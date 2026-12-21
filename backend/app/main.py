from fastapi import FastAPI

from app.api.routes.accounts import router as accounts_router
from app.api.routes.auth import router as auth_router
from app.api.routes.factories import router as factories_router
from app.api.routes.adjustments import router as adjustments_router
from app.api.routes.factory_settings import router as factory_settings_router
from app.api.routes.health import router as health_router
from app.api.routes.invitations import admin_router as invitations_admin_router
from app.api.routes.invitations import inbox_router as invitations_inbox_router
from app.api.routes.lifecycle import router as lifecycle_router
from app.api.routes.notifications import router as notifications_router
from app.api.routes.operator_production import router as operator_production_router
from app.api.routes.payments import router as payments_router
from app.api.routes.rbac import router as rbac_router

app = FastAPI()
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(accounts_router)
app.include_router(factories_router)
app.include_router(adjustments_router)
app.include_router(factory_settings_router)
app.include_router(payments_router)
app.include_router(notifications_router)
app.include_router(operator_production_router)
app.include_router(rbac_router)
app.include_router(lifecycle_router)
app.include_router(invitations_admin_router)
app.include_router(invitations_inbox_router)

@app.get("/")
def read_root():
    return {"message": "Hello Traza!"}
