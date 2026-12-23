"""Contribution registration, withdrawal and correction.

Lock order (extends the Block 8 order without changing any relative order of it):
session or membership -> production order (batch) -> operation -> contribution -> operator ->
terminal -> OperationVariant (taken by the trigger), with the Factory only in share mode.
Every flow that locks an operation takes its production order first, and every flow that creates
or moves a contribution into an operation takes that operation exclusively before touching the
contribution. Withdrawals and quantity corrections take neither an operation nor an order.
"""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.compensation import CompensationStatementItem
from app.models.identity import Factory
from app.models.production import (
    Batch,
    Contribution,
    Operation,
    OperationVariant,
    Operator,
    Terminal,
)
from app.services.authorization import require_resource_permission
from app.services.notifications import notify_permission_holders
from app.services.rbac import ConflictError


_CORRECTABLE_FIELDS = {"quantity", "operator_id", "terminal_id", "operation_variant_id"}
MAX_CONTRIBUTION_QUANTITY = 1_000_000


_ID_REUSED = "The request identifier was already used for different data"
_IN_STATEMENT = "The contribution is already part of a compensation statement"
OPERATIONS_MANAGE = "operations.manage"


def register_contribution(session: Session, **kwargs) -> Contribution:
    """Register an active production row for authenticated Operator/Terminal IDs."""
    return register_contribution_with_status(session, **kwargs)[0]


def _same_data(
    row: Contribution, *, factory_id: UUID, operation_variant_id: UUID, operator_id: UUID,
    terminal_id: UUID, quantity: int,
) -> bool:
    return (row.factory_id, row.operation_variant_id, row.operator_id, row.terminal_id, row.quantity) == (
        factory_id, operation_variant_id, operator_id, terminal_id, quantity)


def register_contribution_with_status(
    session: Session,
    *,
    factory_id: UUID,
    operation_variant_id: UUID,
    operator_id: UUID,
    terminal_id: UUID,
    terminal_credential_hash: str,
    quantity: int,
    session_factory_epoch: int,
    client_request_id: UUID | None = None,
) -> tuple[Contribution, bool]:
    """Register a production row; returns it and whether it was created now (False: a replay).

    ``client_request_id`` is the client's idempotency key, unique per Factory: repeating it with the
    same data returns the stored contribution, with other data it is refused. ``id`` of the result is
    always the server's own identifier. ``session_factory_epoch`` is the Factory epoch stamped on the
    Operator session making the request. It is required on purpose: it is compared again once the
    Factory is locked, and a caller that could leave it out would silently switch that guard off.
    """
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValueError("Contribution quantity must be an integer")
    if not 1 <= quantity <= MAX_CONTRIBUTION_QUANTITY:
        raise ValueError("Contribution quantity must be between 1 and 1,000,000")

    data = dict(
        factory_id=factory_id, operation_variant_id=operation_variant_id,
        operator_id=operator_id, terminal_id=terminal_id, quantity=quantity,
    )
    if client_request_id is not None:
        # Two requests with the same identifier in one Factory take turns, so the second sees the first.
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"contribution-request:{factory_id}:{client_request_id}"},
        )
        # Only this Factory is searched: the identifier of another Factory does not exist here, so it is
        # treated as new and nothing tells the two apart. ``id`` is also compared while contributions
        # exist whose identifier was chosen by the client before migration 0010 (see the plan, section 9).
        existing = session.scalar(
            select(Contribution).where(
                Contribution.factory_id == factory_id,
                (Contribution.client_request_id == client_request_id) | (Contribution.id == client_request_id),
            )
        )
        if existing is not None:
            if _same_data(existing, **data):
                return existing, False
            raise ValueError(_ID_REUSED)

    # Plain read to learn which production order and operation this variant belongs to.
    target = session.execute(
        select(Operation.id, Operation.batch_id)
        .join(OperationVariant, OperationVariant.operation_id == Operation.id)
        .where(
            OperationVariant.id == operation_variant_id,
            OperationVariant.factory_id == factory_id,
            Operation.factory_id == factory_id,
        )
    ).first()
    if target is None:
        raise LookupError("Available operation variant not found")
    operation_id, batch_id = target
    # Production order shared, then operation exclusive: the order every flow uses.
    batch = session.scalar(
        select(Batch).where(Batch.id == batch_id, Batch.factory_id == factory_id)
        .with_for_update(read=True).execution_options(populate_existing=True)
    )
    if batch is None:
        raise LookupError("Available operation variant not found")
    if batch.status != "OPEN":
        raise ValueError("Contributions are accepted only for OPEN production orders")
    operation = session.scalar(
        select(Operation).where(Operation.id == operation_id, Operation.factory_id == factory_id)
        .with_for_update().execution_options(populate_existing=True)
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
    # The session was validated before this lock: a deactivation and reactivation of the
    # Factory may have happened while waiting for it. Compare again, now that the Factory
    # is locked and its epoch cannot move until this transaction ends.
    if factory.operator_session_epoch != session_factory_epoch:
        raise PermissionError("Operator session predates a Factory deactivation")

    request_id = client_request_id or uuid4()
    # A row with this request can still appear between the check and here (a write that bypassed the
    # lock): never a 500, the row that won is read back.
    inserted = session.execute(
        pg_insert(Contribution).values(
            id=uuid4(), client_request_id=request_id, status="ACTIVE", **data,
        ).on_conflict_do_nothing(index_elements=[Contribution.factory_id, Contribution.client_request_id])
        .returning(Contribution.id)
    ).first()
    stored = session.scalar(
        select(Contribution).where(
            Contribution.factory_id == factory_id, Contribution.client_request_id == request_id)
        .execution_options(populate_existing=True)
    )
    if inserted is None:
        if _same_data(stored, **data):
            return stored, False
        raise ValueError(_ID_REUSED)
    return stored, True


def _authorize_contribution(
    session: Session, *, contribution_id: UUID, actor_user_id: UUID, factory_id: UUID | None,
) -> UUID:
    """Membership first. A foreign or missing contribution is the same LookupError."""
    statement = select(Contribution.factory_id).where(Contribution.id == contribution_id)
    if factory_id is not None:
        statement = statement.where(Contribution.factory_id == factory_id)
    found = session.scalar(statement)
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=found,
        permission_code="contributions.correct",
        not_found="Contribution not found",
    )
    return found


def _lock_contribution(session: Session, contribution_id: UUID, factory_id: UUID) -> Contribution:
    contribution = session.scalar(
        select(Contribution)
        .where(Contribution.id == contribution_id, Contribution.factory_id == factory_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if contribution is None:
        raise LookupError("Contribution not found")
    if session.scalar(
        select(CompensationStatementItem.id).where(CompensationStatementItem.contribution_id == contribution_id)
    ) is not None:
        raise ConflictError(_IN_STATEMENT)
    return contribution


def _notify_withdrawal(session: Session, contribution: Contribution, reason: str) -> None:
    notify_permission_holders(
        session, factory_id=contribution.factory_id, permission_code=OPERATIONS_MANAGE,
        type="CONTRIBUTION_WITHDRAWN", title="Contribution withdrawn",
        message=f"A contribution of {contribution.quantity} units was withdrawn. Reason: {reason}",
        now=datetime.now(timezone.utc),
    )


def correct_contribution(
    session: Session,
    *,
    contribution_id: UUID,
    actor_user_id: UUID,
    reason: str,
    changes: dict[str, object],
    factory_id: UUID | None = None,
) -> Contribution:
    """Correct a production row; a PostgreSQL trigger enforces capacity and audit.

    A correction that moves the contribution to another operation variant first takes the destination
    production order (shared) and operation (exclusive), exactly like a registration, so the two can
    never wait for each other. A quantity correction takes neither.
    """
    if not reason.strip():
        raise ValueError("A correction reason is required")
    if not changes or not changes.keys() <= _CORRECTABLE_FIELDS:
        raise ValueError(f"Changes must contain only {_CORRECTABLE_FIELDS}")
    if "quantity" in changes:
        quantity = changes["quantity"]
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not (
            1 <= quantity <= MAX_CONTRIBUTION_QUANTITY
        ):
            raise ValueError("Contribution quantity must be between 1 and 1,000,000")
    factory_id = _authorize_contribution(
        session, contribution_id=contribution_id, actor_user_id=actor_user_id, factory_id=factory_id)
    destination = changes.get("operation_variant_id")
    if destination is not None:
        target = session.execute(
            select(Operation.id, Operation.batch_id)
            .join(OperationVariant, OperationVariant.operation_id == Operation.id)
            .where(OperationVariant.id == destination, OperationVariant.factory_id == factory_id,
                   Operation.factory_id == factory_id)
        ).first()
        if target is None:
            raise LookupError("Operation variant not found")
        batch = session.scalar(
            select(Batch).where(Batch.id == target.batch_id, Batch.factory_id == factory_id)
            .with_for_update(read=True).execution_options(populate_existing=True)
        )
        if batch.status != "OPEN":
            raise ConflictError("Contributions can only be moved into an OPEN production order")
        operation = session.scalar(
            select(Operation).where(Operation.id == target.id, Operation.factory_id == factory_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if operation.status != "OPEN":
            raise ConflictError("Contributions can only be moved into an OPEN operation")
    contribution = _lock_contribution(session, contribution_id, factory_id)
    if contribution.status != "ACTIVE":
        # A withdrawn contribution is history: it is never changed or made ACTIVE again.
        raise ConflictError("Only ACTIVE contributions may be corrected")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    for field, value in changes.items():
        setattr(contribution, field, value)
    session.flush()
    return contribution


def withdraw_contribution(
    session: Session, *, contribution_id: UUID, actor_user_id: UUID, reason: str,
    factory_id: UUID | None = None,
) -> Contribution:
    """Withdraw without deleting; capacity and AuditLog are enforced by PostgreSQL.

    It takes no operation and no production order, so it never waits for a registration or a closure:
    it only releases capacity. A withdrawn contribution is never made ACTIVE again.
    """
    if not reason.strip():
        raise ValueError("A withdrawal reason is required")
    factory_id = _authorize_contribution(
        session, contribution_id=contribution_id, actor_user_id=actor_user_id, factory_id=factory_id)
    contribution = _lock_contribution(session, contribution_id, factory_id)
    if contribution.status != "ACTIVE":
        raise ConflictError("Only ACTIVE contributions may be withdrawn")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    contribution.status = "WITHDRAWN"
    session.flush()
    _notify_withdrawal(session, contribution, reason.strip())
    return contribution
