"""Production orders (batches) and the read-only views of their operations."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.api.batch_form import BatchForm
from app.api.dependencies import get_current_principal
from app.api.errors import RedactedValidationRoute
from app.api.routes.lifecycle import _EXPECTED, _http_error, _run
from app.api.types import Reason, ShortText
from app.db.session import get_db
from app.services import batches as batch_service
from app.services import operations as operation_service
from app.services import production as production_service
from app.services import production_queries as queries
from app.services.authentication import AuthenticatedPrincipal

router = APIRouter(prefix="/factories/{factory_id}", tags=["production"], route_class=RedactedValidationRoute)


class VariantCreate(BaseModel):
    name: ShortText
    quantity: int = Field(ge=1, le=batch_service.MAX_VARIANT_QUANTITY, strict=True)
    attributes: dict[ShortText, ShortText] = Field(default_factory=dict, max_length=20)


class BatchCreate(BatchForm):
    """The form of an order plus where it came from. ``template_id`` is only provenance: the server does
    not read the template, so the form that arrives is the one that is created."""

    template_id: UUID | None = None


class BatchVariantBody(BaseModel):
    id: UUID
    name: str
    attributes: dict
    quantity: int


class BatchBody(BaseModel):
    id: UUID
    batch_code: str
    reference_code: str
    product_name: str
    customer_name: str | None
    total_quantity: int
    status: str
    template_id: UUID | None
    created_at: datetime


class VariantProgressBody(BaseModel):
    operation_variant_id: UUID
    batch_variant_id: UUID
    variant_name: str
    target_quantity: int
    contributed_quantity: int
    remaining_quantity: int


class OperationBody(BaseModel):
    id: UUID
    batch_id: UUID
    name: str
    description: str | None
    status: str
    created_at: datetime
    target_quantity: int
    contributed_quantity: int
    remaining_quantity: int
    variants: list[VariantProgressBody]


class BatchDetailBody(BatchBody):
    variants: list[BatchVariantBody]
    operations: list[OperationBody]


class BatchPageBody(BaseModel):
    items: list[BatchBody]
    next_cursor: str | None


class ContributionRowBody(BaseModel):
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


class ContributionPageBody(BaseModel):
    items: list[ContributionRowBody]
    next_cursor: str | None


def _batch_body(batch) -> BatchBody:
    return BatchBody(
        id=batch.id, batch_code=batch.batch_code, reference_code=batch.reference_code,
        product_name=batch.product_name, customer_name=batch.customer_name,
        total_quantity=batch.total_quantity, status=batch.status, template_id=batch.template_id,
        created_at=batch.created_at,
    )


def _operation_body(summary: queries.OperationSummary) -> OperationBody:
    return OperationBody(
        id=summary.id, batch_id=summary.batch_id, name=summary.name,
        description=summary.description, status=summary.status, created_at=summary.created_at,
        target_quantity=summary.target_quantity, contributed_quantity=summary.contributed_quantity,
        remaining_quantity=summary.remaining_quantity,
        variants=[VariantProgressBody(**{**v.__dict__, "remaining_quantity": v.remaining_quantity})
                  for v in summary.variants],
    )


def _detail_body(detail: queries.BatchDetail) -> BatchDetailBody:
    return BatchDetailBody(
        **_batch_body(detail.batch).model_dump(),
        variants=[
            BatchVariantBody(id=v.id, name=v.name, attributes=v.attributes, quantity=v.quantity)
            for v in detail.variants
        ],
        operations=[_operation_body(o) for o in detail.operations],
    )


@router.post("/batches", status_code=201, response_model=BatchDetailBody)
def create_batch(
    factory_id: UUID, payload: BatchCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Needs ``operations.manage``. The code (``LOT-000001``) is assigned by the server."""
    form = payload.to_input()
    batch_id = _write(db, lambda: batch_service.create_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id,
        reference_code=form.reference_code, product_name=form.product_name,
        customer_name=form.customer_name, template_id=payload.template_id,
        variants=form.variants, operations=form.operations,
    ).id)
    detail = queries.get_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id
    )
    return _detail_body(detail)


@router.get("/batches", response_model=BatchPageBody)
def list_batches(
    factory_id: UUID,
    status: Literal["OPEN", "CLOSED", "CANCELLED"] | None = None,
    limit: int | None = Query(default=None, ge=1, le=queries.MAX_PAGE),
    cursor: str | None = Query(default=None, max_length=200),
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    page = _run(db, lambda: queries.list_batches(
        db, actor_user_id=principal.user_id, factory_id=factory_id, status=status,
        limit=limit, cursor=cursor))
    return BatchPageBody(items=[_batch_body(b) for b in page.items], next_cursor=page.next_cursor)


@router.get("/batches/{batch_id}", response_model=BatchDetailBody)
def get_batch(
    factory_id: UUID, batch_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    return _detail_body(_run(db, lambda: queries.get_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id)))


@router.get("/batches/{batch_id}/operations", response_model=list[OperationBody])
def list_batch_operations(
    factory_id: UUID, batch_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    summaries = _run(db, lambda: queries.list_batch_operations(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id))
    return [_operation_body(s) for s in summaries]


@router.get("/operations/{operation_id}", response_model=OperationBody)
def get_operation(
    factory_id: UUID, operation_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    return _operation_body(_run(db, lambda: queries.get_operation(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id)))


@router.get("/operations/{operation_id}/contributions", response_model=ContributionPageBody)
def list_operation_contributions(
    factory_id: UUID, operation_id: UUID,
    limit: int | None = Query(default=None, ge=1, le=queries.MAX_PAGE),
    cursor: str | None = Query(default=None, max_length=200),
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    page = _run(db, lambda: queries.list_operation_contributions(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id,
        limit=limit, cursor=cursor))
    return ContributionPageBody(
        items=[ContributionRowBody(**row.__dict__) for row in page.items],
        next_cursor=page.next_cursor,
    )


def _write(db: Session, work):
    """Run a write and commit it; deferred checks that fail at commit are mapped like the rest."""
    try:
        result = work()
        db.commit()
    except _EXPECTED as exc:
        db.rollback()
        pending = getattr(exc, "pending", None)
        if pending is not None:
            raise HTTPException(
                status_code=409, detail={"message": str(exc), "pending_operations": pending}) from exc
        raise _http_error(exc) from exc
    return result


class VariantUpdate(VariantCreate):
    id: UUID | None = None


class BatchUpdate(BaseModel):
    reason: Reason
    reference_code: ShortText | None = None
    product_name: ShortText | None = None
    customer_name: ShortText | None = None
    variants: list[VariantUpdate] | None = Field(default=None, min_length=1, max_length=batch_service.MAX_VARIANTS)

    @property
    def clears_customer(self) -> bool:
        """An explicit ``"customer_name": null`` removes the customer; leaving the key out keeps it."""
        return self.customer_name is None and "customer_name" in self.model_fields_set

    @model_validator(mode="after")
    def _something_changes(self):
        if not (self.reference_code or self.product_name or self.customer_name or self.variants
                or self.clears_customer):
            raise ValueError("Nothing to change")
        return self


class ReasonBody(BaseModel):
    reason: Reason


class CloseBatchBody(BaseModel):
    note: Reason | None = None


class OperationVariantInput(BaseModel):
    batch_variant_id: UUID
    target_quantity: int = Field(ge=1, le=batch_service.MAX_VARIANT_QUANTITY, strict=True)


class OperationCreate(BaseModel):
    name: ShortText
    description: Reason | None = None
    # Left out: a general operation, covering every variant of the order in full.
    variants: list[OperationVariantInput] | None = Field(
        default=None, min_length=1, max_length=operation_service.MAX_OPERATION_VARIANTS)


class TargetChange(BaseModel):
    target_quantity: int = Field(ge=1, le=batch_service.MAX_VARIANT_QUANTITY, strict=True)
    reason: Reason


class NoteCreate(BaseModel):
    content: Reason


class NoteBody(BaseModel):
    id: UUID
    user_id: UUID | None
    content: str
    created_at: datetime


class ContributionCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a status can never be sent: nothing is ever made ACTIVE again

    reason: Reason
    quantity: int | None = Field(default=None, ge=1, le=1_000_000, strict=True)
    operator_id: UUID | None = None
    terminal_id: UUID | None = None
    operation_variant_id: UUID | None = None

    @model_validator(mode="after")
    def _something_changes(self):
        if not self.model_dump(exclude={"reason"}, exclude_none=True):
            raise ValueError("Nothing to change")
        return self


class ContributionBody(BaseModel):
    id: UUID
    client_request_id: UUID
    operation_variant_id: UUID
    operator_id: UUID
    terminal_id: UUID
    quantity: int
    status: str
    registered_at: datetime


def _contribution_body(row) -> ContributionBody:
    return ContributionBody(
        id=row.id, client_request_id=row.client_request_id, operation_variant_id=row.operation_variant_id,
        operator_id=row.operator_id, terminal_id=row.terminal_id, quantity=row.quantity,
        status=row.status, registered_at=row.registered_at)


def _batch_answer(db, principal, factory_id, batch_id) -> BatchDetailBody:
    return _detail_body(queries.get_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id))


@router.patch("/batches/{batch_id}", response_model=BatchDetailBody)
def update_batch(
    factory_id: UUID, batch_id: UUID, payload: BatchUpdate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Edit an OPEN order; ``variants`` is the complete new list (an ``id`` changes, none adds)."""
    _write(db, lambda: batch_service.update_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id,
        reason=payload.reason, reference_code=payload.reference_code, product_name=payload.product_name,
        customer_name=payload.customer_name, clear_customer=payload.clears_customer,
        variants=None if payload.variants is None else [
            batch_service.VariantInput(v.name, v.quantity, dict(v.attributes), v.id) for v in payload.variants
        ]).id)
    return _batch_answer(db, principal, factory_id, batch_id)


@router.post("/batches/{batch_id}/close", response_model=BatchDetailBody)
def close_batch(
    factory_id: UUID, batch_id: UUID, payload: CloseBatchBody | None = None,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """With OPEN operations the answer is 409 listing them until a ``note`` is sent."""
    _write(db, lambda: batch_service.close_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id,
        note=payload.note if payload else None).id)
    return _batch_answer(db, principal, factory_id, batch_id)


@router.post("/batches/{batch_id}/reopen", response_model=BatchDetailBody)
def reopen_batch(
    factory_id: UUID, batch_id: UUID, payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    _write(db, lambda: batch_service.reopen_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id,
        reason=payload.reason).id)
    return _batch_answer(db, principal, factory_id, batch_id)


@router.post("/batches/{batch_id}/cancel", response_model=BatchDetailBody)
def cancel_batch(
    factory_id: UUID, batch_id: UUID, payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    _write(db, lambda: batch_service.cancel_batch(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id,
        reason=payload.reason).id)
    return _batch_answer(db, principal, factory_id, batch_id)


@router.post("/batches/{batch_id}/operations", status_code=201, response_model=OperationBody)
def create_operation(
    factory_id: UUID, batch_id: UUID, payload: OperationCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    operation_id = _write(db, lambda: operation_service.create_operation(
        db, actor_user_id=principal.user_id, factory_id=factory_id, batch_id=batch_id,
        name=payload.name, description=payload.description,
        variants=None if payload.variants is None else [
            operation_service.VariantTarget(v.batch_variant_id, v.target_quantity) for v in payload.variants
        ]).id)
    return _operation_body(queries.get_operation(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id))


def _operation_answer(db, principal, factory_id, operation_id) -> OperationBody:
    return _operation_body(queries.get_operation(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id))


@router.post("/operations/{operation_id}/variants", status_code=201, response_model=OperationBody)
def add_operation_variant(
    factory_id: UUID, operation_id: UUID, payload: OperationVariantInput,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    _write(db, lambda: operation_service.add_operation_variant(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id,
        batch_variant_id=payload.batch_variant_id, target_quantity=payload.target_quantity).id)
    return _operation_answer(db, principal, factory_id, operation_id)


@router.patch("/operation-variants/{operation_variant_id}/target", response_model=OperationBody)
def change_target(
    factory_id: UUID, operation_variant_id: UUID, payload: TargetChange,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    operation_id = _write(db, lambda: operation_service.change_target(
        db, actor_user_id=principal.user_id, factory_id=factory_id,
        operation_variant_id=operation_variant_id, target_quantity=payload.target_quantity,
        reason=payload.reason).operation_id)
    return _operation_answer(db, principal, factory_id, operation_id)


def _operation_state_route(path: str, service):
    @router.post(f"/operations/{{operation_id}}/{path}", response_model=OperationBody, name=f"{path}_operation")
    def route(
        factory_id: UUID, operation_id: UUID, payload: ReasonBody,
        principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
    ):
        _write(db, lambda: service(
            db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id,
            reason=payload.reason).id)
        return _operation_answer(db, principal, factory_id, operation_id)
    return route


_operation_state_route("close", operation_service.close_operation)
_operation_state_route("reopen", operation_service.reopen_operation)
_operation_state_route("cancel", operation_service.cancel_operation)


@router.post("/operations/{operation_id}/notes", status_code=201, response_model=NoteBody)
def add_note(
    factory_id: UUID, operation_id: UUID, payload: NoteCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    note = _write(db, lambda: operation_service.add_note(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id,
        content=payload.content))
    return NoteBody(id=note.id, user_id=note.user_id, content=note.content, created_at=note.created_at)


@router.get("/operations/{operation_id}/notes", response_model=list[NoteBody])
def list_notes(
    factory_id: UUID, operation_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    notes = _run(db, lambda: queries.list_operation_notes(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operation_id=operation_id))
    return [NoteBody(id=n.id, user_id=n.user_id, content=n.content, created_at=n.created_at) for n in notes]


@router.post("/contributions/{contribution_id}/withdraw", response_model=ContributionBody)
def withdraw_contribution(
    factory_id: UUID, contribution_id: UUID, payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """Needs ``contributions.correct``. 409 once the contribution is part of a statement."""
    row = _write(db, lambda: _contribution_body(production_service.withdraw_contribution(
        db, contribution_id=contribution_id, actor_user_id=principal.user_id, reason=payload.reason,
        factory_id=factory_id)))
    return row


@router.post("/contributions/{contribution_id}/correct", response_model=ContributionBody)
def correct_contribution(
    factory_id: UUID, contribution_id: UUID, payload: ContributionCorrection,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    changes = payload.model_dump(exclude={"reason"}, exclude_none=True)
    return _write(db, lambda: _contribution_body(production_service.correct_contribution(
        db, contribution_id=contribution_id, actor_user_id=principal.user_id, reason=payload.reason,
        changes=changes, factory_id=factory_id)))
