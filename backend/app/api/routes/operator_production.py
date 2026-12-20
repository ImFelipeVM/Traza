"""Operator authentication and one-contribution production sessions."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_operator_principal
from app.api.errors import RedactedValidationRoute, database_http_error
from app.db.postgresql_integrity import CAPACITY_CONSTRAINT
from app.db.session import get_db
from app.services.operator_authentication import (
    OperatorPrincipal,
    authenticate_operator,
    expire_operator_session,
    issue_operator_session,
    refresh_operator_session_after_failed_contribution,
)
from app.services.production import register_contribution

router = APIRouter(tags=["operator-production"], route_class=RedactedValidationRoute)


class OperatorLoginRequest(BaseModel):
    factory_id: UUID
    operator_code: str = Field(min_length=1, max_length=64)
    pin: str = Field(pattern=r"^[0-9]{4}$")


class OperatorSessionResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_at: datetime
    operator_id: UUID
    operator_code: str
    operator_name: str


class ContributionCreate(BaseModel):
    quantity: int = Field(ge=1, le=1_000_000, strict=True)
    contribution_id: UUID | None = None


def _keep_session_for_retry(db: Session, principal: OperatorPrincipal) -> None:
    """Rollback the failed write, then durably refresh the still-valid session."""
    session_id = principal.session_id
    db.rollback()
    try:
        refresh_operator_session_after_failed_contribution(db, session_id=session_id)
        db.commit()
    except DBAPIError:
        db.rollback()


@router.post("/operators/login", response_model=OperatorSessionResponse)
def operator_login(
    payload: OperatorLoginRequest,
    terminal_credential: Annotated[str, Header(alias="X-Terminal-Credential")],
    db: Session = Depends(get_db),
) -> OperatorSessionResponse:
    result = authenticate_operator(
        db,
        factory_id=payload.factory_id,
        operator_code=payload.operator_code,
        pin=payload.pin,
        terminal_credential=terminal_credential,
    )
    if result.operator is None or result.terminal is None:
        # Failed PIN counters and the fifth-attempt lockout must commit even
        # though the public response remains the same for every failure.
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid credentials")
    record, token = issue_operator_session(
        db,
        factory_id=payload.factory_id,
        operator_id=result.operator.id,
        terminal_id=result.terminal.id,
    )
    db.commit()
    return OperatorSessionResponse(
        access_token=token,
        expires_at=record.expires_at,
        operator_id=result.operator.id,
        operator_code=result.operator.operator_code,
        operator_name=result.operator.name,
    )


@router.post("/operation-variants/{operation_variant_id}/contributions", status_code=201)
def create_contribution(
    operation_variant_id: UUID,
    payload: ContributionCreate,
    principal: OperatorPrincipal = Depends(get_operator_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        contribution = register_contribution(
            db,
            factory_id=principal.factory_id,
            operation_variant_id=operation_variant_id,
            operator_id=principal.operator_id,
            terminal_id=principal.terminal_id,
            terminal_credential_hash=principal.terminal_credential_hash,
            quantity=payload.quantity,
            contribution_id=payload.contribution_id,
        )
        expire_operator_session(db, principal=principal)
        db.commit()
    except LookupError as exc:
        _keep_session_for_retry(db, principal)
        raise HTTPException(status_code=404, detail="Operation variant not found") from exc
    except PermissionError as exc:
        _keep_session_for_retry(db, principal)
        raise HTTPException(status_code=401, detail="Operator or terminal is inactive") from exc
    except ValueError as exc:
        _keep_session_for_retry(db, principal)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DBAPIError as exc:
        _keep_session_for_retry(db, principal)
        diag = getattr(exc.orig, "diag", None)
        if getattr(diag, "constraint_name", None) == CAPACITY_CONSTRAINT:
            raise HTTPException(
                status_code=409, detail="Contribution conflicts with production capacity"
            ) from exc
        # Other deliberate rejections keep their own answer; anything else is a 500.
        raise database_http_error(
            exc,
            forbidden="Operator or terminal is inactive",
            conflict="Contribution is not accepted in the current state",
        ) from exc
    return {
        "id": str(contribution.id),
        "operation_variant_id": str(contribution.operation_variant_id),
        "quantity": contribution.quantity,
        "status": contribution.status,
        "registered_at": contribution.registered_at.isoformat(),
        "session_expired": True,
    }
