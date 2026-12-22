"""Operator sign-in: Argon2id PINs, progressive lockout, one session per Terminal.

Lock order, shared with the lifecycle services: throttle row, the Terminal's login
advisory lock, sessions, Operator, Terminal. Every lock length and clock reading
comes from PostgreSQL under the throttle row lock, so concurrent attempts are
counted once and in order.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.operator_codes import (
    candidate_code_indexes,
    normalize_code,
    unknown_code_fingerprint,
    unknown_code_tag,
)
from app.models.auth import OperatorSession
from app.models.identity import Factory
from app.models.operator_auth import OperatorAuthEvent, OperatorAuthThrottle, OperatorCode
from app.models.production import Operator, Terminal
from app.services.authentication import digest_session_token
from app.services.notifications import notify_permission_holders

OPERATORS_MANAGE = "operators.manage"
_PIN_PATTERN = re.compile(r"^[0-9]{4}$")
_HASHER = PasswordHasher(type=Type.ID)
_DUMMY_PIN_HASH = _HASHER.hash("0000")
LOCK_CAP_MINUTES = 24 * 60


def lock_minutes(consecutive_failures: int) -> int:
    """Minutes of lock after this many consecutive failures: 2, 5, 10, 20 ... capped at 24 h.

    1 -> 2 and then 5 * 2^(n-2), so 2 -> 5, 3 -> 10 ... 10 -> 1280 and from the 11th on 1440.
    """
    if consecutive_failures <= 0:
        return 0
    if consecutive_failures == 1:
        return 2
    if consecutive_failures >= 12:
        return LOCK_CAP_MINUTES
    return min(5 * 2 ** (consecutive_failures - 2), LOCK_CAP_MINUTES)


def describe_duration(minutes: int) -> str:
    if minutes % 60 == 0 and minutes >= 60:
        hours = minutes // 60
        return f"{hours} hour" + ("s" if hours != 1 else "")
    return f"{minutes} minutes"


@dataclass(frozen=True)
class OperatorAuthenticationResult:
    operator: Operator | None
    terminal: Terminal | None
    locked: bool
    newly_locked: bool = False
    # What T1 verified; T2 checks that nothing changed since.
    verified_pin_hash: str | None = None
    credential_hash: str | None = None
    operator_id: UUID | None = None
    terminal_id: UUID | None = None


@dataclass(frozen=True)
class OperatorPrincipal:
    factory_id: UUID
    operator_id: UUID
    terminal_id: UUID
    session: OperatorSession
    # Plain values captured at authentication: error handling must not touch the
    # ORM, and the contribution re-checks the credential the request presented.
    session_id: UUID
    terminal_credential_hash: str


def hash_operator_pin(pin: str) -> str:
    if not _PIN_PATTERN.fullmatch(pin):
        raise ValueError("Operator PIN must contain exactly four digits")
    return _HASHER.hash(pin)


def verify_operator_pin(pin: str, pin_hash: str) -> bool:
    if not _PIN_PATTERN.fullmatch(pin) or not pin_hash.startswith("$argon2id$"):
        return False
    try:
        return _HASHER.verify(pin_hash, pin)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def dummy_pin_verification(pin: str) -> None:
    """Spend the cost of one verification so every failing path takes alike."""
    verify_operator_pin(pin if _PIN_PATTERN.fullmatch(pin) else "0000", _DUMMY_PIN_HASH)


def issue_terminal_credential() -> tuple[str, str]:
    """Return the one-time raw terminal secret and its stored SHA-256 digest."""
    token = secrets.token_urlsafe(32)
    return token, digest_session_token(token)


def database_now(session: Session) -> datetime:
    return session.scalar(select(func.clock_timestamp()))


def operator_fingerprint(factory_id: UUID, operator_id: UUID) -> str:
    """Throttle key of a known Operator: made of identifiers only, never of the code."""
    return hashlib.sha256(f"{factory_id}:operator:{operator_id}".encode("utf-8")).hexdigest()


def load_throttle(
    session: Session, *, factory_id: UUID, operator_id: UUID | None, fingerprint: str, now: datetime
) -> OperatorAuthThrottle:
    """The throttle row, created if needed, locked until the transaction ends."""
    session.execute(
        pg_insert(OperatorAuthThrottle)
        .values(
            factory_id=factory_id,
            credential_fingerprint=fingerprint,
            operator_id=operator_id,
            recent_failed_at=[],
            updated_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=[
                OperatorAuthThrottle.factory_id,
                OperatorAuthThrottle.credential_fingerprint,
            ]
        )
    )
    row = session.scalar(
        select(OperatorAuthThrottle)
        .where(
            OperatorAuthThrottle.factory_id == factory_id,
            OperatorAuthThrottle.credential_fingerprint == fingerprint,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise RuntimeError("Could not acquire Operator authentication throttle")
    if operator_id is not None:
        row.operator_id = operator_id
    return row


def clear_operator_throttle(session: Session, *, factory_id: UUID, operator_id: UUID) -> None:
    """Forget failures and any lock of one Operator (reset, manual unblock)."""
    row = load_throttle(
        session, factory_id=factory_id, operator_id=operator_id,
        fingerprint=operator_fingerprint(factory_id, operator_id), now=database_now(session),
    )
    row.consecutive_failures = 0
    row.recent_failed_at = []
    row.locked_until = None
    row.updated_at = database_now(session)


def record_bucket_event(
    session: Session, *, factory_id: UUID, terminal_id: UUID, kind: str, now: datetime,
    code_tag: int | None = None,
) -> None:
    table = OperatorAuthEvent.__table__
    statement = pg_insert(table).values(
        id=uuid4(), factory_id=factory_id, terminal_id=terminal_id, kind=kind,
        occurred_at=now, last_attempt_at=now, attempt_count=1,
        bucket_hour=now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0),
        code_tag=code_tag,
    ).on_conflict_do_update(
        index_elements=[table.c.factory_id, table.c.terminal_id, table.c.kind, table.c.bucket_hour],
        index_where=text("bucket_hour IS NOT NULL"),
        set_={"attempt_count": table.c.attempt_count + 1, "last_attempt_at": now},
    )
    session.execute(statement)


def _operator_for_code(session: Session, factory_id: UUID, code: str) -> Operator | None:
    """The Operator whose current code this is. A retired code matches nobody."""
    digests = [digest for _key_id, digest in candidate_code_indexes(factory_id, code)]
    operator_id = session.scalar(
        select(OperatorCode.operator_id).where(
            OperatorCode.factory_id == factory_id,
            OperatorCode.code_index.in_(digests),
            OperatorCode.retired_at.is_(None),
        )
    )
    if operator_id is None:
        return None
    return session.scalar(
        select(Operator).where(Operator.id == operator_id, Operator.factory_id == factory_id)
    )


def _count_attempt_during_lock(
    session: Session, *, factory_id: UUID, operator: Operator | None, terminal: Terminal,
    code: str, now: datetime,
) -> None:
    """Attempts inside a lock neither count nor extend it; they only raise a counter."""
    if operator is None:
        record_bucket_event(
            session, factory_id=factory_id, terminal_id=terminal.id, kind="UNKNOWN_CODE",
            now=now, code_tag=unknown_code_tag(factory_id, code),
        )
        return
    lock_event = session.scalar(
        select(OperatorAuthEvent)
        .where(
            OperatorAuthEvent.factory_id == factory_id,
            OperatorAuthEvent.operator_id == operator.id,
            OperatorAuthEvent.kind == "LOCK_STARTED",
        )
        .order_by(OperatorAuthEvent.occurred_at.desc(), OperatorAuthEvent.id.desc())
        .limit(1)
        .with_for_update()
    )
    if lock_event is not None:
        lock_event.attempt_count = lock_event.attempt_count + 1
        lock_event.last_attempt_at = now


def _register_failure(
    session: Session, *, row: OperatorAuthThrottle, factory_id: UUID, operator: Operator | None,
    terminal: Terminal, code: str, now: datetime,
) -> bool:
    """Count one failure, lock progressively, leave the evidence and notify managers."""
    row.consecutive_failures = min(row.consecutive_failures + 1, 1000)
    minutes = lock_minutes(row.consecutive_failures)
    row.locked_until = now + timedelta(minutes=minutes)
    row.recent_failed_at = []
    row.updated_at = now
    if operator is None:
        record_bucket_event(
            session, factory_id=factory_id, terminal_id=terminal.id, kind="UNKNOWN_CODE",
            now=now, code_tag=unknown_code_tag(factory_id, code),
        )
        return True
    session.add(OperatorAuthEvent(
        id=uuid4(), factory_id=factory_id, operator_id=operator.id, terminal_id=terminal.id,
        kind="LOCK_STARTED", occurred_at=now, last_attempt_at=now, attempt_count=1,
        consecutive_failures=row.consecutive_failures, lock_seconds=minutes * 60,
    ))
    notify_permission_holders(
        session,
        factory_id=factory_id,
        permission_code=OPERATORS_MANAGE,
        type="OPERATOR_AUTH_LOCKOUT",
        title="Operator authentication temporarily locked",
        message=(
            f"Operator {operator.name} is locked for {describe_duration(minutes)} after an "
            f"incorrect PIN on terminal {terminal.name}."
        ),
        now=now,
    )
    return True


def authenticate_operator(
    session: Session,
    *,
    factory_id: UUID,
    operator_code: str,
    pin: str,
    terminal_credential: str,
    now: datetime | None = None,
) -> OperatorAuthenticationResult:
    """Authenticate an active, activated Operator through a same-Factory Terminal.

    The caller commits what this wrote (the counters and the lock) before answering the
    generic 401, whatever the failure. A pending account, a retired code, an unknown
    code and a wrong PIN are indistinguishable from outside.
    """
    if len(terminal_credential) != 43 or not terminal_credential.isascii():
        return OperatorAuthenticationResult(None, None, False)
    factory_status = session.scalar(select(Factory.status).where(Factory.id == factory_id))
    if factory_status != "ACTIVE":
        # Same cost and answer as a wrong PIN, but nothing is written or counted.
        dummy_pin_verification(pin)
        return OperatorAuthenticationResult(None, None, False)
    credential_hash = digest_session_token(terminal_credential)
    terminal = session.scalar(
        select(Terminal).where(
            Terminal.factory_id == factory_id,
            Terminal.credential_hash == credential_hash,
            Terminal.status == "ACTIVE",
            Terminal.revoked_at.is_(None),
        )
    )
    if terminal is None:
        dummy_pin_verification(pin)
        return OperatorAuthenticationResult(None, None, False)

    code = normalize_code(operator_code)
    operator = _operator_for_code(session, factory_id, code)
    if operator is not None and (operator.status != "ACTIVE" or operator.pin_hash is None):
        # A pending or inactive account has no PIN to guess: the attempt is counted like one
        # with an unknown code, so it neither locks the Operator nor warns anyone, and the
        # Operator's own counters stay clean for the day the account is activated.
        operator = None
    fingerprint = (
        operator_fingerprint(factory_id, operator.id)
        if operator is not None
        else unknown_code_fingerprint(factory_id, code)
    )
    row = load_throttle(
        session,
        factory_id=factory_id,
        operator_id=operator.id if operator is not None else None,
        fingerprint=fingerprint,
        now=now or database_now(session),
    )
    current_time = now or database_now(session)
    if row.locked_until is not None and row.locked_until > current_time:
        dummy_pin_verification(pin)
        _count_attempt_during_lock(
            session, factory_id=factory_id, operator=operator, terminal=terminal,
            code=code, now=current_time,
        )
        return OperatorAuthenticationResult(None, terminal, True)

    verified_hash = operator.pin_hash if operator is not None else None
    pin_valid = verify_operator_pin(pin, verified_hash or _DUMMY_PIN_HASH)
    if operator is not None and operator.status == "ACTIVE" and verified_hash and pin_valid:
        # T1 ends here: the PIN was right, so the counters are clean and that is committed
        # on its own. Opening the session is a second, separate transaction (T2).
        row.consecutive_failures = 0
        row.recent_failed_at = []
        row.locked_until = None
        row.updated_at = current_time
        result = OperatorAuthenticationResult(
            operator, terminal, False, verified_pin_hash=verified_hash,
            credential_hash=credential_hash, operator_id=operator.id, terminal_id=terminal.id,
        )
        session.commit()
        return result

    _register_failure(
        session, row=row, factory_id=factory_id, operator=operator, terminal=terminal,
        code=code, now=current_time,
    )
    return OperatorAuthenticationResult(None, terminal, True, True)


def open_operator_session(
    session: Session, *, factory_id: UUID, result: OperatorAuthenticationResult,
    now: datetime | None = None,
) -> tuple[OperatorSession, str] | None:
    """T2: lock, check again that nothing changed since the PIN was verified, sign in.

    Locks in the shared order: the Terminal's open sessions, the Operator, the Terminal.
    A change in between (deactivation, reset, rotation, a new PIN) is a plain refusal and
    counts against nobody. Raises IntegrityError on ``uq_operator_sessions_terminal_open``
    when another sign-in on the same Terminal wins the race: the caller retries once.
    """
    operator_id, terminal_id = result.operator_id, result.terminal_id
    # Locking the Terminal's open sessions does nothing when there are none, so two sign-ins
    # could both go on to insert. One lock per Terminal, taken before any row lock, makes them
    # take turns; the partial unique index stays as the last safety net. Never taken while the
    # code-ledger lock is held, and nobody waits for a row while holding this one for long.
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"operator-terminal-login:{terminal_id}"},
    )
    session.scalars(
        select(OperatorSession.id)
        .where(OperatorSession.terminal_id == terminal_id, OperatorSession.revoked_at.is_(None))
        .order_by(OperatorSession.id)
        .with_for_update()
    ).all()
    operator = session.scalar(
        select(Operator).where(Operator.id == operator_id)
        .with_for_update(read=True).execution_options(populate_existing=True)
    )
    terminal = session.scalar(
        select(Terminal).where(Terminal.id == terminal_id)
        .with_for_update(read=True).execution_options(populate_existing=True)
    )
    still_valid = (
        operator is not None
        and operator.factory_id == factory_id
        and operator.status == "ACTIVE"
        and operator.pin_hash is not None
        and operator.pin_hash == result.verified_pin_hash
        and terminal is not None
        and terminal.factory_id == factory_id
        and terminal.status == "ACTIVE"
        and terminal.revoked_at is None
        and terminal.credential_hash == result.credential_hash
        and session.scalar(select(Factory.status).where(Factory.id == factory_id)) == "ACTIVE"
    )
    if not still_valid:
        return None
    return issue_operator_session(
        session, factory_id=factory_id, operator_id=operator_id, terminal_id=terminal_id, now=now
    )


def revoke_terminal_sessions(
    session: Session, *, terminal_id: UUID, now: datetime | None = None
) -> None:
    session.execute(
        update(OperatorSession)
        .where(OperatorSession.terminal_id == terminal_id, OperatorSession.revoked_at.is_(None))
        .values(revoked_at=now or database_now(session))
    )


def issue_operator_session(
    session: Session,
    *,
    factory_id: UUID,
    operator_id: UUID,
    terminal_id: UUID,
    now: datetime | None = None,
) -> tuple[OperatorSession, str]:
    """Open the Terminal's session; whoever was signed in there is signed out first."""
    current_time = now or datetime.now(timezone.utc)
    factory = session.get(Factory, factory_id)
    if factory is None:
        raise LookupError("Factory not found")
    revoke_terminal_sessions(session, terminal_id=terminal_id, now=current_time)
    token = secrets.token_urlsafe(32)
    record = OperatorSession(
        factory_id=factory_id,
        operator_id=operator_id,
        terminal_id=terminal_id,
        token_hash=digest_session_token(token),
        last_seen_at=current_time,
        expires_at=current_time + timedelta(seconds=factory.operator_session_idle_seconds),
    )
    session.add(record)
    session.flush()
    return record, token


def load_and_touch_operator_session(
    session: Session,
    *,
    token: str,
    terminal_credential: str,
    now: datetime | None = None,
) -> OperatorPrincipal | None:
    """Load a live session and keep its row locked until the request ends.

    Only a valid action renews the idle clock, and the one action available, a
    contribution, ends the session. Loading it, or a request that gets rejected,
    therefore never extends it.
    """
    current_time = now or datetime.now(timezone.utc)
    if (
        len(token) != 43
        or not token.isascii()
        or len(terminal_credential) != 43
        or not terminal_credential.isascii()
    ):
        return None
    record = session.scalar(
        select(OperatorSession)
        .where(
            OperatorSession.token_hash == digest_session_token(token),
            OperatorSession.revoked_at.is_(None),
            OperatorSession.expires_at > current_time,
        )
        .with_for_update()
    )
    if record is None:
        return None
    if (
        record.operator.status != "ACTIVE"
        or record.operator.pin_hash is None
        or record.terminal.status != "ACTIVE"
        or record.terminal.revoked_at is not None
        or record.terminal.credential_hash != digest_session_token(terminal_credential)
        or record.factory.status != "ACTIVE"
        or record.factory.operator_session_epoch != record.factory_epoch
    ):
        return None
    return OperatorPrincipal(
        factory_id=record.factory_id,
        operator_id=record.operator_id,
        terminal_id=record.terminal_id,
        session=record,
        session_id=record.id,
        terminal_credential_hash=digest_session_token(terminal_credential),
    )


def expire_operator_session(
    session: Session, *, principal: OperatorPrincipal, now: datetime | None = None
) -> None:
    """End the Operator session: after its contribution was flushed, or at sign-out."""
    principal.session.revoked_at = now or datetime.now(timezone.utc)
    session.flush()
