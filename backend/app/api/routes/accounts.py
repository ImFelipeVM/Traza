"""Open registration of global administrative accounts."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.errors import RedactedValidationRoute
from app.db.session import get_db
from app.services.accounts import register_account

router = APIRouter(prefix="/auth", tags=["accounts"], route_class=RedactedValidationRoute)

_NEUTRAL_MESSAGE = "Registration received. You can now sign in with your email and password."


class RegisterRequest(BaseModel):
    email: str = Field(max_length=254)
    display_name: str = Field(max_length=400)
    password: str = Field(max_length=1024)


class RegisterResponse(BaseModel):
    message: str


@router.post("/register", response_model=RegisterResponse, status_code=201)
def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> RegisterResponse:
    try:
        register_account(
            db, email=payload.email, display_name=payload.display_name, password=payload.password
        )
        db.commit()
    except ValueError as error:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception:
        db.rollback()
        raise
    # Same body and status whether the account was created or already existed.
    return RegisterResponse(message=_NEUTRAL_MESSAGE)
