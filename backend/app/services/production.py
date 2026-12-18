"""Authorized production correction services."""

from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.identity import Factory
from app.models.production import Contribution, Operation, OperationVariant, Operator, Terminal
from app.services.authorization import require_resource_permission


_CORRECTABLE_FIELDS = {"quantity", "operator_id", "terminal_id", "operation_variant_id"}
MAX_CONTRIBUTION_QUANTITY = 1_000_000


def register_contribution(
    session: Session,
    *,
    factory_id: UUID,
    operation_variant_id: UUID,
    operator_id: UUID,
    terminal_id: UUID,
    terminal_credential_hash: str,
    quantity: int,
    contribution_id: UUID | None = None,
) -> Contribution:
    """Register an active production row for authenticated Operator/Terminal IDs."""
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValueError("Contribution quantity must be an integer")
    if not 1 <= quantity <= MAX_CONTRIBUTION_QUANTITY:
        raise ValueError("Contribution quantity must be between 1 and 1,000,000")

    record_id = contribution_id or uuid4()
    if contribution_id is not None:
        existing = session.scalar(
            select(Contribution).where(
                Contribution.id == contribution_id,
                Contribution.factory_id == factory_id,
            )
        )
        if existing is not None:
            matches = (
                existing.operation_variant_id == operation_variant_id
                and existing.operator_id == operator_id
                and existing.terminal_id == terminal_id
                and existing.quantity == quantity
            )
            if matches:
                return existing
            raise ValueError("Contribution identifier was already used for different data")

    operation = session.scalar(
        select(Operation)
        .join(OperationVariant, OperationVariant.operation_id == Operation.id)
        .where(
            OperationVariant.id == operation_variant_id,
            OperationVariant.factory_id == factory_id,
            Operation.factory_id == factory_id,
        )
        .with_for_update(of=Operation)
    )
    if operation is None:
        raise LookupError("Available operation variant not found")
    if operation.status != "OPEN":
        raise ValueError("Contributions are accepted only for OPEN operations")

    # Authentication already loaded these rows into this Session. populate_existing
    # replaces those cached values with the ones read under the shared lock.
    operator = session.scalar(
        select(Operator).where(
            Operator.id == operator_id,
            Operator.factory_id == factory_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if operator is None or operator.status != "ACTIVE":
        raise PermissionError("Active Operator session required")
    terminal = session.scalar(
        select(Terminal).where(
            Terminal.id == terminal_id,
            Terminal.factory_id == factory_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        terminal is None
        or terminal.status != "ACTIVE"
        or terminal.revoked_at is not None
        or terminal.credential_hash != terminal_credential_hash
    ):
        raise PermissionError("Active same-Factory Terminal required")
    factory = session.scalar(
        select(Factory)
        .where(Factory.id == factory_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if factory is None or factory.status != "ACTIVE":
        raise PermissionError("Active Factory required")

    contribution = Contribution(
        id=record_id,
        factory_id=factory_id,
        operation_variant_id=operation_variant_id,
        operator_id=operator_id,
        terminal_id=terminal_id,
        quantity=quantity,
        status="ACTIVE",
    )
    session.add(contribution)
    session.flush()
    return contribution


def correct_contribution(
    session: Session,
    *,
    contribution_id: UUID,
    actor_user_id: UUID,
    reason: str,
    changes: dict[str, object],
) -> Contribution:
    """Correct a production row; a PostgreSQL trigger enforces capacity and audit."""
    if not reason.strip():
        raise ValueError("A correction reason is required")
    if not changes or not changes.keys() <= _CORRECTABLE_FIELDS:
        raise ValueError(f"Changes must contain only {_CORRECTABLE_FIELDS}")
    factory_id = session.scalar(
        select(Contribution.factory_id).where(Contribution.id == contribution_id)
    )
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=factory_id,
        permission_code="contributions.correct",
        not_found="Contribution not found",
    )
    contribution = session.scalar(
        select(Contribution)
        .where(Contribution.id == contribution_id, Contribution.factory_id == factory_id)
        .with_for_update()
    )
    if contribution is None:
        raise LookupError("Contribution not found")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    for field, value in changes.items():
        setattr(contribution, field, value)
    session.flush()
    return contribution


def withdraw_contribution(
    session: Session, *, contribution_id: UUID, actor_user_id: UUID, reason: str
) -> Contribution:
    """Withdraw without deleting; capacity and AuditLog are enforced by PostgreSQL."""
    if not reason.strip():
        raise ValueError("A withdrawal reason is required")
    factory_id = session.scalar(
        select(Contribution.factory_id).where(Contribution.id == contribution_id)
    )
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=factory_id,
        permission_code="contributions.correct",
        not_found="Contribution not found",
    )
    contribution = session.scalar(
        select(Contribution)
        .where(Contribution.id == contribution_id, Contribution.factory_id == factory_id)
        .with_for_update()
    )
    if contribution is None:
        raise LookupError("Contribution not found")
    if contribution.status != "ACTIVE":
        raise ValueError("Only ACTIVE contributions may be withdrawn")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    contribution.status = "WITHDRAWN"
    session.flush()
    return contribution
