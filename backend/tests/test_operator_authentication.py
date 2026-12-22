import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from app.api.dependencies import get_operator_principal
from app.api.routes.operator_production import _keep_session_for_retry

from app.services.operator_authentication import (
    _DUMMY_PIN_HASH,
    describe_duration,
    lock_minutes,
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

    def test_progressive_lock_scale_is_the_approved_one(self) -> None:
        expected = {0: 0, 1: 2, 2: 5, 3: 10, 4: 20, 5: 40, 6: 80, 7: 160, 8: 320, 9: 640,
                    10: 1280, 11: 1440, 12: 1440, 50: 1440, 10_000: 1440}
        for failures, minutes in expected.items():
            with self.subTest(failures=failures):
                self.assertEqual(lock_minutes(failures), minutes)
        self.assertEqual(describe_duration(1440), "24 hours")
        self.assertEqual(describe_duration(40), "40 minutes")

    def test_locked_operator_code_still_runs_dummy_pin_verification(self) -> None:
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        factory_id = uuid4()
        operator = SimpleNamespace(
            id=uuid4(), status="ACTIVE", operator_code="0123", pin_hash="stored-hash"
        )
        terminal_credential = "t" * 43
        terminal = SimpleNamespace(
            id=uuid4(),
            status="ACTIVE",
            revoked_at=None,
            credential_hash=digest_session_token(terminal_credential),
        )
        throttle = SimpleNamespace(
            locked_until=now + timedelta(minutes=1), operator_id=operator.id
        )
        database = Mock()
        database.scalar.side_effect = ["ACTIVE", terminal]

        with patch("app.services.operator_authentication.verify_operator_pin") as verify, patch(
            "app.services.operator_authentication._operator_for_code", return_value=operator
        ), patch(
            "app.services.operator_authentication.load_throttle", return_value=throttle
        ), patch("app.services.operator_authentication._count_attempt_during_lock") as counted:
            result = authenticate_operator(
                database,
                factory_id=factory_id,
                operator_code="0123",
                pin="1234",
                terminal_credential=terminal_credential,
                now=now,
            )

        self.assertTrue(result.locked)
        self.assertFalse(result.newly_locked)
        self.assertIsNone(result.operator)
        verify.assert_called_once_with("1234", _DUMMY_PIN_HASH)
        counted.assert_called_once()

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

    def test_failed_contribution_rolls_back_and_does_not_renew_the_session(self) -> None:
        principal = SimpleNamespace(session_id="session-id")
        database = Mock()
        _keep_session_for_retry(database, principal)

        database.rollback.assert_called_once_with()
        database.commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
