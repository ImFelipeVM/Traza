import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from app.api.dependencies import get_operator_principal
from app.api.routes.operator_production import _keep_session_for_retry

from app.services.operator_authentication import (
    _record_failed_attempt,
    _DUMMY_PIN_HASH,
    authenticate_operator,
    hash_operator_pin,
    issue_terminal_credential,
    verify_operator_pin,
)
from app.services.authentication import digest_session_token


class OperatorAuthenticationTests(unittest.TestCase):
    def test_pin_hash_is_argon2id_and_never_plaintext(self) -> None:
        encoded = hash_operator_pin("4321")
        self.assertTrue(encoded.startswith("$argon2id$"))
        self.assertNotIn("4321", encoded)
        self.assertTrue(verify_operator_pin("4321", encoded))
        self.assertFalse(verify_operator_pin("0000", encoded))
        with self.assertRaises(ValueError):
            hash_operator_pin("12345")

    def test_terminal_credential_is_one_time_and_separate_from_pin(self) -> None:
        token, digest = issue_terminal_credential()
        self.assertEqual(len(token), 43)
        self.assertEqual(len(digest), 64)
        self.assertNotEqual(token, digest)

    def test_fifth_failed_pin_attempt_locks_for_thirty_minutes(self) -> None:
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        row = SimpleNamespace(
            recent_failed_at=[],
            locked_until=None,
            updated_at=now,
        )
        for _ in range(4):
            self.assertFalse(_record_failed_attempt(row, now=now))
        self.assertTrue(_record_failed_attempt(row, now=now))
        self.assertEqual(len(row.recent_failed_at), 5)
        self.assertEqual(row.locked_until, now + timedelta(minutes=30))
        self.assertFalse(_record_failed_attempt(row, now=now + timedelta(minutes=1)))
        self.assertEqual(len(row.recent_failed_at), 5)

    def test_expired_two_minute_window_starts_a_new_count(self) -> None:
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        row = SimpleNamespace(
            recent_failed_at=[now - timedelta(minutes=3)] * 4,
            locked_until=None,
            updated_at=now - timedelta(minutes=3),
        )
        self.assertFalse(_record_failed_attempt(row, now=now))
        self.assertEqual(row.recent_failed_at, [now])

    def test_locked_operator_code_still_runs_dummy_pin_verification(self) -> None:
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        factory_id = uuid4()
        operator = SimpleNamespace(
            id=uuid4(), status="ACTIVE", operator_code="0123", pin_hash="stored-hash"
        )
        terminal_credential = "t" * 43
        terminal = SimpleNamespace(
            status="ACTIVE",
            revoked_at=None,
            credential_hash=digest_session_token(terminal_credential),
        )
        throttle = SimpleNamespace(
            locked_until=now + timedelta(minutes=1), operator_id=operator.id
        )
        database = Mock()
        database.scalar.side_effect = ["ACTIVE", terminal, operator, throttle]

        with patch("app.services.operator_authentication.verify_operator_pin") as verify:
            result = authenticate_operator(
                database,
                factory_id=factory_id,
                operator_code=operator.operator_code,
                pin="1234",
                terminal_credential=terminal_credential,
                now=now,
            )

        self.assertTrue(result.locked)
        self.assertIsNone(result.operator)
        verify.assert_called_once_with("1234", _DUMMY_PIN_HASH)

    def test_inactive_factory_gets_the_generic_answer_without_touching_attempts(self) -> None:
        database = Mock()
        database.scalar.side_effect = ["INACTIVE"]
        with patch("app.services.operator_authentication.verify_operator_pin") as verify:
            result = authenticate_operator(
                database,
                factory_id=uuid4(),
                operator_code="0123",
                pin="1234",
                terminal_credential="t" * 43,
                now=datetime(2026, 12, 15, tzinfo=timezone.utc),
            )
        self.assertIsNone(result.operator)
        self.assertFalse(result.locked)
        self.assertFalse(result.newly_locked)
        verify.assert_called_once_with("1234", _DUMMY_PIN_HASH)
        database.add.assert_not_called()
        self.assertEqual(database.scalar.call_count, 1)

    def test_operator_dependency_keeps_session_transaction_open_for_single_use(self) -> None:
        credentials = SimpleNamespace(scheme="Bearer", credentials="o" * 43)
        principal = SimpleNamespace(operator_id="operator")
        database = Mock()
        with patch(
            "app.api.dependencies.load_and_touch_operator_session", return_value=principal
        ) as load_session:
            result = get_operator_principal(
                credentials=credentials,
                terminal_credential="t" * 43,
                db=database,
            )

        self.assertIs(result, principal)
        load_session.assert_called_once_with(
            database, token="o" * 43, terminal_credential="t" * 43
        )
        database.commit.assert_not_called()

    def test_failed_contribution_rolls_back_then_refreshes_retry_session(self) -> None:
        principal = SimpleNamespace(session_id="session-id")
        database = Mock()
        with patch(
            "app.api.routes.operator_production.refresh_operator_session_after_failed_contribution"
        ) as refresh:
            _keep_session_for_retry(database, principal)

        database.rollback.assert_called_once_with()
        refresh.assert_called_once_with(database, session_id="session-id")
        database.commit.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
