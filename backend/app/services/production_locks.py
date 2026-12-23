"""Row locks of the production flows, in the one order they all share.

session or membership -> production order -> operation -> BatchVariant -> contribution -> operator ->
terminal -> OperationVariant, and the Factory only in share mode (see the Block 9 lock clarification).
A flow takes the locks it needs in that order, never backwards, and always lists several rows of the same
kind in ascending id order. Authorization comes first (it locks the actor's membership) and a plain read
may come before the production-order lock to learn which order a row belongs to.
"""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.production import Batch, BatchVariant, Operation, OperationVariant
from app.services.authorization import require_factory_permission

OPERATIONS_MANAGE = "operations.manage"


def authorize_manager(session: Session, actor_user_id: UUID, factory_id: UUID) -> None:
    """LookupError for non-members, PermissionError for members without ``operations.manage``."""
    require_factory_permission(
        session, actor_user_id=actor_user_id, factory_id=factory_id, permission_code=OPERATIONS_MANAGE
    )


def lock_batch(session: Session, factory_id: UUID, batch_id: UUID, *, exclusive: bool = False) -> Batch:
    """The production order, shared by default; exclusive only to cancel it or change its variants."""
    statement = select(Batch).where(Batch.id == batch_id, Batch.factory_id == factory_id)
    statement = statement.with_for_update() if exclusive else statement.with_for_update(read=True)
    batch = session.scalar(statement.execution_options(populate_existing=True))
    if batch is None:
        raise LookupError("Batch not found")
    return batch


def lock_operation(session: Session, factory_id: UUID, operation_id: UUID) -> Operation:
    operation = session.scalar(
        select(Operation).where(Operation.id == operation_id, Operation.factory_id == factory_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if operation is None:
        raise LookupError("Operation not found")
    return operation


def lock_batch_variants(
    session: Session, factory_id: UUID, batch_id: UUID, ids: Iterable[UUID] | None = None,
    *, exclusive: bool = False,
) -> list[BatchVariant]:
    """BatchVariants of one order in ascending id order (all of them when ``ids`` is None)."""
    statement = select(BatchVariant).where(
        BatchVariant.batch_id == batch_id, BatchVariant.factory_id == factory_id)
    if ids is not None:
        statement = statement.where(BatchVariant.id.in_(list(ids)))
    statement = statement.order_by(BatchVariant.id)
    statement = statement.with_for_update() if exclusive else statement.with_for_update(read=True)
    return list(session.scalars(statement.execution_options(populate_existing=True)))


def lock_operation_variant(session: Session, factory_id: UUID, operation_variant_id: UUID) -> OperationVariant:
    row = session.scalar(
        select(OperationVariant)
        .where(OperationVariant.id == operation_variant_id, OperationVariant.factory_id == factory_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if row is None:
        raise LookupError("Operation variant not found")
    return row
