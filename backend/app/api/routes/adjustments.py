"""Auditable compensation adjustments preserving the original Production Cut."""

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import database_http_error
from app.db.session import get_db
from app.services.authentication import AuthenticatedPrincipal
from app.services.compensation import assess_payment_overage, register_adjustment

router = APIRouter(prefix="/statements/{statement_id}/adjustments", tags=["compensation"])


class AdjustmentCreate(BaseModel):
    amount: Decimal
    reason: str = Field(min_length=1)
    contribution_id: UUID | None = None


@router.post("", status_code=201)
def create_adjustment(
    statement_id: UUID,
    payload: AdjustmentCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        adjustment = register_adjustment(
            db,
            statement_id=statement_id,
            actor_user_id=principal.user_id,
            amount=payload.amount,
            reason=payload.reason,
            contribution_id=payload.contribution_id,
        )
        warning = assess_payment_overage(db, statement_id=statement_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Compensation adjustment permission required") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise database_http_error(
            exc,
            forbidden="Compensation adjustment permission required",
            conflict="Adjustment conflicts with current records",
        ) from exc
    db.commit()
    return {
        "id": str(adjustment.id),
        "statement_id": str(statement_id),
        "amount": str(adjustment.amount),
        "reason": adjustment.reason,
        "contribution_id": str(adjustment.contribution_id) if adjustment.contribution_id else None,
        "adjusted_net": str(warning.compensation_net),
        "payment_warning": warning.exceeds_compensation,
    }
