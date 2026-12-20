"""Creating and listing the Factories of the signed-in account."""

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.db.session import get_db
from app.services.authentication import AuthenticatedPrincipal
from app.services.factories import IdempotencyKeyReused, create_factory, list_factories

router = APIRouter(tags=["factories"])


class FactoryCreate(BaseModel):
    # An unknown field is refused: ignoring it would let two different bodies
    # count as the same request under one Idempotency-Key.
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=400)
    timezone_name: str = Field(min_length=1, max_length=64)


@router.post("/factories", status_code=201)
def create(
    payload: FactoryCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    if idempotency_key is None:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required")
    try:
        factory = create_factory(
            db,
            user_id=principal.user_id,
            idempotency_key=idempotency_key,
            name=payload.name,
            timezone_name=payload.timezone_name,
        )
    except IdempotencyKeyReused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired session") from exc
    db.commit()
    return factory


@router.get("/factories")
def index(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    return list_factories(db, user_id=principal.user_id)
