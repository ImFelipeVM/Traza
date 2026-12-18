"""Owner-managed roles, permissions and memberships, scoped to one Factory."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.api.errors import database_http_error
from app.db.session import get_db
from app.services import rbac
from app.services.authentication import AuthenticatedPrincipal

router = APIRouter(prefix="/factories/{factory_id}", tags=["rbac"])

_Reason = Field(min_length=1, max_length=1000)


class RoleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=rbac.MAX_NAME_LENGTH)
    description: str | None = Field(default=None, max_length=1000)
    permission_codes: list[str] = Field(default_factory=list, max_length=100)
    reason: str = _Reason


class RoleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=rbac.MAX_NAME_LENGTH)
    description: str | None = Field(default=None, max_length=1000)
    reason: str = _Reason


class RolePermissionsReplace(BaseModel):
    permission_codes: list[str] = Field(max_length=100)
    reason: str = _Reason


class MembershipRoleChange(BaseModel):
    role_id: UUID
    reason: str = _Reason


def _http_error(exc: Exception) -> HTTPException:
    """Map a service outcome to the agreed 404/403 policy and a controlled error."""
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail="Factory Owner required")
    if isinstance(exc, rbac.ConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, DBAPIError):
        return database_http_error(
            exc, forbidden="Factory Owner required", conflict="Change conflicts with current records"
        )
    raise exc


_EXPECTED = (LookupError, PermissionError, rbac.ConflictError, ValueError, DBAPIError)


@router.get("/me")
def read_my_permissions(
    factory_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        result = rbac.get_effective_permissions(
            db, actor_user_id=principal.user_id, factory_id=factory_id
        )
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    return {
        "factory_id": str(factory_id),
        "role": {"id": str(result.role_id), "name": result.role_name, "is_owner": result.is_owner},
        "permission_codes": result.permission_codes,
    }


@router.get("/permissions")
def read_permission_catalog(
    factory_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    try:
        return rbac.list_permission_catalog(db, actor_user_id=principal.user_id, factory_id=factory_id)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc


@router.get("/roles")
def read_roles(
    factory_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    try:
        return rbac.list_roles(db, actor_user_id=principal.user_id, factory_id=factory_id)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc


@router.post("/roles", status_code=201)
def create_role(
    factory_id: UUID,
    payload: RoleCreate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        role = rbac.create_role(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            name=payload.name,
            description=payload.description,
            permission_codes=payload.permission_codes,
            reason=payload.reason,
        )
        body = rbac.describe_role(db, role)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    db.commit()
    return body


@router.patch("/roles/{role_id}")
def update_role(
    factory_id: UUID,
    role_id: UUID,
    payload: RoleUpdate,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        role = rbac.update_role(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            role_id=role_id,
            name=payload.name,
            description=payload.description,
            description_given="description" in payload.model_fields_set,
            reason=payload.reason,
        )
        body = rbac.describe_role(db, role)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    db.commit()
    return body


@router.put("/roles/{role_id}/permissions")
def replace_role_permissions(
    factory_id: UUID,
    role_id: UUID,
    payload: RolePermissionsReplace,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        role = rbac.set_role_permissions(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            role_id=role_id,
            permission_codes=payload.permission_codes,
            reason=payload.reason,
        )
        body = rbac.describe_role(db, role)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    db.commit()
    return body


@router.delete("/roles/{role_id}", status_code=204)
def delete_role(
    factory_id: UUID,
    role_id: UUID,
    reason: str = Query(min_length=1, max_length=1000),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> None:
    try:
        rbac.delete_role(
            db, actor_user_id=principal.user_id, factory_id=factory_id, role_id=role_id, reason=reason
        )
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    db.commit()


@router.get("/memberships")
def read_memberships(
    factory_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    try:
        return rbac.list_memberships(db, actor_user_id=principal.user_id, factory_id=factory_id)
    except _EXPECTED as exc:
        raise _http_error(exc) from exc


@router.patch("/memberships/{membership_id}/role")
def change_membership_role(
    factory_id: UUID,
    membership_id: UUID,
    payload: MembershipRoleChange,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        membership = rbac.change_membership_role(
            db,
            actor_user_id=principal.user_id,
            factory_id=factory_id,
            membership_id=membership_id,
            role_id=payload.role_id,
            reason=payload.reason,
        )
        body = {
            "id": str(membership.id),
            "user_id": str(membership.user_id),
            "role_id": str(membership.role_id),
            "status": membership.status,
        }
    except _EXPECTED as exc:
        raise _http_error(exc) from exc
    db.commit()
    return body
