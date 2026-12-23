from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.dependencies import get_db
from app.core.operator_codes import CodeKeyError, validate_code_keys
from app.services.operator_key_check import log_report, verify_keys_against_stored_codes
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes.accounts import router as accounts_router
from app.api.routes.auth import router as auth_router
from app.api.routes.batches import router as batches_router
from app.api.routes.batch_templates import router as batch_templates_router
from app.api.routes.factories import router as factories_router
from app.api.routes.adjustments import router as adjustments_router
from app.api.routes.factory_settings import router as factory_settings_router
from app.api.routes.health import router as health_router
from app.api.routes.invitations import admin_router as invitations_admin_router
from app.api.routes.invitations import inbox_router as invitations_inbox_router
from app.api.routes.lifecycle import router as lifecycle_router
from app.api.routes.notifications import router as notifications_router
from app.api.routes.operator_production import router as operator_production_router
from app.api.routes.operators import activation_router as operator_activation_router
from app.api.routes.operators import router as operators_router
from app.api.routes.payments import router as payments_router
from app.api.routes.terminals import router as terminals_router
from app.api.routes.rbac import router as rbac_router



def verify_stored_codes() -> None:
    """Read-only check that the keys open what is stored. The database dependency is the one
    the application uses (tests point it at their own database); nothing is written."""
    provider = app.dependency_overrides.get(get_db, get_db)
    generator = provider()
    db = next(generator)
    try:
        log_report(verify_keys_against_stored_codes(db))
    except SQLAlchemyError:
        raise CodeKeyError("The database could not be read to verify the Operator code keys") from None
    finally:
        db.rollback()
        generator.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Refuse to start without usable Operator code keys (the message never shows a value).
    validate_code_keys()
    verify_stored_codes()
    yield


app = FastAPI(lifespan=lifespan)
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(accounts_router)
app.include_router(factories_router)
app.include_router(adjustments_router)
app.include_router(factory_settings_router)
app.include_router(payments_router)
app.include_router(notifications_router)
app.include_router(operator_production_router)
app.include_router(operator_activation_router)
app.include_router(operators_router)
app.include_router(terminals_router)
app.include_router(batches_router)
app.include_router(batch_templates_router)
app.include_router(rbac_router)
app.include_router(lifecycle_router)
app.include_router(invitations_admin_router)
app.include_router(invitations_inbox_router)

@app.get("/")
def read_root():
    return {"message": "Hello Traza!"}
