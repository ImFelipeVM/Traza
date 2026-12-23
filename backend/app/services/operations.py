"""Operations and their variants: creation, targets, closing, reopening and cancelling.

Every flow authorizes first (it locks the administrator's membership), reads plainly what it needs to
know which production order the row belongs to, and then takes the locks in the order of
``production_locks``. PostgreSQL repeats each rule in a trigger, so a direct change is covered too.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.audit import AuditLog
from app.models.production import (
    Batch,
    Contribution,
    Operation,
    OperationNote,
    OperationVariant,
)
from app.services.notifications import notify_permission_holders
from app.services.operators import clean_reason, clean_text
from app.services.production_locks import (
    OPERATIONS_MANAGE,
    authorize_manager,
    lock_batch,
    lock_batch_variants,
    lock_operation,
    lock_operation_variant,
)
from app.services.rbac import ConflictError

MAX_NAME_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 1000
MAX_OPERATION_VARIANTS = 200
MAX_NOTE_LENGTH = 2000
# Limits of the operations a production order is created with (from a form or a template): the
# operations themselves and the OperationVariant rows they add up to (a general operation counts
# one row per variant of the order).
MAX_BATCH_OPERATIONS = 100
MAX_BATCH_OPERATION_VARIANTS = 5000


@dataclass(frozen=True)
class VariantTarget:
    batch_variant_id: UUID
    target_quantity: int


@dataclass(frozen=True)
class OperationVariantRef:
    """A variant of a form operation, named by the local ``ref`` the form gives its variant."""

    variant_ref: str
    target_quantity: int


@dataclass(frozen=True)
class OperationInput:
    """An operation of a form: ``variants`` None is a general operation that covers every variant in full."""

    name: str
    description: str | None = None
    variants: list[OperationVariantRef] | None = None


def _target(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("A target must be a whole number of at least 1")
    return value


def _notify(session: Session, factory_id: UUID, kind: str, title: str, message: str) -> None:
    notify_permission_holders(
        session, factory_id=factory_id, permission_code=OPERATIONS_MANAGE, type=kind, title=title,
        message=message, now=datetime.now(timezone.utc),
    )


def _plain_operation_batch(session: Session, factory_id: UUID, operation_id: UUID) -> UUID:
    """Which production order an operation belongs to (a plain read, before any lock)."""
    batch_id = session.scalar(
        select(Operation.batch_id).where(Operation.id == operation_id, Operation.factory_id == factory_id))
    if batch_id is None:
        raise LookupError("Operation not found")
    return batch_id


def _active_total(session: Session, operation_id: UUID) -> int:
    return int(session.scalar(
        select(func.coalesce(func.sum(Contribution.quantity), 0))
        .join(OperationVariant, OperationVariant.id == Contribution.operation_variant_id)
        .where(OperationVariant.operation_id == operation_id, Contribution.status == "ACTIVE")
    ))


def _target_total(session: Session, operation_id: UUID) -> int:
    return int(session.scalar(
        select(func.coalesce(func.sum(OperationVariant.target_quantity), 0))
        .where(OperationVariant.operation_id == operation_id)
    ))


def _check_room(session: Session, batch_id: UUID, *, operations: int = 0, rows: int = 0) -> None:
    """A clear message before PostgreSQL refuses; its limit triggers stay the guard that cannot be raced."""
    if operations and int(session.scalar(
            select(func.count(Operation.id)).where(Operation.batch_id == batch_id))) + operations > MAX_BATCH_OPERATIONS:
        raise ConflictError(f"A production order allows at most {MAX_BATCH_OPERATIONS} operations")
    if rows and int(session.scalar(
            select(func.count(OperationVariant.id)).where(OperationVariant.batch_id == batch_id))
    ) + rows > MAX_BATCH_OPERATION_VARIANTS:
        raise ConflictError(
            f"A production order allows at most {MAX_BATCH_OPERATION_VARIANTS} operation variants")


def pick_targets(quantities: dict[UUID, int], requested: list[VariantTarget] | None) -> list[tuple[UUID, int]]:
    """(BatchVariant id, target) in id order; a general operation (``requested`` None) covers every variant in full.

    Pure: ``quantities`` holds the quantity of each variant the operation may use. It is the one place
    where a target is checked against its variant, for an existing order (rows locked first) and for an
    order that is being created (variants not stored yet).
    """
    if requested is None:
        return sorted(quantities.items())
    if not 1 <= len(requested) <= MAX_OPERATION_VARIANTS:
        raise ValueError(f"An operation needs 1 to {MAX_OPERATION_VARIANTS} variants")
    ids = [item.batch_variant_id for item in requested]
    if len(set(ids)) != len(ids):
        raise ValueError("A variant appears twice in the operation")
    if not set(ids) <= set(quantities):
        raise LookupError("Variant not found")
    targets = {item.batch_variant_id: _target(item.target_quantity) for item in requested}
    for variant_id, target in targets.items():
        if target > quantities[variant_id]:
            raise ConflictError("A target cannot exceed the quantity of its variant")
    return [(variant_id, targets[variant_id]) for variant_id in sorted(targets)]


def _resolve_targets(
    session: Session, factory_id: UUID, batch_id: UUID, requested: list[VariantTarget] | None
) -> list[tuple[UUID, str, int]]:
    """(BatchVariant id, name, target) in id order; general operations cover every variant in full.

    The BatchVariants are locked shared here, so no one lowers one while the targets are written.
    """
    if requested is None:
        variants = lock_batch_variants(session, factory_id, batch_id)
    else:
        if not 1 <= len(requested) <= MAX_OPERATION_VARIANTS:
            raise ValueError(f"An operation needs 1 to {MAX_OPERATION_VARIANTS} variants")
        ids = [item.batch_variant_id for item in requested]
        if len(set(ids)) != len(ids):
            raise ValueError("A variant appears twice in the operation")
        variants = lock_batch_variants(session, factory_id, batch_id, ids)
    by_id = {v.id: v for v in variants}
    picked = pick_targets({v.id: v.quantity for v in variants}, requested)
    return [(variant_id, by_id[variant_id].name, target) for variant_id, target in picked]


def insert_operation(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID, name: str,
    description: str | None, resolve,
) -> Operation:
    """Insert an OPEN operation, its OperationVariant rows and its audit entry (the caller authorized).

    ``resolve`` returns the (BatchVariant id, name, target) rows once the operation exists. The caller
    holds the production order: ``create_operation`` takes it shared before this runs, and a new order is
    held by the transaction that inserts it. This function takes no lock of its own on the order.
    """
    operation = Operation(
        id=uuid4(), factory_id=factory_id, batch_id=batch_id, name=name, description=description,
        status="OPEN")
    session.add(operation)
    session.flush()
    chosen = resolve()
    session.add_all(
        OperationVariant(
            id=uuid4(), factory_id=factory_id, batch_id=batch_id, operation_id=operation.id,
            batch_variant_id=variant_id, target_quantity=target)
        for variant_id, _name, target in chosen
    )
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Operation",
        entity_id=operation.id, action="operation.created",
        new_values={
            "name": name, "batch_id": str(batch_id),
            "variants": [{"batch_variant_id": str(v), "target_quantity": t} for v, _n, t in chosen],
        },
    ))
    session.flush()
    return operation


def create_operation(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID, name: str,
    description: str | None = None, variants: list[VariantTarget] | None = None,
) -> Operation:
    """A general operation (``variants`` None) covers every variant in full; a specific one, only those given."""
    name = clean_text(name, what="The name", maximum=MAX_NAME_LENGTH)
    if description is not None:
        description = clean_text(description, what="The description", maximum=MAX_DESCRIPTION_LENGTH)
    authorize_manager(session, actor_user_id, factory_id)
    batch = lock_batch(session, factory_id, batch_id)
    if batch.status != "OPEN":
        raise ConflictError("Operations are created only in an OPEN production order")
    _check_room(session, batch_id, operations=1)

    def resolve():
        chosen = _resolve_targets(session, factory_id, batch_id, variants)
        _check_room(session, batch_id, rows=len(chosen))
        return chosen

    return insert_operation(
        session, actor_user_id=actor_user_id, factory_id=factory_id, batch_id=batch_id, name=name,
        description=description, resolve=resolve)


def add_operation_variant(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operation_id: UUID,
    batch_variant_id: UUID, target_quantity: int,
) -> OperationVariant:
    authorize_manager(session, actor_user_id, factory_id)
    batch_id = _plain_operation_batch(session, factory_id, operation_id)
    batch = lock_batch(session, factory_id, batch_id)
    operation = lock_operation(session, factory_id, operation_id)
    if batch.status != "OPEN" or operation.status != "OPEN":
        raise ConflictError("Variants are added only to an OPEN operation of an OPEN production order")
    if session.scalar(select(OperationVariant.id).where(
            OperationVariant.operation_id == operation_id,
            OperationVariant.batch_variant_id == batch_variant_id)) is not None:
        raise ConflictError("The operation already covers that variant")
    _check_room(session, batch_id, rows=1)
    (_variant_id, _name, target), = _resolve_targets(
        session, factory_id, batch_id, [VariantTarget(batch_variant_id, target_quantity)])
    row = OperationVariant(
        id=uuid4(), factory_id=factory_id, batch_id=batch_id, operation_id=operation_id,
        batch_variant_id=batch_variant_id, target_quantity=target)
    session.add(row)
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Operation",
        entity_id=operation_id, action="operation.variant_added",
        new_values={"batch_variant_id": str(batch_variant_id), "target_quantity": target},
    ))
    session.flush()
    return row


def change_target(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operation_variant_id: UUID,
    target_quantity: int, reason: str,
) -> OperationVariant:
    """Never below what was contributed, never above the variant (the database enforces both)."""
    target_quantity = _target(target_quantity)
    reason = clean_reason(reason)
    authorize_manager(session, actor_user_id, factory_id)
    found = session.execute(
        select(OperationVariant.operation_id, OperationVariant.batch_id, OperationVariant.batch_variant_id)
        .where(OperationVariant.id == operation_variant_id, OperationVariant.factory_id == factory_id)
    ).first()
    if found is None:
        raise LookupError("Operation variant not found")
    operation_id, batch_id, batch_variant_id = found
    batch = lock_batch(session, factory_id, batch_id)
    operation = lock_operation(session, factory_id, operation_id)
    if batch.status != "OPEN" or operation.status != "OPEN":
        raise ConflictError("Targets change only in an OPEN operation of an OPEN production order")
    (variant,) = lock_batch_variants(session, factory_id, batch_id, [batch_variant_id])
    if target_quantity > variant.quantity:
        raise ConflictError("A target cannot exceed the quantity of its variant")
    row = lock_operation_variant(session, factory_id, operation_variant_id)
    old = row.target_quantity
    if old == target_quantity:
        raise ConflictError("The target already has that value")
    contributed = int(session.scalar(
        select(func.coalesce(func.sum(Contribution.quantity), 0))
        .where(Contribution.operation_variant_id == operation_variant_id, Contribution.status == "ACTIVE")))
    if target_quantity < contributed:
        raise ConflictError("A target cannot be lower than what was already contributed")
    row.target_quantity = target_quantity
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="OperationVariant",
        entity_id=row.id, action="operation_variant.target_changed",
        old_values={"target_quantity": old}, new_values={"target_quantity": target_quantity},
        reason=reason,
    ))
    session.flush()
    return row


def _change_state(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operation_id: UUID, reason: str,
    new_status: str,
) -> Operation:
    reason = clean_reason(reason)
    authorize_manager(session, actor_user_id, factory_id)
    batch_id = _plain_operation_batch(session, factory_id, operation_id)
    batch = lock_batch(session, factory_id, batch_id)
    operation = lock_operation(session, factory_id, operation_id)
    if new_status == "CLOSED" or new_status == "CANCELLED":
        if operation.status != "OPEN":
            raise ConflictError("The operation is not OPEN")
    elif operation.status != "CLOSED":
        raise ConflictError("Only a CLOSED operation can be reopened")
    elif batch.status != "OPEN":
        raise ConflictError("An operation is reopened only while its production order is OPEN")
    if new_status == "CANCELLED" and _active_total(session, operation_id) > 0:
        raise ConflictError("An operation with active contributions cannot be cancelled")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    operation.status = new_status
    session.flush()
    if new_status == "CLOSED":
        remaining = _target_total(session, operation_id) - _active_total(session, operation_id)
        if remaining > 0:
            _notify(session, factory_id, "OPERATION_CLOSED_WITH_REMAINING", "Operation closed with units pending",
                    f"Operation {operation.name} of {batch.batch_code} was closed with {remaining} units pending.")
    elif new_status == "CANCELLED":
        _notify(session, factory_id, "OPERATION_CANCELLED", "Operation cancelled",
                f"Operation {operation.name} of {batch.batch_code} was cancelled.")
    return operation


def close_operation(session: Session, **kwargs) -> Operation:
    return _change_state(session, new_status="CLOSED", **kwargs)


def reopen_operation(session: Session, **kwargs) -> Operation:
    return _change_state(session, new_status="OPEN", **kwargs)


def cancel_operation(session: Session, **kwargs) -> Operation:
    return _change_state(session, new_status="CANCELLED", **kwargs)


def add_note(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operation_id: UUID, content: str
) -> OperationNote:
    content = clean_text(content, what="The note", maximum=MAX_NOTE_LENGTH)
    authorize_manager(session, actor_user_id, factory_id)
    _plain_operation_batch(session, factory_id, operation_id)
    note = OperationNote(
        id=uuid4(), factory_id=factory_id, operation_id=operation_id, user_id=actor_user_id,
        content=content)
    session.add(note)
    session.flush()
    session.refresh(note)
    return note
