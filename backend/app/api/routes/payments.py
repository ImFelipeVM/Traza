"""Payment records and reversible, audited status transitions."""

from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import database_http_error
from app.db.session import get_db
from app.services.authentication import AuthenticatedPrincipal
from app.services.compensation import register_payment, transition_payment_status

router = APIRouter(tags=["payments"])
PaymentStatus = Literal["PENDING", "COMPLETED", "CANCELLED"]


class PaymentCreate(BaseModel):
    amount: Decimal = Field(gt=0)
    status: Literal["PENDING", "COMPLETED"] = "PENDING"
    notes: str | None = None


class PaymentTransition(BaseModel):
    status: PaymentStatus
    reason: str = Field(min_length=1)


def _serialize(payment, warning) -> dict[str, object]:
    return {
        "id": str(payment.id),
        "statement_id": str(payment.statement_id),
        "amount": str(payment.amount),
        "status": payment.status,
        "paid_at": payment.paid_at.isoformat() if payment.paid_at else None,
        "warning": {
            "code": "COMPLETED_PAYMENTS_EXCEED_COMPENSATION" if warning.exceeds_compensation else None,
            "message": (
                "Completed payments exceed net compensation"
                if warning.exceeds_compensation
                else None
            ),
            "completed_payments": str(warning.completed_payments),
            "net_compensation": str(warning.compensation_net),
        },
    }


@router.post("/statements/{statement_id}/payments", status_code=201)
def create_payment(
    statement_id: UUID,
    payload: PaymentCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        payment, warning = register_payment(
            db,
            statement_id=statement_id,
            actor_user_id=principal.user_id,
            amount=payload.amount,
            status=payload.status,
            notes=payload.notes,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Payment permission required") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise database_http_error(
            exc,
            forbidden="Payment permission required",
            conflict="Payment conflicts with current records",
        ) from exc
    db.commit()
    return _serialize(payment, warning)


@router.patch("/payments/{payment_id}/status")
def update_payment_status(
    payment_id: UUID,
    payload: PaymentTransition,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        payment, warning = transition_payment_status(
            db,
            payment_id=payment_id,
            actor_user_id=principal.user_id,
            new_status=payload.status,
            reason=payload.reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Payment permission required") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise database_http_error(
            exc,
            forbidden="Payment permission required",
            conflict="Payment conflicts with current records",
        ) from exc
    db.commit()
    return _serialize(payment, warning)
