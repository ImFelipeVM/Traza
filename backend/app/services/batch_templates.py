"""Production templates: reusable forms that preload the creation of a production order.

A template stores a form (the same one ``POST /batches`` receives, minus the customer's obligation) so
the administrator can pick it, edit anything and confirm. Confirming creates an independent order that
keeps only ``template_id``; editing or deleting the template never touches an order, and an order is
never created from a template without a submitted form (see ``batches.create_batch``).

Stored shape (``default_configuration``, JSON version 1): ``schema_version``, ``product_name``,
``customer_name`` (text or null), ``variants`` (``ref``, ``name``, ``quantity``, ``attributes``) and
``operations`` (``name``, ``description``, ``variants``: null for a general operation, or a list of
``variant_ref`` and ``target_quantity``). ``name`` and ``reference_code`` are columns. Not stored: the
order's code, total, ids, status, creator, dates, contributions or anything an order accumulates.

Writes need ``operations.manage``; reads only an active membership (see ``production_queries``). Lock
order of each flow (see ``production_locks``): membership first, then

* create: nothing else (a new row);
* edit: the template ``FOR NO KEY UPDATE``;
* delete: the template ``FOR UPDATE``, then the count of orders that used it, with the lock held.

An order being created from the template holds it ``FOR KEY SHARE``: that conflicts with a deletion
(``FOR UPDATE``) and with nothing else, so editing a template never waits for, and is never waited for by,
an order that is being created.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models.audit import AuditLog
from app.models.production import Batch, BatchTemplate
from app.services.authorization import require_factory_permission
from app.services.batches import (
    FormInput,
    MAX_TEXT_LENGTH,
    VariantInput,
    clean_form,
    form_dict,
)
from app.services.operations import OperationInput, OperationVariantRef
from app.services.operators import clean_reason, clean_text
from app.services.production_locks import OPERATIONS_MANAGE
from app.services.rbac import ConflictError

SCHEMA_VERSION = 1


class RevisionConflict(ConflictError):
    """The template changed since the caller read it; carries the revision that is current now."""

    def __init__(self, current_revision: int) -> None:
        super().__init__("The template was changed by someone else; read it again")
        self.current_revision = current_revision


def configuration_of(form: FormInput) -> dict[str, Any]:
    """What goes in ``default_configuration``: the form without its reference, plus the version."""
    shape = form_dict(form)
    shape.pop("reference_code")
    return {"schema_version": SCHEMA_VERSION, **shape}


def form_of(template: BatchTemplate) -> FormInput:
    """The stored form back in its input shape (``reference_code`` comes from its own column)."""
    configuration = template.default_configuration
    if configuration.get("schema_version") != SCHEMA_VERSION:
        raise RuntimeError("The template uses a configuration version this server cannot read")
    return FormInput(
        reference_code=template.reference_code,
        product_name=configuration["product_name"],
        customer_name=configuration.get("customer_name"),
        variants=[
            VariantInput(v["name"], v["quantity"], dict(v.get("attributes") or {}), None, v.get("ref"))
            for v in configuration["variants"]
        ],
        operations=[
            OperationInput(
                o["name"], o.get("description"),
                None if o.get("variants") is None else [
                    OperationVariantRef(item["variant_ref"], item["target_quantity"]) for item in o["variants"]
                ],
            )
            for o in configuration.get("operations", [])
        ],
    )


def _snapshot(template: BatchTemplate) -> dict[str, Any]:
    return {
        "name": template.name, "revision": template.revision,
        "form": form_dict(form_of(template)),
    }


def _taken(session: Session, factory_id: UUID, name: str, *, except_id: UUID | None = None) -> bool:
    """Whether another template of the Factory has this name, ignoring case (the index is the real guard)."""
    statement = select(BatchTemplate.id).where(
        BatchTemplate.factory_id == factory_id, func.lower(BatchTemplate.name) == func.lower(name))
    if except_id is not None:
        statement = statement.where(BatchTemplate.id != except_id)
    return session.scalar(statement.limit(1)) is not None


def _authorize(session: Session, actor_user_id: UUID, factory_id: UUID) -> None:
    require_factory_permission(
        session, actor_user_id=actor_user_id, factory_id=factory_id, permission_code=OPERATIONS_MANAGE)


def _lock(session: Session, factory_id: UUID, template_id: UUID, *, deleting: bool) -> BatchTemplate:
    statement = select(BatchTemplate).where(
        BatchTemplate.id == template_id, BatchTemplate.factory_id == factory_id)
    # FOR UPDATE to delete (it must wait for an order being created); FOR NO KEY UPDATE to edit.
    statement = statement.with_for_update() if deleting else statement.with_for_update(key_share=True)
    template = session.scalar(statement.execution_options(populate_existing=True))
    if template is None:
        raise LookupError("Template not found")
    return template


def _orders_using(session: Session, template_id: UUID) -> int:
    return int(session.scalar(select(func.count(Batch.id)).where(Batch.template_id == template_id)))


def _check_revision(template: BatchTemplate, expected_revision: int) -> None:
    if template.revision != expected_revision:
        raise RevisionConflict(template.revision)


def create_template(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, name: str, form: FormInput
) -> BatchTemplate:
    """Store a new template; its name must be new in the Factory (409 otherwise, also when two race)."""
    _authorize(session, actor_user_id, factory_id)
    name = clean_text(name, what="The template name", maximum=MAX_TEXT_LENGTH)
    form = clean_form(form, require_refs=True)
    if _taken(session, factory_id, name):
        raise ConflictError("A template with that name already exists")
    template = BatchTemplate(
        factory_id=factory_id, name=name, reference_code=form.reference_code,
        default_configuration=configuration_of(form), revision=1,
    )
    session.add(template)
    session.flush()
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="BatchTemplate",
        entity_id=template.id, action="batch_template.created", new_values=_snapshot(template)))
    session.flush()
    return template


def update_template(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, template_id: UUID, name: str,
    form: FormInput, reason: str, expected_revision: int,
) -> BatchTemplate:
    """Replace the whole template (no partial merge); 409 when ``expected_revision`` is no longer current."""
    reason = clean_reason(reason)
    _authorize(session, actor_user_id, factory_id)
    name = clean_text(name, what="The template name", maximum=MAX_TEXT_LENGTH)
    form = clean_form(form, require_refs=True)
    template = _lock(session, factory_id, template_id, deleting=False)
    _check_revision(template, expected_revision)
    if _taken(session, factory_id, name, except_id=template_id):
        raise ConflictError("A template with that name already exists")
    before = _snapshot(template)
    template.name = name
    template.reference_code = form.reference_code
    template.default_configuration = configuration_of(form)
    template.revision = template.revision + 1
    session.flush()
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="BatchTemplate",
        entity_id=template.id, action="batch_template.updated", old_values=before,
        new_values=_snapshot(template), reason=reason))
    session.flush()
    return template


def delete_template(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, template_id: UUID, reason: str,
    expected_revision: int,
) -> UUID:
    """Delete a template that no order was created from. Orders and their data are never touched."""
    reason = clean_reason(reason)
    _authorize(session, actor_user_id, factory_id)
    template = _lock(session, factory_id, template_id, deleting=True)
    _check_revision(template, expected_revision)
    # Counted with the template locked FOR UPDATE: an order being created from it holds it FOR KEY
    # SHARE, so the deletion has already waited for it and this count sees it. The foreign keys of
    # ``batches.template_id`` stay as the last safety net.
    if _orders_using(session, template_id):
        raise ConflictError("The template was used to create production orders and cannot be deleted")
    before = _snapshot(template)
    session.execute(delete(BatchTemplate).where(BatchTemplate.id == template_id))
    session.expunge(template)
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="BatchTemplate",
        entity_id=template_id, action="batch_template.deleted", old_values=before, reason=reason))
    session.flush()
    return template_id
