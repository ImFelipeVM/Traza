"""PostgreSQL checks for audit findings H-01, H-02 and H-08 on traza_test.

Each test runs the real Alembic revisions into a new schema. All but one do it
inside a transaction that is rolled back. The H-08 timestamp test commits into
its own temporary schema and drops only that schema. The connection comes only
from TRAZA_TEST_DATABASE_URL. They run only with TRAZA_RUN_INTEGRATION=1.
"""

from __future__ import annotations

import importlib.util
import os
import re
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dotenv import dotenv_values
from psycopg import ProgrammingError as PsycopgProgrammingError
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from tests import _code_keys  # noqa: F401  (random Operator code keys for this run)
from tests._code_keys import operator_rows

from app.db.audit_context import set_audit_context
from app.models import (
    AuditLog,
    Batch,
    BatchVariant,
    CompensationStatement,
    Contribution,
    Factory,
    Membership,
    Operation,
    OperationVariant,
    Operator,
    Permission,
    Role,
    RolePermission,
    Terminal,
    User,
)
from app.services.cadence import set_factory_cadences
from app.services.compensation import (
    register_adjustment,
    register_payment,
    transition_payment_status,
)
from app.services.production import correct_contribution, withdraw_contribution

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CADENCE = {"unit": "WEEK", "interval": 1, "anchor_date": "2026-01-05"}


def load_revision(filename: str):
    path = BACKEND_ROOT / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_database_url():
    """Return the test URL only; never fall back to DATABASE_URL."""
    if os.environ.get("TRAZA_RUN_INTEGRATION") != "1":
        raise unittest.SkipTest("integration tests need TRAZA_RUN_INTEGRATION=1")
    raw = os.environ.get("TRAZA_TEST_DATABASE_URL") or dotenv_values(
        BACKEND_ROOT / ".env"
    ).get("TRAZA_TEST_DATABASE_URL")
    return make_url(raw) if raw else None


class Block1PostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        url = test_database_url()
        if url is None:
            raise unittest.SkipTest("TRAZA_TEST_DATABASE_URL is unavailable")
        if url.database != "traza_test":
            raise RuntimeError("Integration tests refuse any database other than traza_test")
        cls.engine = create_engine(url, connect_args={"connect_timeout": 5})

    @classmethod
    def tearDownClass(cls) -> None:
        cls.engine.dispose()

    def setUp(self) -> None:
        self.connection = self.engine.connect()
        self.transaction = self.connection.begin()
        self.addCleanup(self._roll_back)
        database = self.scalar("SELECT current_database()")
        if database != "traza_test":
            raise RuntimeError("PostgreSQL reports a database other than traza_test")
        self.schema = f"traza_b1_{uuid4().hex}"
        self.connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.connection.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
        self.assertEqual(self.scalar("SELECT current_schema()"), self.schema)

        with Operations.context(MigrationContext.configure(self.connection)):
            load_revision("0001_initial_schema.py").upgrade()
            load_revision("0002_postgresql_triggers.py").upgrade()
            load_revision("0003_rbac.py").upgrade()
            load_revision("0004_lifecycle.py").upgrade()
            load_revision("0005_accounts.py").upgrade()
            load_revision("0006_factory_creation.py").upgrade()
            load_revision("0007_hardening.py").upgrade()
            load_revision("0009_operators_terminals.py").upgrade()
            load_revision("0010_production.py").upgrade()
            load_revision("0011_batch_templates.py").upgrade()

    def _roll_back(self) -> None:
        if self.transaction.is_active:
            self.transaction.rollback()
        self.connection.close()

    def scalar(self, sql: str, **parameters):
        return self.connection.execute(text(sql), parameters).scalar_one()

    def column_default(self, table: str, column: str) -> str:
        return self.scalar(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = :table AND column_name = :column",
            schema=self.schema,
            table=table,
            column=column,
        )

    # H-01 ---------------------------------------------------------------

    def test_trigger_revision_installs_and_raise_placeholders_format(self) -> None:
        revision = load_revision("0002_postgresql_triggers.py")
        installed = self.scalar(
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = :schema",
            schema=self.schema,
        )
        # 0003 replaces the permission function and adds RBAC guards; 0004 adds lifecycle guards.
        names = {
            re.search(r"FUNCTION (\w+)\(", ddl).group(1)
            for ddl in revision.FUNCTION_DDL
            + load_revision("0003_rbac.py").FUNCTION_DDL
            + load_revision("0004_lifecycle.py").FUNCTION_DDL
            + load_revision("0009_operators_terminals.py").FUNCTION_DDL
            + load_revision("0010_production.py").FUNCTION_DDL
            + load_revision("0011_batch_templates.py").FUNCTION_DDL
        }
        self.assertEqual(installed, len(names))

        with self.assertRaises(DBAPIError) as raised:
            with self.connection.begin_nested():
                self.connection.execute(
                    text("SELECT traza_assert_factory_permission(NULL, :factory, 'payments.manage')"),
                    {"factory": uuid4()},
                )
        self.assertIn(
            "with permission payments.manage is required", str(raised.exception.orig)
        )

        # Control: the original call style still fails, so the test detects H-01.
        with self.assertRaises((ProgrammingError, PsycopgProgrammingError)):
            with self.connection.begin_nested():
                self.connection.exec_driver_sql(revision.FUNCTION_DDL[0])

    # H-02 ---------------------------------------------------------------

    def seed(self, session: Session) -> dict:
        ids = {name: uuid4() for name in ("factory", "user", "role", "operator", "terminal",
                                          "batch", "variant", "operation", "operation_variant",
                                          "contribution", "statement")}

        def add(*rows) -> None:
            session.add_all(rows)
            session.flush()

        add(
            Factory(id=ids["factory"], name="F", status="ACTIVE", timezone_name="America/Bogota",
                    production_cut_cadence=CADENCE, payment_cadence=CADENCE,
                    operator_session_idle_seconds=300),
            User(id=ids["user"], email=f"{ids['user']}@example.test", display_name="Test", password_hash="x",
                 status="ACTIVE"),
        )
        add(Role(id=ids["role"], factory_id=ids["factory"], name="Owner"))
        add(Membership(user_id=ids["user"], factory_id=ids["factory"], role_id=ids["role"],
                       status="ACTIVE"))
        add(*[RolePermission(role_id=ids["role"], permission_id=permission.id)
              for permission in session.scalars(
                  select(Permission).where(Permission.owner_exclusive.is_(False)))])
        add(
            *operator_rows(id=ids["operator"], factory_id=ids["factory"], operator_code="OP-1",
                           name="O", pin_hash="x", status="ACTIVE"),
            Terminal(id=ids["terminal"], factory_id=ids["factory"], name="T", status="ACTIVE",
                     credential_hash="x"))
        add(Batch(id=ids["batch"], factory_id=ids["factory"], batch_code="B-1",
                  reference_code="R", product_name="P", customer_name="C", total_quantity=10,
                  status="OPEN", created_by=ids["user"]))
        add(BatchVariant(id=ids["variant"], factory_id=ids["factory"], batch_id=ids["batch"],
                         name="V", attributes={}, quantity=10),
            Operation(id=ids["operation"], factory_id=ids["factory"], batch_id=ids["batch"],
                      name="Sewing", status="OPEN"))
        add(OperationVariant(id=ids["operation_variant"], factory_id=ids["factory"],
                             batch_id=ids["batch"], operation_id=ids["operation"],
                             batch_variant_id=ids["variant"], target_quantity=10))
        start = datetime(2026, 1, 5, tzinfo=timezone.utc)
        add(Contribution(id=ids["contribution"], factory_id=ids["factory"],
                         operation_variant_id=ids["operation_variant"],
                         operator_id=ids["operator"], terminal_id=ids["terminal"],
                         quantity=2, status="ACTIVE"),
            CompensationStatement(id=ids["statement"], factory_id=ids["factory"],
                                  operator_id=ids["operator"], period_start=start,
                                  period_end=start + timedelta(days=7),
                                  total_amount=Decimal("100"), status="GENERATED",
                                  generated_by_user_id=ids["user"]))
        # Check the deferred batch-total triggers now, since nothing commits.
        session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        return ids

    def test_every_audit_path_stores_a_database_generated_id(self) -> None:
        with Session(bind=self.connection, join_transaction_mode="create_savepoint") as session:
            ids = self.seed(session)
            actor, factory = ids["user"], ids["factory"]

            payment, _ = register_payment(
                session, statement_id=ids["statement"], actor_user_id=actor, amount=Decimal("10")
            )
            transition_payment_status(
                session, payment_id=payment.id, actor_user_id=actor,
                new_status="COMPLETED", reason="paid",
            )
            adjustment = register_adjustment(
                session, statement_id=ids["statement"], actor_user_id=actor,
                amount=Decimal("-5"), reason="fix",
            )
            correct_contribution(
                session, contribution_id=ids["contribution"], actor_user_id=actor,
                reason="recount", changes={"quantity": 3},
            )
            withdraw_contribution(
                session, contribution_id=ids["contribution"], actor_user_id=actor,
                reason="duplicate",
            )
            set_factory_cadences(
                session, factory_id=factory, actor_user_id=actor, timezone_name="America/Lima",
                production_cut_cadence=CADENCE, payment_cadence=CADENCE,
            )
            session.flush()
            set_audit_context(session, actor_user_id=actor)
            session.get(Factory, factory).operator_session_idle_seconds = 600
            session.flush()

            # Insert from Python (ORM) and from SQL that omits id.
            session.add(AuditLog(factory_id=factory, actor_user_id=actor, entity_type="Test",
                                 entity_id=factory, action="test.orm"))
            session.flush()
            session.execute(
                text("INSERT INTO audit_logs (factory_id, entity_type, entity_id, action) "
                     "VALUES (:factory, 'Test', :factory, 'test.sql')"),
                {"factory": factory},
            )

            logs = {log.action: log for log in session.scalars(select(AuditLog))}
            self.assertEqual(
                sorted(logs),
                sorted([
                    "payment.recorded", "payment.status_changed",
                    "compensation.adjustment_recorded", "contribution.corrected",
                    "contribution.withdrawn", "factory.cadence_updated",
                    "factory.operator_session_timeout_updated", "test.orm", "test.sql",
                ]),
            )
            self.assertEqual(len({log.id for log in logs.values()}), 9)
            self.assertNotIn(None, [log.id for log in logs.values()])
            status = logs["payment.status_changed"]
            self.assertEqual(
                (status.old_values, status.new_values, status.reason, status.actor_user_id),
                ({"status": "PENDING"}, {"status": "COMPLETED"}, "paid", actor),
            )
            self.assertEqual(logs["compensation.adjustment_recorded"].entity_id, adjustment.id)
            corrected = logs["contribution.corrected"]
            self.assertEqual(
                (corrected.old_values["quantity"], corrected.new_values["quantity"]), (2, 3)
            )

    def test_without_the_default_the_trigger_insert_fails(self) -> None:
        """Control: removing the fix reproduces H-02."""
        self.connection.execute(text("ALTER TABLE audit_logs ALTER COLUMN id DROP DEFAULT"))
        with Session(bind=self.connection, join_transaction_mode="create_savepoint") as session:
            ids = self.seed(session)
            with self.assertRaises(IntegrityError) as raised:
                register_payment(
                    session, statement_id=ids["statement"], actor_user_id=ids["user"],
                    amount=Decimal("10"),
                )
        self.assertEqual(raised.exception.orig.diag.table_name, "audit_logs")
        self.assertEqual(raised.exception.orig.diag.column_name, "id")

    # H-08 ---------------------------------------------------------------

    def test_membership_default_is_an_expression_not_a_frozen_timestamp(self) -> None:
        self.assertEqual(self.column_default("memberships", "created_at"), "now()")

        # Control: the original DDL stores a fixed timestamp literal.
        self.connection.execute(
            text("CREATE TABLE frozen (created_at timestamptz DEFAULT 'now()')")
        )
        self.assertNotEqual(self.column_default("frozen", "created_at"), "now()")


class Block1MembershipTimestampTests(unittest.TestCase):
    """H-08 needs separate committed transactions, so it uses a temporary schema.

    The schema name is generated here and only that schema is dropped.
    """

    def setUp(self) -> None:
        url = test_database_url()
        if url is None:
            raise unittest.SkipTest("TRAZA_TEST_DATABASE_URL is unavailable")
        if url.database != "traza_test":
            raise RuntimeError("Integration tests refuse any database other than traza_test")
        self.engine = create_engine(url, connect_args={"connect_timeout": 5})
        self.addCleanup(self.engine.dispose)
        self.schema = f"traza_b1_{uuid4().hex}"
        with self.transaction() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.addCleanup(self._drop_own_schema)
        with self.transaction() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                load_revision("0001_initial_schema.py").upgrade()
                load_revision("0002_postgresql_triggers.py").upgrade()
                load_revision("0003_rbac.py").upgrade()
                load_revision("0004_lifecycle.py").upgrade()
                load_revision("0005_accounts.py").upgrade()
                load_revision("0006_factory_creation.py").upgrade()
                load_revision("0007_hardening.py").upgrade()
                load_revision("0009_operators_terminals.py").upgrade()
                load_revision("0010_production.py").upgrade()
                load_revision("0011_batch_templates.py").upgrade()

    @contextmanager
    def transaction(self):
        """Commit on success, after checking the database that will be written."""
        with self.engine.begin() as connection:
            database = connection.execute(text("SELECT current_database()")).scalar_one()
            if database != "traza_test":
                raise RuntimeError("PostgreSQL reports a database other than traza_test")
            connection.execute(text(f'SET LOCAL search_path TO "{self.schema}"'))
            yield connection

    def _drop_own_schema(self) -> None:
        with self.transaction() as connection:
            connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))

    def insert_membership(self) -> datetime:
        with self.transaction() as connection:
            with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
                factory, user, role = uuid4(), uuid4(), uuid4()
                session.add_all([
                    Factory(id=factory, name="F", status="ACTIVE", timezone_name="America/Bogota",
                            production_cut_cadence=CADENCE, payment_cadence=CADENCE,
                            operator_session_idle_seconds=300),
                    User(id=user, email=f"{user}@example.test", display_name="Test", password_hash="x",
                         status="ACTIVE"),
                ])
                session.flush()
                session.add(Role(id=role, factory_id=factory, name="Owner"))
                session.flush()
                membership = Membership(user_id=user, factory_id=factory, role_id=role,
                                        status="ACTIVE")
                session.add(membership)
                session.flush()
                session.refresh(membership)
                created_at = membership.created_at
                session.commit()
        return created_at

    def test_memberships_inserted_at_different_times_get_different_values(self) -> None:
        first = self.insert_membership()
        time.sleep(1)
        second = self.insert_membership()

        self.assertGreaterEqual(second - first, timedelta(seconds=1))



if __name__ == "__main__":
    unittest.main()
