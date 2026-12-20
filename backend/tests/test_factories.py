"""Unit tests for Factory creation rules and migration 0006 (no database)."""

import importlib.util
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from app.services import factories

VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def load_revision(filename: str):
    spec = importlib.util.spec_from_file_location(filename[:-3], VERSIONS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FactoryInputTests(unittest.TestCase):
    def test_names_are_trimmed_and_collapsed(self) -> None:
        self.assertEqual(factories.normalize_factory_name("  Jeans \t  del   Sur "), "Jeans del Sur")
        self.assertEqual(len(factories.normalize_factory_name("x" * 120)), 120)

    def test_blank_long_or_invisible_names_are_refused(self) -> None:
        for name in ("", "   ", "\t\n", "x" * 121, "a\x00b", "a\u200bb", "\ud800"):
            with self.subTest(name=repr(name[:10])), self.assertRaises(ValueError):
                factories.normalize_factory_name(name)

    def test_new_factories_start_with_the_first_complete_calendar_fortnight(self) -> None:
        cases = (
            ("2026-12-01", "2026-12-01"), ("2026-12-02", "2026-12-16"), ("2026-12-15", "2026-12-16"),
            ("2026-12-16", "2026-12-16"), ("2026-12-17", "2027-01-01"), ("2026-12-31", "2027-01-01"),
            ("2028-02-29", "2028-03-01"),
        )
        for created, first in cases:
            with self.subTest(created=created):
                instant = datetime.fromisoformat(created + "T12:00:00+00:00")
                self.assertEqual(
                    factories.default_cadence(ZoneInfo("UTC"), instant),
                    {"unit": "SEMI_MONTH", "anchor_date": first},
                )

    def test_idempotency_keys_are_bounded_visible_ascii(self) -> None:
        self.assertEqual(factories._check_key("a" * 200), "a" * 200)
        for key in ("", "a" * 201, "a b", "ñ", "a\x00", "a\n"):
            with self.subTest(key=repr(key[:10])), self.assertRaises(ValueError):
                factories._check_key(key)

    def test_the_creation_day_is_the_local_one(self) -> None:
        # 03:00 UTC on the 2nd is still the 1st in Bogota.
        instant = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
        for zone, first in (("America/Bogota", "2026-12-01"), ("UTC", "2026-12-16")):
            with self.subTest(zone=zone):
                self.assertEqual(
                    factories.default_cadence(ZoneInfo(zone), instant)["anchor_date"], first
                )

    def test_invalid_input_never_reaches_the_database(self) -> None:
        session = MagicMock()
        good = {"user_id": None, "idempotency_key": "k", "name": "n", "timezone_name": "UTC"}
        for field, value in (("idempotency_key", ""), ("name", " "), ("timezone_name", "Nowhere")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                factories.create_factory(session, **{**good, field: value})
        self.assertEqual(session.mock_calls, [])


class FactoryCreationMigrationTests(unittest.TestCase):
    """0006 only adds the idempotency table."""

    def setUp(self) -> None:
        self.revision = load_revision("0006_factory_creation.py")

    def test_revision_is_chained_after_accounts(self) -> None:
        self.assertEqual(
            (self.revision.revision, self.revision.down_revision),
            ("0006_factory_creation", "0005_accounts"),
        )

    def test_it_creates_one_table_and_touches_nothing_else(self) -> None:
        self.assertEqual(len(self.revision.SCHEMA_DDL), 1)
        statement = self.revision.SCHEMA_DDL[0].strip()
        self.assertTrue(statement.startswith("CREATE TABLE factory_creation_requests"))
        for word in ("DROP", "ALTER", "TRUNCATE", "DELETE FROM", "UPDATE "):
            self.assertNotIn(word, statement)

    def test_upgrade_refuses_a_database_without_the_earlier_tables(self) -> None:
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        with patch.object(self.revision, "op") as op, patch.object(self.revision, "sa") as sa:
            op.get_bind.return_value = bind
            sa.inspect.return_value.get_table_names.return_value = ["users"]
            with self.assertRaisesRegex(RuntimeError, "factories"):
                self.revision.upgrade()
        bind.exec_driver_sql.assert_not_called()

    def test_downgrade_is_refused(self) -> None:
        with self.assertRaises(RuntimeError):
            self.revision.downgrade()


if __name__ == "__main__":
    unittest.main()
