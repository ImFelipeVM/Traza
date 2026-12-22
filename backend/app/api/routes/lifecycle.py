"""Deactivate and reactivate Factories, Operators and memberships; rotate Terminal credentials."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import database_http_error
from app.db.session import get_db
from app.services import lifecycle
from app.services.authentication import AuthenticatedPrincipal
from app.services.rbac import ConflictError

router = APIRouter(prefix="/factories/{factory_id}", tags=["lifecycle"])


class ReasonBody(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class ReasonBodyNoNul(ReasonBody):
    """Reason of Operator and Terminal changes: a NUL byte is a 422, never a 500."""

    @field_validator("reason")
    @classmethod
    def _no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Control bytes are not allowed")
        return value


def _http_error(exc: Exception) -> HTTPException:
    """404 for foreign or missing, 403 for members without the permission, 409 for state."""
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail="Permission required")
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, DBAPIError):
        return database_http_error(
            exc, forbidden="Permission required", conflict="Change conflicts with current records"
        )
    raise exc


_EXPECTED = (LookupError, PermissionError, ConflictError, ValueError, DBAPIError)


def _run(db: Session, work):
    """Run a service call, commit on success and map expected failures."""
    try:
        result = work()
        db.flush()
    except _EXPECTED as exc:
        db.rollback()
        raise _http_error(exc) from exc
    return result


@router.post("/deactivate")
def deactivate_factory(
    factory_id: UUID,
    payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    factory = _run(
        db,
        lambda: lifecycle.deactivate_factory(
            db, actor_user_id=principal.user_id, factory_id=factory_id, reason=payload.reason
        ),
    )
    body = {"id": str(factory.id), "status": factory.status}
    db.commit()
    return body


@router.post("/reactivate")
def reactivate_factory(
    factory_id: UUID,
    payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    factory = _run(
        db,
        lambda: lifecycle.reactivate_factory(
            db, actor_user_id=principal.user_id, factory_id=factory_id, reason=payload.reason
        ),
    )
    body = {"id": str(factory.id), "status": factory.status}
    db.commit()
    return body


def _operator_status(factory_id, operator_id, payload, principal, db, active):
    operator = _run(
        db,
        lambda: lifecycle.set_operator_status(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            operator_id=operator_id,
            active=active,
            reason=payload.reason,
        ),
    )
    body = {"id": str(operator.id), "status": operator.status}
    db.commit()
    return body


@router.post("/operators/{operator_id}/deactivate")
def deactivate_operator(
    factory_id: UUID,
    operator_id: UUID,
    payload: ReasonBodyNoNul,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    return _operator_status(factory_id, operator_id, payload, principal, db, False)


@router.post("/operators/{operator_id}/reactivate")
def reactivate_operator(
    factory_id: UUID,
    operator_id: UUID,
    payload: ReasonBodyNoNul,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    return _operator_status(factory_id, operator_id, payload, principal, db, True)


@router.post("/terminals/{terminal_id}/rotate-credential")
def rotate_terminal_credential(
    factory_id: UUID,
    terminal_id: UUID,
    payload: ReasonBodyNoNul,
    response: Response,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """The new secret appears only in this response and is never stored or audited."""
    credential = _run(
        db,
        lambda: lifecycle.rotate_terminal_credential(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            terminal_id=terminal_id,
            reason=payload.reason,
        ),
    )
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"terminal_id": str(terminal_id), "credential": credential}


def _membership_status(factory_id, membership_id, payload, principal, db, active):
    membership = _run(
        db,
        lambda: lifecycle.set_membership_status(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            membership_id=membership_id,
            active=active,
            reason=payload.reason,
        ),
    )
    body = {"id": str(membership.id), "status": membership.status}
    db.commit()
    return body


@router.post("/memberships/{membership_id}/deactivate")
def deactivate_membership(
    factory_id: UUID,
    membership_id: UUID,
    payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    return _membership_status(factory_id, membership_id, payload, principal, db, False)


@router.post("/memberships/{membership_id}/reactivate")
def reactivate_membership(
    factory_id: UUID,
    membership_id: UUID,
    payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    return _membership_status(factory_id, membership_id, payload, principal, db, True)
