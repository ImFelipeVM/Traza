"""Operator accounts for administrators, and activation on a Terminal."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import RedactedValidationRoute
from app.api.routes.lifecycle import _EXPECTED, _http_error
from app.db.session import get_db
from app.services import operators as service
from app.services.authentication import AuthenticatedPrincipal

router = APIRouter(prefix="/factories/{factory_id}", tags=["operators"], route_class=RedactedValidationRoute)
activation_router = APIRouter(tags=["operators"], route_class=RedactedValidationRoute)


def _no_control_bytes(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Control bytes are not allowed")
    return value


class NameBody(BaseModel):
    name: str = Field(min_length=1, max_length=service.MAX_NAME_LENGTH)
    check_name = field_validator("name")(_no_control_bytes)


class RenameBody(NameBody):
    reason: str = Field(min_length=1, max_length=1000)
    check_reason = field_validator("reason")(_no_control_bytes)


class ReasonBody(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)
    check_reason = field_validator("reason")(_no_control_bytes)


class OperatorBody(BaseModel):
    id: UUID
    name: str
    status: str
    state: str
    code: str | None
    code_available: bool
    code_expires_at: datetime | None
    locked_until: datetime | None
    created_at: datetime


class EventBody(BaseModel):
    id: UUID
    kind: str
    occurred_at: datetime
    last_attempt_at: datetime
    attempt_count: int
    consecutive_failures: int | None
    lock_seconds: int | None
    terminal_id: UUID | None
    actor_user_id: UUID | None
    reason: str | None


def _run(db: Session, work):
    try:
        result = work()
        db.flush()
    except _EXPECTED as exc:
        db.rollback()
        raise _http_error(exc) from exc
    return result


def _body(view: service.OperatorView, response: Response) -> OperatorBody:
    # The code is shown here to administrators only and must never be cached.
    response.headers["Cache-Control"] = "no-store"
    return OperatorBody(**view.__dict__)


@router.post("/operators", status_code=201, response_model=OperatorBody)
def create_operator(
    factory_id: UUID, payload: NameBody, response: Response,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    view = _run(db, lambda: service.create_operator(
        db, actor_user_id=principal.user_id, factory_id=factory_id, name=payload.name))
    db.commit()
    return _body(view, response)


@router.get("/operators", response_model=list[OperatorBody])
def list_operators(
    factory_id: UUID, response: Response,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    views = _run(db, lambda: service.list_operators(
        db, actor_user_id=principal.user_id, factory_id=factory_id))
    response.headers["Cache-Control"] = "no-store"
    return [OperatorBody(**view.__dict__) for view in views]


@router.get("/operators/{operator_id}", response_model=OperatorBody)
def get_operator(
    factory_id: UUID, operator_id: UUID, response: Response,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    view = _run(db, lambda: service.get_operator(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operator_id=operator_id))
    return _body(view, response)


@router.patch("/operators/{operator_id}", response_model=OperatorBody)
def rename_operator(
    factory_id: UUID, operator_id: UUID, payload: RenameBody, response: Response,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    view = _run(db, lambda: service.rename_operator(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operator_id=operator_id,
        name=payload.name, reason=payload.reason))
    db.commit()
    return _body(view, response)


@router.post("/operators/{operator_id}/reset-pin", response_model=OperatorBody)
def reset_operator_pin(
    factory_id: UUID, operator_id: UUID, payload: ReasonBody, response: Response,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    view = _run(db, lambda: service.reset_operator_pin(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operator_id=operator_id,
        reason=payload.reason))
    db.commit()
    return _body(view, response)


@router.post("/operators/{operator_id}/unblock", status_code=204)
def unblock_operator(
    factory_id: UUID, operator_id: UUID, payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
) -> Response:
    _run(db, lambda: service.unblock_operator(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operator_id=operator_id,
        reason=payload.reason))
    db.commit()
    return Response(status_code=204)


@router.get("/operators/{operator_id}/auth-events", response_model=list[EventBody])
def operator_auth_events(
    factory_id: UUID, operator_id: UUID, limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    events = _run(db, lambda: service.list_auth_events(
        db, actor_user_id=principal.user_id, factory_id=factory_id, operator_id=operator_id,
        limit=limit, offset=offset))
    return [EventBody(**{name: getattr(event, name) for name in EventBody.model_fields}) for event in events]


@router.post("/operator-activation/unblock", status_code=204)
def unblock_activation(
    factory_id: UUID, payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
) -> Response:
    _run(db, lambda: service.unblock_activation_factory(
        db, actor_user_id=principal.user_id, factory_id=factory_id, reason=payload.reason))
    db.commit()
    return Response(status_code=204)


class ActivationRequest(BaseModel):
    factory_id: UUID
    operator_code: str = Field(min_length=1, max_length=64)
    pin: str = Field(pattern=r"^[0-9]{4}$")
    pin_confirmation: str = Field(min_length=1, max_length=16)

    @field_validator("operator_code", "pin_confirmation")
    @classmethod
    def _no_control_bytes(cls, value: str) -> str:
        return _no_control_bytes(value)


class ActivationResponse(BaseModel):
    operator_name: str


@activation_router.post("/operators/activate", response_model=ActivationResponse)
def activate_operator(
    payload: ActivationRequest,
    terminal_credential: Annotated[str, Header(alias="X-Terminal-Credential")],
    db: Session = Depends(get_db),
):
    """No session: the Terminal's credential and the code authorize this single step."""
    try:
        result = service.activate_operator(
            db, factory_id=payload.factory_id, terminal_credential=terminal_credential,
            operator_code=payload.operator_code, pin=payload.pin,
            pin_confirmation=payload.pin_confirmation,
        )
    except ValueError as exc:
        db.rollback()
        # The PIN is invalid by itself, whatever the code: a clear answer, nothing counted.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        db.rollback()
        diag = getattr(exc.orig, "diag", None)
        if (
            getattr(exc.orig, "sqlstate", None) in {"55000", "23514"}
            and getattr(diag, "source_function", None) == "exec_stmt_raise"
        ):
            raise HTTPException(status_code=401, detail="Invalid credentials") from exc
        raise
    if not result.activated:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return ActivationResponse(operator_name=result.operator_name)
