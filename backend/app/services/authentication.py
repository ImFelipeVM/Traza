"""Opaque bearer sessions and password verification for administrative users."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.auth import AuthSession
from app.models.identity import User

SESSION_IDLE_DAYS = 15
SESSION_TOKEN_LENGTH = 43
_SCRYPT_N = 1 << 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_MAX_PASSWORD_CHARS = 1024


def hash_password(password: str) -> str:
    if not password or len(password) > _MAX_PASSWORD_CHARS:
        raise ValueError("Password length must be between 1 and 1024 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N,
        _SCRYPT_R,
        _SCRYPT_P,
        base64.urlsafe_b64encode(salt).decode("ascii").rstrip("="),
        base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="),
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_text, digest_text = encoded.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_text + "=" * (-len(salt_text) % 4))
        expected = base64.urlsafe_b64decode(digest_text + "=" * (-len(digest_text) % 4))
        if (
            int(n) != _SCRYPT_N
            or int(r) != _SCRYPT_R
            or int(p) != _SCRYPT_P
            or len(salt) != 16
            or len(expected) != 32
            or not password
            or len(password) > _MAX_PASSWORD_CHARS
        ):
            return False
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
    except (ValueError, TypeError, MemoryError, OverflowError):
        return False
    return hmac.compare_digest(actual, expected)


# Equalize the expensive path for an unknown account without keeping a user password.
_DUMMY_PASSWORD_HASH = hash_password("traza-invalid-login-sentinel")


def authenticate_user(session: Session, *, email: str, password: str) -> User | None:
    # Accounts are unique ignoring case (uq_users_email_normalized), so the lookup is too.
    if "\x00" in email or "\x00" in password:
        verify_password("x", _DUMMY_PASSWORD_HASH)  # PostgreSQL cannot store NUL characters
        return None
    user = session.scalar(
        select(User).where(func.lower(func.btrim(User.email)) == email.strip().lower())
    )
    candidate = user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    valid = verify_password(password, candidate)
    if user is None or not valid or user.status != "ACTIVE":
        return None
    return user


def digest_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_session(
    session: Session, *, user_id: UUID, now: datetime | None = None
) -> tuple[AuthSession, str]:
    current_time = now or datetime.now(timezone.utc)
    token = secrets.token_urlsafe(32)
    record = AuthSession(
        user_id=user_id,
        token_hash=digest_session_token(token),
        last_seen_at=current_time,
        expires_at=current_time + timedelta(days=SESSION_IDLE_DAYS),
    )
    session.add(record)
    session.flush()
    return record, token


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    user_id: UUID
    session: AuthSession


def load_and_touch_session(
    session: Session, *, token: str, now: datetime | None = None
) -> AuthenticatedPrincipal | None:
    if len(token) != SESSION_TOKEN_LENGTH or not token.isascii():
        return None
    current_time = now or datetime.now(timezone.utc)
    record = session.scalar(
        select(AuthSession)
        .where(
            AuthSession.token_hash == digest_session_token(token),
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > current_time,
        )
        .with_for_update()
    )
    if record is None or record.user.status != "ACTIVE":
        return None
    record.last_seen_at = current_time
    record.expires_at = current_time + timedelta(days=SESSION_IDLE_DAYS)
    session.flush()
    return AuthenticatedPrincipal(user_id=record.user_id, session=record)


def revoke_session(
    session: Session, *, session_id: UUID, now: datetime | None = None
) -> None:
    session.execute(
        update(AuthSession)
        .where(AuthSession.id == session_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now or datetime.now(timezone.utc))
    )


def revoke_all_sessions(
    session: Session, *, user_id: UUID, now: datetime | None = None
) -> int:
    result = session.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now or datetime.now(timezone.utc))
    )
    return int(result.rowcount or 0)
