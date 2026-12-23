"""Production templates: reusable forms that preload the creation of a production order.

``GET /batch-templates/{id}`` hands over the form; the client shows it, the user changes whatever they
like and ``POST /batches`` (with ``template_id``) confirms. No route here creates an order, and the server
keeps no draft. Writes need ``operations.manage``; reads need only an active membership.
"""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.batch_form import BatchFormBody, TemplateForm
from app.api.dependencies import get_current_principal
from app.api.errors import RedactedValidationRoute
from app.api.routes.lifecycle import _EXPECTED, _http_error
from app.api.types import Reason, ShortText
from app.db.session import get_db
from app.models.production import BatchTemplate
from app.services import batch_templates as template_service
from app.services import production_queries as queries
from app.services.authentication import AuthenticatedPrincipal
from app.services.batches import form_dict

router = APIRouter(prefix="/factories/{factory_id}", tags=["production"], route_class=RedactedValidationRoute)

Revision = Field(ge=1, le=2_000_000_000, strict=True)


class TemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ShortText
    form: TemplateForm


class TemplateReplace(TemplateCreate):
    reason: Reason
    expected_revision: int = Revision


class TemplateDelete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason
    expected_revision: int = Revision


class TemplateDetailBody(BaseModel):
    id: UUID
    name: str
    revision: int
    created_at: datetime
    # Exactly the body of POST /batches, without template_id: this is the preload.
    form: BatchFormBody


class TemplateSummaryBody(BaseModel):
    id: UUID
    name: str
    reference_code: str
    product_name: str
    variant_count: int
    operation_count: int
    revision: int
    created_at: datetime


class TemplatePageBody(BaseModel):
    items: list[TemplateSummaryBody]
    next_cursor: str | None


class TemplateDeletedBody(BaseModel):
    id: UUID
    deleted: bool


def _detail(template: BatchTemplate) -> TemplateDetailBody:
    return TemplateDetailBody(
        id=template.id, name=template.name, revision=template.revision, created_at=template.created_at,
        form=BatchFormBody(**form_dict(template_service.form_of(template))),
    )


def _write(db: Session, work):
    """Run a write and commit it, mapping the expected failures; a stale revision says which is current."""
    try:
        result = work()
        db.commit()
    except _EXPECTED as exc:
        db.rollback()
        current = getattr(exc, "current_revision", None)
        if current is not None:
            raise HTTPException(
                status_code=409, detail={"message": str(exc), "current_revision": current}) from exc
        raise _http_error(exc) from exc
    return result


@router.post("/batch-templates", status_code=201, response_model=TemplateDetailBody)
def create_template(
    factory_id: UUID, payload: TemplateCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Needs ``operations.manage``. The name must be new in the Factory (409 otherwise)."""
    template_id = _write(db, lambda: template_service.create_template(
        db, actor_user_id=principal.user_id, factory_id=factory_id, name=payload.name,
        form=payload.form.to_input()).id)
    return _detail(queries.get_template(
        db, actor_user_id=principal.user_id, factory_id=factory_id, template_id=template_id))


@router.get("/batch-templates", response_model=TemplatePageBody)
def list_templates(
    factory_id: UUID,
    limit: int | None = Query(default=None, ge=1, le=queries.MAX_PAGE),
    cursor: str | None = Query(default=None, max_length=200),
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Any active member. Newest first."""
    try:
        page = queries.list_templates(
            db, actor_user_id=principal.user_id, factory_id=factory_id, limit=limit, cursor=cursor)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    return TemplatePageBody(
        items=[TemplateSummaryBody(**row.__dict__) for row in page.items], next_cursor=page.next_cursor)


@router.get("/batch-templates/{template_id}", response_model=TemplateDetailBody)
def get_template(
    factory_id: UUID, template_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Any active member. The ``form`` is what the client preloads into the creation of an order."""
    try:
        template = queries.get_template(
            db, actor_user_id=principal.user_id, factory_id=factory_id, template_id=template_id)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    return _detail(template)


@router.put("/batch-templates/{template_id}", response_model=TemplateDetailBody)
def replace_template(
    factory_id: UUID, template_id: UUID, payload: TemplateReplace,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Needs ``operations.manage``. Replaces the whole template; 409 when ``expected_revision`` is stale."""
    _write(db, lambda: template_service.update_template(
        db, actor_user_id=principal.user_id, factory_id=factory_id, template_id=template_id,
        name=payload.name, form=payload.form.to_input(), reason=payload.reason,
        expected_revision=payload.expected_revision).id)
    return _detail(queries.get_template(
        db, actor_user_id=principal.user_id, factory_id=factory_id, template_id=template_id))


@router.post("/batch-templates/{template_id}/delete", response_model=TemplateDeletedBody)
def delete_template(
    factory_id: UUID, template_id: UUID, payload: TemplateDelete,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Needs ``operations.manage``. 409 when an order was created from it or the revision is stale."""
    deleted = _write(db, lambda: template_service.delete_template(
        db, actor_user_id=principal.user_id, factory_id=factory_id, template_id=template_id,
        reason=payload.reason, expected_revision=payload.expected_revision))
    return TemplateDeletedBody(id=deleted, deleted=True)
