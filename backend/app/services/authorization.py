"""Factory-scoped authorization shared by write services."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import Membership, Permission, RolePermission, User


def require_factory_permission(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, permission_code: str
) -> None:
    """Require an active membership with a permission granted by its factory role.

    Raises LookupError for anyone without an active membership, so a foreign
    Factory looks like a nonexistent one, and PermissionError for a member whose
    role lacks the permission.
    """
    membership = session.scalar(
        select(Membership)
        .join(
            RolePermission,
            RolePermission.role_id == Membership.role_id,
        )
        .join(Permission, Permission.id == RolePermission.permission_id)
        .join(User, User.id == Membership.user_id)
        .where(
            Membership.user_id == actor_user_id,
            Membership.factory_id == factory_id,
            Membership.status == "ACTIVE",
            User.status == "ACTIVE",
            Permission.code == permission_code,
        )
        .with_for_update(of=Membership)
    )
    if membership is not None:
        return
    member = session.scalar(
        select(Membership.id)
        .join(User, User.id == Membership.user_id)
        .where(
            Membership.user_id == actor_user_id,
            Membership.factory_id == factory_id,
            Membership.status == "ACTIVE",
            User.status == "ACTIVE",
        )
    )
    if member is None:
        raise LookupError("Factory not found")
    raise PermissionError(f"Actor lacks permission {permission_code!r}")


def require_resource_permission(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID | None,
    permission_code: str,
    not_found: str,
) -> None:
    """Authorize access to a resource before reading or locking it.

    ``factory_id`` is the resource's Factory, or None if it does not exist. Both
    a missing resource and a foreign one raise the same LookupError.
    """
    if factory_id is None:
        raise LookupError(not_found)
    try:
        require_factory_permission(
            session,
            actor_user_id=actor_user_id,
            factory_id=factory_id,
            permission_code=permission_code,
        )
    except LookupError:
        raise LookupError(not_found) from None
