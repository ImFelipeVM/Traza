"""Factory-scoped authorization shared by write services."""

from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models.identity import Membership, Permission, Role, RolePermission, User


def require_factory_permission(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, permission_code: str,
    lock: bool = True,
) -> None:
    """Require an active membership with a permission granted by its factory role.

    Raises LookupError for anyone without an active membership, so a foreign
    Factory looks like a nonexistent one, and PermissionError for a member whose
    role lacks the permission. The Owner role holds every permission, including
    permissions added in the future, without any RolePermission rows.

    A write keeps ``lock``: the membership stays locked until commit, so it cannot
    be revoked half way. A read passes ``lock=False`` and blocks nobody.
    """
    def locking(statement):
        # FOR NO KEY UPDATE: still blocks any change or revocation of the membership, but
        # not the key-share lock other rows take when they reference it (a notification
        # or an audit entry), which FOR UPDATE turned into deadlocks.
        return statement.with_for_update(of=Membership, key_share=True) if lock else statement

    owner_membership = session.scalar(locking(
        select(Membership)
        .join(User, User.id == Membership.user_id)
        .join(
            Role,
            and_(Role.id == Membership.role_id, Role.factory_id == Membership.factory_id),
        )
        .where(
            Membership.user_id == actor_user_id,
            Membership.factory_id == factory_id,
            Membership.status == "ACTIVE",
            User.status == "ACTIVE",
            Role.system_key == "OWNER",
        )
    ))
    if owner_membership is not None:
        return
    membership = session.scalar(locking(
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
    ))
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
