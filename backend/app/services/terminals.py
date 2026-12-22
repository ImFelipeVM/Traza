"""Terminals: shared devices of a Factory. Their secret is shown once and never stored."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.audit import AuditLog
from app.models.production import Terminal
from app.services.lifecycle import TERMINALS_MANAGE, _authorize_permission, _lock_operator_sessions
from app.services.operator_authentication import issue_terminal_credential
from app.services.operators import clean_reason, clean_text
from app.services.rbac import ConflictError

MAX_NAME_LENGTH = 80


@dataclass(frozen=True)
class TerminalView:
    id: UUID
    name: str
    status: str
    created_at: datetime


def _view(terminal: Terminal) -> TerminalView:
    return TerminalView(terminal.id, terminal.name, terminal.status, terminal.created_at)


def _own(session: Session, factory_id: UUID, terminal_id: UUID, *, lock: bool = False) -> Terminal:
    statement = select(Terminal).where(
        Terminal.id == terminal_id, Terminal.factory_id == factory_id
    ).execution_options(populate_existing=True)
    terminal = session.scalar(statement.with_for_update() if lock else statement)
    if terminal is None:
        raise LookupError("Terminal not found")
    return terminal


def create_terminal(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, name: str
) -> tuple[TerminalView, str]:
    """Returns the new Terminal and its secret, which only this answer ever contains."""
    _authorize_permission(session, actor_user_id, factory_id, TERMINALS_MANAGE)
    name = clean_text(name, what="The name", maximum=MAX_NAME_LENGTH)
    secret, digest = issue_terminal_credential()
    terminal = Terminal(
        id=uuid4(), factory_id=factory_id, name=name, status="ACTIVE", credential_hash=digest
    )
    session.add(terminal)
    session.flush()
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Terminal",
        entity_id=terminal.id, action="terminal.created", new_values={"name": name},
    ))
    session.flush()
    session.refresh(terminal)
    return _view(terminal), secret


def list_terminals(session: Session, *, actor_user_id: UUID, factory_id: UUID) -> list[TerminalView]:
    _authorize_permission(session, actor_user_id, factory_id, TERMINALS_MANAGE, lock=False)
    rows = session.scalars(
        select(Terminal).where(Terminal.factory_id == factory_id)
        .order_by(Terminal.created_at, Terminal.id)
    ).all()
    return [_view(row) for row in rows]


def rename_terminal(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, terminal_id: UUID,
    name: str, reason: str,
) -> TerminalView:
    name = clean_text(name, what="The name", maximum=MAX_NAME_LENGTH)
    reason = clean_reason(reason)
    _authorize_permission(session, actor_user_id, factory_id, TERMINALS_MANAGE)
    _own(session, factory_id, terminal_id)
    terminal = _own(session, factory_id, terminal_id, lock=True)
    old = terminal.name
    terminal.name = name
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Terminal",
        entity_id=terminal_id, action="terminal.renamed", old_values={"name": old},
        new_values={"name": name}, reason=reason,
    ))
    session.flush()
    return _view(terminal)


def set_terminal_status(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, terminal_id: UUID,
    active: bool, reason: str,
) -> TerminalView:
    """Deactivating signs out whoever is on the Terminal (the trigger revokes the sessions)."""
    reason = clean_reason(reason)
    _authorize_permission(session, actor_user_id, factory_id, TERMINALS_MANAGE)
    _own(session, factory_id, terminal_id)
    _lock_operator_sessions(session, terminal_id=terminal_id)
    terminal = _own(session, factory_id, terminal_id, lock=True)
    target = "ACTIVE" if active else "INACTIVE"
    if terminal.status == target:
        raise ConflictError(f"The Terminal is already {target.lower()}")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    terminal.status = target
    session.flush()
    return _view(terminal)
