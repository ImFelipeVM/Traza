"""Production orders (``Batch``): creation with sequential codes, edits and state changes.

A new order takes its code from the Factory's counter row inside the same transaction
that inserts the order, so a failed creation gives the number back and two creations
never share one. Closing and reopening take the order exclusively; cancelling also takes
every operation of the order, in id order, before counting contributions. Editing variants
takes the order exclusively, so it waits for every flow that holds it shared (registrations,
targets, new operations). Lock order: see ``production_locks``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from datetime import datetime, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.audit import AuditLog
from app.models.production import (
    Batch,
    BatchTemplate,
    BatchVariant,
    Contribution,
    Operation,
    OperationVariant,
)
from app.services.authorization import require_factory_permission
from app.services.notifications import notify_permission_holders
from app.services.operators import clean_reason, clean_text
from app.services import operations as operation_service
from app.services.operations import OperationInput, OperationVariantRef, VariantTarget
from app.services.production_locks import authorize_manager, lock_batch, lock_batch_variants
from app.services.rbac import ConflictError

OPERATIONS_MANAGE = "operations.manage"
MAX_VARIANTS = 200
# Far below the BIGINT limit, so a sum of variants can never overflow.
MAX_VARIANT_QUANTITY = 1_000_000_000_000
MAX_TEXT_LENGTH = 120
CODE_PREFIX = "LOT-"
MAX_ATTRIBUTES = 20
MAX_REF_LENGTH = 40
# The form of an order (what ``POST /batches`` and a template carry), serialized compactly in UTF-8.
MAX_FORM_BYTES = 262_144
_REF = re.compile(r"[A-Za-z0-9_-]{1,40}")


@dataclass(frozen=True)
class VariantInput:
    name: str
    quantity: int
    attributes: dict[str, Any] | None = None
    # Set to change an existing variant of the order; left out to add a new one.
    id: UUID | None = None
    # Local key of a form: the operations of the same form name their variants by it. Never stored.
    ref: str | None = None


@dataclass(frozen=True)
class FormInput:
    """The form of a production order: what a template stores and what ``POST /batches`` receives."""

    reference_code: str
    product_name: str
    customer_name: str | None
    variants: list[VariantInput]
    operations: list[OperationInput] = field(default_factory=list)


class PendingOperationsError(ConflictError):
    """Closing an order that still has OPEN operations needs a note; this carries the list."""

    def __init__(self, pending: list[dict[str, str]]) -> None:
        super().__init__("The production order has OPEN operations; a note is required to close it")
        self.pending = pending


def format_batch_code(number: int) -> str:
    """``LOT-000001``: at least six digits, more when the counter grows past them."""
    return f"{CODE_PREFIX}{number:06d}"


def next_batch_number(session: Session, factory_id: UUID) -> int:
    """Take the next number of the Factory's counter; undone with the transaction.

    The ``UPDATE`` locks the counter row until commit, so creations in one Factory are
    serialized exactly here and nowhere else; other Factories do not wait. Lock order:
    membership -> counter row -> (batch insert: Factory share lock by the write barrier).
    The Factory row is a leaf of the lock graph (see the Block 8 order), so this adds no cycle.
    """
    session.execute(
        text("INSERT INTO batch_code_counters (factory_id, last_value) VALUES (:f, 0) "
             "ON CONFLICT (factory_id) DO NOTHING"),
        {"f": factory_id},
    )
    return session.execute(
        text("UPDATE batch_code_counters SET last_value = last_value + 1 "
             "WHERE factory_id = :f RETURNING last_value"),
        {"f": factory_id},
    ).scalar_one()


def _clean_variants(variants: list[VariantInput]) -> list[VariantInput]:
    if not 1 <= len(variants) <= MAX_VARIANTS:
        raise ValueError(f"A batch needs 1 to {MAX_VARIANTS} variants")
    cleaned = []
    for variant in variants:
        quantity = variant.quantity
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not (
            1 <= quantity <= MAX_VARIANT_QUANTITY
        ):
            raise ValueError("A variant quantity must be a whole number of at least 1")
        cleaned.append(VariantInput(
            name=clean_text(variant.name, what="The variant name", maximum=MAX_TEXT_LENGTH),
            quantity=quantity,
            attributes=dict(variant.attributes or {}),
            id=variant.id,
            ref=variant.ref,
        ))
    return cleaned


def form_dict(form: FormInput) -> dict[str, Any]:
    """The JSON shape of a form (the body of ``POST /batches`` without ``template_id``)."""
    return {
        "reference_code": form.reference_code,
        "product_name": form.product_name,
        "customer_name": form.customer_name,
        "variants": [
            {"ref": v.ref, "name": v.name, "quantity": v.quantity, "attributes": dict(v.attributes or {})}
            for v in form.variants
        ],
        "operations": [
            {
                "name": o.name, "description": o.description,
                "variants": None if o.variants is None else [
                    {"variant_ref": item.variant_ref, "target_quantity": item.target_quantity}
                    for item in o.variants
                ],
            }
            for o in form.operations
        ],
    }


def form_size(form: FormInput) -> int:
    """Bytes of the compact UTF-8 serialization of the form: the 256 KB limit is measured on this."""
    return len(json.dumps(form_dict(form), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _clean_attributes(attributes: dict[str, Any] | None) -> dict[str, str]:
    attributes = attributes or {}
    if len(attributes) > MAX_ATTRIBUTES:
        raise ValueError(f"A variant has at most {MAX_ATTRIBUTES} attributes")
    return {
        clean_text(key, what="An attribute name", maximum=MAX_TEXT_LENGTH):
        clean_text(value, what="An attribute value", maximum=MAX_TEXT_LENGTH)
        for key, value in attributes.items()
    }


def _clean_operation(operation: OperationInput) -> OperationInput:
    variants = None
    if operation.variants is not None:
        variants = [
            OperationVariantRef(item.variant_ref, item.target_quantity) for item in operation.variants
        ]
    return OperationInput(
        name=clean_text(operation.name, what="The operation name", maximum=operation_service.MAX_NAME_LENGTH),
        description=None if operation.description is None else clean_text(
            operation.description, what="The description", maximum=operation_service.MAX_DESCRIPTION_LENGTH),
        variants=variants,
    )


def check_form(form: FormInput, *, require_refs: bool = False) -> None:
    """Rules that relate the parts of a form to each other (a ValueError is a 422).

    Variant refs are unique and well formed; every operation names variants of the form, once each, with
    a whole target from 1 up to the variant's quantity; at most 100 operations and 5000 operation-variant
    rows (a general operation counts one row per variant); at most 256 KB serialized. ``require_refs``
    (templates) asks for a ref on every variant.
    """
    quantity_of: dict[str, int] = {}
    for variant in form.variants:
        if variant.ref is None:
            if require_refs:
                raise ValueError("Every variant of a template needs a ref")
            continue
        if not _REF.fullmatch(variant.ref):
            raise ValueError(f"A variant ref has 1 to {MAX_REF_LENGTH} letters, digits, _ or -")
        if variant.ref in quantity_of:
            raise ValueError("A variant ref appears twice")
        quantity_of[variant.ref] = variant.quantity
    if len(form.operations) > operation_service.MAX_BATCH_OPERATIONS:
        raise ValueError(f"An order allows at most {operation_service.MAX_BATCH_OPERATIONS} operations")
    rows = 0
    for operation in form.operations:
        if operation.variants is None:
            rows += len(form.variants)
            continue
        if not 1 <= len(operation.variants) <= operation_service.MAX_OPERATION_VARIANTS:
            raise ValueError(
                f"An operation needs 1 to {operation_service.MAX_OPERATION_VARIANTS} variants")
        seen: set[str] = set()
        for item in operation.variants:
            if item.variant_ref not in quantity_of:
                raise ValueError("An operation names a variant that the form does not have")
            if item.variant_ref in seen:
                raise ValueError("A variant appears twice in an operation")
            seen.add(item.variant_ref)
            target = item.target_quantity
            if isinstance(target, bool) or not isinstance(target, int) or target < 1:
                raise ValueError("A target must be a whole number of at least 1")
            if target > quantity_of[item.variant_ref]:
                raise ValueError("A target cannot exceed the quantity of its variant")
        rows += len(operation.variants)
    if rows > operation_service.MAX_BATCH_OPERATION_VARIANTS:
        raise ValueError(
            f"The operations of an order add up to at most {operation_service.MAX_BATCH_OPERATION_VARIANTS} variant rows")
    if form_size(form) > MAX_FORM_BYTES:
        raise ValueError("The form is larger than 256 KB")


def clean_form(form: FormInput, *, require_refs: bool = False) -> FormInput:
    """The form with trimmed text and checked parts; the single place that decides if a form is valid."""
    cleaned = FormInput(
        reference_code=clean_text(form.reference_code, what="The reference", maximum=MAX_TEXT_LENGTH),
        product_name=clean_text(form.product_name, what="The product", maximum=MAX_TEXT_LENGTH),
        customer_name=None if form.customer_name is None else clean_text(
            form.customer_name, what="The customer", maximum=MAX_TEXT_LENGTH),
        variants=[
            VariantInput(v.name, v.quantity, _clean_attributes(v.attributes), v.id, v.ref)
            for v in _clean_variants(form.variants)
        ],
        operations=[_clean_operation(operation) for operation in form.operations],
    )
    check_form(cleaned, require_refs=require_refs)
    return cleaned


def lock_template_for_use(session: Session, factory_id: UUID, template_id: UUID) -> None:
    """Lock the template ``FOR KEY SHARE``: it cannot be deleted until this transaction ends, but it can be edited.

    A foreign or missing template is the same ``LookupError``. Only its id is read: an order is created
    from the form that was submitted, and the template is not consulted for anything but its existence.
    """
    found = session.scalar(
        select(BatchTemplate.id)
        .where(BatchTemplate.id == template_id, BatchTemplate.factory_id == factory_id)
        .with_for_update(read=True, key_share=True)
    )
    if found is None:
        raise LookupError("Template not found")


def create_batch(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, reference_code: str,
    product_name: str, customer_name: str | None, variants: list[VariantInput],
    template_id: UUID | None = None, operations: list[OperationInput] | None = None,
) -> Batch:
    """Create an OPEN order with its variants and, when the form has them, its operations; one transaction.

    Everything is checked in memory before any row or counter is touched. The order's total is the sum of
    the variants. ``template_id`` only records provenance: the template is not read, just locked against
    deletion until the order exists. The customer is optional (NULL when absent). Lock order: membership ->
    template (FOR KEY SHARE) -> code counter -> rows of the new order (Factory share lock by the barrier).
    """
    require_factory_permission(
        session, actor_user_id=actor_user_id, factory_id=factory_id,
        permission_code=OPERATIONS_MANAGE,
    )
    form = clean_form(FormInput(
        reference_code, product_name, customer_name, variants, list(operations or [])))
    variant_ids = [uuid4() for _ in form.variants]
    plan = _plan_operations(form, variant_ids)
    if template_id is not None:
        lock_template_for_use(session, factory_id, template_id)

    code = format_batch_code(next_batch_number(session, factory_id))
    batch = Batch(
        id=uuid4(), factory_id=factory_id, batch_code=code, template_id=template_id,
        reference_code=form.reference_code, product_name=form.product_name,
        customer_name=form.customer_name,
        total_quantity=sum(variant.quantity for variant in form.variants), status="OPEN",
        created_by=actor_user_id,
    )
    session.add(batch)
    session.flush()
    session.add_all(
        BatchVariant(
            id=variant_id, factory_id=factory_id, batch_id=batch.id, name=variant.name,
            attributes=variant.attributes or {}, quantity=variant.quantity,
        )
        for variant_id, variant in zip(variant_ids, form.variants)
    )
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Batch",
        entity_id=batch.id, action="batch.created",
        new_values={
            "batch_code": code, "reference_code": form.reference_code,
            "product_name": form.product_name, "customer_name": form.customer_name,
            "total_quantity": batch.total_quantity,
            "variants": [{"name": v.name, "quantity": v.quantity} for v in form.variants],
            "template_id": None if template_id is None else str(template_id),
            "operations": len(plan),
        },
    ))
    session.flush()
    for operation, chosen in plan:
        operation_service.insert_operation(
            session, actor_user_id=actor_user_id, factory_id=factory_id, batch_id=batch.id,
            name=operation.name, description=operation.description, resolve=lambda chosen=chosen: chosen)
    session.flush()
    return batch


def _plan_operations(
    form: FormInput, variant_ids: list[UUID]
) -> list[tuple[OperationInput, list[tuple[UUID, str, int]]]]:
    """Each operation with its (variant id, name, target) rows, resolved in memory against the new variants.

    The target rule is ``operation_service.pick_targets``, the same one an existing order uses.
    """
    names = {variant_id: v.name for variant_id, v in zip(variant_ids, form.variants)}
    quantities = {variant_id: v.quantity for variant_id, v in zip(variant_ids, form.variants)}
    by_ref = {v.ref: variant_id for variant_id, v in zip(variant_ids, form.variants) if v.ref is not None}
    plan = []
    for operation in form.operations:
        requested = None if operation.variants is None else [
            VariantTarget(by_ref[item.variant_ref], item.target_quantity) for item in operation.variants
        ]
        picked = operation_service.pick_targets(quantities, requested)
        plan.append((operation, [(variant_id, names[variant_id], target) for variant_id, target in picked]))
    return plan


def _notify(session: Session, factory_id: UUID, kind: str, title: str, message: str) -> None:
    notify_permission_holders(
        session, factory_id=factory_id, permission_code=OPERATIONS_MANAGE, type=kind, title=title,
        message=message, now=datetime.now(timezone.utc),
    )


def _snapshot(batch: Batch, variants: list[BatchVariant]) -> dict[str, Any]:
    return {
        "reference_code": batch.reference_code, "product_name": batch.product_name,
        "customer_name": batch.customer_name, "total_quantity": batch.total_quantity,
        "variants": [{"id": str(v.id), "name": v.name, "quantity": v.quantity}
                     for v in sorted(variants, key=lambda item: str(item.id))],
    }


def update_batch(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID, reason: str,
    reference_code: str | None = None, product_name: str | None = None,
    customer_name: str | None = None, variants: list[VariantInput] | None = None,
    clear_customer: bool = False,
) -> Batch:
    """Edit an OPEN order. ``variants``, when given, is the complete new list: a variant with an ``id``
    is changed, one without it is added, and one of the order that is missing is removed (refused while
    an operation uses it). The total becomes the sum of the variants. The order is taken exclusively
    before its variants, so every flow that holds it shared finishes first."""
    reason = clean_reason(reason)
    authorize_manager(session, actor_user_id, factory_id)
    batch = lock_batch(session, factory_id, batch_id, exclusive=True)
    if batch.status != "OPEN":
        raise ConflictError("Only an OPEN production order can be edited")
    current = lock_batch_variants(session, factory_id, batch_id, exclusive=True)
    before = _snapshot(batch, current)
    if reference_code is not None:
        batch.reference_code = clean_text(reference_code, what="The reference", maximum=MAX_TEXT_LENGTH)
    if product_name is not None:
        batch.product_name = clean_text(product_name, what="The product", maximum=MAX_TEXT_LENGTH)
    if customer_name is not None:
        batch.customer_name = clean_text(customer_name, what="The customer", maximum=MAX_TEXT_LENGTH)
    elif clear_customer:
        batch.customer_name = None
    if variants is not None:
        wanted = _clean_variants(variants)
        by_id = {v.id: v for v in current}
        given = [item.id for item in wanted if item.id is not None]
        if len(set(given)) != len(given) or not set(given) <= set(by_id):
            raise LookupError("Variant not found")
        used = set(session.scalars(
            select(OperationVariant.batch_variant_id).where(OperationVariant.batch_id == batch_id)))
        removed = [v for v in current if v.id not in given]
        if any(v.id in used for v in removed):
            raise ConflictError("A variant used by an operation cannot be removed")
        # Quantities first go to a temporary shape that the deferred total check accepts only at commit.
        for item, original in ((item, by_id.get(item.id)) for item in wanted):
            if original is not None:
                original.name, original.quantity = item.name, item.quantity
                original.attributes = dict(item.attributes or {})
        for variant in removed:
            session.delete(variant)
        session.add_all(
            BatchVariant(id=uuid4(), factory_id=factory_id, batch_id=batch_id, name=item.name,
                         attributes=dict(item.attributes or {}), quantity=item.quantity)
            for item in wanted if item.id is None
        )
        batch.total_quantity = sum(item.quantity for item in wanted)
    session.flush()
    after_variants = lock_batch_variants(session, factory_id, batch_id)
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Batch", entity_id=batch_id,
        action="batch.updated", old_values=before, new_values=_snapshot(batch, after_variants),
        reason=reason,
    ))
    session.flush()
    return batch


def _pending_operations(session: Session, batch_id: UUID) -> list[dict[str, str]]:
    rows = session.execute(
        select(Operation.id, Operation.name)
        .where(Operation.batch_id == batch_id, Operation.status == "OPEN").order_by(Operation.id)
    ).all()
    return [{"id": str(row.id), "name": row.name} for row in rows]


def close_batch(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID, note: str | None = None,
) -> Batch:
    """Closing never cancels or closes the operations. With OPEN operations a note is required (409
    with the list otherwise) and is stored as the reason of the closure."""
    authorize_manager(session, actor_user_id, factory_id)
    batch = lock_batch(session, factory_id, batch_id, exclusive=True)
    if batch.status != "OPEN":
        raise ConflictError("The production order is not OPEN")
    pending = _pending_operations(session, batch_id)
    note = clean_reason(note) if note is not None else None
    if pending and note is None:
        raise PendingOperationsError(pending)
    set_audit_context(session, actor_user_id=actor_user_id, reason=note)
    batch.status = "CLOSED"
    session.flush()
    if pending:
        _notify(session, factory_id, "BATCH_CLOSED_WITH_PENDING", "Production order closed with operations pending",
                f"{batch.batch_code} was closed with {len(pending)} operations still OPEN.")
    return batch


def reopen_batch(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID, reason: str
) -> Batch:
    reason = clean_reason(reason)
    authorize_manager(session, actor_user_id, factory_id)
    batch = lock_batch(session, factory_id, batch_id, exclusive=True)
    if batch.status != "CLOSED":
        raise ConflictError("Only a CLOSED production order can be reopened")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    batch.status = "OPEN"
    session.flush()
    return batch


def cancel_batch(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, batch_id: UUID, reason: str
) -> Batch:
    """Only an OPEN order without ACTIVE contributions; the cancellation is final.

    Every operation is locked, in id order, before the contributions are counted: a registration or a
    correction that moves a contribution into one of them waits, then sees the order cancelled."""
    reason = clean_reason(reason)
    authorize_manager(session, actor_user_id, factory_id)
    batch = lock_batch(session, factory_id, batch_id, exclusive=True)
    if batch.status != "OPEN":
        raise ConflictError("Only an OPEN production order can be cancelled")
    list(session.scalars(
        select(Operation).where(Operation.batch_id == batch_id).order_by(Operation.id)
        .with_for_update().execution_options(populate_existing=True)))
    active = session.scalar(
        select(func.count()).select_from(Contribution)
        .join(OperationVariant, OperationVariant.id == Contribution.operation_variant_id)
        .where(OperationVariant.batch_id == batch_id, Contribution.status == "ACTIVE"))
    if active:
        raise ConflictError("A production order with active contributions cannot be cancelled")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    batch.status = "CANCELLED"
    session.flush()
    _notify(session, factory_id, "BATCH_CANCELLED", "Production order cancelled",
            f"{batch.batch_code} was cancelled.")
    return batch
