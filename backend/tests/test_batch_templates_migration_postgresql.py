"""Migration 0011 (production templates) against real PostgreSQL: ``traza_test``, temporary schemas only."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tests.test_operators_migration_postgresql import MigrationHarness

from app.models import Batch, BatchVariant, Factory, Membership, Role, User

CADENCE = {
    "timezone_name": "America/Bogota",
    "production_cut_cadence": {"unit": "WEEK", "interval": 1, "anchor_date": "2026-01-05"},
    "payment_cadence": {"unit": "WEEK", "interval": 2, "anchor_date": "2026-01-05"},
    "operator_session_idle_seconds": 300,
}
REVISION = "0011_batch_templates.py"
VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
GOOD = {"schema_version": 1, "product_name": "P", "customer_name": None, "variants": [], "operations": []}


class Migration0011Tests(MigrationHarness):
    """The schema starts at revision 0010 with some data in it."""

    def setUp(self) -> None:
        super().setUp()
        with self.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            self.load_revision("0009_operators_terminals.py").upgrade()
            self.load_revision("0010_production.py").upgrade()

    def world(self) -> dict:
        ids = {name: uuid4() for name in ("f1", "f2", "user", "role1", "role2")}
        with self.engine.begin() as connection:
            connection.execute(text("DROP TRIGGER IF EXISTS traza_membership_origin ON memberships"))
        with Session(self.engine) as session:
            session.add(User(id=ids["user"], email="a@example.test", display_name="A",
                             password_hash="x", status="ACTIVE"))
            session.add_all([Factory(id=ids["f1"], name="One", status="ACTIVE", **CADENCE),
                             Factory(id=ids["f2"], name="Two", status="ACTIVE", **CADENCE)])
            session.flush()
            session.add_all([Role(id=ids["role1"], factory_id=ids["f1"], name="R"),
                             Role(id=ids["role2"], factory_id=ids["f2"], name="R")])
            session.flush()
            session.add_all([
                Membership(user_id=ids["user"], factory_id=ids["f1"], role_id=ids["role1"], status="ACTIVE"),
                Membership(user_id=ids["user"], factory_id=ids["f2"], role_id=ids["role2"], status="ACTIVE")])
            session.flush()
            session.add(Batch(id=ids.setdefault("batch", uuid4()), factory_id=ids["f1"], batch_code="LOT-000001",
                              reference_code="R", product_name="P", customer_name="Cliente", total_quantity=10,
                              status="OPEN", created_by=ids["user"]))
            session.flush()
            session.add(BatchVariant(id=uuid4(), factory_id=ids["f1"], batch_id=ids["batch"], name="V",
                                     attributes={}, quantity=10))
            session.commit()
        return ids

    def template(self, factory, *, name="T", reference="R", configuration=GOOD) -> None:
        """A template row the way the schema before 0011 allowed it (raw SQL: the model has ``revision``)."""
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO batch_templates (id, factory_id, name, reference_code, default_configuration) "
                "VALUES (:i, :f, :n, :r, CAST(:c AS jsonb))"),
                {"i": uuid4(), "f": factory, "n": name, "r": reference, "c": json.dumps(configuration)})

    def migrate(self) -> None:
        with self.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            self.load_revision(REVISION).upgrade()

    def scalar(self, sql: str, **values):
        with self.engine.connect() as connection:
            return connection.execute(text(sql), values).scalar_one()

    def untouched(self) -> None:
        """Nothing of 0011 exists: the refused run changed nothing."""
        self.assertNotIn("revision", self.columns("batch_templates"))
        self.assertEqual(self.scalar(
            "SELECT is_nullable FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = 'batches' AND column_name = 'customer_name'", s=self.schema), "NO")
        self.assertEqual(self.scalar(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = :s AND indexname IN "
            "('uq_batch_templates_factory_name', 'ix_operation_variants_batch')", s=self.schema), 0)
        self.assertEqual(self.scalar(
            "SELECT count(*) FROM pg_trigger WHERE tgname IN ('traza_operation_limit', "
            "'traza_operation_variant_limit', 'traza_batch_template_identity')"), 0)

    # PL-11 ------------------------------------------------------------------------------------------

    def test_it_adds_every_object_and_keeps_the_data(self) -> None:
        ids = self.world()
        self.template(ids["f1"], name="Una")
        self.template(ids["f2"], name="Una", configuration={**GOOD, "product_name": "Q"})
        self.migrate()
        self.assertEqual(self.scalar("SELECT array_agg(revision) FROM batch_templates"), [1, 1])
        self.assertEqual(self.scalar(
            "SELECT column_default FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = 'batch_templates' AND column_name = 'revision'", s=self.schema), "1")
        self.assertEqual(self.scalar("SELECT count(*) FROM batch_templates"), 2)
        self.assertEqual(self.scalar("SELECT customer_name FROM batches"), "Cliente")
        self.assertEqual(self.scalar(
            "SELECT is_nullable FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = 'batches' AND column_name = 'customer_name'", s=self.schema), "YES")
        names = {row[0] for row in self.engine.connect().execute(text(
            "SELECT conname FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = :s"), {"s": self.schema})}
        for name in ("ck_batch_templates_revision", "ck_batch_templates_name", "ck_batch_templates_reference",
                     "ck_batch_templates_configuration", "ck_batch_templates_size", "ck_batches_customer_name"):
            self.assertIn(name, names)
        self.assertEqual(self.scalar(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = :s AND indexname IN "
            "('uq_batch_templates_factory_name', 'ix_operation_variants_batch')", s=self.schema), 2)
        self.assertEqual(self.scalar(
            "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgname IN ('traza_operation_limit', "
            "'traza_operation_variant_limit', 'traza_batch_template_identity')"), 3)

    def test_the_new_rules_are_enforced_after_it(self) -> None:
        ids = self.world()
        self.migrate()
        with self.assertRaises(DBAPIError) as caught:
            self.template(ids["f1"], configuration={"product_name": "P"})
        self.assertEqual(caught.exception.orig.diag.constraint_name, "ck_batch_templates_configuration")
        with self.assertRaises(DBAPIError) as caught:
            with self.engine.begin() as connection:
                connection.execute(text("UPDATE batches SET customer_name = ' '"))
        self.assertEqual(caught.exception.orig.diag.constraint_name, "ck_batches_customer_name")
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE batches SET customer_name = NULL"))
        with self.assertRaises(DBAPIError) as caught:
            with self.engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO operations (id, factory_id, batch_id, name, status) SELECT gen_random_uuid(), "
                    "factory_id, id, 'O' || g, 'OPEN' FROM batches, generate_series(1, 101) g"))
        self.assertIn("at most 100 operations", caught.exception.orig.diag.message_primary)

    def refuses(self, expected: str, *, setup) -> None:
        ids = self.world()
        setup(ids)
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("none was changed", str(caught.exception))
        self.assertIn(expected, str(caught.exception))
        self.assertNotRegex(str(caught.exception), r"Cliente|secret")  # counts only, never the data
        self.untouched()

    def test_it_refuses_a_configuration_that_is_not_an_object_with_a_version(self) -> None:
        self.refuses("1 templates whose configuration is not a JSON object",
                     setup=lambda ids: (self.template(ids["f1"], name="Ok"),
                                        self.template(ids["f1"], name="Bad", configuration={})))

    def test_it_refuses_a_configuration_with_a_version_that_is_not_a_positive_whole_number(self) -> None:
        self.refuses("templates whose configuration is not a JSON object",
                     setup=lambda ids: self.template(ids["f1"], configuration={"schema_version": "1"}))

    def test_it_refuses_a_configuration_larger_than_384_kb(self) -> None:
        self.refuses("1 templates whose configuration is larger than 384 KB",
                     setup=lambda ids: self.template(
                         ids["f1"], configuration={"schema_version": 1, "padding": "x" * 393_300}))

    def test_it_refuses_an_empty_name(self) -> None:
        self.refuses("1 templates with an empty name",
                     setup=lambda ids: self.template(ids["f1"], name="  "))

    def test_it_refuses_an_empty_reference(self) -> None:
        self.refuses("1 templates with an empty reference",
                     setup=lambda ids: self.template(ids["f1"], reference=""))

    def test_it_refuses_names_that_repeat_in_a_factory_ignoring_case(self) -> None:
        def setup(ids):
            self.template(ids["f1"], name="Pantalón")
            self.template(ids["f1"], name="PANTALÓN")
            self.template(ids["f2"], name="Pantalón")  # another Factory: allowed
        self.refuses("1 template names that repeat inside a Factory", setup=setup)

    def test_it_refuses_a_blank_customer(self) -> None:
        def setup(ids):
            with self.engine.begin() as connection:
                connection.execute(text("UPDATE batches SET customer_name = '   '"))
        self.refuses("1 production orders whose customer name is blank", setup=setup)

    def test_it_refuses_to_run_twice_and_without_the_previous_revision(self) -> None:
        self.world()
        self.migrate()
        with self.assertRaisesRegex(RuntimeError, "applied already"):
            self.migrate()

    def test_downgrade_is_disabled_and_revision_0010_is_untouched(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "downgrade is disabled"):
            self.load_revision(REVISION).downgrade()
        source = (VERSIONS / "0010_production.py").read_bytes()
        self.assertTrue(hashlib.md5(source).hexdigest().startswith("9c21749a307f"))
        self.assertEqual(self.load_revision(REVISION).down_revision, "0010_production")

    # Parity with the models -------------------------------------------------------------------------

    def test_it_builds_the_same_objects_as_the_models(self) -> None:
        self.world()
        self.migrate()
        migrated = self._shape(self.engine, self.schema)
        model_schema = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{model_schema}"'))
        self.addCleanup(self._drop_schema, model_schema)
        model_engine = create_engine(self.url, connect_args={"options": f"-csearch_path={model_schema}"})
        self.addCleanup(model_engine.dispose)
        from app.db.base import Base

        Base.metadata.create_all(model_engine)
        built = self._shape(model_engine, model_schema)
        for key in migrated:
            with self.subTest(key):
                self.assertTrue(migrated[key], f"nothing found for {key}")
                self.assertEqual(migrated[key], built[key])

    @staticmethod
    def _shape(engine, schema: str) -> dict:
        with engine.connect() as c:
            q = lambda sql, **p: c.execute(text(sql), {"s": schema, **p}).all()  # noqa: E731
            return {
                "columns": q(
                    "SELECT table_name, column_name, data_type, is_nullable, column_default "
                    "FROM information_schema.columns WHERE table_schema = :s AND "
                    "((table_name = 'batch_templates') OR (table_name = 'batches' AND column_name = 'customer_name')) "
                    "ORDER BY 1, 2"),
                "constraints": q(
                    "SELECT conname, pg_get_constraintdef(k.oid) FROM pg_constraint k "
                    "JOIN pg_class t ON t.oid = k.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
                    "WHERE n.nspname = :s AND k.contype <> 'n' AND (t.relname = 'batch_templates' OR "
                    "conname = 'ck_batches_customer_name') ORDER BY 1"),
                "indexes": q(
                    "SELECT indexname, regexp_replace(indexdef, '^.* USING', '') FROM pg_indexes "
                    "WHERE schemaname = :s AND (tablename = 'batch_templates' OR indexname = 'ix_operation_variants_batch') "
                    "ORDER BY 1"),
                "triggers": q(
                    "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :s AND NOT t.tgisinternal "
                    "AND (c.relname = 'batch_templates' OR t.tgname IN ('traza_operation_limit', "
                    "'traza_operation_variant_limit')) ORDER BY 1, 2"),
                "functions": q(
                    "SELECT proname, regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc p "
                    "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = :s AND proname IN "
                    "('traza_guard_batch_template_identity', 'traza_check_operation_limit', "
                    "'traza_check_operation_variant_limit') ORDER BY 1"),
            }


class Migration0011RequiresTheProductionRevision(MigrationHarness):
    def test_it_refuses_a_schema_without_0010(self) -> None:
        with self.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            self.load_revision("0009_operators_terminals.py").upgrade()
        with self.assertRaises(RuntimeError) as caught:
            with self.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                self.load_revision(REVISION).upgrade()
        self.assertIn("0010_production is not applied", str(caught.exception))
        with self.engine.connect() as connection:
            columns = {row[0] for row in connection.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = :s "
                "AND table_name = 'batch_templates'"), {"s": self.schema})}
        self.assertNotIn("revision", columns)


if __name__ == "__main__":
    unittest.main()
