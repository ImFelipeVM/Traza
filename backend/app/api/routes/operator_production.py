"""Operator authentication and one-contribution production sessions."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.api.dependencies import get_operator_principal
from app.api.errors import RedactedValidationRoute, database_http_error
from app.db.postgresql_integrity import CAPACITY_CONSTRAINT
from app.db.session import get_db
from app.services.operator_authentication import (
    OperatorPrincipal,
    authenticate_operator,
    expire_operator_session,
    open_operator_session,
)
from app.services import production_queries as queries
from app.services.production import register_contribution_with_status

router = APIRouter(tags=["operator-production"], route_class=RedactedValidationRoute)


class AvailableVariantBody(BaseModel):
    operation_variant_id: UUID
    variant_name: str
    remaining_quantity: int


class AvailableOperationBody(BaseModel):
    operation_id: UUID
    operation_name: str
    batch_code: str
    product_name: str
    variants: list[AvailableVariantBody]


class OperatorLoginRequest(BaseModel):
    factory_id: UUID
    operator_code: str = Field(min_length=1, max_length=64)
    pin: str = Field(pattern=r"^[0-9]{4}$")

    @field_validator("operator_code")
    @classmethod
    def _no_control_bytes(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Control bytes are not allowed")
        return value


class OperatorSessionResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_at: datetime
    operator_id: UUID
    operator_name: str


class ContributionCreate(BaseModel):
    quantity: int = Field(ge=1, le=1_000_000, strict=True)
    # Chosen by the client for each submission; repeating it with the same data returns the same
    # contribution. The ``id`` in the answer is the server's own identifier of the stored contribution.
    client_request_id: UUID


def _keep_session_for_retry(db: Session, principal: OperatorPrincipal) -> None:
    """Undo the failed write. The session stays valid for a retry but is not renewed."""
    db.rollback()


@router.post("/operators/login", response_model=OperatorSessionResponse)
def operator_login(
    payload: OperatorLoginRequest,
    terminal_credential: Annotated[str, Header(alias="X-Terminal-Credential")],
    db: Session = Depends(get_db),
) -> OperatorSessionResponse:
    try:
        result = authenticate_operator(
            db,
            factory_id=payload.factory_id,
            operator_code=payload.operator_code,
            pin=payload.pin,
            terminal_credential=terminal_credential,
        )
        if result.operator is None or result.terminal is None:
            # Failure counters and any lock must commit even though the public
            # response is the same for every failure.
            db.commit()
            raise HTTPException(status_code=401, detail="Invalid credentials")
        operator_id, operator_name = result.operator.id, result.operator.name
        opened = None
        for attempt in (1, 2):
            try:
                opened = open_operator_session(db, factory_id=payload.factory_id, result=result)
                break
            except IntegrityError as exc:
                # Another sign-in on this Terminal won the race: look again once.
                db.rollback()
                constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
                if attempt == 2 or constraint != "uq_operator_sessions_terminal_open":
                    raise
        if opened is None:
            db.rollback()
            raise HTTPException(status_code=401, detail="Invalid credentials")
        record, token = opened
        expires_at = record.expires_at
        db.commit()
    except DBAPIError as exc:
        # The Factory was deactivated half way through: the same refusal as any other.
        db.rollback()
        diag = getattr(exc.orig, "diag", None)
        if (
            getattr(exc.orig, "sqlstate", None) == "55000"
            and getattr(diag, "source_function", None) == "exec_stmt_raise"
        ):
            raise HTTPException(status_code=401, detail="Invalid credentials") from exc
        raise
    return OperatorSessionResponse(
        access_token=token,
        expires_at=expires_at,
        operator_id=operator_id,
        operator_name=operator_name,
    )


@router.post("/operators/logout", status_code=204)
def operator_logout(
    principal: OperatorPrincipal = Depends(get_operator_principal),
    db: Session = Depends(get_db),
) -> Response:
    """End this Terminal's session without registering anything."""
    expire_operator_session(db, principal=principal)
    db.commit()
    return Response(status_code=204)


@router.post("/operation-variants/{operation_variant_id}/contributions", status_code=201)
def create_contribution(
    operation_variant_id: UUID,
    payload: ContributionCreate,
    principal: OperatorPrincipal = Depends(get_operator_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        contribution, created = register_contribution_with_status(
            db,
            factory_id=principal.factory_id,
            operation_variant_id=operation_variant_id,
            operator_id=principal.operator_id,
            terminal_id=principal.terminal_id,
            terminal_credential_hash=principal.terminal_credential_hash,
            quantity=payload.quantity,
            client_request_id=payload.client_request_id,
            session_factory_epoch=principal.session.factory_epoch,
        )
        if created:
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
        "client_request_id": str(contribution.client_request_id),
        "operation_variant_id": str(contribution.operation_variant_id),
        "quantity": contribution.quantity,
        "status": contribution.status,
        "registered_at": contribution.registered_at.isoformat(),
        # A repeated request (same client_request_id, same data) answers like the first one but
        # leaves the session alone: nothing new was registered.
        "session_expired": created,
    }


@router.get("/operator/operations", response_model=list[AvailableOperationBody])
def available_operations(
    principal: OperatorPrincipal = Depends(get_operator_principal),
    db: Session = Depends(get_db),
):
    """OPEN operations of OPEN production orders with what each variant still accepts.

    Read only: it neither consumes the session nor renews its inactivity period.
    """
    rows = queries.available_operations(db, factory_id=principal.factory_id)
    db.rollback()  # nothing was written: release the session row the dependency holds
    return [
        AvailableOperationBody(
            operation_id=row.operation_id, operation_name=row.operation_name,
            batch_code=row.batch_code, product_name=row.product_name,
            variants=[AvailableVariantBody(**variant.__dict__) for variant in row.variants],
        )
        for row in rows
    ]
