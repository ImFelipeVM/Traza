"""Operator accounts: creation, activation on a Terminal, PIN reset, unblocking, history.

An Operator has no account of their own. An administrator with ``operators.manage``
creates the record and gets an 8-digit code; the Operator opens that code on a Terminal
and chooses a four-digit PIN. Nobody, administrators included, ever sees a PIN.

Lock order, shared with sign-in: attempt/limit rows (1) -> sessions (3) -> Operator (5)
-> Terminal (6) -> activations and code ledger (7). Counters are always written in
their own short transaction, committed before anything else is touched, because the
Factory write barrier takes a share lock on the Factory at the first write and no route
may lock sessions after that.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.core.operator_codes import (
    CodeKeyError,
    candidate_code_indexes,
    decrypt_code,
    generate_operator_code,
    normalize_code,
    seal_new_code,
)
from app.db.audit_context import set_operator_origin
from app.models.audit import AuditLog
from app.models.auth import OperatorSession
from app.models.identity import Factory
from app.models.operator_auth import (
    OperatorActivation,
    OperatorAuthEvent,
    OperatorAuthThrottle,
    OperatorCode,
)
from app.models.production import Operator, Terminal
from app.services.authentication import digest_session_token
from app.services.authorization import require_factory_permission
from app.services.notifications import notify_permission_holders
from app.services.operator_authentication import (
    _DUMMY_PIN_HASH,
    _HASHER,
    OPERATORS_MANAGE,
    clear_operator_throttle,
    database_now,
    load_throttle,
    operator_fingerprint,
    record_bucket_event,
    verify_operator_pin,
)
from app.services.rbac import ConflictError

INITIAL_WINDOW = timedelta(hours=24)
RESET_WINDOW = timedelta(minutes=30)
TERMINAL_ACTIVATION_LIMIT, TERMINAL_ACTIVATION_PERIOD = 10, timedelta(hours=1)
FACTORY_ACTIVATION_LIMIT, FACTORY_ACTIVATION_PERIOD = 30, timedelta(days=1)
MAX_NAME_LENGTH = 120
PIN_PREVIOUS_MESSAGE = "Debes utilizar un PIN distinto al anterior"

# PINs people pick first, and which are therefore the first ones tried.
COMMON_PINS = frozenset({
    "1234", "1111", "0000", "1212", "7777", "1004", "2000", "4444", "2222", "6969",
    "9999", "3333", "5555", "6666", "1122", "1313", "8888", "4321", "2001", "1010",
    "1230", "2580", "0852", "1357", "2468", "1999", "2002", "2020", "2021", "2023",
})


def clean_text(value: str | None, *, what: str, maximum: int) -> str:
    cleaned = (value or "").strip()
    if not cleaned or len(cleaned) > maximum or "\x00" in cleaned:
        raise ValueError(f"{what} must contain 1 to {maximum} characters and no control bytes")
    return cleaned


def clean_reason(reason: str | None) -> str:
    return clean_text(reason, what="A reason", maximum=1000)


def validate_new_pin(pin: str, confirmation: str) -> None:
    """422 material: raised before anything is looked up or counted."""
    if not (pin.isascii() and pin.isdigit() and len(pin) == 4):
        raise ValueError("The PIN must contain exactly four digits")
    if pin != confirmation:
        raise ValueError("The PIN and its confirmation are different")
    digits = [int(char) for char in pin]
    steps = {digits[i + 1] - digits[i] for i in range(3)}
    if (
        len(set(pin)) == 1
        or steps == {1}
        or steps == {-1}
        or pin[:2] == pin[2:]
        or pin in COMMON_PINS
    ):
        raise ValueError("That PIN is too easy to guess; choose another one")


def _lock_code_ledger(session: Session, factory_id: UUID) -> None:
    """One creator or rotator at a time per Factory: uniqueness holds across key rotations."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"operator-codes:{factory_id}"},
    )


def _fresh_code(session: Session, factory_id: UUID) -> str:
    """A random code that no current or retired code of this Factory ever had."""
    for _ in range(50):
        code = generate_operator_code()
        taken = session.scalar(
            select(func.count()).select_from(OperatorCode).where(
                OperatorCode.factory_id == factory_id,
                OperatorCode.code_index.in_(
                    [digest for _key, digest in candidate_code_indexes(factory_id, code)]
                ),
            )
        )
        if not taken:
            return code
    raise RuntimeError("Could not find an unused Operator code")


def _audit(session, factory_id, actor_user_id, operator_id, action, *, old=None, new=None, reason=None):
    session.add(AuditLog(
        factory_id=factory_id, actor_user_id=actor_user_id, entity_type="Operator",
        entity_id=operator_id, action=action, old_values=old, new_values=new, reason=reason,
    ))


def _own_operator(session: Session, factory_id: UUID, operator_id: UUID) -> Operator:
    operator = session.scalar(
        select(Operator).where(Operator.id == operator_id, Operator.factory_id == factory_id)
        .execution_options(populate_existing=True)
    )
    if operator is None:
        raise LookupError("Operator not found")
    return operator


def _authorize(session: Session, actor_user_id: UUID, factory_id: UUID, *, lock: bool = True) -> None:
    require_factory_permission(
        session, actor_user_id=actor_user_id, factory_id=factory_id,
        permission_code=OPERATORS_MANAGE, lock=lock,
    )


def operator_state(operator: Operator) -> str:
    if operator.status != "ACTIVE":
        return "INACTIVE"
    return "PENDING" if operator.pin_hash is None else "ACTIVE"


@dataclass(frozen=True)
class OperatorView:
    id: UUID
    name: str
    status: str
    state: str
    code: str | None
    code_available: bool
    code_expires_at: datetime | None
    locked_until: datetime | None
    created_at: datetime


def _view(session: Session, operator: Operator, now: datetime) -> OperatorView:
    window = session.scalar(
        select(OperatorActivation.expires_at).where(
            OperatorActivation.operator_id == operator.id,
            OperatorActivation.completed_at.is_(None),
            OperatorActivation.cancelled_at.is_(None),
        )
    )
    throttle = session.get(
        OperatorAuthThrottle,
        (operator.factory_id, operator_fingerprint(operator.factory_id, operator.id)),
    )
    locked = throttle.locked_until if throttle and throttle.locked_until and throttle.locked_until > now else None
    # One unreadable row (key missing, other key, damaged data) must not break the others:
    # it shows no code and says so. Nothing about the cause is revealed.
    try:
        code = decrypt_code(
            operator.factory_id, operator.id, operator.code_enc_key_id, operator.code_ciphertext
        )
    except (CodeKeyError, ValueError):
        code = None
    return OperatorView(
        id=operator.id, name=operator.name, status=operator.status, state=operator_state(operator),
        code=code, code_available=code is not None, code_expires_at=window, locked_until=locked, created_at=operator.created_at,
    )


def create_operator(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, name: str
) -> OperatorView:
    _authorize(session, actor_user_id, factory_id)
    name = clean_text(name, what="The name", maximum=MAX_NAME_LENGTH)
    if session.scalar(select(Factory.status).where(Factory.id == factory_id)) != "ACTIVE":
        raise ConflictError("The Factory is not active")
    _lock_code_ledger(session, factory_id)
    operator_id = uuid4()
    code = _fresh_code(session, factory_id)
    sealed = seal_new_code(factory_id, operator_id, code)
    operator = Operator(
        id=operator_id, factory_id=factory_id, name=name, status="ACTIVE", pin_hash=None,
        code_ciphertext=sealed["code_ciphertext"], code_enc_key_id=sealed["code_enc_key_id"],
    )
    session.add(operator)
    session.flush()
    session.add(OperatorCode(
        factory_id=factory_id, operator_id=operator_id,
        code_index=sealed["code_index"], index_key_id=sealed["index_key_id"],
    ))
    now = database_now(session)
    session.add(OperatorActivation(
        factory_id=factory_id, operator_id=operator_id, kind="INITIAL",
        opened_by_user_id=actor_user_id, opened_at=now, expires_at=now + INITIAL_WINDOW,
    ))
    _audit(session, factory_id, actor_user_id, operator_id, "operator.created",
           new={"name": name, "state": "PENDING"})
    session.flush()
    session.refresh(operator)
    return _view(session, operator, now)


def list_operators(session: Session, *, actor_user_id: UUID, factory_id: UUID) -> list[OperatorView]:
    _authorize(session, actor_user_id, factory_id, lock=False)
    now = database_now(session)
    operators = session.scalars(
        select(Operator).where(Operator.factory_id == factory_id)
        .order_by(Operator.created_at, Operator.id)
    ).all()
    return [_view(session, operator, now) for operator in operators]


def get_operator(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operator_id: UUID
) -> OperatorView:
    _authorize(session, actor_user_id, factory_id, lock=False)
    return _view(session, _own_operator(session, factory_id, operator_id), database_now(session))


def rename_operator(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operator_id: UUID,
    name: str, reason: str,
) -> OperatorView:
    name = clean_text(name, what="The name", maximum=MAX_NAME_LENGTH)
    reason = clean_reason(reason)
    _authorize(session, actor_user_id, factory_id)
    _own_operator(session, factory_id, operator_id)
    operator = session.scalar(
        select(Operator).where(Operator.id == operator_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    old = operator.name
    operator.name = name
    _audit(session, factory_id, actor_user_id, operator_id, "operator.renamed",
           old={"name": old}, new={"name": name}, reason=reason)
    session.flush()
    return _view(session, operator, database_now(session))


def unblock_operator(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operator_id: UUID, reason: str
) -> None:
    """Lift a PIN lock by hand. Needs a reason, is audited and never changes the PIN."""
    reason = clean_reason(reason)
    _authorize(session, actor_user_id, factory_id)
    _own_operator(session, factory_id, operator_id)
    clear_operator_throttle(session, factory_id=factory_id, operator_id=operator_id)
    now = database_now(session)
    session.add(OperatorAuthEvent(
        id=uuid4(), factory_id=factory_id, operator_id=operator_id, actor_user_id=actor_user_id,
        kind="UNLOCKED_MANUAL", occurred_at=now, last_attempt_at=now, reason=reason,
    ))
    _audit(session, factory_id, actor_user_id, operator_id, "operator.unblocked", reason=reason)
    session.flush()


def reset_operator_pin(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operator_id: UUID, reason: str
) -> OperatorView:
    """Invalidate the PIN and the code, issue a new code and open a new activation window."""
    reason = clean_reason(reason)
    _authorize(session, actor_user_id, factory_id)
    operator = _own_operator(session, factory_id, operator_id)
    if operator.status != "ACTIVE":
        raise ConflictError("An inactive Operator cannot be reset")
    # Counters first, alone and committed: see the module docstring.
    clear_operator_throttle(session, factory_id=factory_id, operator_id=operator_id)
    session.commit()

    _authorize(session, actor_user_id, factory_id)
    _lock_code_ledger(session, factory_id)
    now = database_now(session)
    # Sessions, then the Operator row.
    open_sessions = session.scalars(
        select(OperatorSession.id).where(
            OperatorSession.operator_id == operator_id, OperatorSession.revoked_at.is_(None)
        ).order_by(OperatorSession.id).with_for_update()
    ).all()
    operator = session.scalar(
        select(Operator).where(Operator.id == operator_id, Operator.factory_id == factory_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if operator.status != "ACTIVE":
        raise ConflictError("An inactive Operator cannot be reset")
    if open_sessions:
        session.execute(
            update(OperatorSession).where(OperatorSession.id.in_(open_sessions))
            .values(revoked_at=now)
        )
    ever_activated = operator.pin_hash is not None or bool(session.scalar(
        select(func.count()).select_from(OperatorActivation).where(
            OperatorActivation.operator_id == operator_id,
            OperatorActivation.completed_at.is_not(None),
        )
    ))
    window = RESET_WINDOW if ever_activated else INITIAL_WINDOW
    session.execute(
        update(OperatorActivation)
        .where(
            OperatorActivation.operator_id == operator_id,
            OperatorActivation.completed_at.is_(None),
            OperatorActivation.cancelled_at.is_(None),
        )
        .values(cancelled_at=now, previous_pin_hash=None)
    )
    session.execute(
        update(OperatorCode)
        .where(OperatorCode.operator_id == operator_id, OperatorCode.retired_at.is_(None))
        .values(retired_at=now)
    )
    code = _fresh_code(session, factory_id)
    sealed = seal_new_code(factory_id, operator_id, code)
    previous_hash = operator.pin_hash
    set_operator_origin(session, "reset")
    operator.code_enc_key_id = sealed["code_enc_key_id"]
    operator.code_ciphertext = sealed["code_ciphertext"]
    operator.pin_hash = None
    session.flush()
    session.add(OperatorCode(
        factory_id=factory_id, operator_id=operator_id,
        code_index=sealed["code_index"], index_key_id=sealed["index_key_id"],
    ))
    session.add(OperatorActivation(
        factory_id=factory_id, operator_id=operator_id,
        kind="RESET" if ever_activated else "INITIAL", opened_by_user_id=actor_user_id,
        opened_at=now, expires_at=now + window, previous_pin_hash=previous_hash,
    ))
    _audit(session, factory_id, actor_user_id, operator_id, "operator.pin_reset",
           new={"window_minutes": int(window.total_seconds() // 60), "sessions_revoked": len(open_sessions)},
           reason=reason)
    session.flush()
    session.refresh(operator)
    return _view(session, operator, now)


def list_auth_events(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, operator_id: UUID,
    limit: int = 50, offset: int = 0,
) -> list[OperatorAuthEvent]:
    if not (1 <= limit <= 100) or offset < 0:
        raise ValueError("limit must be between 1 and 100 and offset not negative")
    _authorize(session, actor_user_id, factory_id, lock=False)
    _own_operator(session, factory_id, operator_id)
    return list(session.scalars(
        select(OperatorAuthEvent)
        .where(OperatorAuthEvent.factory_id == factory_id, OperatorAuthEvent.operator_id == operator_id)
        .order_by(OperatorAuthEvent.occurred_at.desc(), OperatorAuthEvent.id.desc())
        .limit(limit).offset(offset)
    ))


# --- Activation on a Terminal ------------------------------------------------------


def _limit_fingerprint(factory_id: UUID, scope: str, subject: UUID) -> str:
    return hashlib.sha256(f"{factory_id}:activation-{scope}:{subject}".encode("utf-8")).hexdigest()


def _argon_pair(pin: str, previous_hash: str | None) -> tuple[str, bool]:
    """Exactly two Argon2 operations on every path: hash the new PIN, verify against the old."""
    new_hash = _HASHER.hash(pin)
    same = verify_operator_pin(pin, previous_hash or _DUMMY_PIN_HASH)
    return new_hash, bool(previous_hash) and same


def unblock_activation_factory(
    session: Session, *, actor_user_id: UUID, factory_id: UUID, reason: str
) -> None:
    """Lift the Factory-wide activation block (30 failures in a day)."""
    reason = clean_reason(reason)
    _authorize(session, actor_user_id, factory_id)
    now = database_now(session)
    row = load_throttle(
        session, factory_id=factory_id, operator_id=None,
        fingerprint=_limit_fingerprint(factory_id, "factory", factory_id), now=now,
    )
    row.recent_failed_at = []
    row.locked_until = None
    row.updated_at = now
    session.add(OperatorAuthEvent(
        id=uuid4(), factory_id=factory_id, actor_user_id=actor_user_id,
        kind="ACTIVATION_UNBLOCKED", occurred_at=now, last_attempt_at=now, reason=reason,
    ))
    session.flush()


@dataclass(frozen=True)
class ActivationResult:
    activated: bool
    operator_name: str | None = None


def _reserve_attempt(session, *, factory_id: UUID, terminal_id: UUID, now: datetime) -> bool:
    """T1: count this attempt against both limits before verifying anything.

    Returns False when a limit is already reached. The rows are locked in fingerprint
    order so two terminals of one Factory cannot deadlock.
    """
    specs = sorted((
        (_limit_fingerprint(factory_id, "terminal", terminal_id), TERMINAL_ACTIVATION_LIMIT, TERMINAL_ACTIVATION_PERIOD),
        (_limit_fingerprint(factory_id, "factory", factory_id), FACTORY_ACTIVATION_LIMIT, FACTORY_ACTIVATION_PERIOD),
    ))
    rows = [(load_throttle(session, factory_id=factory_id, operator_id=None, fingerprint=f, now=now), limit, period)
            for f, limit, period in specs]
    for row, _limit, period in rows:
        row.recent_failed_at = [t for t in row.recent_failed_at if now - t < period]
    if any(len(row.recent_failed_at) >= limit for row, limit, _p in rows):
        return False
    for row, _limit, _period in rows:
        row.recent_failed_at = [*row.recent_failed_at, now]
        row.updated_at = now
    return True


def _give_back_attempt(session, *, factory_id: UUID, terminal_id: UUID, reserved: datetime, now: datetime) -> None:
    for fingerprint in sorted((
        _limit_fingerprint(factory_id, "terminal", terminal_id),
        _limit_fingerprint(factory_id, "factory", factory_id),
    )):
        row = load_throttle(session, factory_id=factory_id, operator_id=None, fingerprint=fingerprint, now=now)
        remaining = list(row.recent_failed_at)
        if reserved in remaining:
            remaining.remove(reserved)
        row.recent_failed_at = remaining
        row.updated_at = now


def activate_operator(
    session: Session, *, factory_id: UUID, terminal_credential: str, operator_code: str,
    pin: str, pin_confirmation: str,
) -> ActivationResult:
    """The Operator sets a PIN with the code an administrator gave them.

    Every failure after the format checks looks the same from outside. Raises ValueError
    (422) for a bad PIN or confirmation, before anything is looked up or counted.
    """
    validate_new_pin(pin, pin_confirmation)
    code = normalize_code(operator_code)
    invalid = len(terminal_credential) != 43 or not terminal_credential.isascii()
    credential_hash = None if invalid else digest_session_token(terminal_credential)

    terminal = None
    if not invalid and session.scalar(select(Factory.status).where(Factory.id == factory_id)) == "ACTIVE":
        terminal = session.scalar(
            select(Terminal).where(
                Terminal.factory_id == factory_id, Terminal.credential_hash == credential_hash,
                Terminal.status == "ACTIVE", Terminal.revoked_at.is_(None),
            )
        )
    if terminal is None:
        _argon_pair(pin, None)
        return ActivationResult(False)
    terminal_id, terminal_name = terminal.id, terminal.name

    # T1: reserve the attempt and commit it alone.
    now = database_now(session)
    allowed = _reserve_attempt(session, factory_id=factory_id, terminal_id=terminal_id, now=now)
    if not allowed:
        record_bucket_event(session, factory_id=factory_id, terminal_id=terminal_id,
                            kind="ACTIVATION_BLOCKED", now=now)
        session.commit()
        _argon_pair(pin, None)
        return ActivationResult(False)
    session.commit()

    # T2: limit rows first, then the Operator, the Terminal and the activation.
    for fingerprint in sorted((
        _limit_fingerprint(factory_id, "terminal", terminal_id),
        _limit_fingerprint(factory_id, "factory", factory_id),
    )):
        load_throttle(session, factory_id=factory_id, operator_id=None, fingerprint=fingerprint, now=now)
    digests = [digest for _key, digest in candidate_code_indexes(factory_id, code)]
    operator_id = session.scalar(
        select(OperatorCode.operator_id).where(
            OperatorCode.factory_id == factory_id, OperatorCode.code_index.in_(digests),
            OperatorCode.retired_at.is_(None),
        )
    )
    operator = None
    activation = None
    if operator_id is not None:
        operator = session.scalar(
            select(Operator).where(Operator.id == operator_id, Operator.factory_id == factory_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        current = database_now(session)
        if operator is not None and operator.status == "ACTIVE" and operator.pin_hash is None:
            activation = session.scalar(
                select(OperatorActivation).where(
                    OperatorActivation.operator_id == operator_id,
                    OperatorActivation.completed_at.is_(None),
                    OperatorActivation.cancelled_at.is_(None),
                    OperatorActivation.expires_at > current,
                ).with_for_update()
            )
    fresh_terminal = session.scalar(
        select(Terminal).where(Terminal.id == terminal_id)
        .with_for_update(read=True).execution_options(populate_existing=True)
    )
    terminal_ok = (
        fresh_terminal is not None and fresh_terminal.status == "ACTIVE"
        and fresh_terminal.revoked_at is None and fresh_terminal.credential_hash == credential_hash
    )
    previous = activation.previous_pin_hash if activation is not None else None
    new_hash, same_as_previous = _argon_pair(pin, previous)
    if activation is None or operator is None or not terminal_ok or same_as_previous:
        record_bucket_event(session, factory_id=factory_id, terminal_id=terminal_id,
                            kind="ACTIVATION_FAILED", now=database_now(session))
        session.commit()
        return ActivationResult(False)

    finished = database_now(session)
    set_operator_origin(session, "activation")
    operator.pin_hash = new_hash
    session.flush()  # while the window is still open: the guard checks for it
    activation.completed_at = finished
    activation.completed_terminal_id = terminal_id
    activation.previous_pin_hash = None
    session.flush()
    _give_back_attempt(session, factory_id=factory_id, terminal_id=terminal_id, reserved=now, now=finished)
    _audit(session, factory_id, None, operator.id, "operator.activated",
           new={"terminal_id": str(terminal_id), "kind": activation.kind})
    notify_permission_holders(
        session, factory_id=factory_id, permission_code=OPERATORS_MANAGE,
        type="OPERATOR_ACTIVATED", title="Operator account activated",
        message=f"Operator {operator.name} activated their account on terminal {terminal_name}.",
        now=finished,
    )
    name = operator.name
    session.commit()
    return ActivationResult(True, name)
