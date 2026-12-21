"""Invitations: administration inside a Factory, and the invitee's global inbox."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import database_http_error
from app.db.session import get_db
from app.services import invitations
from app.services.authentication import AuthenticatedPrincipal
from app.services.rbac import ConflictError

admin_router = APIRouter(prefix="/factories/{factory_id}/invitations", tags=["invitations"])
inbox_router = APIRouter(prefix="/me/invitations", tags=["invitations"])


class InvitationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    role_id: UUID


class RevokeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


def _http_error(exc: Exception) -> HTTPException:
    """404 for foreign or missing, 403 without the permission, 409 for state, 422 for bad input."""
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc) or "Permission required")
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    return database_http_error(
        exc, forbidden="Permission required", conflict="Invitation conflicts with current records"
    )


_EXPECTED = (LookupError, PermissionError, ConflictError, ValueError, DBAPIError)


def _run(db: Session, work):
    try:
        result = work()
        db.commit()
    except _EXPECTED as exc:
        db.rollback()
        raise _http_error(exc) from exc
    return result


@admin_router.post("", status_code=201)
def create_invitation(
    factory_id: UUID,
    payload: InvitationCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    return _run(db, lambda: invitations.create_invitation(
        db, actor_user_id=principal.user_id, factory_id=factory_id,
        email=payload.email, role_id=payload.role_id,
    ))


@admin_router.get("")
def list_invitations(
    factory_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    return _run(db, lambda: invitations.list_factory_invitations(
        db, actor_user_id=principal.user_id, factory_id=factory_id,
    ))


@admin_router.post("/{invitation_id}/revoke")
def revoke_invitation(
    factory_id: UUID,
    invitation_id: UUID,
    payload: RevokeBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    return _run(db, lambda: invitations.revoke_invitation(
        db, actor_user_id=principal.user_id, factory_id=factory_id,
        invitation_id=invitation_id, reason=payload.reason,
    ))


@inbox_router.get("")
def my_invitations(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    return _run(db, lambda: invitations.list_my_invitations(db, user_id=principal.user_id))


@inbox_router.post("/{invitation_id}/accept")
def accept_invitation(
    invitation_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    return _run(db, lambda: invitations.accept_invitation(
        db, user_id=principal.user_id, invitation_id=invitation_id,
    ))


@inbox_router.post("/{invitation_id}/reject")
def reject_invitation(
    invitation_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    return _run(db, lambda: invitations.reject_invitation(
        db, user_id=principal.user_id, invitation_id=invitation_id,
    ))
