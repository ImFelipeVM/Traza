"""User login and opaque-session endpoints."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import RedactedValidationRoute
from app.db.session import get_db
from app.models.identity import User
from app.services.authentication import (
    AuthenticatedPrincipal,
    authenticate_user,
    issue_session,
    revoke_all_sessions,
    revoke_session,
)

router = APIRouter(prefix="/auth", tags=["authentication"], route_class=RedactedValidationRoute)


class LoginRequest(BaseModel):
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_at: datetime


class IdentityResponse(BaseModel):
    id: UUID
    email: str


@router.post("/login", response_model=LoginResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> LoginResponse:
    user = authenticate_user(db, email=payload.email, password=payload.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    record, token = issue_session(db, user_id=user.id)
    db.commit()
    return LoginResponse(access_token=token, expires_at=record.expires_at)


@router.get("/me", response_model=IdentityResponse)
def read_identity(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> IdentityResponse:
    user = db.get(User, principal.user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid session")
    return IdentityResponse(id=user.id, email=user.email)


@router.post("/logout", status_code=204)
def logout(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> Response:
    revoke_session(db, session_id=principal.session.id)
    db.commit()
    return Response(status_code=204)


@router.post("/logout-all", status_code=204)
def logout_all(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> Response:
    revoke_all_sessions(db, user_id=principal.user_id)
    db.commit()
    return Response(status_code=204)
