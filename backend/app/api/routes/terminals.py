"""Terminals for administrators with ``terminals.manage``."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import RedactedValidationRoute
from app.api.routes.operators import NameBody, RenameBody, ReasonBody, _run
from app.db.session import get_db
from app.services import terminals as service
from app.services.authentication import AuthenticatedPrincipal

router = APIRouter(prefix="/factories/{factory_id}", tags=["terminals"], route_class=RedactedValidationRoute)


class TerminalBody(BaseModel):
    id: UUID
    name: str
    status: str
    created_at: datetime


class CreatedTerminalBody(TerminalBody):
    credential: str


@router.post("/terminals", status_code=201, response_model=CreatedTerminalBody)
def create_terminal(
    factory_id: UUID, payload: NameBody, response: Response,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    """The secret is in this answer only; it is not stored and cannot be read again."""
    view, secret = _run(db, lambda: service.create_terminal(
        db, actor_user_id=principal.user_id, factory_id=factory_id, name=payload.name))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return CreatedTerminalBody(**view.__dict__, credential=secret)


@router.get("/terminals", response_model=list[TerminalBody])
def list_terminals(
    factory_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    views = _run(db, lambda: service.list_terminals(
        db, actor_user_id=principal.user_id, factory_id=factory_id))
    return [TerminalBody(**view.__dict__) for view in views]


@router.patch("/terminals/{terminal_id}", response_model=TerminalBody)
def rename_terminal(
    factory_id: UUID, terminal_id: UUID, payload: RenameBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    view = _run(db, lambda: service.rename_terminal(
        db, actor_user_id=principal.user_id, factory_id=factory_id, terminal_id=terminal_id,
        name=payload.name, reason=payload.reason))
    db.commit()
    return TerminalBody(**view.__dict__)


def _status(factory_id, terminal_id, payload, principal, db, active):
    view = _run(db, lambda: service.set_terminal_status(
        db, actor_user_id=principal.user_id, factory_id=factory_id, terminal_id=terminal_id,
        active=active, reason=payload.reason))
    db.commit()
    return TerminalBody(**view.__dict__)


@router.post("/terminals/{terminal_id}/deactivate", response_model=TerminalBody)
def deactivate_terminal(
    factory_id: UUID, terminal_id: UUID, payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    return _status(factory_id, terminal_id, payload, principal, db, False)


@router.post("/terminals/{terminal_id}/reactivate", response_model=TerminalBody)
def reactivate_terminal(
    factory_id: UUID, terminal_id: UUID, payload: ReasonBody,
    principal: AuthenticatedPrincipal = Depends(get_current_principal), db: Session = Depends(get_db),
):
    return _status(factory_id, terminal_id, payload, principal, db, True)
