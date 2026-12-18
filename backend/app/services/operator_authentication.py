"""Argon2id Operator PIN verification and PostgreSQL-backed lockout tracking."""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.identity import Factory, Membership, Role, User
from app.models.auth import OperatorSession
from app.models.notifications import Notification
from app.models.operator_auth import OperatorAuthThrottle
from app.models.production import Operator, Terminal
from app.services.authentication import digest_session_token

_PIN_PATTERN = re.compile(r"^[0-9]{4}$")
_WINDOW = timedelta(minutes=2)
_LOCKOUT = timedelta(minutes=30)
_HASHER = PasswordHasher(type=Type.ID)
_DUMMY_PIN_HASH = _HASHER.hash("0000")


@dataclass(frozen=True)
class OperatorAuthenticationResult:
    operator: Operator | None
    terminal: Terminal | None
    locked: bool
    newly_locked: bool = False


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


def issue_terminal_credential() -> tuple[str, str]:
    """Return the one-time raw terminal secret and its stored SHA-256 digest."""
    token = secrets.token_urlsafe(32)
    return token, digest_session_token(token)


def _fingerprint(factory_id: UUID, operator_code: str, operator_id: UUID | None) -> str:
    identity = f"operator:{operator_id}" if operator_id else f"code:{operator_code.strip()}"
    return hashlib.sha256(f"{factory_id}:{identity}".encode("utf-8")).hexdigest()


def _load_or_create_throttle(
    session: Session,
    *,
    factory_id: UUID,
    operator_id: UUID | None,
    fingerprint: str,
    now: datetime,
) -> OperatorAuthThrottle:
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
    )
    if row is None:
        raise RuntimeError("Could not acquire Operator authentication throttle")
    if operator_id is not None:
        row.operator_id = operator_id
    return row


def _notify_factory_owners(
    session: Session, *, factory_id: UUID, operator_code: str, now: datetime
) -> None:
    owner_ids = session.scalars(
        select(Membership.user_id)
        .join(
            Role,
            and_(Role.id == Membership.role_id, Role.factory_id == Membership.factory_id),
        )
        .join(User, User.id == Membership.user_id)
        .where(
            Membership.factory_id == factory_id,
            Membership.status == "ACTIVE",
            User.status == "ACTIVE",
            Role.system_key == "OWNER",
        )
    ).all()
    session.add_all(
        Notification(
            factory_id=factory_id,
            recipient_user_id=user_id,
            type="OPERATOR_AUTH_LOCKOUT",
            title="Operator authentication temporarily locked",
            message=(
                f"Repeated invalid PIN attempts placed Operator {operator_code} "
                "in a 30-minute lockout."
            ),
            created_at=now,
        )
        for user_id in set(owner_ids)
    )


def _record_failed_attempt(
    row: OperatorAuthThrottle, *, now: datetime
) -> bool:
    if row.locked_until is not None and row.locked_until > now:
        return False
    recent = [attempt for attempt in row.recent_failed_at if now - attempt < _WINDOW]
    recent.append(now)
    row.recent_failed_at = recent
    row.locked_until = None
    row.updated_at = now
    if len(recent) >= 5:
        row.locked_until = now + _LOCKOUT
        return True
    return False


def authenticate_operator(
    session: Session,
    *,
    factory_id: UUID,
    operator_code: str,
    pin: str,
    terminal_credential: str,
    now: datetime | None = None,
) -> OperatorAuthenticationResult:
    """Authenticate an active Operator through a same-Factory Terminal.

    The caller must commit failed attempts before returning a generic 401 so the
    counter/lockout and owner notification survive failed authentication.
    """
    current_time = now or datetime.now(timezone.utc)
    if len(terminal_credential) != 43 or not terminal_credential.isascii():
        return OperatorAuthenticationResult(None, None, False)
    factory_status = session.scalar(select(Factory.status).where(Factory.id == factory_id))
    if factory_status != "ACTIVE":
        # Same cost and answer as a wrong PIN, but nothing is written or counted.
        verify_operator_pin(pin if _PIN_PATTERN.fullmatch(pin) else "0000", _DUMMY_PIN_HASH)
        return OperatorAuthenticationResult(None, None, False)
    terminal = session.scalar(
        select(Terminal).where(
            Terminal.factory_id == factory_id,
            Terminal.credential_hash == digest_session_token(terminal_credential),
            Terminal.status == "ACTIVE",
            Terminal.revoked_at.is_(None),
        )
    )
    if terminal is None:
        return OperatorAuthenticationResult(None, None, False)

    normalized_code = operator_code.strip()
    operator = session.scalar(
        select(Operator).where(
            Operator.factory_id == factory_id,
            Operator.operator_code == normalized_code,
        )
    )
    fingerprint = _fingerprint(
        factory_id, normalized_code, operator.id if operator is not None else None
    )
    throttle = _load_or_create_throttle(
        session,
        factory_id=factory_id,
        operator_id=operator.id if operator is not None else None,
        fingerprint=fingerprint,
        now=current_time,
    )
    if throttle.locked_until is not None and throttle.locked_until > current_time:
        # Keep the locked and unlocked paths close in cost so a valid terminal
        # cannot use timing to distinguish a locked Operator code.
        dummy_pin = pin if _PIN_PATTERN.fullmatch(pin) else "0000"
        verify_operator_pin(dummy_pin, _DUMMY_PIN_HASH)
        return OperatorAuthenticationResult(None, terminal, True)

    pin_hash = operator.pin_hash if operator is not None else _DUMMY_PIN_HASH
    pin_valid = verify_operator_pin(pin, pin_hash)
    if operator is not None and operator.status == "ACTIVE" and pin_valid:
        throttle.recent_failed_at = []
        throttle.locked_until = None
        throttle.updated_at = current_time
        return OperatorAuthenticationResult(operator, terminal, False)

    newly_locked = _record_failed_attempt(throttle, now=current_time)
    if newly_locked and operator is not None:
        _notify_factory_owners(
            session,
            factory_id=factory_id,
            operator_code=normalized_code,
            now=current_time,
        )
    return OperatorAuthenticationResult(None, terminal, newly_locked, newly_locked)


def issue_operator_session(
    session: Session,
    *,
    factory_id: UUID,
    operator_id: UUID,
    terminal_id: UUID,
    now: datetime | None = None,
) -> tuple[OperatorSession, str]:
    current_time = now or datetime.now(timezone.utc)
    factory = session.get(Factory, factory_id)
    if factory is None:
        raise LookupError("Factory not found")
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
        or record.terminal.status != "ACTIVE"
        or record.terminal.revoked_at is not None
        or record.terminal.credential_hash != digest_session_token(terminal_credential)
        or record.factory.status != "ACTIVE"
    ):
        return None
    record.last_seen_at = current_time
    record.expires_at = current_time + timedelta(
        seconds=record.factory.operator_session_idle_seconds
    )
    session.flush()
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
    """Consume the Operator session only after its contribution was flushed."""
    principal.session.revoked_at = now or datetime.now(timezone.utc)
    session.flush()


def refresh_operator_session_after_failed_contribution(
    session: Session, *, session_id: UUID, now: datetime | None = None
) -> bool:
    """Persist activity after rolling back a failed contribution transaction."""
    current_time = now or datetime.now(timezone.utc)
    record = session.scalar(
        select(OperatorSession)
        .where(OperatorSession.id == session_id, OperatorSession.revoked_at.is_(None))
        .with_for_update()
    )
    if record is None:
        return False
    if (
        record.operator.status != "ACTIVE"
        or record.terminal.status != "ACTIVE"
        or record.terminal.revoked_at is not None
        or record.factory.status != "ACTIVE"
    ):
        return False
    record.last_seen_at = current_time
    record.expires_at = current_time + timedelta(
        seconds=record.factory.operator_session_idle_seconds
    )
    session.flush()
    return True
