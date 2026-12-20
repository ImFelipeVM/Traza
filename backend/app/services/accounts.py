"""Registration of global administrative accounts.

Registration is open and does not verify the email address yet. A repeated email
gets exactly the same answer as a new one, so the endpoint cannot be used to find
out which emails already have an account.
"""

import re

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.identity import User
from app.services.authentication import hash_password

MAX_EMAIL_CHARS = 254
MAX_EMAIL_LOCAL_CHARS = 64
MAX_NAME_CHARS = 120
MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_CHARS = 1024

# The only constraints whose violation means "this email already has an account".
_EMAIL_UNIQUE_CONSTRAINTS = frozenset({"uq_users_email", "uq_users_email_normalized"})

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s.][^@\s]*\.[^@\s.]+$")


def normalize_email(email: str) -> str:
    """The stored form: trimmed and lower-case. The database enforces it with a unique index."""
    if not isinstance(email, str):
        raise ValueError("Email is required")
    value = email.strip().lower()
    local, _, _domain = value.partition("@")
    if (
        not value
        or len(value) > MAX_EMAIL_CHARS
        or len(local) > MAX_EMAIL_LOCAL_CHARS
        or _EMAIL_PATTERN.match(value) is None
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ValueError("A valid email address is required")
    return value


def normalize_display_name(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("Name is required")
    value = " ".join(name.split())
    if not value or len(value) > MAX_NAME_CHARS or any(not ch.isprintable() for ch in value):
        raise ValueError(f"Name must have between 1 and {MAX_NAME_CHARS} characters")
    return value


def validate_password(password: str, *, email: str) -> None:
    """At least 8 characters with an upper-case letter, a lower-case letter and a symbol; not the email."""
    if not isinstance(password, str):
        raise ValueError("Password is required")
    if len(password) < MIN_PASSWORD_CHARS or len(password) > MAX_PASSWORD_CHARS:
        raise ValueError(
            f"Password must have between {MIN_PASSWORD_CHARS} and {MAX_PASSWORD_CHARS} characters"
        )
    if password.strip().lower() == email.strip().lower():
        raise ValueError("Password must be different from the email")
    if not any(ch.isupper() for ch in password):
        raise ValueError("Password must contain an upper-case letter")
    if not any(ch.islower() for ch in password):
        raise ValueError("Password must contain a lower-case letter")
    if not any(not ch.isalnum() and not ch.isspace() for ch in password):
        raise ValueError("Password must contain a symbol")


def register_account(session: Session, *, email: str, display_name: str, password: str) -> bool:
    """Create an ACTIVE account. Returns False when the email already has one.

    The caller must answer both outcomes identically. The password is hashed before
    the database is consulted, so both paths cost the same.
    """
    normalized = normalize_email(email)
    name = normalize_display_name(display_name)
    validate_password(password, email=normalized)
    password_hash = hash_password(password)
    try:
        # The unique index on lower(btrim(email)) decides, so two concurrent
        # registrations of one email cannot both succeed.
        with session.begin_nested():
            session.add(
                User(email=normalized, display_name=name, password_hash=password_hash, status="ACTIVE")
            )
    except IntegrityError as error:
        diag = getattr(error.orig, "diag", None)
        if (
            getattr(error.orig, "sqlstate", None) == "23505"
            and getattr(diag, "constraint_name", None) in _EMAIL_UNIQUE_CONSTRAINTS
        ):
            return False
        # Any other failure (another unique key, a null, a check) is a real error.
        raise
    return True
