"""Factory, Operator, Terminal and membership lifecycle.

Every change here runs the same way: authorize without locking, take the locks in
the order used by the code paths it competes with, authorize again, then change
the row. PostgreSQL triggers repeat the authorization and write the audit record,
and revoke sessions in the same transaction, so a direct SQL change is covered too.

Lock order: Owner role row (RBAC mutex) -> Factory row -> sessions -> the target row.
Contributions take Factory (shared) -> session -> Operator, which is compatible.
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.identity import Factory, Membership, Role, User
from app.models.auth import OperatorSession
from app.models.production import Operator, Terminal
from app.services.authorization import require_factory_permission
from app.services.operator_authentication import issue_terminal_credential
from app.services.rbac import (
    OWNER_KEY,
    ConflictError,
    _clean_reason,
    _require_owner,
    _active_member_role,
)

OPERATORS_MANAGE = "operators.manage"
TERMINALS_MANAGE = "terminals.manage"
MEMBERSHIPS_MANAGE = "memberships.manage"
_NOT_FOUND = "Factory not found"


def _reason_without_control_bytes(reason: str) -> str:
    """A NUL byte cannot be stored in PostgreSQL text: refuse it as a plain 422, not a 500."""
    cleaned = _clean_reason(reason)
    if "\x00" in cleaned:
        raise ValueError("A reason cannot contain control bytes")
    return cleaned


def _authorize_permission(
    session: Session, actor_user_id: UUID, factory_id: UUID, code: str, *, lock: bool = True
) -> None:
    """LookupError for non-members, PermissionError for members without the permission."""
    require_factory_permission(
        session, actor_user_id=actor_user_id, factory_id=factory_id, permission_code=code,
        lock=lock,
    )


def _lock_owner_role(session: Session, factory_id: UUID) -> None:
    locked = session.scalar(
        select(Role.id)
        .where(Role.factory_id == factory_id, Role.system_key == OWNER_KEY)
        .with_for_update(key_share=True)
    )
    if locked is None:
        raise LookupError(_NOT_FOUND)


def _lock_factory(session: Session, factory_id: UUID) -> Factory:
    factory = session.scalar(
        select(Factory)
        .where(Factory.id == factory_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if factory is None:
        raise LookupError(_NOT_FOUND)
    return factory


def _set_factory_status(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, reason: str, active: bool
) -> Factory:
    reason = _clean_reason(reason)
    _require_owner(session, actor_user_id, factory_id)
    _lock_owner_role(session, factory_id)
    _require_owner(session, actor_user_id, factory_id)
    factory = _lock_factory(session, factory_id)
    target = "ACTIVE" if active else "INACTIVE"
    if factory.status == target:
        raise ConflictError(f"The Factory is already {target.lower()}")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    factory.status = target
    session.flush()
    return factory


def deactivate_factory(session: Session, *, actor_user_id: UUID, factory_id: UUID, reason: str) -> Factory:
    return _set_factory_status(
        session, actor_user_id=actor_user_id, factory_id=factory_id, reason=reason, active=False
    )


def reactivate_factory(session: Session, *, actor_user_id: UUID, factory_id: UUID, reason: str) -> Factory:
    return _set_factory_status(
        session, actor_user_id=actor_user_id, factory_id=factory_id, reason=reason, active=True
    )


def _lock_operator_sessions(session: Session, *, operator_id=None, terminal_id=None) -> None:
    statement = select(OperatorSession.id).where(OperatorSession.revoked_at.is_(None))
    if operator_id is not None:
        statement = statement.where(OperatorSession.operator_id == operator_id)
    if terminal_id is not None:
        statement = statement.where(OperatorSession.terminal_id == terminal_id)
    session.execute(statement.order_by(OperatorSession.id).with_for_update()).all()


def set_operator_status(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID,
    operator_id: UUID,
    active: bool,
    reason: str,
) -> Operator:
    reason = _reason_without_control_bytes(reason)
    _authorize_permission(session, actor_user_id, factory_id, OPERATORS_MANAGE)
    known = session.scalar(
        select(Operator.id).where(Operator.id == operator_id, Operator.factory_id == factory_id)
    )
    if known is None:
        raise LookupError("Operator not found")
    # Same order as a contribution: sessions first, then the Operator row.
    _lock_operator_sessions(session, operator_id=operator_id)
    operator = session.scalar(
        select(Operator)
        .where(Operator.id == operator_id, Operator.factory_id == factory_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    target = "ACTIVE" if active else "INACTIVE"
    if operator.status == target:
        raise ConflictError(f"The Operator is already {target.lower()}")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    operator.status = target
    session.flush()
    return operator


def rotate_terminal_credential(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID,
    terminal_id: UUID,
    reason: str,
) -> str:
    """Replace the credential and return the new secret. It is not stored anywhere."""
    reason = _reason_without_control_bytes(reason)
    _authorize_permission(session, actor_user_id, factory_id, TERMINALS_MANAGE)
    known = session.scalar(
        select(Terminal.id).where(Terminal.id == terminal_id, Terminal.factory_id == factory_id)
    )
    if known is None:
        raise LookupError("Terminal not found")
    _lock_operator_sessions(session, terminal_id=terminal_id)
    terminal = session.scalar(
        select(Terminal)
        .where(Terminal.id == terminal_id, Terminal.factory_id == factory_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if terminal.status != "ACTIVE" or terminal.revoked_at is not None:
        raise ConflictError("The Terminal is not active")
    credential, credential_hash = issue_terminal_credential()
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    terminal.credential_hash = credential_hash
    session.flush()
    return credential


def set_membership_status(
    session: Session,
    *,
    actor_user_id: UUID,
    factory_id: UUID,
    membership_id: UUID,
    active: bool,
    reason: str,
) -> Membership:
    reason = _clean_reason(reason)
    # No locks yet. Locking the actor's own membership before the mutex let two
    # Owners deactivating each other wait on one another forever.
    # Lock order: Owner role (mutex) -> actor's membership -> target membership.
    _authorize_permission(session, actor_user_id, factory_id, MEMBERSHIPS_MANAGE, lock=False)
    # Same mutex as role changes, so Owner-affecting changes are serialized.
    _lock_owner_role(session, factory_id)
    # Again under the mutex: the actor may have been deactivated while waiting.
    _authorize_permission(session, actor_user_id, factory_id, MEMBERSHIPS_MANAGE)
    membership = session.scalar(
        select(Membership)
        .where(Membership.id == membership_id, Membership.factory_id == factory_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if membership is None:
        raise LookupError("Membership not found")
    target = "ACTIVE" if active else "INACTIVE"
    if membership.status == target:
        raise ConflictError(f"The membership is already {target.lower()}")
    target_role = session.get(Role, membership.role_id)
    if target_role.system_key == OWNER_KEY:
        actor_role = _active_member_role(session, actor_user_id, factory_id)
        if actor_role is None or actor_role.system_key != OWNER_KEY:
            raise PermissionError("Only an Owner can change an Owner membership")
        if not active:
            others = session.scalar(
                select(func.count())
                .select_from(Membership)
                .join(User, User.id == Membership.user_id)
                .where(
                    Membership.factory_id == factory_id,
                    Membership.role_id == target_role.id,
                    Membership.status == "ACTIVE",
                    User.status == "ACTIVE",
                    Membership.id != membership.id,
                )
            )
            if not others:
                raise ConflictError("A Factory must keep at least one active Owner")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    membership.status = target
    session.flush()
    return membership
