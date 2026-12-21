"""Unit tests for Block 7C: migration 0008, the origin helper and request bodies."""

import importlib.util
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pydantic import ValidationError

from app.api.routes.invitations import InvitationCreate, RevokeBody
from app.db import postgresql_integrity as integrity
from app.db.audit_context import MEMBERSHIP_ORIGINS, set_membership_origin


class InvitationUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0008_invitations.py"
        spec = importlib.util.spec_from_file_location("m0008", path)
        self.revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.revision)

    def test_chain_and_no_destructive_statements(self) -> None:
        self.assertEqual((self.revision.revision, self.revision.down_revision),
                         ("0008_invitations", "0007_hardening"))
        for statement in self.revision.SCHEMA_DDL:
            for word in ("DROP TABLE", "DELETE FROM", "UPDATE ", "TRUNCATE"):
                self.assertNotIn(word, statement)
        with self.assertRaises(RuntimeError):
            self.revision.downgrade()

    def test_the_migration_installs_exactly_what_the_models_register(self) -> None:
        def normal(sql: str) -> str:
            return " ".join(sql.replace("%%", "%").split())

        registered = {normal(sql) for sql in integrity._FUNCTIONS + integrity._TRIGGERS}
        for statement in self.revision.FUNCTION_DDL + tuple(
            s for s in self.revision.TRIGGER_DDL if "traza_000_factory_active" not in s
        ):
            self.assertIn(normal(statement), registered)
        self.assertIn("traza_membership_origin BEFORE INSERT ON memberships", " ".join(self.revision.TRIGGER_DDL))

    def test_the_trigger_trusts_only_two_server_origins(self) -> None:
        function = " ".join(self.revision.FUNCTION_DDL)
        self.assertEqual(MEMBERSHIP_ORIGINS, ("factory_creation", "invitation"))
        for origin in MEMBERSHIP_ORIGINS:
            self.assertIn(f"origin = '{origin}'", function)
        self.assertNotIn("test_fixture", function)
        self.assertNotIn("test_fixture", " ".join(map(str, integrity._FUNCTIONS)))

    def test_the_origin_helper_rejects_anything_else_without_touching_the_database(self) -> None:
        session = MagicMock()
        for bad in ("test_fixture", "", "Invitation", None, "invitation'--"):
            with self.assertRaises(ValueError):
                set_membership_origin(session, bad)
        session.execute.assert_not_called()
        set_membership_origin(session, "invitation")
        self.assertEqual(session.execute.call_count, 1)

    def test_request_bodies_refuse_unknown_fields(self) -> None:
        good = {"email": "a@example.com", "role_id": "00000000-0000-0000-0000-000000000001"}
        InvitationCreate(**good)
        with self.assertRaises(ValidationError):
            InvitationCreate(**good, membership_origin="invitation")
        with self.assertRaises(ValidationError):
            RevokeBody(reason="x", status="ACCEPTED")
        with self.assertRaises(ValidationError):
            RevokeBody(reason="")


if __name__ == "__main__":
    unittest.main()
