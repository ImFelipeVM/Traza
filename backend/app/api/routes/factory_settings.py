"""Factory-specific Production Cut and payment cadence configuration."""

from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import database_http_error
from app.db.session import get_db
from app.models.identity import Factory
from app.services.authentication import AuthenticatedPrincipal
from app.services.authorization import require_factory_permission
from app.services.cadence import (
    factory_period_for_date,
    set_factory_cadences,
    set_operator_session_idle_timeout,
    validate_timezone_name,
)

router = APIRouter(prefix="/factories/{factory_id}", tags=["factory-settings"])


class CadenceInput(BaseModel):
    unit: Literal["DAY", "WEEK", "MONTH", "SEMI_MONTH"]
    # Which fields each unit needs is validated by the cadence service.
    interval: int | None = Field(default=None, ge=1, strict=True)
    anchor_date: date | None = None


class FactoryCadenceUpdate(BaseModel):
    timezone_name: str = Field(min_length=1, max_length=64)
    production_cut_cadence: CadenceInput
    payment_cadence: CadenceInput


class OperatorSessionTimeoutUpdate(BaseModel):
    idle_timeout_seconds: int = Field(ge=1, le=2_147_483_647, strict=True)


def _authorize_settings(db: Session, principal: AuthenticatedPrincipal, factory_id: UUID) -> None:
    try:
        require_factory_permission(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            permission_code="factory.settings.manage",
            lock=False,  # only the cadence-period read uses this
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Factory not found") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Factory settings permission required") from exc


@router.put("/cadence")
def update_factory_cadence(
    factory_id: UUID,
    payload: FactoryCadenceUpdate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        validate_timezone_name(payload.timezone_name)
        factory = set_factory_cadences(
            db,
            factory_id=factory_id,
            actor_user_id=principal.user_id,
            timezone_name=payload.timezone_name,
            production_cut_cadence=payload.production_cut_cadence.model_dump(mode="json", exclude_none=True),
            payment_cadence=payload.payment_cadence.model_dump(mode="json", exclude_none=True),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Factory not found") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Factory settings permission required") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise database_http_error(
            exc,
            forbidden="Factory settings permission required",
            conflict="Factory settings conflict with current records",
        ) from exc
    db.commit()
    return {
        "factory_id": str(factory.id),
        "timezone_name": factory.timezone_name,
        "production_cut_cadence": factory.production_cut_cadence,
        "payment_cadence": factory.payment_cadence,
    }


@router.get("/cadence-period")
def read_factory_cadence_period(
    factory_id: UUID,
    target_date: date = Query(),
    cadence_kind: Literal["production_cut", "payment"] = Query(),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    _authorize_settings(db, principal, factory_id)
    factory = db.scalar(select(Factory).where(Factory.id == factory_id))
    if factory is None:
        raise HTTPException(status_code=404, detail="Factory not found")
    try:
        period = factory_period_for_date(
            factory, target=target_date, cadence_kind=cadence_kind
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"start_inclusive": period.start.isoformat(), "end_exclusive": period.end.isoformat()}


@router.put("/operator-session-timeout")
def update_operator_session_timeout(
    factory_id: UUID,
    payload: OperatorSessionTimeoutUpdate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        factory = set_operator_session_idle_timeout(
            db,
            factory_id=factory_id,
            actor_user_id=principal.user_id,
            timeout_seconds=payload.idle_timeout_seconds,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Factory not found") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Factory settings permission required") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise database_http_error(
            exc,
            forbidden="Factory settings permission required",
            conflict="Factory settings conflict with current records",
        ) from exc
    db.commit()
    return {
        "factory_id": str(factory.id),
        "operator_session_idle_seconds": factory.operator_session_idle_seconds,
    }
