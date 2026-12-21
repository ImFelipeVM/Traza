"""Invitations to join a Factory, and the invitee's inbox.

An invitation is addressed to an e-mail, not to an account: the invitee may
register later, and nobody learns whether an address already has an account.
Whoever signs in with that e-mail sees and answers it. Nothing here verifies
that the person owns the address (accepted debt, see the block notes).

Rules:

* ``memberships.manage`` administers invitations. Only an Owner invites an Owner;
  anyone else can only grant a role whose permissions he or she already holds.
* One open (PENDING) invitation per Factory and address; the database enforces it.
* Lifetime is seven days, measured by the database clock.
* Accepting creates the membership in the same transaction. The invitation row is
  locked first, so a double accept, or an accept racing a revoke, has one winner.

Lock order, shared with the other membership and role changes: Owner role or role
row -> the actor's membership -> the invitation or membership being changed.
"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.db.audit_context import set_membership_origin
from app.models.audit import AuditLog
from app.models.identity import Factory, Membership, Role, User
from app.models.invitations import FactoryInvitation
from app.models.notifications import Notification
from app.services.accounts import normalize_email
from app.services.authorization import require_factory_permission
from app.services.rbac import (
    OWNER_KEY,
    ConflictError,
    _role_codes,
    get_effective_permissions,
)

MEMBERSHIPS_MANAGE = "memberships.manage"
INVITATION_LIFETIME = timedelta(days=7)
_NOT_FOUND = "Invitation not found"
# Neutral on purpose: it must not tell a manager whether the address is a member.
_ALREADY = "That address already belongs to this Factory or has an open invitation"


def _effective_status():
    return case(
        (
            and_(FactoryInvitation.status == "PENDING", FactoryInvitation.expires_at <= func.now()),
            "EXPIRED",
        ),
        else_=FactoryInvitation.status,
    )


def _authorize(session: Session, actor_user_id: UUID, factory_id: UUID, *, lock: bool) -> None:
    require_factory_permission(
        session, actor_user_id=actor_user_id, factory_id=factory_id,
        permission_code=MEMBERSHIPS_MANAGE, lock=lock,
    )


def _audit(session, invitation, action, *, actor_user_id, old=None, new=None, reason=None) -> None:
    session.add(
        AuditLog(
            factory_id=invitation.factory_id,
            actor_user_id=actor_user_id,
            entity_type="Invitation",
            entity_id=invitation.id,
            action=action,
            old_values=old,
            new_values=new,
            reason=reason,
        )
    )


def _describe(session: Session, invitation: FactoryInvitation) -> dict[str, object]:
    status, role_name = session.execute(
        select(_effective_status(), func.coalesce(Role.name, FactoryInvitation.role_name))
        .select_from(FactoryInvitation)
        .outerjoin(Role, and_(Role.id == FactoryInvitation.role_id, Role.factory_id == FactoryInvitation.factory_id))
        .where(FactoryInvitation.id == invitation.id)
    ).one()
    return {
        "id": str(invitation.id),
        "invited_email": invitation.invited_email,
        "role_id": str(invitation.role_id) if invitation.role_id else None,
        "role_name": role_name,
        "invited_by_user_id": str(invitation.invited_by_user_id),
        "status": status,
        "created_at": invitation.created_at.isoformat(),
        "expires_at": invitation.expires_at.isoformat(),
        "resolved_at": invitation.resolved_at.isoformat() if invitation.resolved_at else None,
    }


# --- Administration -----------------------------------------------------------


def create_invitation(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, email: str, role_id: UUID
) -> dict[str, object]:
    normalized = normalize_email(email)
    _authorize(session, actor_user_id, factory_id, lock=False)
    role = session.scalar(
        select(Role).where(Role.id == role_id, Role.factory_id == factory_id)
        .execution_options(populate_existing=True)
        .with_for_update(read=True)  # a concurrent role deletion waits, or we see it gone
    )
    if role is None:
        raise LookupError("Role not found")
    _authorize(session, actor_user_id, factory_id, lock=True)
    effective = get_effective_permissions(session, actor_user_id=actor_user_id, factory_id=factory_id)
    if role.system_key == OWNER_KEY:
        if not effective.is_owner:
            raise PermissionError("Only an Owner can invite an Owner")
    elif not effective.is_owner:
        missing = set(_role_codes(session, [role.id])[role.id]) - set(effective.permission_codes)
        if missing:
            raise PermissionError("The role grants permissions the inviter does not hold")

    address = func.lower(normalized)  # the database's lower(), as its CHECK requires
    already_member = (
        select(Membership.id)
        .join(User, User.id == Membership.user_id)
        .where(Membership.factory_id == factory_id, func.lower(func.btrim(User.email)) == address)
    )
    if session.scalar(already_member) is not None:
        raise ConflictError(_ALREADY)
    # Settle a lapsed open invitation, so the same address can be invited again.
    lapsed = session.execute(
        update(FactoryInvitation)
        .where(
            FactoryInvitation.factory_id == factory_id,
            FactoryInvitation.invited_email == address,
            FactoryInvitation.status == "PENDING",
            FactoryInvitation.expires_at <= func.now(),
        )
        .values(status="EXPIRED", resolved_at=func.now())
        .returning(FactoryInvitation.id)
    ).scalars().all()
    for invitation_id in lapsed:
        session.add(AuditLog(
            factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Invitation",
            entity_id=invitation_id, action="invitation.expired",
            old_values={"status": "PENDING"}, new_values={"status": "EXPIRED"},
        ))
    invitation_id = session.execute(
        pg_insert(FactoryInvitation)
        .values(
            factory_id=factory_id,
            invited_email=address,
            role_id=role.id,
            role_name=role.name,
            invited_by_user_id=actor_user_id,
            expires_at=func.now() + INVITATION_LIFETIME,
        )
        .on_conflict_do_nothing(
            index_elements=["factory_id", "invited_email"],
            index_where=text("status = 'PENDING'"),  # constant: a bound parameter breaks once prepared
        )
        .returning(FactoryInvitation.id)
    ).scalar()
    # Checked again: the insert may have waited for this address's invitation to be
    # accepted, and only a new statement sees the membership that created.
    if invitation_id is None or session.scalar(already_member) is not None:
        raise ConflictError(_ALREADY)
    invitation = session.scalar(
        select(FactoryInvitation).where(FactoryInvitation.id == invitation_id)
        .execution_options(populate_existing=True)
    )
    _audit(
        session, invitation, "invitation.created", actor_user_id=actor_user_id,
        new={
            "invited_email": invitation.invited_email, "role_id": str(role.id),
            "expires_at": invitation.expires_at.isoformat(),
        },
    )
    session.flush()
    return _describe(session, invitation)


def list_factory_invitations(
    session: Session, *, actor_user_id: UUID, factory_id: UUID
) -> list[dict[str, object]]:
    _authorize(session, actor_user_id, factory_id, lock=False)
    invitations = session.scalars(
        select(FactoryInvitation)
        .where(FactoryInvitation.factory_id == factory_id)
        .order_by(FactoryInvitation.created_at.desc(), FactoryInvitation.id.desc())
    ).all()
    return [_describe(session, invitation) for invitation in invitations]


def revoke_invitation(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, invitation_id: UUID, reason: str
) -> dict[str, object]:
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required")
    if "\x00" in reason:
        raise ValueError("The reason contains an invalid character")
    _authorize(session, actor_user_id, factory_id, lock=True)
    invitation = session.scalar(
        select(FactoryInvitation)
        .where(FactoryInvitation.id == invitation_id, FactoryInvitation.factory_id == factory_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if invitation is None:
        raise LookupError(_NOT_FOUND)
    if invitation.status != "PENDING":
        raise ConflictError("The invitation is no longer pending")
    if session.scalar(select(invitation.expires_at <= func.now())):
        raise ConflictError("The invitation has expired")
    owner_role = session.scalar(select(Role.system_key).where(Role.id == invitation.role_id))
    if owner_role == OWNER_KEY:
        effective = get_effective_permissions(session, actor_user_id=actor_user_id, factory_id=factory_id)
        if not effective.is_owner:
            raise PermissionError("Only an Owner can revoke an invitation to become an Owner")
    invitation.status = "REVOKED"
    invitation.resolved_at = func.now()
    invitation.resolved_by_user_id = actor_user_id
    session.flush()
    _audit(
        session, invitation, "invitation.revoked", actor_user_id=actor_user_id, reason=reason,
        old={"status": "PENDING"}, new={"status": "REVOKED"},
    )
    session.flush()
    return _describe(session, invitation)


def revoke_pending_for_role(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, role_id: UUID, reason: str
) -> int:
    """Called when a role is deleted: its open invitations can no longer be accepted.

    Every invitation that pointed at the role is detached from it, so the delete is
    not blocked by history; ``role_name`` keeps what the role was called.
    """
    ids = session.scalars(
        update(FactoryInvitation)
        .where(
            FactoryInvitation.factory_id == factory_id,
            FactoryInvitation.role_id == role_id,
            FactoryInvitation.status == "PENDING",
        )
        .values(status="REVOKED", resolved_at=func.now(), resolved_by_user_id=actor_user_id,
                role_id=None)
        .returning(FactoryInvitation.id)
    ).all()
    session.execute(
        update(FactoryInvitation)
        .where(FactoryInvitation.factory_id == factory_id, FactoryInvitation.role_id == role_id)
        .values(role_id=None)
    )
    for invitation_id in ids:
        session.add(AuditLog(
            factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Invitation",
            entity_id=invitation_id, action="invitation.revoked", reason=reason,
            old_values={"status": "PENDING"}, new_values={"status": "REVOKED", "cause": "role deleted"},
        ))
    return len(ids)


# --- The invitee's inbox --------------------------------------------------------


def _own_address(session: Session, user_id: UUID, *, lock: bool):
    statement = select(func.lower(func.btrim(User.email)), User.status, User.display_name).where(User.id == user_id)
    if lock:
        statement = statement.with_for_update(read=True)
    row = session.execute(statement).first()
    if row is None or row.status != "ACTIVE":
        raise PermissionError("Account is not active")
    return row[0], row.display_name


def list_my_invitations(session: Session, *, user_id: UUID) -> list[dict[str, object]]:
    """Open invitations addressed to the account's e-mail. Reveals only what the invitee needs."""
    address, _ = _own_address(session, user_id, lock=False)
    inviter = select(User.display_name).where(User.id == FactoryInvitation.invited_by_user_id).scalar_subquery()
    rows = session.execute(
        select(
            FactoryInvitation.id, Factory.name, Role.name, inviter,
            FactoryInvitation.created_at, FactoryInvitation.expires_at,
        )
        .join(Factory, Factory.id == FactoryInvitation.factory_id)
        .join(Role, and_(Role.id == FactoryInvitation.role_id, Role.factory_id == FactoryInvitation.factory_id))
        .where(
            FactoryInvitation.invited_email == address,
            FactoryInvitation.status == "PENDING",
            FactoryInvitation.expires_at > func.now(),
            Factory.status == "ACTIVE",
        )
        .order_by(FactoryInvitation.created_at.desc(), FactoryInvitation.id.desc())
    ).all()
    return [
        {
            "id": str(i), "factory_name": factory_name, "role_name": role_name,
            "invited_by": invited_by, "status": "PENDING",
            "created_at": created.isoformat(), "expires_at": expires.isoformat(),
        }
        for i, factory_name, role_name, invited_by, created, expires in rows
    ]


def _lock_own_pending(
    session: Session, user_id: UUID, invitation_id: UUID, *, lock_role: bool = False
) -> tuple[FactoryInvitation, str]:
    address, display_name = _own_address(session, user_id, lock=True)
    if lock_role:
        # Same order as role deletion (role, then invitations). Taking the invitation
        # first and the role later, through the membership's foreign key, deadlocked.
        role_id = session.scalar(
            select(FactoryInvitation.role_id)
            .where(FactoryInvitation.id == invitation_id, FactoryInvitation.invited_email == address)
        )
        if role_id is not None:
            session.execute(select(Role.id).where(Role.id == role_id).with_for_update(read=True))
    invitation = session.scalar(
        select(FactoryInvitation)
        .where(FactoryInvitation.id == invitation_id, FactoryInvitation.invited_email == address)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if invitation is None:
        raise LookupError(_NOT_FOUND)  # also what an invitation for someone else looks like
    if invitation.status != "PENDING":
        raise ConflictError("The invitation is no longer pending")
    if session.scalar(select(invitation.expires_at <= func.now())):
        raise ConflictError("The invitation has expired")
    return invitation, display_name


def _notify_inviter_and_owners(session, invitation, *, kind: str, invitee_name: str, factory_name: str) -> None:
    owners = select(Membership.user_id).join(
        Role, and_(Role.id == Membership.role_id, Role.factory_id == Membership.factory_id)
    ).join(User, User.id == Membership.user_id).where(
        Membership.factory_id == invitation.factory_id, Membership.status == "ACTIVE",
        User.status == "ACTIVE", Role.system_key == OWNER_KEY,
    )
    inviter = select(Membership.user_id).join(User, User.id == Membership.user_id).where(
        Membership.factory_id == invitation.factory_id,
        Membership.user_id == invitation.invited_by_user_id,
        Membership.status == "ACTIVE", User.status == "ACTIVE",
    )
    recipients = set(session.scalars(owners)) | set(session.scalars(inviter))
    verb = "accepted" if kind == "ACCEPTED" else "rejected"
    session.add_all(
        Notification(
            factory_id=invitation.factory_id, recipient_user_id=user_id,
            type=f"INVITATION_{kind}", title=f"Invitation {verb}",
            message=f"{invitee_name} {verb} the invitation to join {factory_name}.",
        )
        for user_id in recipients
    )


def accept_invitation(session: Session, *, user_id: UUID, invitation_id: UUID) -> dict[str, object]:
    invitation, display_name = _lock_own_pending(session, user_id, invitation_id, lock_role=True)
    factory = session.scalar(
        select(Factory).where(Factory.id == invitation.factory_id)
        .execution_options(populate_existing=True).with_for_update(read=True)
    )
    if factory.status != "ACTIVE":
        raise ConflictError("The Factory is not active")
    if session.scalar(
        select(Membership.id).where(Membership.user_id == user_id, Membership.factory_id == factory.id)
    ) is not None:
        raise ConflictError("You already belong to this Factory")
    # The membership trigger accepts this insert only for an open invitation like this one.
    set_membership_origin(session, "invitation")
    membership = Membership(
        user_id=user_id, factory_id=factory.id, role_id=invitation.role_id, status="ACTIVE"
    )
    session.add(membership)
    session.flush()
    invitation.status = "ACCEPTED"
    invitation.resolved_at = func.now()
    invitation.resolved_by_user_id = user_id
    invitation.membership_id = membership.id
    session.flush()
    # The audit actor must be a member, which the invitee now is.
    _audit(
        session, invitation, "invitation.accepted", actor_user_id=user_id,
        old={"status": "PENDING"}, new={"status": "ACCEPTED", "membership_id": str(membership.id)},
    )
    session.add(AuditLog(
        factory_id=factory.id, actor_user_id=user_id, entity_type="Membership",
        entity_id=membership.id, action="membership.created",
        new_values={
            "user_id": str(user_id), "role_id": str(invitation.role_id),
            "status": "ACTIVE", "invitation_id": str(invitation.id),
        },
    ))
    _notify_inviter_and_owners(
        session, invitation, kind="ACCEPTED", invitee_name=display_name, factory_name=factory.name
    )
    session.flush()
    return {
        "id": str(invitation.id), "status": "ACCEPTED", "factory_id": str(factory.id),
        "membership_id": str(membership.id), "role_id": str(invitation.role_id),
    }


def reject_invitation(session: Session, *, user_id: UUID, invitation_id: UUID) -> dict[str, object]:
    invitation, display_name = _lock_own_pending(session, user_id, invitation_id)
    factory_name = session.scalar(select(Factory.name).where(Factory.id == invitation.factory_id))
    invitation.status = "REJECTED"
    invitation.resolved_at = func.now()
    invitation.resolved_by_user_id = user_id
    session.flush()
    # The invitee is not a member, so the audit row has no actor; the user is in the values.
    _audit(
        session, invitation, "invitation.rejected", actor_user_id=None,
        old={"status": "PENDING"}, new={"status": "REJECTED", "resolved_by_user_id": str(user_id)},
    )
    _notify_inviter_and_owners(
        session, invitation, kind="REJECTED", invitee_name=display_name, factory_name=factory_name
    )
    session.flush()
    return {"id": str(invitation.id), "status": "REJECTED"}
