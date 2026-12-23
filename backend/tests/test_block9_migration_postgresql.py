"""Migration 0010 (Block 9, first part) against real PostgreSQL: ``traza_test``, temporary schemas only."""

from __future__ import annotations

import unittest
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tests._code_keys import operator_rows
from tests.test_operators_migration_postgresql import MigrationHarness

from app.models import (
    Batch, BatchVariant, Factory, Membership, Operation, OperationVariant, Role, Terminal, User,
)

CADENCE = {
    "timezone_name": "America/Bogota",
    "production_cut_cadence": {"unit": "WEEK", "interval": 1, "anchor_date": "2026-01-05"},
    "payment_cadence": {"unit": "WEEK", "interval": 2, "anchor_date": "2026-01-05"},
    "operator_session_idle_seconds": 300,
}
REVISION = "0010_production.py"


class Migration0010Tests(MigrationHarness):
    """The schema starts at revision 0009 with some production data in it."""

    def setUp(self) -> None:
        super().setUp()
        with self.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            self.load_revision("0009_operators_terminals.py").upgrade()

    def seed(self, first: tuple[tuple[str, str], ...], second: tuple[tuple[str, str], ...] = ()) -> dict:
        """Two Factories with the given (batch_code, status) rows; the first has two contributions."""
        ids = {name: uuid4() for name in (
            "f1", "f2", "user", "role1", "role2", "operator", "terminal", "operation", "ov", "bv")}
        with self.engine.begin() as connection:
            # Only this temporary schema's copy: fixtures insert memberships directly.
            connection.execute(text("DROP TRIGGER IF EXISTS traza_membership_origin ON memberships"))
        with Session(self.engine) as session:
            session.add(User(id=ids["user"], email="a@example.test", display_name="A",
                             password_hash="x", status="ACTIVE"))
            session.add_all([
                Factory(id=ids["f1"], name="One", status="ACTIVE", **CADENCE),
                Factory(id=ids["f2"], name="Two", status="ACTIVE", **CADENCE),
            ])
            session.flush()
            session.add_all([Role(id=ids["role1"], factory_id=ids["f1"], name="R"),
                             Role(id=ids["role2"], factory_id=ids["f2"], name="R")])
            session.flush()
            session.add_all([
                Membership(user_id=ids["user"], factory_id=ids["f1"], role_id=ids["role1"], status="ACTIVE"),
                Membership(user_id=ids["user"], factory_id=ids["f2"], role_id=ids["role2"], status="ACTIVE"),
            ])
            session.flush()
            for factory, rows in ((ids["f1"], first), (ids["f2"], second)):
                for index, (code, status) in enumerate(rows):
                    batch_id = ids["bv"] if (factory, index) == (ids["f1"], 0) else uuid4()
                    session.add(Batch(
                        id=batch_id, factory_id=factory, batch_code=code, reference_code="R",
                        product_name="P", customer_name="C", total_quantity=10, status=status,
                        created_by=ids["user"]))
                    variant_id = uuid4()
                    session.add(BatchVariant(id=variant_id, factory_id=factory, batch_id=batch_id,
                                             name="V", attributes={}, quantity=10))
                    if (factory, index) == (ids["f1"], 0):
                        ids["variant"] = variant_id
            session.flush()
            session.add(Operation(id=ids["operation"], factory_id=ids["f1"], batch_id=ids["bv"],
                                  name="Sew", status="OPEN"))
            session.flush()
            session.add(OperationVariant(id=ids["ov"], factory_id=ids["f1"], batch_id=ids["bv"],
                                         operation_id=ids["operation"], batch_variant_id=ids["variant"],
                                         target_quantity=10))
            session.add(Terminal(id=ids["terminal"], factory_id=ids["f1"], name="T", status="ACTIVE",
                                 credential_hash="h"))
            session.add_all(operator_rows(operator_code="OP-1", id=ids["operator"], factory_id=ids["f1"],
                                          name="O", pin_hash="x", status="ACTIVE"))
            session.flush()
            for quantity in (3, 4):
                session.execute(text(
                    "INSERT INTO contributions (id, factory_id, operation_variant_id, operator_id, "
                    "terminal_id, quantity, status) VALUES (:i, :f, :ov, :o, :t, :q, 'ACTIVE')"),
                    {"i": uuid4(), "f": ids["f1"], "ov": ids["ov"], "o": ids["operator"],
                     "t": ids["terminal"], "q": quantity})
            session.commit()
        return ids

    def migrate(self) -> None:
        with self.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            self.load_revision(REVISION).upgrade()

    def scalar(self, sql: str, **values):
        with self.engine.connect() as connection:
            return connection.execute(text(sql), values).scalar_one()

    def _tables(self) -> set[str]:
        with self.engine.connect() as connection:
            return {row[0] for row in connection.execute(text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = :s"), {"s": self.schema})}

    def untouched(self) -> None:
        """Nothing of 0010 exists: the refused run changed nothing."""
        self.assertNotIn("batch_code_counters", self._tables())
        self.assertNotIn("client_request_id", self.columns("contributions"))
        self.assertEqual(self.scalar(
            "SELECT count(*) FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = :s AND k.conname = 'ck_batches_status'",
            s=self.schema), 0)

    def test_it_adds_every_object_and_keeps_the_data(self) -> None:
        ids = self.seed((("LOT-7", "OPEN"), ("LOT-000012", "CLOSED"), ("B-1", "CANCELLED")))
        self.migrate()
        # Every existing contribution got its own identifier, and the column has no default left.
        values = self.scalar("SELECT array_agg(client_request_id::text) FROM contributions")
        self.assertEqual((len(values), len(set(values))), (2, 2))
        self.assertEqual(self.scalar(
            "SELECT is_nullable || coalesce(column_default, '-') FROM information_schema.columns "
            "WHERE table_schema = :s AND table_name = 'contributions' AND column_name = 'client_request_id'",
            s=self.schema), "NO-")
        self.assertEqual(self.scalar("SELECT sum(quantity) FROM contributions"), 7)
        # The counter continues from the highest LOT-n number; other formats and Factories are left alone.
        self.assertEqual(self.scalar("SELECT last_value FROM batch_code_counters WHERE factory_id = :f",
                                     f=ids["f1"]), 12)
        self.assertEqual(self.scalar("SELECT count(*) FROM batch_code_counters"), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM batches"), 3)

    def test_the_new_rules_are_enforced_by_the_database(self) -> None:
        ids = self.seed((("LOT-1", "OPEN"),))
        self.migrate()
        insert_batch = (
            "INSERT INTO batches (id, factory_id, batch_code, reference_code, product_name, customer_name, "
            "total_quantity, status, created_by) VALUES (gen_random_uuid(), :f, 'X-9', 'R', 'P', 'C', 5, "
            "'ACTIVE', :u)")
        with self.engine.begin() as connection:
            with self.assertRaises(DBAPIError) as caught, connection.begin_nested():
                connection.execute(text(insert_batch), {"f": ids["f1"], "u": ids["user"]})
            self.assertEqual(caught.exception.orig.diag.constraint_name, "ck_batches_status")
            # The guards fire first on updates, so the CHECK of operations is shown with its guard off.
            connection.execute(text("ALTER TABLE operations DISABLE TRIGGER traza_operation_insert_guard"))
            with self.assertRaises(DBAPIError) as caught, connection.begin_nested():
                connection.execute(text(
                    "INSERT INTO operations (id, factory_id, batch_id, name, status) "
                    "SELECT gen_random_uuid(), factory_id, id, 'Z', 'DONE' FROM batches"))
            self.assertEqual(caught.exception.orig.diag.constraint_name, "ck_operations_status")
            for column, value in (("batch_code", "'LOT-9'"), ("created_by", f"'{uuid4()}'"),
                                  ("factory_id", f"'{ids['f2']}'")):
                with self.subTest(column=column):
                    with self.assertRaises(DBAPIError) as caught, connection.begin_nested():
                        connection.execute(text(f"UPDATE batches SET {column} = {value}"))
                    self.assertEqual(caught.exception.orig.sqlstate, "55000")
            # An ordinary change of a batch still works.
            connection.execute(text("UPDATE batches SET product_name = 'Other'"))
            with self.assertRaises(DBAPIError) as caught, connection.begin_nested():
                connection.execute(text(
                    "UPDATE contributions SET client_request_id = gen_random_uuid() "
                    "WHERE id = (SELECT id FROM contributions LIMIT 1)"))
            self.assertIn(caught.exception.orig.sqlstate, {"55000", "23514"})
            with self.assertRaises(DBAPIError) as caught, connection.begin_nested():
                connection.execute(text(
                    "UPDATE contributions SET client_request_id = "
                    "(SELECT client_request_id FROM contributions LIMIT 1) WHERE quantity = 4"))
            self.assertIn(caught.exception.orig.sqlstate, {"55000", "23505"})

    def test_the_new_guards_cover_states_targets_and_availability(self) -> None:
        ids = self.seed((("LOT-1", "OPEN"),))
        self.migrate()
        with self.engine.begin() as connection:
            for statement, sqlstate in (
                ("UPDATE batches SET status = 'ACTIVE'", "55000"),
                ("UPDATE operations SET status = 'DONE'", "55000"),
                ("UPDATE operation_variants SET target_quantity = 11", "23514"),
                ("UPDATE batch_variants SET quantity = 9", "23514"),
                ("UPDATE batches SET status = 'CLOSED'", "42501"),  # no audit actor in this session
            ):
                with self.subTest(statement=statement):
                    with self.assertRaises(DBAPIError) as caught, connection.begin_nested():
                        connection.execute(text(statement))
                    self.assertEqual(caught.exception.orig.sqlstate, sqlstate)
        self.assertEqual(ids["f1"], ids["f1"])

    def test_a_request_identifier_repeats_across_factories_but_never_inside_one(self) -> None:
        ids = self.seed((("LOT-1", "OPEN"),))
        self.migrate()
        repeated = uuid4()
        insert = text(
            "INSERT INTO contributions (id, factory_id, client_request_id, operation_variant_id, operator_id, "
            "terminal_id, quantity, status) VALUES (:i, :f, :r, :ov, :o, :t, 1, 'ACTIVE')")
        values = {"r": repeated, "ov": ids["ov"], "o": ids["operator"], "t": ids["terminal"], "f": ids["f1"]}
        with self.engine.begin() as connection:
            connection.execute(insert, {**values, "i": uuid4()})
            with self.assertRaises(DBAPIError) as caught, connection.begin_nested():
                connection.execute(insert, {**values, "i": uuid4()})
            self.assertEqual(caught.exception.orig.diag.constraint_name, "uq_contributions_factory_request")

    def test_unknown_statuses_stop_it_and_change_nothing(self) -> None:
        self.seed((("LOT-1", "ACTIVE"), ("LOT-2", "OPEN")))
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("1 batches with a status", str(caught.exception))
        self.untouched()
        self.assertEqual(self.scalar("SELECT count(*) FROM batches WHERE status = 'ACTIVE'"), 1)

    def test_an_unknown_operation_status_stops_it_too(self) -> None:
        self.seed((("LOT-1", "OPEN"),))
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE operations SET status = 'DONE'"))
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("1 operations with a status", str(caught.exception))
        self.untouched()

    def test_a_target_above_its_variant_stops_it(self) -> None:
        self.seed((("LOT-1", "OPEN"),))
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE operation_variants SET target_quantity = 50"))
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("1 operation variants whose target is above", str(caught.exception))
        self.untouched()

    def test_a_cancelled_order_or_operation_with_active_contributions_stops_it(self) -> None:
        self.seed((("LOT-1", "OPEN"),))
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE batches SET status = 'CANCELLED'"))
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("CANCELLED operations or production orders", str(caught.exception))
        self.untouched()
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE batches SET status = 'OPEN'"))
            connection.execute(text("UPDATE operations SET status = 'CANCELLED'"))
        with self.assertRaises(RuntimeError):
            self.migrate()
        self.untouched()

    def test_codes_with_the_same_number_stop_it_and_change_nothing(self) -> None:
        self.seed((("LOT-1", "OPEN"), ("LOT-000001", "OPEN")))
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("number repeats", str(caught.exception))
        self.untouched()

    def test_the_same_number_in_two_factories_is_not_a_problem(self) -> None:
        ids = self.seed((("LOT-1", "OPEN"),), (("LOT-000001", "OPEN"),))
        self.migrate()
        self.assertEqual(self.scalar("SELECT count(*) FROM batch_code_counters WHERE last_value = 1"), 2)
        self.assertEqual(self.scalar("SELECT count(*) FROM batches WHERE factory_id = :f", f=ids["f2"]), 1)

    def test_a_code_with_too_many_digits_stops_it(self) -> None:
        self.seed((("LOT-" + "9" * 19, "OPEN"),))
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("more than 18 digits", str(caught.exception))
        self.untouched()

    def test_the_problems_are_reported_together_with_counts_and_no_data(self) -> None:
        self.seed((("LOT-1", "ACTIVE"), ("LOT-000001", "OPEN")))
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        message = str(caught.exception)
        self.assertIn("1 batches with a status", message)
        self.assertIn("number repeats", message)
        self.assertNotIn("a@example.test", message)
        self.untouched()

    def test_a_second_run_is_refused(self) -> None:
        self.seed((("LOT-1", "OPEN"),))
        self.migrate()
        with self.assertRaises(RuntimeError) as caught:
            self.migrate()
        self.assertIn("applied already", str(caught.exception))

    def test_downgrade_is_refused(self) -> None:
        with self.assertRaises(RuntimeError):
            self.load_revision(REVISION).downgrade()

    def test_it_builds_the_same_objects_as_the_models(self) -> None:
        self.seed((("LOT-1", "OPEN"),))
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
                    "SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = :s AND (table_name = 'batch_code_counters' OR "
                    "(table_name = 'contributions' AND column_name = 'client_request_id')) ORDER BY 1, 2"),
                "constraints": q(
                    "SELECT conname, pg_get_constraintdef(k.oid) FROM pg_constraint k "
                    "JOIN pg_class t ON t.oid = k.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
                    "WHERE n.nspname = :s AND k.contype <> 'n' AND (t.relname = 'batch_code_counters' OR "
                    "conname IN ('ck_batches_status', 'ck_operations_status', 'uq_contributions_factory_request')) "
                    "ORDER BY 1"),
                "indexes": q(
                    "SELECT indexname, regexp_replace(indexdef, '^.* USING', '') FROM pg_indexes "
                    "WHERE schemaname = :s AND indexname IN ('ix_contributions_variant_status', "
                    "'ix_contributions_active_operator_time', 'ix_batches_factory_status_created', "
                    "'ix_operations_batch_status', 'ix_operation_notes_operation_created') ORDER BY 1"),
                "triggers": q(
                    "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :s AND NOT t.tgisinternal "
                    "AND (c.relname = 'batch_code_counters' OR t.tgname IN ('traza_batch_identity', 'traza_batch_status_guard', 'traza_operation_insert_guard', 'traza_operation_status_guard', 'traza_operation_variant_target_guard', 'traza_batch_variant_quantity_floor')) ORDER BY 1, 2"),
                "functions": q(
                    "SELECT proname, regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc p "
                    "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = :s AND proname IN "
                    "('traza_guard_batch_identity', 'traza_check_contribution_update', 'traza_check_contribution_operation_open', 'traza_guard_batch_status', 'traza_guard_operation_insert', 'traza_guard_operation_status', 'traza_guard_operation_variant_target', 'traza_guard_batch_variant_floor') ORDER BY 1"),
            }


if __name__ == "__main__":
    unittest.main()
