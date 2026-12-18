import unittest
import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from app.services.authentication import (
    SESSION_IDLE_DAYS,
    digest_session_token,
    hash_password,
    load_and_touch_session,
    verify_password,
)


class AuthenticationPrimitiveTests(unittest.TestCase):
    def test_password_hash_is_salted_and_verifiable(self) -> None:
        first = hash_password("long-test-password")
        second = hash_password("long-test-password")
        self.assertNotEqual(first, second)
        self.assertTrue(verify_password("long-test-password", first))
        self.assertFalse(verify_password("wrong-password", first))
        self.assertTrue(first.startswith("scrypt$"))

    def test_session_token_storage_uses_one_way_digest(self) -> None:
        token = "opaque-random-session-token"
        digest = digest_session_token(token)
        self.assertNotEqual(token, digest)
        self.assertEqual(len(digest), 64)

    def test_scrypt_parameters_are_bounded_before_hashing(self) -> None:
        salt = base64.urlsafe_b64encode(b"s" * 16).decode().rstrip("=")
        digest = base64.urlsafe_b64encode(b"d" * 32).decode().rstrip("=")
        encoded = f"scrypt$1073741824$8$1${salt}${digest}"
        with patch("app.services.authentication.hashlib.scrypt") as scrypt:
            self.assertFalse(verify_password("password", encoded))
            scrypt.assert_not_called()

    def test_authenticated_session_refreshes_idle_expiry(self) -> None:
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        record = SimpleNamespace(
            id=uuid4(), user_id=uuid4(), user=SimpleNamespace(status="ACTIVE"),
            revoked_at=None, last_seen_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=1),
        )
        session = Mock()
        session.scalar.return_value = record

        principal = load_and_touch_session(session, token="x" * 43, now=now)

        self.assertIsNotNone(principal)
        self.assertEqual(principal.user_id, record.user_id)
        self.assertEqual(record.last_seen_at, now)
        self.assertEqual(record.expires_at, now + timedelta(days=SESSION_IDLE_DAYS))
        session.flush.assert_called_once()

    def test_invalid_session_token_shape_is_rejected_before_database_access(self) -> None:
        session = Mock()
        self.assertIsNone(load_and_touch_session(session, token="bad"))
        session.scalar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
