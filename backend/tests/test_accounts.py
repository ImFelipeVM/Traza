"""Unit tests for account registration rules and the sign-in guard (no database)."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy.exc import IntegrityError

from app.services import accounts
from app.services.accounts import (
    normalize_display_name,
    normalize_email,
    register_account,
    validate_password,
)


class EmailTests(unittest.TestCase):
    def test_email_is_trimmed_and_lower_cased(self) -> None:
        self.assertEqual(normalize_email("  Ana.Perez@Example.COM \n"), "ana.perez@example.com")

    def test_invalid_emails_are_rejected(self) -> None:
        for bad in (
            "", "   ", "no-at-sign", "two@@example.com", "a@b", "a b@example.com", "a@exa mple.com",
            "@example.com", "a@.com", "a@example.", "a@example..", "x" * 65 + "@example.com",
            "a@" + "d" * 250 + ".com", "a\x00@example.com", "a\n@example.com",
        ):
            with self.subTest(email=bad), self.assertRaises(ValueError):
                normalize_email(bad)

    def test_non_text_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            normalize_email(None)  # type: ignore[arg-type]


class DisplayNameTests(unittest.TestCase):
    def test_name_is_trimmed_and_inner_spaces_collapse(self) -> None:
        self.assertEqual(normalize_display_name("  Ana   María  Pérez "), "Ana María Pérez")

    def test_blank_long_or_control_names_are_rejected(self) -> None:
        for bad in ("", "   ", "x" * 121, "Ana\x00", "Ana\x07"):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                normalize_display_name(bad)
        self.assertEqual(len(normalize_display_name("x" * 120)), 120)


class PasswordTests(unittest.TestCase):
    EMAIL = "ana@example.com"

    def test_a_password_with_every_required_class_is_accepted(self) -> None:
        validate_password("Abcdefg!", email=self.EMAIL)
        validate_password("pässWord" + "€", email=self.EMAIL)
        validate_password("A" + "b" * 1021 + "!!", email=self.EMAIL)  # 1024 characters

    def test_each_rule_is_enforced_on_its_own(self) -> None:
        cases = {
            "Ab1!": "between 8",                 # too short
            "abcdefg!": "upper-case",
            "ABCDEFG!": "lower-case",
            "Abcdefgh": "symbol",
            "Abcdef gh": "symbol",               # whitespace is not a symbol
            "A" + "b" * 1023 + "!": "between 8",  # 1025 characters
        }
        for password, expected in cases.items():
            with self.subTest(password=password[:12]), self.assertRaisesRegex(ValueError, expected):
                validate_password(password, email=self.EMAIL)

    def test_password_cannot_be_the_email(self) -> None:
        with self.assertRaisesRegex(ValueError, "different from the email"):
            validate_password("Ana@Example.com", email="ana@example.com")
        with self.assertRaisesRegex(ValueError, "different from the email"):
            validate_password("  ana@example.com ", email="Ana@example.com")

    def test_errors_never_echo_the_password(self) -> None:
        secret = "weakpassword"
        with self.assertRaises(ValueError) as caught:
            validate_password(secret, email=self.EMAIL)
        self.assertNotIn(secret, str(caught.exception))


class RegisterAccountTests(unittest.TestCase):
    def make_session(self, *, duplicate: bool, constraint: str = "uq_users_email_normalized"):
        session = MagicMock()
        nested = MagicMock()
        nested.__enter__.return_value = nested
        nested.__exit__.return_value = False
        session.begin_nested.return_value = nested
        if duplicate:
            orig = SimpleNamespace(
                sqlstate="23505", diag=SimpleNamespace(constraint_name=constraint)
            )
            nested.__exit__.side_effect = IntegrityError("insert", {}, orig)
        return session

    def test_validation_runs_before_anything_is_hashed_or_stored(self) -> None:
        session = self.make_session(duplicate=False)
        with patch.object(accounts, "hash_password") as hasher:
            with self.assertRaises(ValueError):
                register_account(session, email="bad", display_name="Ana", password="Abcdefg!")
            with self.assertRaises(ValueError):
                register_account(session, email="a@b.co", display_name="Ana", password="weak")
        hasher.assert_not_called()
        session.add.assert_not_called()

    def test_new_and_duplicate_accounts_cost_the_same_hash(self) -> None:
        for duplicate in (False, True):
            session = self.make_session(duplicate=duplicate)
            with patch.object(accounts, "hash_password", return_value="h") as hasher:
                created = register_account(
                    session, email=" A@B.co ", display_name="Ana", password="Abcdefg!"
                )
            self.assertEqual(created, not duplicate)
            hasher.assert_called_once_with("Abcdefg!")
            self.assertEqual(session.add.call_args.args[0].email, "a@b.co")

    def test_both_email_constraints_mean_a_duplicate(self) -> None:
        for constraint in ("uq_users_email", "uq_users_email_normalized"):
            session = self.make_session(duplicate=True, constraint=constraint)
            with patch.object(accounts, "hash_password", return_value="h"):
                self.assertFalse(register_account(
                    session, email="a@b.co", display_name="Ana", password="Abcdefg!"))

    def test_a_unique_violation_on_another_constraint_is_a_real_error(self) -> None:
        for constraint in ("users_pkey", "uq_something_else", None):
            session = self.make_session(duplicate=True, constraint=constraint)
            with self.subTest(constraint=constraint), \
                    patch.object(accounts, "hash_password", return_value="h"), \
                    self.assertRaises(IntegrityError):
                register_account(session, email="a@b.co", display_name="Ana", password="Abcdefg!")

    def test_other_integrity_errors_are_not_swallowed(self) -> None:
        session = self.make_session(duplicate=False)
        session.begin_nested.return_value.__exit__.side_effect = IntegrityError(
            "insert", {}, SimpleNamespace(sqlstate="23502")
        )
        with patch.object(accounts, "hash_password", return_value="h"), self.assertRaises(IntegrityError):
            register_account(session, email="a@b.co", display_name="Ana", password="Abcdefg!")



class SignInGuardTests(unittest.TestCase):
    def test_nul_characters_never_reach_the_database(self) -> None:
        from app.services.authentication import authenticate_user

        session = MagicMock()
        for email, password in (("a\x00@x.co", "pw"), ("a@x.co", "p\x00w")):
            self.assertIsNone(authenticate_user(session, email=email, password=password))
        session.scalar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
