"""Read-only queries of orders, operations and contributions.

Every function authorizes with an active membership (no permission is needed to read) and
takes no row lock, so a read never makes an administrator wait for a writer. A foreign or
missing Factory, and a foreign or missing record inside one, are the same ``LookupError``.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.models.production import (
    Batch,
    BatchTemplate,
    BatchVariant,
    Contribution,
    Operation,
    OperationNote,
    OperationVariant,
    Operator,
    Terminal,
)
from app.services.rbac import _require_member

MAX_PAGE = 100
DEFAULT_PAGE = 50
BATCH_STATUSES = ("OPEN", "CLOSED", "CANCELLED")


@dataclass(frozen=True)
class Page:
    items: list
    next_cursor: str | None


@dataclass(frozen=True)
class VariantProgress:
    operation_variant_id: UUID
    batch_variant_id: UUID
    variant_name: str
    target_quantity: int
    contributed_quantity: int

    @property
    def remaining_quantity(self) -> int:
        return self.target_quantity - self.contributed_quantity


@dataclass(frozen=True)
class OperationSummary:
    id: UUID
    batch_id: UUID
    name: str
    description: str | None
    status: str
    created_at: datetime
    variants: list[VariantProgress]

    @property
    def target_quantity(self) -> int:
        return sum(v.target_quantity for v in self.variants)

    @property
    def contributed_quantity(self) -> int:
        return sum(v.contributed_quantity for v in self.variants)

    @property
    def remaining_quantity(self) -> int:
        return self.target_quantity - self.contributed_quantity


@dataclass(frozen=True)
class BatchDetail:
    batch: Batch
    variants: list[BatchVariant]
    operations: list[OperationSummary]


def encode_cursor(moment: datetime, identifier: UUID) -> str:
    return base64.urlsafe_b64encode(f"{moment.isoformat()}|{identifier}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    """A cursor that is not ours is a 422 (ValueError), never a 500."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        moment, identifier = base64.urlsafe_b64decode(padded.encode()).decode().split("|")
        return datetime.fromisoformat(moment), UUID(identifier)
    except (ValueError, binascii.Error, UnicodeDecodeError) as error:
        raise ValueError("The cursor is not valid") from error


def _page_size(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_PAGE
    if not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"The page size must be between 1 and {MAX_PAGE}")
    return limit


def _before(moment_column, id_column, cursor: str | None):
    if cursor is None:
        return None
    moment, identifier = decode_cursor(cursor)
    return or_(moment_column < moment, and_(moment_column == moment, id_column < identifier))


def _own_batch(session: Session, factory_id: UUID, batch_id: UUID) -> Batch:
    batch = session.scalar(
        select(Batch).where(Batch.id == batch_id, Batch.factory_id == factory_id)
    )
    if batch is None:
        raise LookupError("Batch not found")
    return batch


def list_batches(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, status: str | None = None,
    limit: int | None = None, cursor: str | None = None,
) -> Page:
    """Newest first, by (created_at, id); the cursor is the last row of the previous page."""
    _require_member(session, actor_user_id, factory_id)
    size = _page_size(limit)
    if status is not None and status not in BATCH_STATUSES:
        raise ValueError("Unknown status")
    statement = select(Batch).where(Batch.factory_id == factory_id)
    if status is not None:
        statement = statement.where(Batch.status == status)
    after = _before(Batch.created_at, Batch.id, cursor)
    if after is not None:
        statement = statement.where(after)
    rows = list(session.scalars(
        statement.order_by(Batch.created_at.desc(), Batch.id.desc()).limit(size + 1)
    ))
    more = len(rows) > size
    rows = rows[:size]
    return Page(rows, encode_cursor(rows[-1].created_at, rows[-1].id) if more else None)


def _operation_summaries(
    session: Session, factory_id: UUID, *, batch_id: UUID | None = None,
    operation_id: UUID | None = None,
) -> list[OperationSummary]:
    operations = select(Operation).where(Operation.factory_id == factory_id)
    if batch_id is not None:
        operations = operations.where(Operation.batch_id == batch_id)
    if operation_id is not None:
        operations = operations.where(Operation.id == operation_id)
    operations = list(session.scalars(operations.order_by(Operation.created_at, Operation.id)))
    if not operations:
        return []
    contributed = func.coalesce(
        func.sum(case((Contribution.status == "ACTIVE", Contribution.quantity), else_=0)), 0
    )
    rows = session.execute(
        select(
            OperationVariant.operation_id, OperationVariant.id, OperationVariant.batch_variant_id,
            BatchVariant.name, OperationVariant.target_quantity, contributed,
        )
        .join(BatchVariant, BatchVariant.id == OperationVariant.batch_variant_id)
        .outerjoin(Contribution, Contribution.operation_variant_id == OperationVariant.id)
        .where(
            OperationVariant.factory_id == factory_id,
            OperationVariant.operation_id.in_([operation.id for operation in operations]),
        )
        .group_by(
            OperationVariant.operation_id, OperationVariant.id, OperationVariant.batch_variant_id,
            BatchVariant.name, OperationVariant.target_quantity,
        )
        .order_by(BatchVariant.name, OperationVariant.id)
    ).all()
    by_operation: dict[UUID, list[VariantProgress]] = {operation.id: [] for operation in operations}
    for op_id, ov_id, bv_id, name, target, total in rows:
        by_operation[op_id].append(VariantProgress(ov_id, bv_id, name, int(target), int(total)))
    return [
        OperationSummary(
            operation.id, operation.batch_id, operation.name, operation.description,
            operation.status, operation.created_at, by_operation[operation.id],
        )
        for operation in operations
    ]


def get_batch(session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID) -> BatchDetail:
    _require_member(session, actor_user_id, factory_id)
    batch = _own_batch(session, factory_id, batch_id)
    variants = list(session.scalars(
        select(BatchVariant).where(BatchVariant.batch_id == batch.id, BatchVariant.factory_id == factory_id)
        .order_by(BatchVariant.name, BatchVariant.id)
    ))
    return BatchDetail(batch, variants, _operation_summaries(session, factory_id, batch_id=batch.id))


def list_batch_operations(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID
) -> list[OperationSummary]:
    _require_member(session, actor_user_id, factory_id)
    _own_batch(session, factory_id, batch_id)
    return _operation_summaries(session, factory_id, batch_id=batch_id)


def get_operation(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operation_id: UUID
) -> OperationSummary:
    _require_member(session, actor_user_id, factory_id)
    found = _operation_summaries(session, factory_id, operation_id=operation_id)
    if not found:
        raise LookupError("Operation not found")
    return found[0]


@dataclass(frozen=True)
class ContributionRow:
    id: UUID
    operation_variant_id: UUID
    variant_name: str
    operator_id: UUID
    operator_name: str
    terminal_id: UUID
    terminal_name: str
    quantity: int
    status: str
    registered_at: datetime


def list_operation_contributions(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operation_id: UUID,
    limit: int | None = None, cursor: str | None = None,
) -> Page:
    """Newest first, with who registered each one and on which Terminal."""
    _require_member(session, actor_user_id, factory_id)
    if session.scalar(
        select(Operation.id).where(Operation.id == operation_id, Operation.factory_id == factory_id)
    ) is None:
        raise LookupError("Operation not found")
    size = _page_size(limit)
    statement = (
        select(Contribution, BatchVariant.name, Operator.name, Terminal.name)
        .join(OperationVariant, OperationVariant.id == Contribution.operation_variant_id)
        .join(BatchVariant, BatchVariant.id == OperationVariant.batch_variant_id)
        .join(Operator, Operator.id == Contribution.operator_id)
        .join(Terminal, Terminal.id == Contribution.terminal_id)
        .where(Contribution.factory_id == factory_id, OperationVariant.operation_id == operation_id)
    )
    after = _before(Contribution.registered_at, Contribution.id, cursor)
    if after is not None:
        statement = statement.where(after)
    rows = session.execute(
        statement.order_by(Contribution.registered_at.desc(), Contribution.id.desc()).limit(size + 1)
    ).all()
    more = len(rows) > size
    rows = rows[:size]
    items = [
        ContributionRow(
            c.id, c.operation_variant_id, variant, c.operator_id, operator, c.terminal_id, terminal,
            c.quantity, c.status, c.registered_at,
        )
        for c, variant, operator, terminal in rows
    ]
    last = rows[-1][0] if rows else None
    return Page(items, encode_cursor(last.registered_at, last.id) if more else None)


@dataclass(frozen=True)
class AvailableVariant:
    operation_variant_id: UUID
    variant_name: str
    remaining_quantity: int


@dataclass(frozen=True)
class AvailableOperation:
    operation_id: UUID
    operation_name: str
    batch_code: str
    product_name: str
    variants: list[AvailableVariant]


def available_operations(session: Session, *, factory_id: UUID) -> list[AvailableOperation]:
    """What an Operator can register against: OPEN operations of OPEN orders, variants with room left.

    The caller is an authenticated Operator session of ``factory_id``. Customer names and targets are
    not part of the answer.
    """
    contributed = func.coalesce(
        func.sum(case((Contribution.status == "ACTIVE", Contribution.quantity), else_=0)), 0
    )
    rows = session.execute(
        select(
            Operation.id, Operation.name, Batch.batch_code, Batch.product_name,
            OperationVariant.id, BatchVariant.name, OperationVariant.target_quantity, contributed,
        )
        .join(Batch, Batch.id == Operation.batch_id)
        .join(OperationVariant, OperationVariant.operation_id == Operation.id)
        .join(BatchVariant, BatchVariant.id == OperationVariant.batch_variant_id)
        .outerjoin(Contribution, Contribution.operation_variant_id == OperationVariant.id)
        .where(Operation.factory_id == factory_id, Operation.status == "OPEN", Batch.status == "OPEN")
        .group_by(Operation.id, Operation.name, Batch.batch_code, Batch.product_name,
                  OperationVariant.id, BatchVariant.name, OperationVariant.target_quantity)
        .order_by(Batch.batch_code, Operation.name, Operation.id, BatchVariant.name, OperationVariant.id)
    ).all()
    grouped: dict[UUID, AvailableOperation] = {}
    for op_id, op_name, code, product, ov_id, variant, target, total in rows:
        remaining = int(target) - int(total)
        if remaining <= 0:
            continue
        entry = grouped.setdefault(op_id, AvailableOperation(op_id, op_name, code, product, []))
        entry.variants.append(AvailableVariant(ov_id, variant, remaining))
    return list(grouped.values())


def list_operation_notes(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operation_id: UUID
) -> list[OperationNote]:
    """Notes of an operation, oldest first. A foreign or missing operation is the same LookupError."""
    _require_member(session, actor_user_id=actor_user_id, factory_id=factory_id)
    if session.scalar(select(Operation.id).where(
            Operation.id == operation_id, Operation.factory_id == factory_id)) is None:
        raise LookupError("Operation not found")
    return list(session.scalars(
        select(OperationNote).where(
            OperationNote.operation_id == operation_id, OperationNote.factory_id == factory_id)
        .order_by(OperationNote.created_at, OperationNote.id)))


@dataclass(frozen=True)
class TemplateRow:
    id: UUID
    name: str
    reference_code: str
    product_name: str
    variant_count: int
    operation_count: int
    revision: int
    created_at: datetime


def get_template(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, template_id: UUID
) -> BatchTemplate:
    """The whole template (its ``form`` is the preload). A foreign or missing one is the same 404."""
    _require_member(session, actor_user_id, factory_id)
    template = session.scalar(
        select(BatchTemplate).where(BatchTemplate.id == template_id, BatchTemplate.factory_id == factory_id)
    )
    if template is None:
        raise LookupError("Template not found")
    return template


def list_templates(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, limit: int | None = None,
    cursor: str | None = None,
) -> Page:
    """Newest first, by (created_at, id). Only summary columns are read: never the whole configuration."""
    _require_member(session, actor_user_id, factory_id)
    size = _page_size(limit)
    configuration = BatchTemplate.default_configuration
    statement = select(
        BatchTemplate.id, BatchTemplate.name, BatchTemplate.reference_code,
        configuration["product_name"].astext.label("product_name"),
        func.coalesce(func.jsonb_array_length(configuration["variants"]), 0).label("variant_count"),
        func.coalesce(func.jsonb_array_length(configuration["operations"]), 0).label("operation_count"),
        BatchTemplate.revision, BatchTemplate.created_at,
    ).where(BatchTemplate.factory_id == factory_id)
    after = _before(BatchTemplate.created_at, BatchTemplate.id, cursor)
    if after is not None:
        statement = statement.where(after)
    rows = session.execute(
        statement.order_by(BatchTemplate.created_at.desc(), BatchTemplate.id.desc()).limit(size + 1)
    ).all()
    more = len(rows) > size
    rows = rows[:size]
    items = [TemplateRow(*row) for row in rows]
    return Page(items, encode_cursor(items[-1].created_at, items[-1].id) if more else None)
