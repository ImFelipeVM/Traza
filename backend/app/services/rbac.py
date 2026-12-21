"""Owner-managed roles, permissions and memberships for one Factory.

Only the Owner role (``system_key = 'OWNER'``) administers roles and memberships.
It holds every permission implicitly. Every other role is an ordinary,
Factory-specific role whose permissions an Owner chooses.

Order of every administrative change:

1. authorize the actor without locking anything (a foreign or nonexistent
   Factory gives LookupError, a member who is not an Owner gives PermissionError);
2. take the Factory's single RBAC lock (its Owner role row);
3. authorize again under that lock;
4. read the target rows, filtered by Factory, and change them.

The lock serializes Owners so two of them cannot demote each other at once. The
PostgreSQL triggers still enforce the last-Owner rule if this code is bypassed.
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, delete, func, select
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.identity import Membership, Permission, Role, RolePermission, User

OWNER_KEY = "OWNER"
MAX_NAME_LENGTH = 80
_NOT_FOUND = "Factory not found"


class ConflictError(Exception):
    """The request is valid but conflicts with the current state (HTTP 409)."""


@dataclass(frozen=True)
class EffectivePermissions:
    role_id: UUID
    role_name: str
    is_owner: bool
    permission_codes: list[str]


def _role_join():
    return and_(Role.id == Membership.role_id, Role.factory_id == Membership.factory_id)


def _active_member_role(session: Session, actor_user_id: UUID, factory_id: UUID):
    """Return the actor's Role in the Factory, or None. Plain read, no locks."""
    return session.execute(
        select(Role.id, Role.name, Role.system_key)
        .select_from(Membership)
        .join(Role, _role_join())
        .join(User, User.id == Membership.user_id)
        .where(
            Membership.user_id == actor_user_id,
            Membership.factory_id == factory_id,
            Membership.status == "ACTIVE",
            User.status == "ACTIVE",
        )
    ).first()


def _require_member(session: Session, actor_user_id: UUID, factory_id: UUID):
    role = _active_member_role(session, actor_user_id, factory_id)
    if role is None:
        raise LookupError(_NOT_FOUND)
    return role


def _require_owner(session: Session, actor_user_id: UUID, factory_id: UUID) -> None:
    role = _require_member(session, actor_user_id, factory_id)
    if role.system_key != OWNER_KEY:
        raise PermissionError("Factory Owner required")


def _clean_reason(reason: str | None) -> str:
    if not reason or not reason.strip():
        raise ValueError("A reason is required")
    return reason.strip()


def _clean_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or len(cleaned) > MAX_NAME_LENGTH:
        raise ValueError(f"Role name must contain 1 to {MAX_NAME_LENGTH} characters")
    return cleaned


def _begin_change(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, reason: str | None
) -> str:
    """Authorize an Owner, take the Factory's RBAC lock and record the audit context."""
    reason = _clean_reason(reason)
    _require_owner(session, actor_user_id, factory_id)
    lock = session.scalar(
        select(Role.id)
        .where(Role.factory_id == factory_id, Role.system_key == OWNER_KEY)
        .with_for_update(key_share=True)
    )
    if lock is None:
        raise LookupError(_NOT_FOUND)
    _require_owner(session, actor_user_id, factory_id)
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    return reason


def _codes_to_permissions(session: Session, codes: list[str]) -> dict[str, Permission]:
    wanted = set(codes)
    if len(wanted) != len(codes):
        raise ValueError("Permission codes must not repeat")
    found = {
        permission.code: permission
        for permission in session.scalars(select(Permission).where(Permission.code.in_(wanted)))
    }
    unknown = sorted(wanted - found.keys())
    if unknown:
        raise ValueError(f"Unknown permission codes: {', '.join(unknown)}")
    exclusive = sorted(code for code, permission in found.items() if permission.owner_exclusive)
    if exclusive:
        raise ValueError(f"Permissions exclusive to the Owner: {', '.join(exclusive)}")
    return found


def _role_codes(session: Session, role_ids: list[UUID]) -> dict[UUID, list[str]]:
    rows = session.execute(
        select(RolePermission.role_id, Permission.code)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(RolePermission.role_id.in_(role_ids))
        .order_by(Permission.code)
    ).all()
    codes: dict[UUID, list[str]] = {role_id: [] for role_id in role_ids}
    for role_id, code in rows:
        codes[role_id].append(code)
    return codes


def _load_role(session: Session, factory_id: UUID, role_id: UUID, *, lock: bool) -> Role:
    statement = (
        select(Role)
        .where(Role.id == role_id, Role.factory_id == factory_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        statement = statement.with_for_update()
    role = session.scalar(statement)
    if role is None:
        raise LookupError("Role not found")
    return role


def _name_taken(session: Session, factory_id: UUID, name: str, *, except_role: UUID | None) -> bool:
    statement = select(Role.id).where(
        Role.factory_id == factory_id, func.lower(Role.name) == name.lower()
    )
    if except_role is not None:
        statement = statement.where(Role.id != except_role)
    return session.scalar(statement) is not None


def describe_role(session: Session, role: Role) -> dict[str, object]:
    codes = _role_codes(session, [role.id])[role.id]
    return {
        "id": str(role.id),
        "name": role.name,
        "description": role.description,
        "is_owner": role.system_key == OWNER_KEY,
        "permission_codes": codes,
    }


# --- Reads ------------------------------------------------------------------


def get_effective_permissions(
    session: Session, *, actor_user_id: UUID, factory_id: UUID
) -> EffectivePermissions:
    """Permissions of the actor's role right now; the Owner has every catalog code."""
    role = _require_member(session, actor_user_id, factory_id)
    if role.system_key == OWNER_KEY:
        codes = sorted(session.scalars(select(Permission.code)).all())
    else:
        codes = _role_codes(session, [role.id])[role.id]
    return EffectivePermissions(role.id, role.name, role.system_key == OWNER_KEY, codes)


def list_permission_catalog(
    session: Session, *, actor_user_id: UUID, factory_id: UUID
) -> list[dict[str, object]]:
    _require_member(session, actor_user_id, factory_id)
    return [
        {
            "code": permission.code,
            "description": permission.description,
            "category": permission.category,
            "owner_exclusive": permission.owner_exclusive,
        }
        for permission in session.scalars(
            select(Permission).order_by(Permission.category, Permission.code)
        )
    ]


def list_roles(session: Session, *, actor_user_id: UUID, factory_id: UUID) -> list[dict[str, object]]:
    _require_owner(session, actor_user_id, factory_id)
    roles = session.scalars(
        select(Role).where(Role.factory_id == factory_id).order_by(func.lower(Role.name))
    ).all()
    codes = _role_codes(session, [role.id for role in roles])
    return [
        {
            "id": str(role.id),
            "name": role.name,
            "description": role.description,
            "is_owner": role.system_key == OWNER_KEY,
            "permission_codes": codes[role.id],
        }
        for role in roles
    ]


def list_memberships(
    session: Session, *, actor_user_id: UUID, factory_id: UUID
) -> list[dict[str, object]]:
    _require_owner(session, actor_user_id, factory_id)
    rows = session.execute(
        select(Membership, User.email, Role.name)
        .join(User, User.id == Membership.user_id)
        .join(Role, _role_join())
        .where(Membership.factory_id == factory_id)
        .order_by(User.email)
    ).all()
    return [
        {
            "id": str(membership.id),
            "user_id": str(membership.user_id),
            "email": email,
            "role_id": str(membership.role_id),
            "role_name": role_name,
            "status": membership.status,
            "created_at": membership.created_at.isoformat(),
        }
        for membership, email, role_name in rows
    ]


# --- Changes ----------------------------------------------------------------


def create_role(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID,
    name: str,
    description: str | None,
    permission_codes: list[str],
    reason: str,
) -> Role:
    name = _clean_name(name)
    permissions = _codes_to_permissions(session, permission_codes)
    _begin_change(session, actor_user_id=actor_user_id, factory_id=factory_id, reason=reason)
    if _name_taken(session, factory_id, name, except_role=None):
        raise ConflictError("A role with that name already exists")
    role = Role(factory_id=factory_id, name=name, description=description, system_key=None)
    session.add(role)
    session.flush()
    session.add_all(
        RolePermission(role_id=role.id, permission_id=permissions[code].id)
        for code in sorted(permissions)
    )
    session.flush()
    return role


def update_role(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID,
    role_id: UUID,
    name: str | None,
    description: str | None,
    description_given: bool,
    reason: str,
) -> Role:
    cleaned = _clean_name(name) if name is not None else None
    _begin_change(session, actor_user_id=actor_user_id, factory_id=factory_id, reason=reason)
    role = _load_role(session, factory_id, role_id, lock=True)
    # The Owner role may be renamed or described; its system_key never changes.
    if cleaned is not None and cleaned.lower() != role.name.lower():
        if _name_taken(session, factory_id, cleaned, except_role=role.id):
            raise ConflictError("A role with that name already exists")
    if cleaned is not None:
        role.name = cleaned
    if description_given:
        role.description = description
    session.flush()
    return role


def set_role_permissions(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID,
    role_id: UUID,
    permission_codes: list[str],
    reason: str,
) -> Role:
    """Replace the role's permission set; each grant and revoke is audited."""
    wanted = _codes_to_permissions(session, permission_codes)
    _begin_change(session, actor_user_id=actor_user_id, factory_id=factory_id, reason=reason)
    role = _load_role(session, factory_id, role_id, lock=True)
    if role.system_key == OWNER_KEY:
        raise ConflictError("The Owner role holds every permission implicitly")
    current = {
        code: row
        for code, row in session.execute(
            select(Permission.code, RolePermission)
            .join(Permission, Permission.id == RolePermission.permission_id)
            .where(RolePermission.role_id == role.id)
        )
    }
    for code in sorted(current.keys() - wanted.keys()):
        session.delete(current[code])
    session.flush()
    session.add_all(
        RolePermission(role_id=role.id, permission_id=wanted[code].id)
        for code in sorted(wanted.keys() - current.keys())
    )
    session.flush()
    return role


def delete_role(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, role_id: UUID, reason: str
) -> None:
    _begin_change(session, actor_user_id=actor_user_id, factory_id=factory_id, reason=reason)
    role = _load_role(session, factory_id, role_id, lock=True)
    if role.system_key == OWNER_KEY:
        raise ConflictError("The Owner role cannot be deleted")
    in_use = session.scalar(
        select(func.count()).select_from(Membership).where(Membership.role_id == role.id)
    )
    if in_use:
        raise ConflictError("The role still has members; change their role first")
    from app.services.invitations import revoke_pending_for_role

    revoke_pending_for_role(
        session, actor_user_id=actor_user_id, factory_id=factory_id, role_id=role.id, reason=reason
    )
    # Core DELETE: the database cascades the permission rows and the trigger audits
    # the Role together with the permission codes it held.
    session.execute(delete(Role).where(Role.id == role.id))
    session.expunge(role)


def change_membership_role(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID,
    membership_id: UUID,
    role_id: UUID,
    reason: str,
) -> Membership:
    _begin_change(session, actor_user_id=actor_user_id, factory_id=factory_id, reason=reason)
    membership = session.scalar(
        select(Membership)
        .where(Membership.id == membership_id, Membership.factory_id == factory_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if membership is None:
        raise LookupError("Membership not found")
    new_role = _load_role(session, factory_id, role_id, lock=False)
    if membership.role_id == new_role.id:
        return membership
    current_role = _load_role(session, factory_id, membership.role_id, lock=False)
    leaving_owner = (
        current_role.system_key == OWNER_KEY
        and new_role.system_key != OWNER_KEY
        and membership.status == "ACTIVE"
    )
    if leaving_owner:
        other_owners = session.scalar(
            select(func.count())
            .select_from(Membership)
            .join(User, User.id == Membership.user_id)
            .where(
                Membership.factory_id == factory_id,
                Membership.role_id == current_role.id,
                Membership.status == "ACTIVE",
                User.status == "ACTIVE",
                Membership.id != membership.id,
            )
        )
        if not other_owners:
            raise ConflictError("A Factory must keep at least one active Owner")
    membership.role_id = new_role.id
    session.flush()
    return membership
