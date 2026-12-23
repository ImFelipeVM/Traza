"""Real PostgreSQL integration tests; require an isolated traza_test database.

The suite creates a uniquely named schema only after verifying both the URL
database and current_database() are exactly ``traza_test``. It drops only that
temporary schema in tearDown. It runs only when TRAZA_RUN_INTEGRATION=1 is set
in the process environment, so plain test discovery never touches a database.
"""

from __future__ import annotations

import importlib.util
import os
import threading
import time
import unittest
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dotenv import dotenv_values
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, close_all_sessions, sessionmaker

from tests import _code_keys  # noqa: F401  (random Operator code keys for this run)
from tests._code_keys import operator_rows

from app.api.dependencies import get_operator_principal
from app.api.routes import adjustments as adjustment_routes
from app.api.routes import factory_settings as settings_routes
from app.api.routes import lifecycle as lifecycle_routes
from app.api.routes import notifications as notification_routes
from app.api.routes import payments as payment_routes
from app.api.routes import rbac as rbac_routes
from app.api.routes.operator_production import ContributionCreate, create_contribution
from app.db.audit_context import set_audit_context
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models import (
    AuditLog,
    Batch,
    BatchVariant,
    CompensationAdjustment,
    CompensationStatement,
    CompensationStatementItem,
    Contribution,
    Factory,
    Membership,
    Notification,
    Operation,
    OperationVariant,
    Operator,
    OperatorAuthThrottle,
    OperatorSession,
    Payment,
    Permission,
    Role,
    RolePermission,
    Terminal,
    User,
)
from app.services.compensation import (
    assess_payment_overage,
    register_adjustment,
    register_payment,
    transition_payment_status,
)
from app.services.accounts import register_account
from app.services.authentication import (
    authenticate_user,
    digest_session_token,
    hash_password,
)
from app.services.rbac import ConflictError
from app.services import cadence as cadence_service
from app.services import compensation as compensation_service
from app.services import lifecycle as lifecycle_service
from app.services import rbac as rbac_service
from app.services.authorization import require_factory_permission
from app.services.cadence import factory_period_for_date, set_factory_cadences
from app.services.operator_authentication import (
    authenticate_operator,
    lock_minutes,
    operator_fingerprint,
    expire_operator_session,
    hash_operator_pin,
    issue_terminal_credential,
    issue_operator_session,
    load_and_touch_operator_session,
)
from app.services.production import correct_contribution, register_contribution, withdraw_contribution


BACKEND_ROOT = os.path.dirname(os.path.dirname(__file__))
FACTORY_CADENCE = {
    "timezone_name": "America/Bogota",
    "production_cut_cadence": {"unit": "WEEK", "interval": 1, "anchor_date": "2026-01-05"},
    "payment_cadence": {"unit": "WEEK", "interval": 2, "anchor_date": "2026-01-05"},
    "operator_session_idle_seconds": 300,
}


def terminal_hash_of(ids: dict[str, object]) -> str:
    return digest_session_token(ids["terminal_credential"])


class PostgreSQLIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if os.environ.get("TRAZA_RUN_INTEGRATION") != "1":
            raise unittest.SkipTest("integration tests need TRAZA_RUN_INTEGRATION=1")
        # Read only the test variable; never load DATABASE_URL from .env.
        raw_url = os.environ.get("TRAZA_TEST_DATABASE_URL") or dotenv_values(
            os.path.join(BACKEND_ROOT, ".env")
        ).get("TRAZA_TEST_DATABASE_URL")
        if not raw_url:
            raise unittest.SkipTest("TRAZA_TEST_DATABASE_URL is unavailable to this process")
        cls.url = make_url(raw_url)
        if cls.url.database != "traza_test":
            raise RuntimeError("Integration tests refuse any database other than traza_test")
        cls.admin_engine = create_engine(
            cls.url, pool_pre_ping=True, connect_args={"connect_timeout": 5}
        )
        with cls.admin_engine.connect() as connection:
            current_database = connection.execute(text("SELECT current_database()")).scalar_one()
        if current_database != "traza_test":
            cls.admin_engine.dispose()
            raise RuntimeError("PostgreSQL reports a database other than traza_test")

    @classmethod
    def tearDownClass(cls) -> None:
        engine = getattr(cls, "admin_engine", None)
        if engine is not None:
            engine.dispose()

    def setUp(self) -> None:
        self.schema = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        schema = self.schema
        # A startup option survives pool resets. A SET issued inside a transaction
        # is undone by the pool's rollback, which sent tables to "public".
        self.engine = create_engine(
            self.url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": 5, "options": f"-csearch_path={schema}"},
        )

        self.Session = sessionmaker(self.engine, expire_on_commit=False)
        try:
            with self.engine.connect() as conn:
                target = conn.execute(text("SELECT current_database(), current_schema()")).one()
            if tuple(target) != ("traza_test", schema):
                raise RuntimeError("Refusing to create tables outside the temporary test schema")
            Base.metadata.create_all(self.engine)
            if not getattr(self, "enforce_membership_origin", False):
                # Most fixtures insert memberships directly. The guard that forbids it
                # lives only in this temporary schema's copy: production keeps it, and
                # the tests of invitations turn it back on with the flag above.
                with self.engine.begin() as conn:
                    conn.execute(text("DROP TRIGGER IF EXISTS traza_membership_origin ON memberships"))
        except Exception:
            self.engine.dispose()
            with self.admin_engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
            raise

    def tearDown(self) -> None:
        # A failed assertion can leave a session holding locks, which would make
        # DROP SCHEMA wait forever.
        close_all_sessions()
        engine = getattr(self, "engine", None)
        if engine is not None:
            engine.dispose()
        schema = getattr(self, "schema", None)
        if schema:
            with self.admin_engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))

    @contextmanager
    def assert_db_error(self, sqlstate: str, *, constraint: str | None = None,
                        message: str | None = None):
        """Require the specific PostgreSQL rejection, not just any database error."""
        with self.assertRaises(DBAPIError) as caught:
            yield
        error = caught.exception.orig
        self.assertEqual(error.sqlstate, sqlstate, error.diag.message_primary)
        if constraint is not None:
            self.assertEqual(error.diag.constraint_name, constraint)
        if message is not None:
            self.assertIn(message, error.diag.message_primary)

    def run_while_first_is_open(self, first: Session, second_work):
        """Run second_work while first still holds its uncommitted transaction.

        Returns (waited, result): waited says PostgreSQL reported the second
        backend blocked by the first one before the first committed.
        """
        first_pid = first.execute(text("SELECT pg_backend_pid()")).scalar_one()
        second_pid: list[int] = []
        ready = threading.Event()

        def second():
            with self.Session() as session:
                second_pid.append(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
                ready.set()
                return second_work(session)

        waited = False
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(second)
            try:
                self.assertTrue(ready.wait(timeout=5))
                deadline = time.monotonic() + 5
                with self.engine.connect() as observer:
                    while not waited and not future.done() and time.monotonic() < deadline:
                        waited = observer.execute(
                            text("SELECT :first = ANY(pg_blocking_pids(:second))"),
                            {"first": first_pid, "second": second_pid[0]},
                        ).scalar_one()
                        time.sleep(0.02)
            finally:
                first.commit()  # always release, so the second thread can finish
            result = future.result(timeout=10)
        return waited, result

    def seed_factory(self, *, total: int = 10, target: int = 10) -> dict[str, object]:
        session = self.Session()
        factory_id, user_id, role_id = uuid4(), uuid4(), uuid4()
        operator_id, terminal_id = uuid4(), uuid4()
        terminal_credential, terminal_hash = issue_terminal_credential()
        batch_id, variant_id, operation_id, operation_variant_id = (
            uuid4(), uuid4(), uuid4(), uuid4()
        )
        permissions = {
            code: Permission(id=uuid4(), code=code, description=code)
            for code in (
                "payments.manage",
                "contributions.correct",
                "compensation.adjust",
                "factory.settings.manage",
                "operations.manage",
            )
        }
        session.add_all(
            [
                Factory(id=factory_id, name="Test factory", status="ACTIVE", **FACTORY_CADENCE),
                User(id=user_id, email=f"{user_id}@example.test", display_name="Test", password_hash="hash", status="ACTIVE"),
                Role(id=role_id, factory_id=factory_id, name="Owner"),
                *permissions.values(),
                Membership(
                    user_id=user_id,
                    factory_id=factory_id,
                    role_id=role_id,
                    status="ACTIVE",
                ),
            ]
        )
        # batches.created_by references memberships, which the unit of work cannot infer.
        session.flush()
        session.add_all(
            [
                *operator_rows(
                    id=operator_id,
                    factory_id=factory_id,
                    operator_code="OP-1",
                    name="Test Operator",
                    pin_hash=hash_operator_pin("1234"),
                    status="ACTIVE",
                ),
                Terminal(
                    id=terminal_id,
                    factory_id=factory_id,
                    name="Test terminal",
                    status="ACTIVE",
                    credential_hash=terminal_hash,
                ),
                Batch(
                    id=batch_id,
                    factory_id=factory_id,
                    batch_code="B-1",
                    reference_code="R-1",
                    product_name="Test product",
                    customer_name="Test customer",
                    total_quantity=total,
                    status="OPEN",
                    created_by=user_id,
                ),
                BatchVariant(
                    id=variant_id,
                    factory_id=factory_id,
                    batch_id=batch_id,
                    name="Default",
                    attributes={},
                    quantity=total,
                ),
                Operation(
                    id=operation_id,
                    factory_id=factory_id,
                    batch_id=batch_id,
                    name="Sewing",
                    status="OPEN",
                ),
                OperationVariant(
                    id=operation_variant_id,
                    factory_id=factory_id,
                    batch_id=batch_id,
                    operation_id=operation_id,
                    batch_variant_id=variant_id,
                    target_quantity=target,
                ),
                *[
                    RolePermission(id=uuid4(), role_id=role_id, permission_id=p.id)
                    for p in permissions.values()
                ],
            ]
        )
        session.commit()
        session.close()
        return {
            "factory_id": factory_id,
            "user_id": user_id,
            "role_id": role_id,
            "operator_id": operator_id,
            "terminal_id": terminal_id,
            "terminal_credential": terminal_credential,
            "batch_id": batch_id,
            "variant_id": variant_id,
            "operation_id": operation_id,
            "operation_variant_id": operation_variant_id,
        }

    def test_operator_and_terminal_deactivation_wait_for_contribution_registration(self) -> None:
        ids = self.seed_factory()
        admin_user = self.add_keyed_owner(ids)
        producer = self.Session()
        register_contribution(
            producer,
            factory_id=ids["factory_id"],
            operation_variant_id=ids["operation_variant_id"],
            operator_id=ids["operator_id"],
            terminal_id=ids["terminal_id"],
            terminal_credential_hash=terminal_hash_of(ids),
            quantity=1, session_factory_epoch=0,
        )

        started = threading.Barrier(3)
        completed = {"operator": threading.Event(), "terminal": threading.Event()}

        def deactivate(model, row_id, key: str) -> None:
            session = self.Session()
            try:
                started.wait(timeout=5)
                set_audit_context(session, actor_user_id=admin_user, reason="test change")
                row = session.get(model, row_id)
                row.status = "INACTIVE"
                session.commit()
                completed[key].set()
            finally:
                session.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            operator_update = pool.submit(deactivate, Operator, ids["operator_id"], "operator")
            terminal_update = pool.submit(deactivate, Terminal, ids["terminal_id"], "terminal")
            started.wait(timeout=5)
            try:
                self.assertFalse(completed["operator"].wait(timeout=0.2))
                self.assertFalse(completed["terminal"].wait(timeout=0.2))
            finally:
                producer.commit()
            self.assertTrue(completed["operator"].wait(timeout=5))
            self.assertTrue(completed["terminal"].wait(timeout=5))
            operator_update.result(timeout=5)
            terminal_update.result(timeout=5)
        producer.close()

    def add_contribution(
        self, ids: dict[str, object], quantity: int, *, operator_id=None, factory_id=None
    ) -> UUID:
        contribution_id = uuid4()
        session = self.Session()
        session.add(
            Contribution(
                id=contribution_id,
                factory_id=factory_id or ids["factory_id"],
                operation_variant_id=ids["operation_variant_id"],
                operator_id=operator_id or ids["operator_id"],
                terminal_id=ids["terminal_id"],
                quantity=quantity,
                status="ACTIVE",
            )
        )
        session.commit()
        session.close()
        return contribution_id

    def add_statement(self, ids: dict[str, object], total: Decimal = Decimal("100.00")) -> UUID:
        statement_id = uuid4()
        session = self.Session()
        session.add(
            CompensationStatement(
                id=statement_id,
                factory_id=ids["factory_id"],
                operator_id=ids["operator_id"],
                period_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
                period_end=datetime(2026, 1, 8, tzinfo=timezone.utc),
                total_amount=total,
                status="GENERATED",
                generated_by_user_id=ids["user_id"],
            )
        )
        session.commit()
        session.close()
        return statement_id

    def test_database_types_and_quantity_limit(self) -> None:
        ids = self.seed_factory(total=3_000_000, target=3_000_000)
        with self.engine.connect() as connection:
            db_type = connection.execute(
                text("SELECT pg_typeof(total_quantity)::text FROM batches WHERE id=:id"),
                {"id": ids["batch_id"]},
            ).scalar_one()
        self.assertEqual(db_type, "bigint")
        self.add_contribution(ids, 1_000_000)
        with self.assert_db_error("23514", constraint="ck_contributions_quantity_max"):
            self.add_contribution(ids, 1_000_001)

    def test_contribution_service_requires_open_operation_and_active_factory_entities(self) -> None:
        ids = self.seed_factory(total=10, target=10)
        with self.Session() as session:
            contribution = register_contribution(
                session,
                factory_id=ids["factory_id"],
                operation_variant_id=ids["operation_variant_id"],
                operator_id=ids["operator_id"],
                terminal_id=ids["terminal_id"],
                terminal_credential_hash=terminal_hash_of(ids),
                quantity=3,
                client_request_id=uuid4(), session_factory_epoch=0,
            )
            session.commit()
            self.assertEqual(contribution.status, "ACTIVE")
            self.assertEqual(contribution.factory_id, ids["factory_id"])
            retried = register_contribution(
                session,
                factory_id=ids["factory_id"],
                operation_variant_id=ids["operation_variant_id"],
                operator_id=ids["operator_id"],
                terminal_id=ids["terminal_id"],
                terminal_credential_hash=terminal_hash_of(ids),
                quantity=3,
                client_request_id=contribution.id, session_factory_epoch=0,
            )
            self.assertEqual(retried.id, contribution.id)
            with self.assertRaisesRegex(ValueError, "already used for different data"):
                register_contribution(
                    session,
                    factory_id=ids["factory_id"],
                    operation_variant_id=ids["operation_variant_id"],
                    operator_id=ids["operator_id"],
                    terminal_id=ids["terminal_id"],
                    terminal_credential_hash=terminal_hash_of(ids),
                    quantity=4,
                    client_request_id=contribution.id, session_factory_epoch=0,
                )
            operation = session.get(Operation, ids["operation_id"])
            set_audit_context(session, actor_user_id=ids["user_id"], reason="Closed for the test")
            operation.status = "CLOSED"
            session.commit()
            with self.assertRaisesRegex(ValueError, "only for OPEN operations"):
                register_contribution(
                    session,
                    factory_id=ids["factory_id"],
                    operation_variant_id=ids["operation_variant_id"],
                    operator_id=ids["operator_id"],
                    terminal_id=ids["terminal_id"],
                    terminal_credential_hash=terminal_hash_of(ids),
                    quantity=1, session_factory_epoch=0,
                )

    def test_factory_composite_integrity_rejects_cross_factory_contribution(self) -> None:
        ids_a = self.seed_factory()
        # A second independent Factory/Operator/Terminal is built in its own schema rows.
        session = self.Session()
        factory_b, user_b, role_b, operator_b, terminal_b = [uuid4() for _ in range(5)]
        session.add_all(
            [
                Factory(id=factory_b, name="Other", status="ACTIVE", **FACTORY_CADENCE),
                User(id=user_b, email=f"{user_b}@example.test", display_name="Test", password_hash="hash", status="ACTIVE"),
                Role(id=role_b, factory_id=factory_b, name="Other manager"),
                Membership(user_id=user_b, factory_id=factory_b, role_id=role_b, status="ACTIVE"),
                *operator_rows(
                    id=operator_b,
                    factory_id=factory_b,
                    operator_code="OP-1",
                    name="Another factory operator",
                    pin_hash="$argon2id$other-test-hash",
                    status="ACTIVE",
                ),
                Terminal(
                    id=terminal_b,
                    factory_id=factory_b,
                    name="Other terminal",
                    status="ACTIVE",
                    credential_hash="other-terminal-hash",
                ),
            ]
        )
        session.commit()
        cases = (
            (operator_b, ids_a["terminal_id"], "fk_contributions_operator_factory"),
            (ids_a["operator_id"], terminal_b, "fk_contributions_terminal_factory"),
        )
        for operator_id, terminal_id, constraint in cases:
            with self.subTest(constraint=constraint):
                session.add(
                    Contribution(
                        id=uuid4(),
                        factory_id=ids_a["factory_id"],
                        operation_variant_id=ids_a["operation_variant_id"],
                        operator_id=operator_id,
                        terminal_id=terminal_id,
                        quantity=1,
                        status="ACTIVE",
                    )
                )
                try:
                    with self.assert_db_error("23503", constraint=constraint):
                        session.commit()
                finally:
                    session.rollback()
        session.close()

    def test_operator_pin_lockout_persists_and_notifies_active_factory_owner(self) -> None:
        ids = self.seed_factory()
        owner_user_id = self.add_keyed_owner(ids)
        now = datetime.now(timezone.utc)
        session = self.Session()
        result = authenticate_operator(
            session, factory_id=ids["factory_id"], operator_code="OP-1", pin="9999",
            terminal_credential=ids["terminal_credential"], now=now,
        )
        self.assertIsNone(result.operator)
        self.assertTrue(result.newly_locked)
        session.commit()
        session.close()

        session = self.Session()
        throttle = session.get(
            OperatorAuthThrottle,
            (ids["factory_id"], operator_fingerprint(ids["factory_id"], ids["operator_id"])),
        )
        notification = session.scalar(
            select(Notification).where(
                Notification.factory_id == ids["factory_id"],
                Notification.recipient_user_id == owner_user_id,
                Notification.type == "OPERATOR_AUTH_LOCKOUT",
            )
        )
        self.assertEqual(throttle.locked_until, now + timedelta(minutes=lock_minutes(1)))
        self.assertEqual(throttle.consecutive_failures, 1)
        self.assertIsNotNone(notification)
        self.assertNotIn("OP-1", notification.message)

        result = authenticate_operator(
            session, factory_id=ids["factory_id"], operator_code="OP-1", pin="1234",
            terminal_credential=ids["terminal_credential"], now=now + timedelta(seconds=5),
        )
        self.assertIsNone(result.operator)
        self.assertTrue(result.locked)
        self.assertFalse(result.newly_locked)
        session.commit()
        session.close()

    def test_statement_item_rejects_contribution_from_another_operator(self) -> None:
        ids = self.seed_factory(total=20, target=20)
        contribution_id = self.add_contribution(ids, 1)
        statement_id = self.add_statement(ids)
        session = self.Session()
        other_operator_id = uuid4()
        session.add_all(
            operator_rows(
                id=other_operator_id,
                factory_id=ids["factory_id"],
                operator_code="OP-2",
                name="Other operator",
                pin_hash="$argon2id$other-test-hash",
                status="ACTIVE",
            )
        )
        session.commit()
        contribution_id_other = uuid4()
        session.add(
            Contribution(
                id=contribution_id_other,
                factory_id=ids["factory_id"],
                operation_variant_id=ids["operation_variant_id"],
                operator_id=other_operator_id,
                terminal_id=ids["terminal_id"],
                quantity=1,
                status="ACTIVE",
            )
        )
        session.commit()
        session.add(
            CompensationStatementItem(
                factory_id=ids["factory_id"],
                statement_id=statement_id,
                operator_id=ids["operator_id"],
                contribution_id=contribution_id_other,
                applied_rate=Decimal("1.00"),
                quantity=1,
                amount=Decimal("1.00"),
            )
        )
        with self.assert_db_error("23514", message="statement item contribution must belong"):
            session.commit()
        session.rollback()
        with self.assert_db_error("23514", message="adjustment contribution must belong"):
            register_adjustment(
                session,
                statement_id=statement_id,
                actor_user_id=ids["user_id"],
                amount=Decimal("1.00"),
                reason="Must match the statement Operator",
                contribution_id=contribution_id_other,
            )
        session.rollback()
        session.close()
        self.assertNotEqual(contribution_id, contribution_id_other)

    def test_batch_requires_variants_summing_to_total(self) -> None:
        ids = self.seed_factory()
        session = self.Session()
        batch_id = uuid4()
        session.add(
            Batch(
                id=batch_id,
                factory_id=ids["factory_id"],
                batch_code="B-EMPTY",
                reference_code="R",
                product_name="P",
                customer_name="C",
                total_quantity=10,
                status="OPEN",
                created_by=ids["user_id"],
            )
        )
        with self.assert_db_error("23514", message="requires variants summing"):
            session.commit()
        session.rollback()
        session.add(
            Batch(
                id=batch_id,
                factory_id=ids["factory_id"],
                batch_code="B-EMPTY",
                reference_code="R",
                product_name="P",
                customer_name="C",
                total_quantity=10,
                status="OPEN",
                created_by=ids["user_id"],
            )
        )
        session.add(
            BatchVariant(
                id=uuid4(), factory_id=ids["factory_id"], batch_id=batch_id,
                name="Wrong sum", attributes={}, quantity=9
            )
        )
        with self.assert_db_error("23514", message="requires variants summing"):
            session.commit()
        session.rollback()
        session.close()

    def test_capacity_limit_is_atomic_under_concurrent_inserts(self) -> None:
        ids = self.seed_factory(total=10, target=10)

        def six_units() -> Contribution:
            return Contribution(
                id=uuid4(),
                factory_id=ids["factory_id"],
                operation_variant_id=ids["operation_variant_id"],
                operator_id=ids["operator_id"],
                terminal_id=ids["terminal_id"],
                quantity=6,
                status="ACTIVE",
            )

        def add_second(session: Session) -> str:
            try:
                session.add(six_units())
                session.commit()
                return "accepted"
            except DBAPIError as error:
                session.rollback()
                return error.orig.sqlstate

        with self.Session() as first:
            first.add(six_units())
            first.flush()
            waited, outcome = self.run_while_first_is_open(first, add_second)

        self.assertTrue(waited, "the second insert did not wait for the first")
        self.assertEqual(outcome, "23514")
        with self.Session() as session:
            total = session.scalar(
                select(func.sum(Contribution.quantity)).where(
                    Contribution.operation_variant_id == ids["operation_variant_id"],
                    Contribution.status == "ACTIVE",
                )
            )
            self.assertEqual(total, 6)

    def test_operator_session_allows_only_one_concurrent_successful_contribution(self) -> None:
        ids = self.seed_factory()
        setup = self.Session()
        record, operator_token = issue_operator_session(
            setup,
            factory_id=ids["factory_id"],
            operator_id=ids["operator_id"],
            terminal_id=ids["terminal_id"],
        )
        setup.commit()
        session_id = record.id
        setup.close()

        def contribute(session: Session) -> str:
            """Authenticate, register and consume the session, without committing."""
            principal = load_and_touch_operator_session(
                session,
                token=operator_token,
                terminal_credential=ids["terminal_credential"],
            )
            if principal is None:
                return "no-session"
            register_contribution(
                session,
                factory_id=principal.factory_id,
                operation_variant_id=ids["operation_variant_id"],
                operator_id=principal.operator_id,
                terminal_id=principal.terminal_id,
                terminal_credential_hash=principal.terminal_credential_hash,
                quantity=1, session_factory_epoch=0,
            )
            expire_operator_session(session, principal=principal)
            return "accepted"

        def contribute_and_commit(session: Session) -> str:
            # A database error is not a valid rejection: it propagates and fails.
            outcome = contribute(session)
            session.commit()
            return outcome

        with self.Session() as first:
            self.assertEqual(contribute(first), "accepted")
            waited, outcome = self.run_while_first_is_open(first, contribute_and_commit)

        self.assertTrue(waited, "the second request did not wait for the first")
        self.assertEqual(outcome, "no-session")
        with self.Session() as session:
            stored = session.get(OperatorSession, session_id)
            contribution_ids = session.scalars(
                select(Contribution.id).where(
                    Contribution.factory_id == ids["factory_id"],
                    Contribution.operator_id == ids["operator_id"],
                    Contribution.operation_variant_id == ids["operation_variant_id"],
                )
            ).all()
        self.assertIsNotNone(stored.revoked_at)
        self.assertEqual(len(contribution_ids), 1)

    def test_failed_contribution_keeps_the_session_without_renewing_it(self) -> None:
        ids = self.seed_factory()
        now = datetime.now(timezone.utc)
        setup = self.Session()
        record, operator_token = issue_operator_session(
            setup,
            factory_id=ids["factory_id"],
            operator_id=ids["operator_id"],
            terminal_id=ids["terminal_id"],
            now=now,
        )
        session_id = record.id
        original_expiry = record.expires_at
        operation = setup.get(Operation, ids["operation_id"])
        set_audit_context(setup, actor_user_id=ids["user_id"], reason="Closed for the test")
        operation.status = "CLOSED"
        setup.commit()
        setup.close()

        retry = self.Session()
        principal = load_and_touch_operator_session(
            retry,
            token=operator_token,
            terminal_credential=ids["terminal_credential"],
            now=now + timedelta(minutes=1),
        )
        self.assertIsNotNone(principal)
        with self.assertRaisesRegex(ValueError, "only for OPEN operations"):
            register_contribution(
                retry,
                factory_id=ids["factory_id"],
                operation_variant_id=ids["operation_variant_id"],
                operator_id=ids["operator_id"],
                terminal_id=ids["terminal_id"],
                terminal_credential_hash=terminal_hash_of(ids),
                quantity=1, session_factory_epoch=0,
            )
        retry.rollback()
        unchanged = retry.get(OperatorSession, session_id)
        self.assertEqual(unchanged.expires_at, original_expiry)
        self.assertIsNone(unchanged.revoked_at)

        principal = load_and_touch_operator_session(
            retry,
            token=operator_token,
            terminal_credential=ids["terminal_credential"],
            now=now + timedelta(minutes=2),
        )
        self.assertIsNotNone(principal)
        retry.rollback()
        retry.close()

    def test_membership_permissions_capacity_withdrawal_and_audit(self) -> None:
        ids = self.seed_factory()
        contribution_id = self.add_contribution(ids, 4)
        session = self.Session()
        updated = correct_contribution(
            session,
            contribution_id=contribution_id,
            actor_user_id=ids["user_id"],
            reason="Corrected to the verified count",
            changes={"quantity": 5},
        )
        self.assertEqual(updated.quantity, 5)
        session.commit()
        withdrawn = withdraw_contribution(
            session,
            contribution_id=contribution_id,
            actor_user_id=ids["user_id"],
            reason="Supervisor approved withdrawal",
        )
        self.assertEqual(withdrawn.status, "WITHDRAWN")
        session.commit()
        log = session.scalar(
            select(AuditLog)
            .where(AuditLog.entity_type == "Contribution", AuditLog.entity_id == contribution_id,
                   AuditLog.action == "contribution.withdrawn")
            .order_by(AuditLog.created_at.desc())
        )
        self.assertEqual(log.actor_user_id, ids["user_id"])
        self.assertEqual(log.old_values["status"], "ACTIVE")
        self.assertEqual(log.new_values["status"], "WITHDRAWN")
        self.assertEqual(log.reason, "Supervisor approved withdrawal")
        with self.assert_db_error("55000", message="contributions rows are immutable"):
            session.execute(text("DELETE FROM contributions WHERE id = :id"), {"id": withdrawn.id})
        session.rollback()
        session.close()

    def test_existing_contributions_remain_correctable_after_operation_closes(self) -> None:
        ids = self.seed_factory()
        contribution_id = self.add_contribution(ids, 4)
        session = self.Session()
        operation = session.get(Operation, ids["operation_id"])
        set_audit_context(session, actor_user_id=ids["user_id"], reason="Closed for the test")
        operation.status = "CLOSED"
        session.commit()

        corrected = correct_contribution(
            session,
            contribution_id=contribution_id,
            actor_user_id=ids["user_id"],
            reason="Correcting a verified count after the operation closed",
            changes={"quantity": 5},
        )
        self.assertEqual(corrected.quantity, 5)
        session.commit()
        withdrawn = withdraw_contribution(
            session,
            contribution_id=contribution_id,
            actor_user_id=ids["user_id"],
            reason="Withdrawing an entry after the operation closed",
        )
        self.assertEqual(withdrawn.status, "WITHDRAWN")
        session.commit()
        session.close()

    def test_variant_sum_remains_valid_under_concurrent_changes(self) -> None:
        # The target is kept below the quantities the test sets: a variant may not drop below its targets (D5).
        ids = self.seed_factory(total=10, target=3)
        other_variant_id = uuid4()
        with self.Session.begin() as session:
            session.get(BatchVariant, ids["variant_id"]).quantity = 5
            session.add(
                BatchVariant(
                    id=other_variant_id, factory_id=ids["factory_id"], batch_id=ids["batch_id"],
                    name="Second", attributes={}, quantity=5
                )
            )

        # Each transaction touches different rows, so only the parent Batch lock
        # can make one wait for the other.
        def move_one_unit(session: Session, variant_id, new_name: str) -> None:
            session.get(BatchVariant, variant_id).quantity = 4
            session.add(
                BatchVariant(
                    id=uuid4(), factory_id=ids["factory_id"], batch_id=ids["batch_id"],
                    name=new_name, attributes={}, quantity=1
                )
            )
            session.flush()

        def second_change(session: Session) -> str:
            move_one_unit(session, other_variant_id, "From second")
            session.commit()
            return "accepted"

        with self.Session() as first:
            move_one_unit(first, ids["variant_id"], "From first")
            waited, outcome = self.run_while_first_is_open(first, second_change)

        self.assertTrue(waited, "the second change did not wait for the first")
        self.assertEqual(outcome, "accepted")
        with self.Session() as session:
            variants = session.scalars(
                select(BatchVariant).where(BatchVariant.batch_id == ids["batch_id"])
            ).all()
            self.assertEqual(len(variants), 4)
            self.assertEqual(sum(row.quantity for row in variants), 10)

    def test_payment_warning_adjustments_tenant_and_transition_audit(self) -> None:
        ids = self.seed_factory(total=20, target=20)
        contribution_id = self.add_contribution(ids, 1)
        statement_id = self.add_statement(ids, Decimal("100.00"))
        session = self.Session()
        register_adjustment(
            session, statement_id=statement_id, actor_user_id=ids["user_id"],
            amount=Decimal("20.00"), reason="Approved additional compensation",
            contribution_id=contribution_id
        )
        register_adjustment(
            session, statement_id=statement_id, actor_user_id=ids["user_id"],
            amount=Decimal("-10.00"), reason="Corrected calculation"
        )
        session.commit()
        pending, warning = register_payment(
            session, statement_id=statement_id, actor_user_id=ids["user_id"],
            amount=Decimal("125.00")
        )
        session.commit()
        self.assertEqual(pending.status, "PENDING")
        self.assertFalse(warning.exceeds_compensation)

        completed_payment, warning = register_payment(
            session, statement_id=statement_id, actor_user_id=ids["user_id"],
            amount=Decimal("125.00"), status="COMPLETED"
        )
        session.commit()
        self.assertTrue(warning.exceeds_compensation)
        self.assertEqual(warning.completed_payments, Decimal("125.00"))
        recorded = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == completed_payment.id,
                AuditLog.action == "payment.recorded",
            )
        )
        self.assertEqual(recorded.actor_user_id, ids["user_id"])

        with self.assertRaisesRegex(ValueError, "net compensation negative"):
            register_adjustment(
                session, statement_id=statement_id, actor_user_id=ids["user_id"],
                amount=Decimal("-111.00"), reason="Would make net compensation negative"
            )
        session.rollback()
        set_audit_context(
            session, actor_user_id=ids["user_id"], reason="Direct database negative-net guard"
        )
        session.add(
            CompensationAdjustment(
                factory_id=ids["factory_id"],
                statement_id=statement_id,
                amount=Decimal("-111.00"),
                reason="Direct database negative-net guard",
                recorded_by_user_id=ids["user_id"],
            )
        )
        with self.assert_db_error("23514", message="cannot make compensation total negative"):
            session.commit()
        session.rollback()
        register_adjustment(
            session, statement_id=statement_id, actor_user_id=ids["user_id"],
            amount=Decimal("-50.00"), reason="Reduce net despite payment overage"
        )
        session.commit()
        warning = assess_payment_overage(session, statement_id=statement_id)
        self.assertEqual(warning.compensation_net, Decimal("60.00"))
        self.assertTrue(warning.exceeds_compensation)

        pending, _ = transition_payment_status(
            session, payment_id=completed_payment.id, actor_user_id=ids["user_id"],
            new_status="PENDING", reason="Entered as completed by mistake"
        )
        session.commit()
        self.assertIsNone(pending.paid_at)
        _, warning = transition_payment_status(
            session, payment_id=completed_payment.id, actor_user_id=ids["user_id"],
            new_status="COMPLETED", reason="Confirmed after review"
        )
        session.commit()
        self.assertTrue(warning.exceeds_compensation)
        cancelled, warning = transition_payment_status(
            session, payment_id=completed_payment.id, actor_user_id=ids["user_id"],
            new_status="CANCELLED", reason="Cancel the mistaken payment record"
        )
        session.commit()
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertIsNone(cancelled.paid_at)
        self.assertFalse(warning.exceeds_compensation)
        log = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "Payment",
                AuditLog.entity_id == completed_payment.id,
                AuditLog.action == "payment.status_changed",
                AuditLog.new_values == {"status": "CANCELLED"},
            )
        )
        self.assertEqual(log.actor_user_id, ids["user_id"])
        self.assertEqual(log.reason, "Cancel the mistaken payment record")
        self.assertIsNotNone(log.created_at)
        with self.assert_db_error("55000", message="payments rows are immutable"):
            session.execute(text("DELETE FROM payments WHERE id = :id"), {"id": cancelled.id})
        session.rollback()
        session.close()

    def test_payment_and_adjustment_do_not_reserve_or_block_each_other(self) -> None:
        ids = self.seed_factory()
        statement_id = self.add_statement(ids)
        barrier = threading.Barrier(2)

        def add_payment(_: int) -> str:
            session = self.Session()
            try:
                barrier.wait(timeout=5)
                set_audit_context(session, actor_user_id=ids["user_id"])
                session.add(
                    Payment(
                        id=uuid4(), statement_id=statement_id, amount=Decimal("60.00"),
                        status="PENDING", paid_at=None, recorded_by_user_id=ids["user_id"]
                    )
                )
                session.commit()
                return "accepted"
            except DBAPIError:
                session.rollback()
                return "rejected"
            finally:
                session.close()

        def add_adjustment(_: int) -> str:
            from app.db.audit_context import set_audit_context

            session = self.Session()
            try:
                barrier.wait(timeout=5)
                set_audit_context(
                    session, actor_user_id=ids["user_id"], reason="Concurrent negative adjustment"
                )
                session.add(
                    CompensationAdjustment(
                        factory_id=ids["factory_id"], statement_id=statement_id,
                        amount=Decimal("-50.00"), reason="Concurrent negative adjustment",
                        recorded_by_user_id=ids["user_id"]
                    )
                )
                session.commit()
                return "accepted"
            except DBAPIError:
                session.rollback()
                return "rejected"
            finally:
                session.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            payment_future = pool.submit(add_payment, 0)
            adjustment_future = pool.submit(add_adjustment, 0)
            outcomes = [payment_future.result(), adjustment_future.result()]
        self.assertCountEqual(outcomes, ["accepted", "accepted"])
        with self.Session() as session:
            amount_paid = session.scalar(
                select(func.sum(Payment.amount)).where(Payment.statement_id == statement_id)
            ) or Decimal("0")
            amount_adjusted = session.scalar(
                select(func.sum(CompensationAdjustment.amount)).where(
                    CompensationAdjustment.statement_id == statement_id
                )
            ) or Decimal("0")
            self.assertEqual(amount_paid, Decimal("60.00"))
            self.assertEqual(amount_adjusted, Decimal("-50.00"))

    def test_statement_item_adjustment_and_audit_history_are_immutable(self) -> None:
        ids = self.seed_factory(total=20, target=20)
        contribution_id = self.add_contribution(ids, 1)
        statement_id = self.add_statement(ids)
        session = self.Session()
        item = CompensationStatementItem(
            factory_id=ids["factory_id"], statement_id=statement_id,
            operator_id=ids["operator_id"], contribution_id=contribution_id,
            applied_rate=Decimal("1.00"), quantity=1, amount=Decimal("1.00")
        )
        session.add(item)
        session.commit()
        register_adjustment(
            session, statement_id=statement_id, actor_user_id=ids["user_id"],
            amount=Decimal("1.00"), reason="Additional amount"
        )
        session.commit()
        adjustment_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "CompensationAdjustment",
                AuditLog.action == "compensation.adjustment_recorded",
            )
        )
        self.assertEqual(adjustment_audit.actor_user_id, ids["user_id"])
        self.assertEqual(adjustment_audit.reason, "Additional amount")
        statement = session.get(CompensationStatement, statement_id)
        statement.total_amount = Decimal("90.00")
        with self.assert_db_error("55000", message="compensation_statements rows are immutable"):
            session.commit()
        session.rollback()
        with self.assert_db_error("55000", message="compensation_statements rows are immutable"):
            session.execute(text("DELETE FROM compensation_statements WHERE id = :id"), {"id": statement.id})
        session.rollback()
        item.amount = Decimal("2.00")
        with self.assert_db_error("55000", message="compensation_statement_items rows are immutable"):
            session.commit()
        session.rollback()
        with self.assert_db_error("55000", message="compensation_statement_items rows are immutable"):
            session.execute(text("DELETE FROM compensation_statement_items WHERE id = :id"), {"id": item.id})
        session.rollback()
        adjustment = session.scalar(select(CompensationAdjustment))
        adjustment.amount = Decimal("2.00")
        with self.assert_db_error("55000", message="compensation_adjustments rows are immutable"):
            session.commit()
        session.rollback()
        with self.assert_db_error("55000", message="compensation_adjustments rows are immutable"):
            session.execute(text("DELETE FROM compensation_adjustments WHERE id = :id"), {"id": adjustment.id})
        session.rollback()
        audit = AuditLog(
            factory_id=ids["factory_id"], actor_user_id=ids["user_id"],
            entity_type="Test", entity_id=uuid4(), action="test.inserted"
        )
        session.add(audit)
        session.commit()
        audit.action = "test.changed"
        with self.assert_db_error("55000", message="audit_logs rows are immutable"):
            session.commit()
        session.rollback()
        with self.assert_db_error("55000", message="audit_logs rows are immutable"):
            session.execute(text("DELETE FROM audit_logs WHERE id = :id"), {"id": audit.id})
        session.rollback()
        with self.assert_db_error("55000", message="audit_logs are append-only"):
            session.execute(text("TRUNCATE TABLE audit_logs"))
        session.rollback()
        # CASCADE reaches the trigger even for tables referenced by foreign keys;
        # the message must name this table, not a cascaded one.
        for table in (
            "compensation_statements",
            "compensation_statement_items",
            "compensation_adjustments",
            "payments",
            "contributions",
        ):
            with self.subTest(table=table):
                try:
                    with self.assert_db_error("55000", message=f"{table} rows are immutable"):
                        session.execute(text(f"TRUNCATE TABLE {table} CASCADE"))
                finally:
                    session.rollback()
        session.close()

    def test_nonmember_cannot_record_payment_even_with_user_account(self) -> None:
        ids = self.seed_factory()
        statement_id = self.add_statement(ids)
        other_user_id = uuid4()
        other_factory_id, other_role_id, other_operator_id = uuid4(), uuid4(), uuid4()
        with self.Session.begin() as session:
            session.add_all([
                Factory(id=other_factory_id, name="Another factory", status="ACTIVE", **FACTORY_CADENCE),
                User(id=other_user_id, email=f"{other_user_id}@example.test", display_name="Test", password_hash="hash", status="ACTIVE"),
                Role(id=other_role_id, factory_id=other_factory_id, name="Other manager"),
                Membership(
                    user_id=other_user_id, factory_id=other_factory_id,
                    role_id=other_role_id, status="ACTIVE"
                ),
                *operator_rows(
                    id=other_operator_id, factory_id=other_factory_id,
                    operator_code="OP-1", name="Independent Operator",
                    pin_hash="$argon2id$separate-factory-hash", status="ACTIVE"
                ),
            ])
        session = self.Session()
        # Policy A: a non-member cannot tell this statement from a nonexistent one.
        with self.assertRaisesRegex(LookupError, "Compensation statement not found"):
            register_payment(
                session, statement_id=statement_id, actor_user_id=other_user_id,
                amount=Decimal("1.00")
            )
        session.close()
        session = self.Session()
        set_audit_context(session, actor_user_id=other_user_id)
        session.add(
            Payment(
                id=uuid4(), statement_id=statement_id, amount=Decimal("1.00"),
                status="PENDING", paid_at=None, recorded_by_user_id=other_user_id
            )
        )
        with self.assert_db_error("42501", message="payments.manage"):
            session.commit()
        session.rollback()
        session.close()

    # --- Block 3: the production request path (H-03, H-04) -----------------

    IDENTITY_CHANGES = (
        "operator deactivated",
        "terminal deactivated",
        "terminal revoked",
        "terminal credential changed",
        "factory deactivated",
    )

    def open_operator_session(self, ids: dict[str, object]) -> str:
        with self.Session() as session:
            _, token = issue_operator_session(
                session,
                factory_id=ids["factory_id"],
                operator_id=ids["operator_id"],
                terminal_id=ids["terminal_id"],
            )
            session.commit()
        return token

    def request_session(self) -> Session:
        """A database session configured like the application's get_db."""
        return sessionmaker(self.engine, autoflush=False)()

    def authenticate_request(self, db: Session, ids: dict[str, object], token: str):
        return get_operator_principal(
            credentials=SimpleNamespace(scheme="Bearer", credentials=token),
            terminal_credential=ids["terminal_credential"],
            db=db,
        )

    def post_contribution(self, db: Session, ids: dict[str, object], principal, quantity: int = 1) -> int:
        """Call the route and return its HTTP status; any other error propagates."""
        try:
            create_contribution(
                operation_variant_id=ids["operation_variant_id"],
                payload=ContributionCreate(quantity=quantity, client_request_id=uuid4()),
                principal=principal,
                db=db,
            )
        except HTTPException as error:
            return error.status_code
        return 201

    def change_identity(self, session: Session, ids: dict[str, object], change: str) -> None:
        """Apply an administrative change without committing it."""
        model, key, values = {
            "operator deactivated": (Operator, "operator_id", {"status": "INACTIVE"}),
            "terminal deactivated": (Terminal, "terminal_id", {"status": "INACTIVE"}),
            "terminal revoked": (Terminal, "terminal_id", {"revoked_at": func.now()}),
            "terminal credential changed": (
                Terminal, "terminal_id", {"credential_hash": issue_terminal_credential()[1]}
            ),
            "factory deactivated": (Factory, "factory_id", {"status": "INACTIVE"}),
        }[change]
        # Lifecycle changes need an audited actor with the right to make them.
        if "keyed_owner" not in ids:
            ids["keyed_owner"] = self.add_keyed_owner(ids)
        set_audit_context(session, actor_user_id=ids["keyed_owner"], reason="test change")
        session.execute(update(model).where(model.id == ids[key]).values(**values))

    def production_state(self, ids: dict[str, object]) -> tuple[int, bool]:
        """Return (registered quantity, whether the Operator session was consumed)."""
        with self.Session() as session:
            total = session.scalar(
                select(func.coalesce(func.sum(Contribution.quantity), 0)).where(
                    Contribution.factory_id == ids["factory_id"]
                )
            )
            revoked_at = session.scalar(
                select(OperatorSession.revoked_at).where(
                    OperatorSession.factory_id == ids["factory_id"]
                )
            )
        return int(total), revoked_at is not None

    @staticmethod
    def revokes_sessions(change: str) -> bool:
        """PostgreSQL revokes the Operator sessions itself for every change except the Factory's."""
        return change != "factory deactivated"

    def fresh_schema(self) -> None:
        self.tearDown()
        self.setUp()

    def test_database_rejection_returns_409_and_keeps_session_usable(self) -> None:
        ids = self.seed_factory(total=10, target=10)
        token = self.open_operator_session(ids)
        with self.request_session() as db:
            principal = self.authenticate_request(db, ids, token)
            authenticated_expiry = principal.session.expires_at
            self.assertEqual(self.post_contribution(db, ids, principal, quantity=11), 409)
            self.assertFalse(db.in_transaction())
        self.assertEqual(self.production_state(ids), (0, False))
        with self.Session() as session:
            expiry = session.scalar(
                select(OperatorSession.expires_at).where(
                    OperatorSession.factory_id == ids["factory_id"]
                )
            )
        self.assertEqual(expiry, authenticated_expiry)  # a rejection does not renew the idle clock

        with self.request_session() as db:
            principal = self.authenticate_request(db, ids, token)
            self.assertEqual(self.post_contribution(db, ids, principal), 201)
        self.assertEqual(self.production_state(ids), (1, True))

    def test_identity_changed_after_authentication_cannot_contribute(self) -> None:
        for change in self.IDENTITY_CHANGES:
            with self.subTest(change=change):
                self.fresh_schema()
                ids = self.seed_factory()
                token = self.open_operator_session(ids)
                with self.request_session() as db:
                    principal = self.authenticate_request(db, ids, token)
                    # The change must wait for an in-flight request (another test covers
                    # that), so end this request's transaction before changing the identity.
                    db.commit()
                    with self.Session() as admin:
                        self.change_identity(admin, ids, change)
                        admin.commit()
                    self.assertEqual(self.post_contribution(db, ids, principal), 401)
                self.assertEqual(self.production_state(ids), (0, self.revokes_sessions(change)))

    def test_contribution_waits_for_an_uncommitted_identity_change_and_rejects_it(self) -> None:
        for change in self.IDENTITY_CHANGES:
            with self.subTest(change=change):
                self.fresh_schema()
                ids = self.seed_factory()
                token = self.open_operator_session(ids)

                # Authentication still sees the old, committed identity.
                def contribute_on(session: Session) -> int:
                    try:
                        principal = self.authenticate_request(session, ids, token)
                    except HTTPException as error:
                        # The session was revoked, or the Factory went inactive mid-request.
                        return error.status_code
                    return self.post_contribution(session, ids, principal)

                with self.Session() as admin:
                    self.change_identity(admin, ids, change)
                    waited, status = self.run_while_first_is_open(admin, contribute_on)

                self.assertTrue(waited, "the contribution did not wait for the change")
                self.assertEqual(status, 401)
                self.assertEqual(self.production_state(ids), (0, self.revokes_sessions(change)))

    def test_identity_change_waits_for_an_open_contribution(self) -> None:
        for change in self.IDENTITY_CHANGES:
            with self.subTest(change=change):
                self.fresh_schema()
                ids = self.seed_factory()
                token = self.open_operator_session(ids)

                def apply_change(session: Session) -> None:
                    self.change_identity(session, ids, change)
                    session.commit()

                with self.request_session() as db:
                    principal = self.authenticate_request(db, ids, token)
                    db.commit = db.flush  # keep the route's transaction open
                    self.assertEqual(self.post_contribution(db, ids, principal), 201)
                    del db.commit
                    waited, _ = self.run_while_first_is_open(db, apply_change)

                self.assertTrue(waited, "the change did not wait for the contribution")
                self.assertEqual(self.production_state(ids), (1, True))

    # --- Block 4: authorization before access (H-23, H-05, H-09) -----------

    def seed_actors(self) -> dict[str, object]:
        """Factory A's resources plus people who may or may not touch them."""
        ids = self.seed_factory()
        ids["statement_id"] = self.add_statement(ids, Decimal("100.00"))
        ids["contribution_id"] = self.add_contribution(ids, 1)
        other_factory, other_role, no_rights_role = uuid4(), uuid4(), uuid4()
        people = {
            name: uuid4()
            for name in ("outsider", "other_owner", "inactive_member", "member", "second_owner", "both")
        }
        with self.Session() as session:
            permission_ids = session.scalars(select(Permission.id)).all()
            session.add_all(
                [
                    Factory(id=other_factory, name="Factory B", status="ACTIVE", **FACTORY_CADENCE),
                    Role(id=other_role, factory_id=other_factory, name="Owner"),
                    Role(id=no_rights_role, factory_id=ids["factory_id"], name="Viewer"),
                    *[
                        User(id=user_id, email=f"{user_id}@example.test", display_name="Test", password_hash="hash", status="ACTIVE")
                        for user_id in people.values()
                    ],
                ]
            )
            session.flush()
            session.add_all(
                [RolePermission(id=uuid4(), role_id=other_role, permission_id=p) for p in permission_ids]
            )
            for name, factory_id, role_id, status in (
                ("other_owner", other_factory, other_role, "ACTIVE"),
                ("inactive_member", ids["factory_id"], ids["role_id"], "INACTIVE"),
                ("member", ids["factory_id"], no_rights_role, "ACTIVE"),
                ("second_owner", ids["factory_id"], ids["role_id"], "ACTIVE"),
                ("both", ids["factory_id"], no_rights_role, "ACTIVE"),
                ("both", other_factory, other_role, "ACTIVE"),
            ):
                session.add(
                    Membership(user_id=people[name], factory_id=factory_id, role_id=role_id, status=status)
                )
            session.commit()

        with self.Session() as session:
            payment, _ = compensation_service.register_payment(
                session, statement_id=ids["statement_id"], actor_user_id=ids["user_id"], amount=Decimal("1")
            )
            session.commit()
        ids.update(people, payment_id=payment.id, other_factory_id=other_factory)
        return ids

    def respond(self, call) -> tuple[int, str]:
        """Return (HTTP status, detail). Any other exception propagates: it is a 500."""
        with self.request_session() as db:
            db.execute(text("SET LOCAL lock_timeout = '2s'"))
            try:
                call(db)
            except HTTPException as error:
                return error.status_code, error.detail
        return 200, ""

    def protected_calls(self, ids: dict[str, object], actor, *, real: bool = True):
        """Every protected entry point, aimed at real or invented identifiers."""
        principal = SimpleNamespace(user_id=actor)

        def pick(key: str):
            return ids[key] if real else uuid4()

        cadence = settings_routes.FactoryCadenceUpdate(
            timezone_name="America/Bogota",
            production_cut_cadence=FACTORY_CADENCE["production_cut_cadence"],
            payment_cadence=FACTORY_CADENCE["payment_cadence"],
        )

        def service(function, **kwargs):
            def call(db: Session) -> None:
                try:
                    function(db, actor_user_id=actor, reason="Review", **kwargs)
                except LookupError as error:
                    raise HTTPException(404, str(error)) from error
                except PermissionError as error:
                    raise HTTPException(403, "denied") from error

            return call

        return {
            "create adjustment": lambda db: adjustment_routes.create_adjustment(
                statement_id=pick("statement_id"), principal=principal, db=db,
                payload=adjustment_routes.AdjustmentCreate(amount=Decimal("1"), reason="Review"),
            ),
            "create payment": lambda db: payment_routes.create_payment(
                statement_id=pick("statement_id"), principal=principal, db=db,
                payload=payment_routes.PaymentCreate(amount=Decimal("1")),
            ),
            "change payment status": lambda db: payment_routes.update_payment_status(
                payment_id=pick("payment_id"), principal=principal, db=db,
                payload=payment_routes.PaymentTransition(status="COMPLETED", reason="Review"),
            ),
            "update cadence": lambda db: settings_routes.update_factory_cadence(
                factory_id=pick("factory_id"), payload=cadence, principal=principal, db=db
            ),
            "update idle timeout": lambda db: settings_routes.update_operator_session_timeout(
                factory_id=pick("factory_id"), principal=principal, db=db,
                payload=settings_routes.OperatorSessionTimeoutUpdate(idle_timeout_seconds=60),
            ),
            "read cadence period": lambda db: settings_routes.read_factory_cadence_period(
                factory_id=pick("factory_id"), target_date=datetime(2026, 1, 6).date(),
                cadence_kind="payment", principal=principal, db=db,
            ),
            "list notifications": lambda db: notification_routes.list_notifications(
                factory_id=pick("factory_id"), limit=5, principal=principal, db=db
            ),
            "read notification": lambda db: notification_routes.mark_notification_read(
                factory_id=pick("factory_id"), notification_id=uuid4(), principal=principal, db=db
            ),
            "withdraw contribution": service(withdraw_contribution, contribution_id=pick("contribution_id")),
            "correct contribution": service(
                correct_contribution, contribution_id=pick("contribution_id"), changes={"quantity": 2}
            ),
        }

    def test_foreign_and_nonexistent_resources_are_indistinguishable(self) -> None:
        ids = self.seed_actors()
        for actor in ("outsider", "other_owner", "inactive_member"):
            real = self.protected_calls(ids, ids[actor])
            invented = self.protected_calls(ids, ids[actor], real=False)
            for name in real:
                with self.subTest(actor=actor, call=name):
                    answer = self.respond(real[name])
                    self.assertEqual(answer[0], 404, answer)
                    self.assertEqual(answer, self.respond(invented[name]))

    def test_member_without_permission_is_refused_with_403(self) -> None:
        ids = self.seed_actors()
        for name, call in self.protected_calls(ids, ids["member"]).items():
            if "notification" in name:
                continue  # any active member may use their own notifications
            with self.subTest(call=name):
                self.assertEqual(self.respond(call)[0], 403)

    def adjust(self, ids: dict[str, object], actor: str, amount: str) -> tuple[int, str]:
        return self.respond(
            lambda db: adjustment_routes.create_adjustment(
                statement_id=ids["statement_id"], principal=SimpleNamespace(user_id=ids[actor]), db=db,
                payload=adjustment_routes.AdjustmentCreate(amount=Decimal(amount), reason="Review"),
            )
        )

    def test_adjustment_answer_does_not_depend_on_the_net_for_unauthorized_users(self) -> None:
        ids = self.seed_actors()
        for actor, status in (("outsider", 404), ("other_owner", 404), ("member", 403)):
            with self.subTest(actor=actor):
                answers = {self.adjust(ids, actor, a) for a in ("1", "-50", "-100", "-100.01", "-500")}
                self.assertEqual({answer[0] for answer in answers}, {status}, answers)
                self.assertEqual(len(answers), 1)
        self.assertEqual(self.adjust(ids, "second_owner", "-100.01")[0], 422)

    def test_permissions_are_per_factory_and_shared_by_several_owners(self) -> None:
        ids = self.seed_actors()
        self.assertEqual(self.adjust(ids, "both", "1")[0], 403)  # Owner only in Factory B
        other = self.protected_calls(dict(ids, factory_id=ids["other_factory_id"]), ids["both"])
        self.assertEqual(self.respond(other["update idle timeout"])[0], 200)
        self.assertEqual(self.adjust(ids, "second_owner", "1")[0], 200)
        self.assertEqual(self.adjust(ids, "user_id", "1")[0], 200)

    def test_unauthorized_requests_do_not_wait_on_foreign_locks(self) -> None:
        ids = self.seed_actors()
        with self.Session() as holder:
            for table in ("factories", "compensation_statements", "payments", "contributions"):
                holder.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
            for name, call in self.protected_calls(ids, ids["outsider"]).items():
                with self.subTest(call=name):
                    self.assertEqual(self.respond(call)[0], 404)
            holder.rollback()

    def test_trigger_permission_rejection_is_a_403_not_a_500(self) -> None:
        """A permission lost between the service check and the write reaches the trigger."""
        ids = self.seed_actors()
        calls = self.protected_calls(ids, ids["member"])
        names = ("create adjustment", "create payment", "change payment status",
                 "update cadence", "update idle timeout")
        changed = settings_routes.FactoryCadenceUpdate(
            timezone_name="UTC",
            production_cut_cadence=FACTORY_CADENCE["production_cut_cadence"],
            payment_cadence=FACTORY_CADENCE["payment_cadence"],
        )
        calls["update cadence"] = lambda db: settings_routes.update_factory_cadence(
            factory_id=ids["factory_id"], payload=changed, db=db,
            principal=SimpleNamespace(user_id=ids["member"]),
        )
        patches = [
            patch.object(module, name, lambda *args, **kwargs: None)
            for module in (compensation_service, cadence_service)
            for name in ("require_resource_permission", "require_factory_permission")
            if hasattr(module, name)
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        for name in names:
            with self.subTest(call=name):
                self.assertEqual(self.respond(calls[name])[0], 403)

    # --- Block 5: role-based access control per Factory -----------------------

    RBAC_CODES = (
        "payments.manage",
        "contributions.correct",
        "compensation.adjust",
        "factory.settings.manage",
        "operations.manage",
    )

    def seed_rbac(self, *, second_owner: bool = True) -> dict[str, object]:
        """Factory A with an Owner role, a custom role and look-alikes; Factory B beside it."""
        ids: dict[str, object] = {
            name: uuid4()
            for name in (
                "factory", "other_factory", "owner_role", "supervisor_role", "decoy_role",
                "other_owner_role", "owner_a", "owner_b", "supervisor", "decoy", "outsider",
                "other_owner",
            )
        }
        with self.Session() as session:
            permissions = [Permission(id=uuid4(), code=code, description=code) for code in self.RBAC_CODES]
            session.add_all(
                [
                    Factory(id=ids["factory"], name="A", status="ACTIVE", **FACTORY_CADENCE),
                    Factory(id=ids["other_factory"], name="B", status="ACTIVE", **FACTORY_CADENCE),
                    *permissions,
                    *[
                        User(id=ids[name], email=f"{ids[name]}@example.test", display_name="Test", password_hash="hash", status="ACTIVE")
                        for name in ("owner_a", "owner_b", "supervisor", "decoy", "outsider", "other_owner")
                    ],
                ]
            )
            session.flush()
            session.add_all(
                [
                    # The Owner's display name is deliberately not "Owner".
                    Role(id=ids["owner_role"], factory_id=ids["factory"], name="Dueño", system_key="OWNER"),
                    Role(id=ids["supervisor_role"], factory_id=ids["factory"], name="Supervisor"),
                    # Looks like an Owner by name, has no authority.
                    Role(id=ids["decoy_role"], factory_id=ids["factory"], name="Owner"),
                    Role(id=ids["other_owner_role"], factory_id=ids["other_factory"], name="Owner", system_key="OWNER"),
                ]
            )
            session.flush()
            session.add(
                RolePermission(role_id=ids["supervisor_role"], permission_id=permissions[0].id)
            )
            members = [
                ("owner_a", "factory", "owner_role"),
                ("supervisor", "factory", "supervisor_role"),
                ("decoy", "factory", "decoy_role"),
                ("other_owner", "other_factory", "other_owner_role"),
            ]
            if second_owner:
                members.append(("owner_b", "factory", "owner_role"))
            for user, factory, role in members:
                ids[f"{user}_membership"] = uuid4()
                session.add(
                    Membership(
                        id=ids[f"{user}_membership"], user_id=ids[user],
                        factory_id=ids[factory], role_id=ids[role], status="ACTIVE",
                    )
                )
            session.commit()
        return ids

    def owners_left(self, ids: dict[str, object]) -> int:
        with self.Session() as session:
            return session.scalar(
                select(func.count())
                .select_from(Membership)
                .join(Role, Role.id == Membership.role_id)
                .where(
                    Membership.factory_id == ids["factory"],
                    Membership.status == "ACTIVE",
                    Role.system_key == "OWNER",
                )
            )

    def audit_actions(self, ids: dict[str, object]) -> list[AuditLog]:
        with self.Session() as session:
            return list(
                session.scalars(
                    select(AuditLog)
                    .where(AuditLog.factory_id == ids["factory"], AuditLog.entity_type.in_(("Role", "Membership")))
                    .order_by(AuditLog.created_at, AuditLog.action)
                )
            )

    @contextmanager
    def acting(self, actor, reason: str | None = "test reason"):
        """A session whose transaction carries the audit actor, like a service call."""
        with self.request_session() as session:
            set_audit_context(session, actor_user_id=actor, reason=reason)
            yield session

    def test_owner_is_identified_by_system_key_not_by_name(self) -> None:
        ids = self.seed_rbac()
        with self.request_session() as session:
            rbac_service.list_roles(session, actor_user_id=ids["owner_a"], factory_id=ids["factory"])
            with self.assertRaises(PermissionError):
                rbac_service.list_roles(session, actor_user_id=ids["decoy"], factory_id=ids["factory"])
            with self.assertRaises(PermissionError):
                require_factory_permission(
                    session, actor_user_id=ids["decoy"], factory_id=ids["factory"],
                    permission_code="payments.manage",
                )
            owner_view = rbac_service.get_effective_permissions(
                session, actor_user_id=ids["owner_a"], factory_id=ids["factory"]
            )
            self.assertTrue(owner_view.is_owner)
            self.assertEqual(owner_view.permission_codes, sorted(self.RBAC_CODES))
            decoy_view = rbac_service.get_effective_permissions(
                session, actor_user_id=ids["decoy"], factory_id=ids["factory"]
            )
            self.assertEqual((decoy_view.is_owner, decoy_view.permission_codes), (False, []))
            session.add(Permission(id=uuid4(), code="future.permission", description="added later"))
            session.commit()
            self.assertIn(
                "future.permission",
                rbac_service.get_effective_permissions(
                    session, actor_user_id=ids["owner_a"], factory_id=ids["factory"]
                ).permission_codes,
            )
            for code in ("payments.manage", "future.permission"):
                require_factory_permission(
                    session, actor_user_id=ids["owner_a"], factory_id=ids["factory"], permission_code=code
                )
                session.execute(
                    text("SELECT traza_assert_factory_permission(:u, :f, :c)"),
                    {"u": ids["owner_a"], "f": ids["factory"], "c": code},
                )
            with self.assertRaises(DBAPIError) as raised:
                session.execute(
                    text("SELECT traza_assert_factory_permission(:u, :f, 'payments.manage')"),
                    {"u": ids["decoy"], "f": ids["factory"]},
                )
            self.assertEqual(raised.exception.orig.sqlstate, "42501")

    def test_owner_role_is_protected_and_custom_roles_are_free(self) -> None:
        ids = self.seed_rbac()
        owner = dict(actor_user_id=ids["owner_a"], factory_id=ids["factory"])
        with self.request_session() as session:
            # The visible name can be customized; the identity (system_key) cannot.
            renamed = rbac_service.update_role(
                session, role_id=ids["owner_role"], name="Propietario", description="La dirección",
                description_given=True, reason="r", **owner,
            )
            self.assertEqual((renamed.name, renamed.system_key), ("Propietario", "OWNER"))
            session.commit()
            with self.assertRaises(rbac_service.ConflictError):
                rbac_service.delete_role(session, role_id=ids["owner_role"], reason="r", **owner)
            session.rollback()
            with self.assertRaises(rbac_service.ConflictError):
                rbac_service.set_role_permissions(
                    session, role_id=ids["owner_role"], permission_codes=["payments.manage"], reason="r", **owner
                )
            session.rollback()

        # The same rules hold in PostgreSQL for anyone who bypasses the service.
        for sql, state in (
            ("DELETE FROM roles WHERE id = :role", "55000"),
            ("UPDATE roles SET system_key = NULL WHERE id = :role", "55000"),
            (
                "INSERT INTO role_permissions (id, role_id, permission_id) "
                "SELECT gen_random_uuid(), :role, id FROM permissions LIMIT 1",
                "23514",
            ),
        ):
            with self.subTest(sql=sql), self.assert_db_error(state):
                with self.acting(ids["owner_a"]) as session:
                    session.execute(text(sql), {"role": ids["owner_role"]})

        # Supervisor, Contador and any other name behave like any custom role.
        with self.request_session() as session:
            created = rbac_service.create_role(
                session, name="Contador", description="books", permission_codes=["payments.manage"],
                reason="new role", **owner,
            )
            role_id = created.id
            session.commit()
            rbac_service.update_role(
                session, role_id=role_id, name="Auxiliar", description="x", description_given=True,
                reason="rename", **owner,
            )
            rbac_service.set_role_permissions(
                session, role_id=role_id, permission_codes=["compensation.adjust", "operations.manage"],
                reason="change", **owner,
            )
            session.commit()
            with self.assertRaises(rbac_service.ConflictError):
                rbac_service.create_role(
                    session, name="SUPERVISOR", description=None, permission_codes=[],
                    reason="duplicate", **owner,
                )
            session.rollback()
            with self.assertRaises(rbac_service.ConflictError):
                rbac_service.delete_role(session, role_id=ids["supervisor_role"], reason="in use", **owner)
            session.rollback()
            rbac_service.delete_role(session, role_id=role_id, reason="not needed", **owner)
            session.commit()
            self.assertIsNone(session.get(Role, role_id))
            # Holding every permission still gives no administrative authority.
            all_codes = [code for code in self.RBAC_CODES]
            wide = rbac_service.create_role(
                session, name="Administrador", description=None, permission_codes=all_codes,
                reason="wide", **owner,
            )
            session.commit()
            self.assertEqual(len(rbac_service.describe_role(session, wide)["permission_codes"]), 5)

    def test_the_last_active_owner_cannot_be_removed(self) -> None:
        ids = self.seed_rbac(second_owner=False)
        with self.request_session() as session:
            with self.assertRaises(rbac_service.ConflictError):
                rbac_service.change_membership_role(
                    session, actor_user_id=ids["owner_a"], factory_id=ids["factory"],
                    membership_id=ids["owner_a_membership"], role_id=ids["supervisor_role"], reason="r",
                )
            session.rollback()
        # Direct SQL is stopped by the database trigger, not only by the service.
        for sql in (
            "UPDATE memberships SET role_id = :other WHERE id = :membership",
            "UPDATE memberships SET status = 'INACTIVE' WHERE id = :membership",
            "DELETE FROM memberships WHERE id = :membership",
        ):
            with self.subTest(sql=sql), self.assert_db_error("23514", message="at least one active Owner"):
                with self.acting(ids["owner_a"]) as session:
                    session.execute(
                        text(sql),
                        {"membership": ids["owner_a_membership"], "other": ids["supervisor_role"]},
                    )
        self.assertEqual(self.owners_left(ids), 1)

    def test_an_owner_can_step_down_when_another_owner_remains(self) -> None:
        ids = self.seed_rbac()
        with self.request_session() as session:
            rbac_service.change_membership_role(
                session, actor_user_id=ids["owner_a"], factory_id=ids["factory"],
                membership_id=ids["owner_a_membership"], role_id=ids["supervisor_role"], reason="stepping down",
            )
            session.commit()
        self.assertEqual(self.owners_left(ids), 1)

    def test_two_owners_cannot_remove_each_other_at_the_same_time(self) -> None:
        ids = self.seed_rbac()

        def demote(actor, target_membership):
            def work(session: Session):
                try:
                    rbac_service.change_membership_role(
                        session, actor_user_id=ids[actor], factory_id=ids["factory"],
                        membership_id=ids[target_membership], role_id=ids["supervisor_role"], reason="swap",
                    )
                    session.commit()
                    return "changed"
                except (PermissionError, rbac_service.ConflictError) as error:
                    session.rollback()
                    return type(error).__name__
            return work

        # The first Owner's change is still uncommitted when the second one arrives.
        first = self.request_session()
        rbac_service.change_membership_role(
            first, actor_user_id=ids["owner_a"], factory_id=ids["factory"],
            membership_id=ids["owner_b_membership"], role_id=ids["supervisor_role"], reason="swap",
        )
        waited, outcome = self.run_while_first_is_open(first, demote("owner_b", "owner_a_membership"))
        self.assertTrue(waited, "the second Owner must wait for the first change")
        self.assertEqual(outcome, "PermissionError")
        self.assertEqual(self.owners_left(ids), 1)

    def test_database_stops_two_owners_removing_each_other_without_the_service(self) -> None:
        ids = self.seed_rbac()
        first = self.request_session()
        set_audit_context(first, actor_user_id=ids["owner_a"], reason="swap")
        first.execute(
            text("UPDATE memberships SET role_id = :role WHERE id = :membership"),
            {"role": ids["supervisor_role"], "membership": ids["owner_b_membership"]},
        )

        def second_demotes_first(session: Session):
            set_audit_context(session, actor_user_id=ids["owner_b"], reason="swap")
            try:
                session.execute(
                    text("UPDATE memberships SET role_id = :role WHERE id = :membership"),
                    {"role": ids["supervisor_role"], "membership": ids["owner_a_membership"]},
                )
                session.commit()
                return "changed"
            except DBAPIError as error:
                session.rollback()
                return error.orig.sqlstate

        waited, outcome = self.run_while_first_is_open(first, second_demotes_first)
        self.assertTrue(waited, "the second change must queue behind the first")
        self.assertEqual(outcome, "23514")
        self.assertEqual(self.owners_left(ids), 1)

    def test_permission_changes_apply_on_the_next_request(self) -> None:
        ids = self.seed_rbac()
        member = dict(actor_user_id=ids["supervisor"], factory_id=ids["factory"])
        with self.request_session() as session:
            require_factory_permission(session, permission_code="payments.manage", **member)
            session.commit()
        with self.request_session() as session:
            rbac_service.set_role_permissions(
                session, actor_user_id=ids["owner_a"], factory_id=ids["factory"],
                role_id=ids["supervisor_role"], permission_codes=["compensation.adjust"], reason="rotate",
            )
            session.commit()
        with self.request_session() as session:
            with self.assertRaises(PermissionError):
                require_factory_permission(session, permission_code="payments.manage", **member)
            session.rollback()
            require_factory_permission(session, permission_code="compensation.adjust", **member)
            self.assertEqual(
                rbac_service.get_effective_permissions(session, **member).permission_codes,
                ["compensation.adjust"],
            )
            with self.assertRaises(DBAPIError) as raised:
                session.execute(
                    text("SELECT traza_assert_factory_permission(:u, :f, 'payments.manage')"),
                    {"u": ids["supervisor"], "f": ids["factory"]},
                )
            self.assertEqual(raised.exception.orig.sqlstate, "42501")

    def test_every_rbac_change_needs_a_reason_and_leaves_an_audit_record(self) -> None:
        ids = self.seed_rbac()
        owner = dict(actor_user_id=ids["owner_a"], factory_id=ids["factory"])
        calls = {
            "create": lambda s, reason: rbac_service.create_role(
                s, name="Nuevo", description=None, permission_codes=["payments.manage"], reason=reason, **owner),
            "update": lambda s, reason: rbac_service.update_role(
                s, role_id=ids["supervisor_role"], name="Jefe", description=None, description_given=False,
                reason=reason, **owner),
            "permissions": lambda s, reason: rbac_service.set_role_permissions(
                s, role_id=ids["supervisor_role"], permission_codes=["operations.manage"], reason=reason, **owner),
            "membership": lambda s, reason: rbac_service.change_membership_role(
                s, membership_id=ids["decoy_membership"], role_id=ids["supervisor_role"], reason=reason, **owner),
            "delete": lambda s, reason: rbac_service.delete_role(
                s, role_id=ids["decoy_role"], reason=reason, **owner),
        }
        for name, call in calls.items():
            for blank in (None, "", "   "):
                with self.subTest(change=name, reason=blank), self.request_session() as session:
                    with self.assertRaises(ValueError):
                        call(session, blank)
        self.assertEqual(self.audit_actions(ids), [])

        # The database refuses an unexplained change even without the service.
        with self.assert_db_error("23514", message="reason"):
            with self.acting(ids["owner_a"], reason="  ") as session:
                session.execute(
                    text("UPDATE roles SET name = 'Sin motivo' WHERE id = :role"),
                    {"role": ids["supervisor_role"]},
                )

        for name in ("create", "update", "permissions", "membership"):
            with self.request_session() as session:
                calls[name](session, f"why {name}")
                session.commit()
        with self.request_session() as session:
            # decoy's role has no members now, so it can be deleted.
            rbac_service.delete_role(session, role_id=ids["decoy_role"], reason="why delete", **owner)
            session.commit()

        logs = {(log.action, log.reason): log for log in self.audit_actions(ids)}
        self.assertEqual(
            sorted(action for action, _ in logs),
            sorted([
                "role.created", "role.permission_granted", "role.updated", "role.permission_granted",
                "role.permission_revoked", "membership.role_changed", "role.deleted",
            ]),
        )
        for log in logs.values():
            self.assertEqual(log.actor_user_id, ids["owner_a"])
            self.assertTrue(log.reason.startswith("why"))
        updated = logs[("role.updated", "why update")]
        self.assertEqual(updated.old_values["name"], "Supervisor")
        self.assertEqual(updated.new_values["name"], "Jefe")
        changed = logs[("membership.role_changed", "why membership")]
        self.assertEqual(changed.old_values["role_id"], str(ids["decoy_role"]))
        self.assertEqual(changed.new_values["role_id"], str(ids["supervisor_role"]))
        revoked = logs[("role.permission_revoked", "why permissions")]
        self.assertEqual(revoked.old_values["permission_code"], "payments.manage")
        deleted = logs[("role.deleted", "why delete")]
        self.assertEqual(deleted.old_values["name"], "Owner")

    def test_role_constraints_are_enforced_by_the_database(self) -> None:
        ids = self.seed_rbac()
        cases = (
            ("23505", "uq_roles_factory_owner", "Second", "OWNER"),
            ("23505", "uq_roles_factory_lower_name", "SUPERVISOR", None),
            ("23514", "ck_roles_name_not_blank", "   ", None),
            ("23514", "ck_roles_system_key", "Admin", "ADMIN"),
        )
        for state, constraint, name, key in cases:
            with self.subTest(constraint=constraint), self.assert_db_error(state, constraint=constraint):
                with self.request_session() as session:
                    session.execute(
                        text("INSERT INTO roles (id, factory_id, name, system_key) VALUES (:id, :f, :n, :k)"),
                        {"id": uuid4(), "f": ids["factory"], "n": name, "k": key},
                    )
        # Another Factory may reuse a name; only one Owner role per Factory is allowed.
        with self.request_session() as session:
            session.execute(
                text("INSERT INTO roles (id, factory_id, name) VALUES (:id, :f, 'Supervisor')"),
                {"id": uuid4(), "f": ids["other_factory"]},
            )
            session.commit()

    def rbac_calls(self, ids: dict[str, object], actor, *, factory=None, role=None, membership=None):
        """Every RBAC endpoint, called as `actor` against `factory`."""
        factory_id = factory or ids["factory"]
        role_id = role or ids["supervisor_role"]
        membership_id = membership or ids["decoy_membership"]
        principal = SimpleNamespace(user_id=actor)
        new_role = rbac_routes.RoleCreate(name="Otro", permission_codes=[], reason="because")
        return {
            "me": lambda db: rbac_routes.read_my_permissions(factory_id=factory_id, principal=principal, db=db),
            "catalog": lambda db: rbac_routes.read_permission_catalog(factory_id=factory_id, principal=principal, db=db),
            "list roles": lambda db: rbac_routes.read_roles(factory_id=factory_id, principal=principal, db=db),
            "create role": lambda db: rbac_routes.create_role(
                factory_id=factory_id, payload=new_role, principal=principal, db=db),
            "update role": lambda db: rbac_routes.update_role(
                factory_id=factory_id, role_id=role_id,
                payload=rbac_routes.RoleUpdate(name="Renombrado", reason="because"), principal=principal, db=db),
            "put permissions": lambda db: rbac_routes.replace_role_permissions(
                factory_id=factory_id, role_id=role_id,
                payload=rbac_routes.RolePermissionsReplace(permission_codes=[], reason="because"),
                principal=principal, db=db),
            "delete role": lambda db: rbac_routes.delete_role(
                factory_id=factory_id, role_id=role_id, reason="because", principal=principal, db=db),
            "list memberships": lambda db: rbac_routes.read_memberships(factory_id=factory_id, principal=principal, db=db),
            "change membership": lambda db: rbac_routes.change_membership_role(
                factory_id=factory_id, membership_id=membership_id,
                payload=rbac_routes.MembershipRoleChange(role_id=role_id, reason="because"),
                principal=principal, db=db),
        }

    def test_rbac_endpoints_keep_the_404_and_403_policy(self) -> None:
        ids = self.seed_rbac()
        owner_only = [name for name in self.rbac_calls(ids, ids["owner_a"]) if name not in ("me", "catalog")]

        # Not a member of the Factory (including an Owner of another Factory): 404,
        # with the very same answer as for a Factory that does not exist.
        for actor, factory in (("outsider", ids["factory"]), ("other_owner", ids["factory"]), ("owner_a", uuid4())):
            for name, call in self.rbac_calls(ids, ids[actor], factory=factory).items():
                with self.subTest(actor=actor, call=name):
                    self.assertEqual(self.respond(call), (404, "Factory not found"))

        # A member without the Owner role: 403 on administration, but may see their own rights.
        for actor in ("supervisor", "decoy"):
            calls = self.rbac_calls(ids, ids[actor])
            for name in owner_only:
                with self.subTest(actor=actor, call=name):
                    self.assertEqual(self.respond(calls[name])[0], 403)
            for name in ("me", "catalog"):
                with self.subTest(actor=actor, call=name):
                    self.assertEqual(self.respond(calls[name])[0], 200)

        # An Owner reaching for another Factory's rows gets the same answer as for missing ones.
        foreign = self.rbac_calls(ids, ids["owner_a"], role=uuid4(), membership=uuid4())
        for name in ("update role", "put permissions", "delete role", "change membership"):
            missing = self.respond(foreign[name])
            self.assertEqual(missing[0], 404)
            other_role, other_membership = ids["other_owner_role"], ids["other_owner_membership"]
            real_but_foreign = self.rbac_calls(
                ids, ids["owner_a"], role=other_role, membership=other_membership
            )[name]
            with self.subTest(call=name):
                self.assertEqual(self.respond(real_but_foreign), missing)
        move = self.rbac_calls(ids, ids["owner_a"], role=ids["other_owner_role"])["change membership"]
        self.assertEqual(self.respond(move), (404, "Role not found"))

    def test_rbac_owner_success_paths_and_errors_over_http_layer(self) -> None:
        ids = self.seed_rbac()
        calls = self.rbac_calls(ids, ids["owner_a"], membership=ids["decoy_membership"])
        for name in ("me", "catalog", "list roles", "list memberships", "create role", "update role",
                     "put permissions", "change membership"):
            with self.subTest(call=name):
                self.assertEqual(self.respond(calls[name])[0], 200)
        # A duplicate name is a 409 and an unknown permission code a 422; neither is a 500.
        duplicate = rbac_routes.RoleCreate(name="otro", permission_codes=[], reason="because")
        unknown = rbac_routes.RoleCreate(name="Nueva", permission_codes=["nope"], reason="because")
        for payload, expected in ((duplicate, 409), (unknown, 422)):
            call = lambda db, payload=payload: rbac_routes.create_role(
                factory_id=ids["factory"], payload=payload, principal=SimpleNamespace(user_id=ids["owner_a"]), db=db)
            self.assertEqual(self.respond(call)[0], expected)
        self.assertEqual(self.respond(calls["delete role"])[0], 409)  # the role still has a member

    def add_keyed_owner(self, ids: dict[str, object]):
        """Add a real Owner (by system_key) to seed_factory's Factory, whose own "Owner" role has none."""
        keyed_user, keyed_role = uuid4(), uuid4()
        with self.Session() as session:
            session.add_all(
                [
                    User(id=keyed_user, email=f"{keyed_user}@example.test", display_name="Test", password_hash="hash", status="ACTIVE"),
                    Role(id=keyed_role, factory_id=ids["factory_id"], name="Titular", system_key="OWNER"),
                ]
            )
            session.flush()
            session.add(
                Membership(user_id=keyed_user, factory_id=ids["factory_id"], role_id=keyed_role, status="ACTIVE")
            )
            session.commit()
        return keyed_user

    def test_lockout_notification_goes_to_the_owner_role_not_to_a_role_named_owner(self) -> None:
        ids = self.seed_factory()  # its "Owner" role has no system_key
        keyed_user = self.add_keyed_owner(ids)
        now = datetime.now(timezone.utc)
        for attempt in range(5):
            with self.Session() as session:
                authenticate_operator(
                    session, factory_id=ids["factory_id"], operator_code="OP-1", pin="9999",
                    terminal_credential=ids["terminal_credential"], now=now + timedelta(seconds=attempt),
                )
                session.commit()
        with self.Session() as session:
            recipients = set(
                session.scalars(
                    select(Notification.recipient_user_id).where(
                        Notification.factory_id == ids["factory_id"],
                        Notification.type == "OPERATOR_AUTH_LOCKOUT",
                    )
                )
            )
        self.assertEqual(recipients, {keyed_user})

    # --- Block 6: deactivation, reactivation and the Factory write barrier ----

    LIFECYCLE_PERMISSIONS = (
        ("operators.manage", "ADMIN", False),
        ("terminals.manage", "ADMIN", False),
        ("memberships.manage", "ADMIN", False),
        ("roles.manage", "ADMIN", True),
    )

    def seed_lifecycle(self) -> dict[str, object]:
        """seed_factory plus two Owners, a delegate, plain members and a second Factory."""
        ids = self.seed_factory()
        names = ("owner", "owner2", "delegate", "nobody", "member", "outsider", "other_owner")
        people = {name: uuid4() for name in names}
        roles = {name: uuid4() for name in ("owner", "delegate", "viewer", "other_owner")}
        other_factory = uuid4()
        foreign = {"operator": uuid4(), "terminal": uuid4()}
        with self.Session() as session:
            permissions = {
                code: Permission(
                    id=uuid4(), code=code, description=code, category=category,
                    owner_exclusive=exclusive,
                )
                for code, category, exclusive in self.LIFECYCLE_PERMISSIONS
            }
            session.add_all(
                [
                    Factory(id=other_factory, name="Factory B", status="ACTIVE", **FACTORY_CADENCE),
                    *permissions.values(),
                    *[
                        User(id=user_id, email=f"{user_id}@example.test",
                             display_name="Test", password_hash=hash_password("secret-pass"), status="ACTIVE")
                        for user_id in people.values()
                    ],
                ]
            )
            session.flush()
            session.add_all(
                [
                    Role(id=roles["owner"], factory_id=ids["factory_id"], name="Titular", system_key="OWNER"),
                    Role(id=roles["delegate"], factory_id=ids["factory_id"], name="Delegado"),
                    Role(id=roles["viewer"], factory_id=ids["factory_id"], name="Consulta"),
                    Role(id=roles["other_owner"], factory_id=other_factory, name="Titular", system_key="OWNER"),
                ]
            )
            session.flush()
            session.add_all(
                RolePermission(role_id=roles["delegate"], permission_id=permissions[code].id)
                for code in ("operators.manage", "terminals.manage", "memberships.manage")
            )
            for key, name, factory_id, role in (
                ("m_owner", "owner", ids["factory_id"], "owner"),
                ("m_owner2", "owner2", ids["factory_id"], "owner"),
                ("m_delegate", "delegate", ids["factory_id"], "delegate"),
                ("m_nobody", "nobody", ids["factory_id"], "viewer"),
                ("m_member", "member", ids["factory_id"], "viewer"),
                ("m_other_owner_b", "other_owner", other_factory, "other_owner"),
                ("m_other_owner_a", "other_owner", ids["factory_id"], "viewer"),
            ):
                ids[key] = uuid4()
                session.add(
                    Membership(id=ids[key], user_id=people[name], factory_id=factory_id,
                               role_id=roles[role], status="ACTIVE")
                )
            session.flush()
            session.add_all(
                [
                    *operator_rows(id=foreign["operator"], factory_id=other_factory, operator_code="OP-B",
                             name="B", pin_hash=hash_operator_pin("4321"), status="ACTIVE"),
                    Terminal(id=foreign["terminal"], factory_id=other_factory, name="T-B",
                             status="ACTIVE", credential_hash=issue_terminal_credential()[1]),
                ]
            )
            session.commit()
        ids.update(people)
        ids.update(
            other_factory_id=other_factory, owner_role_id=roles["owner"], delegate_role_id=roles["delegate"],
            viewer_role_id=roles["viewer"], foreign_operator_id=foreign["operator"],
            foreign_terminal_id=foreign["terminal"],
        )
        return ids

    def lifecycle_calls(self, ids: dict[str, object], actor, *, factory=None, operator=None,
                        terminal=None, membership=None) -> dict[str, object]:
        factory_id = factory or ids["factory_id"]
        principal = SimpleNamespace(user_id=actor)
        body = lifecycle_routes.ReasonBody(reason="because")
        operator_id = operator or ids["operator_id"]
        terminal_id = terminal or ids["terminal_id"]
        membership_id = membership or ids["m_member"]
        return {
            "deactivate factory": lambda db: lifecycle_routes.deactivate_factory(
                factory_id=factory_id, payload=body, principal=principal, db=db),
            "reactivate factory": lambda db: lifecycle_routes.reactivate_factory(
                factory_id=factory_id, payload=body, principal=principal, db=db),
            "deactivate operator": lambda db: lifecycle_routes.deactivate_operator(
                factory_id=factory_id, operator_id=operator_id, payload=body, principal=principal, db=db),
            "reactivate operator": lambda db: lifecycle_routes.reactivate_operator(
                factory_id=factory_id, operator_id=operator_id, payload=body, principal=principal, db=db),
            "rotate credential": lambda db: lifecycle_routes.rotate_terminal_credential(
                factory_id=factory_id, terminal_id=terminal_id, payload=body, response=Response(),
                principal=principal, db=db),
            "deactivate membership": lambda db: lifecycle_routes.deactivate_membership(
                factory_id=factory_id, membership_id=membership_id, payload=body, principal=principal, db=db),
            "reactivate membership": lambda db: lifecycle_routes.reactivate_membership(
                factory_id=factory_id, membership_id=membership_id, payload=body, principal=principal, db=db),
        }

    def serve(self, work):
        """Run a service call like a route does: commit on success, roll back on error."""
        with self.request_session() as db:
            try:
                result = work(db)
                db.commit()
                return result
            except Exception:
                db.rollback()
                raise

    def audit_of(self, ids: dict[str, object], entity_type: str) -> list[AuditLog]:
        with self.Session() as session:
            return list(
                session.scalars(
                    select(AuditLog)
                    .where(AuditLog.factory_id == ids["factory_id"], AuditLog.entity_type == entity_type)
                    .order_by(AuditLog.created_at, AuditLog.action)
                )
            )

    def operator_sessions_revoked(self, ids: dict[str, object]) -> list[bool]:
        with self.Session() as session:
            return [
                row.revoked_at is not None
                for row in session.scalars(
                    select(OperatorSession).where(OperatorSession.factory_id == ids["factory_id"])
                )
            ]

    # Factory

    def test_inactive_factory_rejects_every_write_in_postgres_but_still_answers_reads(self) -> None:
        ids = self.seed_lifecycle()
        self.open_operator_session(ids)
        statement_id = self.add_statement(ids)
        contribution_id = self.add_contribution(ids, 1)
        self.serve(lambda db: lifecycle_service.deactivate_factory(
            db, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="closing for the year"))

        params = {
            "f": ids["factory_id"], "batch": ids["batch_id"], "operation": ids["operation_id"],
            "ov": ids["operation_variant_id"], "contribution": contribution_id, "operator": ids["operator_id"],
            "terminal": ids["terminal_id"], "role": ids["delegate_role_id"], "membership": ids["m_member"],
            "statement": statement_id, "user": ids["owner"],
        }
        writes = (
            "UPDATE batches SET product_name = 'x' WHERE id = :batch",
            "UPDATE operations SET name = 'x' WHERE id = :operation",
            "UPDATE operation_variants SET target_quantity = target_quantity WHERE id = :ov",
            "UPDATE contributions SET quantity = quantity WHERE id = :contribution",
            "UPDATE operators SET name = 'x' WHERE id = :operator",
            "UPDATE terminals SET name = 'x' WHERE id = :terminal",
            "UPDATE operator_sessions SET last_seen_at = now() WHERE factory_id = :f",
            "UPDATE roles SET description = 'x' WHERE id = :role",
            "DELETE FROM role_permissions WHERE role_id = :role",
            "UPDATE memberships SET created_at = created_at WHERE id = :membership",
            "UPDATE compensation_statements SET status = status WHERE id = :statement",
            "INSERT INTO notifications (id, factory_id, recipient_user_id, type, title, message) "
            "VALUES (gen_random_uuid(), :f, :user, 'T', 'T', 'M')",
            "UPDATE factories SET name = 'renamed' WHERE id = :f",
        )
        for sql in writes:
            with self.subTest(sql=sql), self.assert_db_error("55000", message="not active"):
                with self.request_session() as session:
                    session.execute(text(sql), params)
        with self.subTest(sql="INSERT payments"), self.assert_db_error("55000", message="not active"):
            with self.request_session() as session:
                session.add(Payment(id=uuid4(), statement_id=statement_id, amount=Decimal("1.00"),
                                    status="PENDING", paid_at=None, recorded_by_user_id=ids["owner"]))
                session.commit()

        # Reads still work, for the Owner and for the account's login.
        with self.request_session() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Batch)), 1)
            self.assertTrue(
                rbac_service.get_effective_permissions(
                    db, actor_user_id=ids["owner"], factory_id=ids["factory_id"]).is_owner)
            rbac_service.list_roles(db, actor_user_id=ids["owner"], factory_id=ids["factory_id"])
            self.assertIsNotNone(authenticate_user(
                db, email=db.get(User, ids["owner"]).email, password="secret-pass"))

        # HTTP layer: administrative writes answer 409.
        owner = SimpleNamespace(user_id=ids["owner"])
        calls = self.lifecycle_calls(ids, ids["owner"])
        creations = {
            "create role": lambda db: rbac_routes.create_role(
                factory_id=ids["factory_id"],
                payload=rbac_routes.RoleCreate(name="Nuevo", permission_codes=[], reason="because"),
                principal=owner, db=db),
            "deactivate operator": calls["deactivate operator"],
            "rotate credential": calls["rotate credential"],
            "deactivate membership": calls["deactivate membership"],
            "deactivate again": calls["deactivate factory"],
        }
        for name, call in creations.items():
            with self.subTest(call=name):
                self.assertEqual(self.respond(call)[0], 409)
        with self.assert_db_error("55000", message="not active"):
            self.serve(lambda db: register_payment(
                db, statement_id=statement_id, actor_user_id=ids["owner"], amount=Decimal("1")))

        # Only the Owner can reactivate; then writes work again.
        reactivate = {actor: self.lifecycle_calls(ids, ids[actor])["reactivate factory"]
                      for actor in ("delegate", "outsider", "owner")}
        self.assertEqual(self.respond(reactivate["delegate"])[0], 403)
        self.assertEqual(self.respond(reactivate["outsider"]), (404, "Factory not found"))
        self.assertEqual(self.respond(reactivate["owner"])[0], 200)
        with self.request_session() as session:
            session.execute(text("UPDATE batches SET product_name = 'x' WHERE id = :batch"), params)
            session.commit()
        logs = self.audit_of(ids, "Factory")
        self.assertEqual([log.action for log in logs], ["factory.deactivated", "factory.reactivated"])
        self.assertEqual(logs[0].reason, "closing for the year")
        self.assertEqual((logs[0].old_values, logs[0].new_values), ({"status": "ACTIVE"}, {"status": "INACTIVE"}))
        self.assertEqual(logs[0].actor_user_id, ids["owner"])

    def test_factory_status_changes_need_an_owner_a_reason_and_nothing_else_changed(self) -> None:
        ids = self.seed_lifecycle()
        with self.request_session() as db:
            for blank in (None, "", "  "):
                with self.assertRaises(ValueError):
                    lifecycle_service.deactivate_factory(
                        db, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason=blank)
            with self.assertRaises(PermissionError):
                lifecycle_service.deactivate_factory(
                    db, actor_user_id=ids["delegate"], factory_id=ids["factory_id"], reason="r")
            db.rollback()
        for actor, reason, state in (
            (None, "r", "42501"), ("delegate", "r", "42501"), ("owner", "  ", "23514"),
        ):
            with self.subTest(actor=actor, reason=reason), self.assert_db_error(state):
                with self.acting(ids[actor] if actor else None, reason=reason) as session:
                    session.execute(text("UPDATE factories SET status = 'INACTIVE' WHERE id = :f"),
                                    {"f": ids["factory_id"]})
        with self.assert_db_error("23514", message="other Factory data"):
            with self.acting(ids["owner"]) as session:
                session.execute(
                    text("UPDATE factories SET status = 'INACTIVE', name = 'sneaky' WHERE id = :f"),
                    {"f": ids["factory_id"]})
        with self.assert_db_error("23514"):
            with self.acting(ids["owner"]) as session:
                session.execute(text("UPDATE factories SET status = 'ARCHIVED' WHERE id = :f"),
                                {"f": ids["factory_id"]})
        self.assertEqual(self.audit_of(ids, "Factory"), [])

    def test_lifecycle_endpoints_keep_the_404_and_403_policy(self) -> None:
        ids = self.seed_lifecycle()
        for actor, factory in (("outsider", ids["factory_id"]), ("other_owner", ids["factory_id"]),
                               ("owner", uuid4())):
            if actor == "other_owner":
                continue  # a viewer of this Factory, tested below as a member without rights
            for name, call in self.lifecycle_calls(ids, ids[actor], factory=factory).items():
                with self.subTest(actor=actor, call=name):
                    self.assertEqual(self.respond(call), (404, "Factory not found"))
        # A member of this Factory without the permission: 403 everywhere.
        for actor in ("nobody", "other_owner"):
            for name, call in self.lifecycle_calls(ids, ids[actor]).items():
                with self.subTest(actor=actor, call=name):
                    self.assertEqual(self.respond(call)[0], 403)
        # A delegate with the three permissions still cannot deactivate the Factory itself.
        self.assertEqual(self.respond(self.lifecycle_calls(ids, ids["delegate"])["deactivate factory"])[0], 403)
        # Another Factory's rows look exactly like missing ones.
        for name, kwargs, missing in (
            ("deactivate operator", {"operator": ids["foreign_operator_id"]}, {"operator": uuid4()}),
            ("rotate credential", {"terminal": ids["foreign_terminal_id"]}, {"terminal": uuid4()}),
            ("deactivate membership", {"membership": ids["m_other_owner_b"]}, {"membership": uuid4()}),
        ):
            foreign = self.respond(self.lifecycle_calls(ids, ids["owner"], **kwargs)[name])
            absent = self.respond(self.lifecycle_calls(ids, ids["owner"], **missing)[name])
            with self.subTest(call=name):
                self.assertEqual(foreign[0], 404)
                self.assertEqual(foreign, absent)

    def test_factory_deactivation_waits_for_open_writes_and_later_writes_fail(self) -> None:
        ids = self.seed_lifecycle()
        first = self.request_session()
        first.execute(text("UPDATE batches SET product_name = 'writer' WHERE id = :b"), {"b": ids["batch_id"]})

        def deactivate(session: Session) -> str:
            lifecycle_service.deactivate_factory(
                session, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="stop")
            session.commit()
            return "deactivated"

        waited, outcome = self.run_while_first_is_open(first, deactivate)
        self.assertTrue(waited, "deactivation must wait for the write in flight")
        self.assertEqual(outcome, "deactivated")
        with self.assert_db_error("55000"):
            with self.request_session() as session:
                session.execute(text("UPDATE batches SET product_name = 'late' WHERE id = :b"), {"b": ids["batch_id"]})
        with self.Session() as session:
            self.assertEqual(session.get(Batch, ids["batch_id"]).product_name, "writer")

    def test_writes_wait_for_an_open_deactivation_and_then_fail(self) -> None:
        ids = self.seed_lifecycle()
        first = self.request_session()
        lifecycle_service.deactivate_factory(
            first, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="stop")

        def write(session: Session) -> str:
            try:
                session.execute(text("UPDATE batches SET product_name = 'late' WHERE id = :b"), {"b": ids["batch_id"]})
                session.commit()
                return "written"
            except DBAPIError as error:
                session.rollback()
                return error.orig.sqlstate

        waited, outcome = self.run_while_first_is_open(first, write)
        self.assertTrue(waited, "the write must wait for the open deactivation")
        self.assertEqual(outcome, "55000")

    def test_deactivation_does_not_lose_or_duplicate_a_contribution_in_flight(self) -> None:
        ids = self.seed_lifecycle()
        token = self.open_operator_session(ids)

        def deactivate(session: Session) -> None:
            lifecycle_service.deactivate_factory(
                session, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="stop")
            session.commit()

        with self.request_session() as db:
            principal = self.authenticate_request(db, ids, token)
            db.commit = db.flush  # keep the route's transaction open
            self.assertEqual(self.post_contribution(db, ids, principal), 201)
            del db.commit
            waited, _ = self.run_while_first_is_open(db, deactivate)
        self.assertTrue(waited, "deactivation did not wait for the contribution")
        self.assertEqual(self.production_state(ids), (1, True))
        with self.Session() as session:
            self.assertEqual(session.get(Factory, ids["factory_id"]).status, "INACTIVE")
        # The session was consumed, and nobody can use it on an inactive Factory.
        with self.request_session() as db, self.assertRaises(HTTPException):
            self.authenticate_request(db, ids, token)

    def test_operator_login_on_an_inactive_factory_is_generic_and_not_counted(self) -> None:
        ids = self.seed_lifecycle()
        self.serve(lambda db: lifecycle_service.deactivate_factory(
            db, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="stop"))
        now = datetime.now(timezone.utc)
        for attempt in range(7):
            pin = "1234" if attempt == 0 else "9999"
            with self.Session() as session:
                result = authenticate_operator(
                    session, factory_id=ids["factory_id"], operator_code="OP-1", pin=pin,
                    terminal_credential=ids["terminal_credential"], now=now + timedelta(seconds=attempt))
                session.commit()
            self.assertEqual((result.operator, result.locked, result.newly_locked), (None, False, False))
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(OperatorAuthThrottle)), 0)
            self.assertEqual(session.scalar(select(func.count()).select_from(Notification)), 0)
        self.serve(lambda db: lifecycle_service.reactivate_factory(
            db, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="reopen"))
        with self.Session() as session:
            result = authenticate_operator(
                session, factory_id=ids["factory_id"], operator_code="OP-1", pin="1234",
                terminal_credential=ids["terminal_credential"], now=now + timedelta(minutes=1))
            self.assertIsNotNone(result.operator)

    # Operators and Terminals

    def test_operator_deactivation_revokes_sessions_in_the_same_transaction(self) -> None:
        ids = self.seed_lifecycle()
        token = self.open_operator_session(ids)
        with self.request_session() as db:
            lifecycle_service.set_operator_status(
                db, actor_user_id=ids["delegate"], factory_id=ids["factory_id"],
                operator_id=ids["operator_id"], active=False, reason="left the company")
            # Still uncommitted: both the status and the revocation are in this transaction.
            self.assertEqual(self.operator_sessions_revoked(ids), [False])
            db.commit()
        self.assertEqual(self.operator_sessions_revoked(ids), [True])
        with self.request_session() as db, self.assertRaises(HTTPException):
            self.authenticate_request(db, ids, token)
        with self.assertRaises(ConflictError):
            self.serve(lambda db: lifecycle_service.set_operator_status(
                db, actor_user_id=ids["delegate"], factory_id=ids["factory_id"],
                operator_id=ids["operator_id"], active=False, reason="again"))
        self.serve(lambda db: lifecycle_service.set_operator_status(
            db, actor_user_id=ids["delegate"], factory_id=ids["factory_id"],
            operator_id=ids["operator_id"], active=True, reason="came back"))
        # Reactivation does not bring the old session back.
        self.assertEqual(self.operator_sessions_revoked(ids), [True])
        with self.request_session() as db, self.assertRaises(HTTPException):
            self.authenticate_request(db, ids, token)
        logs = self.audit_of(ids, "Operator")
        self.assertEqual([log.action for log in logs], ["operator.deactivated", "operator.reactivated"])
        self.assertEqual(logs[0].actor_user_id, ids["delegate"])
        self.assertEqual((logs[0].reason, logs[0].new_values), ("left the company", {"status": "INACTIVE"}))

    def test_operator_status_needs_permission_reason_and_is_enforced_without_the_service(self) -> None:
        ids = self.seed_lifecycle()
        for blank in (None, "", "  "):
            with self.assertRaises(ValueError):
                self.serve(lambda db: lifecycle_service.set_operator_status(
                    db, actor_user_id=ids["owner"], factory_id=ids["factory_id"],
                    operator_id=ids["operator_id"], active=False, reason=blank))
        with self.assertRaises(PermissionError):
            self.serve(lambda db: lifecycle_service.set_operator_status(
                db, actor_user_id=ids["nobody"], factory_id=ids["factory_id"],
                operator_id=ids["operator_id"], active=False, reason="r"))
        # Direct SQL still needs an actor with the right and a reason.
        self.open_operator_session(ids)
        for actor, reason, state in (
            (None, "r", "42501"), ("nobody", "r", "42501"), ("delegate", " ", "23514"),
        ):
            with self.subTest(actor=actor, reason=reason), self.assert_db_error(state):
                with self.acting(ids[actor] if actor else None, reason=reason) as session:
                    session.execute(text("UPDATE operators SET status = 'INACTIVE' WHERE id = :o"),
                                    {"o": ids["operator_id"]})
        self.assertEqual(self.operator_sessions_revoked(ids), [False])
        with self.acting(ids["owner"]) as session:
            session.execute(text("UPDATE operators SET status = 'INACTIVE' WHERE id = :o"),
                            {"o": ids["operator_id"]})
            session.commit()
        self.assertEqual(self.operator_sessions_revoked(ids), [True])

    def test_terminal_rotation_invalidates_sessions_and_the_old_credential(self) -> None:
        ids = self.seed_lifecycle()
        token = self.open_operator_session(ids)
        old_credential = ids["terminal_credential"]
        old_hash = terminal_hash_of(ids)
        new_credential = self.serve(lambda db: lifecycle_service.rotate_terminal_credential(
            db, actor_user_id=ids["delegate"], factory_id=ids["factory_id"],
            terminal_id=ids["terminal_id"], reason="lost tablet"))
        self.assertNotEqual(new_credential, old_credential)
        self.assertEqual(self.operator_sessions_revoked(ids), [True])
        with self.request_session() as db, self.assertRaises(HTTPException):
            self.authenticate_request(db, ids, token)
        now = datetime.now(timezone.utc)
        with self.Session() as session:
            old = authenticate_operator(session, factory_id=ids["factory_id"], operator_code="OP-1",
                                        pin="1234", terminal_credential=old_credential, now=now)
            new = authenticate_operator(session, factory_id=ids["factory_id"], operator_code="OP-1",
                                        pin="1234", terminal_credential=new_credential, now=now)
            session.commit()
        self.assertIsNone(old.operator)
        self.assertIsNotNone(new.operator)
        # The secret and both hashes never reach the audit trail.
        with self.Session() as session:
            trail = " ".join(
                f"{log.action} {log.old_values} {log.new_values} {log.reason}"
                for log in session.scalars(select(AuditLog))
            )
            notes = " ".join(n.message for n in session.scalars(select(Notification)))
            new_hash = session.get(Terminal, ids["terminal_id"]).credential_hash
        for secret in (new_credential, old_credential, old_hash, new_hash):
            self.assertNotIn(secret, trail)
            self.assertNotIn(secret, notes)
        logs = self.audit_of(ids, "Terminal")
        self.assertEqual([log.action for log in logs], ["terminal.credential_rotated"])
        self.assertEqual((logs[0].actor_user_id, logs[0].reason), (ids["delegate"], "lost tablet"))
        other = self.serve(lambda db: lifecycle_service.rotate_terminal_credential(
            db, actor_user_id=ids["owner"], factory_id=ids["factory_id"],
            terminal_id=ids["terminal_id"], reason="again"))
        self.assertNotIn(other, (old_credential, new_credential))

    def test_terminal_rotation_is_authorized_and_enforced_in_the_database(self) -> None:
        ids = self.seed_lifecycle()
        with self.assertRaises(PermissionError):
            self.serve(lambda db: lifecycle_service.rotate_terminal_credential(
                db, actor_user_id=ids["nobody"], factory_id=ids["factory_id"],
                terminal_id=ids["terminal_id"], reason="r"))
        for blank in (None, " "):
            with self.assertRaises(ValueError):
                self.serve(lambda db: lifecycle_service.rotate_terminal_credential(
                    db, actor_user_id=ids["owner"], factory_id=ids["factory_id"],
                    terminal_id=ids["terminal_id"], reason=blank))
        new_hash = issue_terminal_credential()[1]
        for actor, reason, state in ((None, "r", "42501"), ("nobody", "r", "42501"), ("delegate", "", "23514")):
            with self.subTest(actor=actor), self.assert_db_error(state):
                with self.acting(ids[actor] if actor else None, reason=reason) as session:
                    session.execute(text("UPDATE terminals SET credential_hash = :h WHERE id = :t"),
                                    {"h": new_hash, "t": ids["terminal_id"]})
        self.open_operator_session(ids)
        with self.acting(ids["owner"]) as session:
            session.execute(text("UPDATE terminals SET credential_hash = :h WHERE id = :t"),
                            {"h": new_hash, "t": ids["terminal_id"]})
            session.commit()
        self.assertEqual(self.operator_sessions_revoked(ids), [True])
        with self.acting(ids["owner"]) as session:
            session.execute(text("UPDATE terminals SET revoked_at = now() WHERE id = :t"), {"t": ids["terminal_id"]})
            session.commit()
        with self.assertRaises(ConflictError):
            self.serve(lambda db: lifecycle_service.rotate_terminal_credential(
                db, actor_user_id=ids["owner"], factory_id=ids["factory_id"],
                terminal_id=ids["terminal_id"], reason="r"))

    def test_rotation_response_shows_the_secret_once_and_is_not_cacheable(self) -> None:
        ids = self.seed_lifecycle()
        response = Response()
        with self.request_session() as db:
            body = lifecycle_routes.rotate_terminal_credential(
                factory_id=ids["factory_id"], terminal_id=ids["terminal_id"],
                payload=lifecycle_routes.ReasonBody(reason="because"), response=response,
                principal=SimpleNamespace(user_id=ids["owner"]), db=db)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(len(body["credential"]), 43)
        with self.Session() as session:
            self.assertNotEqual(session.get(Terminal, ids["terminal_id"]).credential_hash, body["credential"])

    # Memberships and the last Owner

    def test_membership_deactivation_is_delegable_but_never_over_an_owner(self) -> None:
        ids = self.seed_lifecycle()

        def change(actor, membership, *, active=False, reason="r"):
            return self.serve(lambda db: lifecycle_service.set_membership_status(
                db, actor_user_id=ids[actor], factory_id=ids["factory_id"],
                membership_id=ids[membership] if isinstance(membership, str) else membership,
                active=active, reason=reason))

        change("delegate", "m_member")
        with self.request_session() as db, self.assertRaises(LookupError):
            rbac_service.get_effective_permissions(db, actor_user_id=ids["member"], factory_id=ids["factory_id"])
        change("delegate", "m_member", active=True)
        with self.assertRaises(PermissionError):
            change("nobody", "m_member")
        with self.assertRaises(PermissionError):
            change("delegate", "m_owner2")
        with self.assert_db_error("42501", message="Owner"):
            with self.acting(ids["delegate"]) as session:
                session.execute(text("UPDATE memberships SET status = 'INACTIVE' WHERE id = :m"),
                                {"m": ids["m_owner2"]})
        with self.assertRaises(ValueError):
            change("owner", "m_member", reason=" ")
        with self.assertRaises(LookupError):
            change("owner", uuid4())
        with self.assertRaises(LookupError):
            change("owner", "m_other_owner_b")
        # An Owner may suspend another Owner, but never the last one.
        change("owner", "m_owner2")
        with self.assertRaises(ConflictError):
            change("owner", "m_owner")
        with self.assert_db_error("23514", message="at least one active Owner"):
            with self.acting(ids["owner"]) as session:
                session.execute(text("UPDATE memberships SET status = 'INACTIVE' WHERE id = :m"),
                                {"m": ids["m_owner"]})
        self.assertEqual(self.owners_left({"factory": ids["factory_id"]}), 1)
        logs = [log for log in self.audit_actions({"factory": ids["factory_id"]})
                if log.action == "membership.status_changed"]
        self.assertEqual(len(logs), 3)  # member off, member on, owner2 off
        self.assertEqual(sorted(log.new_values["status"] for log in logs), ["ACTIVE", "INACTIVE", "INACTIVE"])

    def test_the_last_owner_survives_user_status_changes_by_any_path(self) -> None:
        ids = self.seed_lifecycle()
        deactivate_user = "UPDATE users SET status = 'INACTIVE' WHERE id = :u"
        with self.request_session() as session:
            session.execute(text(deactivate_user), {"u": ids["owner2"]})
            session.commit()  # two Owners: one may go
        with self.assert_db_error("23514", message="at least one active Owner"):
            with self.request_session() as session:
                session.execute(text(deactivate_user), {"u": ids["owner"]})
        with self.assert_db_error("23514", message="at least one active Owner"):
            with self.request_session() as session:
                session.execute(text("UPDATE users SET status = 'SUSPENDED' WHERE id = :u"), {"u": ids["owner"]})
        # The protection follows the account: this user is the sole Owner of Factory B,
        # although here they are only a viewer.
        with self.assert_db_error("23514", message="at least one active Owner"):
            with self.request_session() as session:
                session.execute(text(deactivate_user), {"u": ids["other_owner"]})
        with self.Session() as session:
            self.assertEqual(session.get(User, ids["owner"]).status, "ACTIVE")
            self.assertEqual(session.get(User, ids["owner2"]).status, "INACTIVE")

    def test_two_owners_cannot_deactivate_each_others_accounts_concurrently(self) -> None:
        ids = self.seed_lifecycle()
        deactivate_user = "UPDATE users SET status = 'INACTIVE' WHERE id = :u"
        first = self.request_session()
        first.execute(text(deactivate_user), {"u": ids["owner2"]})

        def second_work(session: Session) -> str:
            try:
                session.execute(text(deactivate_user), {"u": ids["owner"]})
                session.commit()
                return "changed"
            except DBAPIError as error:
                session.rollback()
                return error.orig.sqlstate

        waited, outcome = self.run_while_first_is_open(first, second_work)
        self.assertTrue(waited, "the second account change must queue behind the first")
        self.assertEqual(outcome, "23514")
        with self.Session() as session:
            active = session.scalar(select(func.count()).select_from(User).where(
                User.id.in_((ids["owner"], ids["owner2"])), User.status == "ACTIVE"))
        self.assertEqual(active, 1)

    def test_two_owners_suspending_each_other_serialize_without_deadlock(self) -> None:
        ids = self.seed_lifecycle()
        first = self.request_session()
        lifecycle_service.set_membership_status(
            first, actor_user_id=ids["owner"], factory_id=ids["factory_id"],
            membership_id=ids["m_owner2"], active=False, reason="swap")

        def second_work(session: Session) -> str:
            try:
                lifecycle_service.set_membership_status(
                    session, actor_user_id=ids["owner2"], factory_id=ids["factory_id"],
                    membership_id=ids["m_owner"], active=False, reason="swap")
                session.commit()
                return "changed"
            except (LookupError, PermissionError, ConflictError) as error:
                session.rollback()
                return type(error).__name__

        waited, outcome = self.run_while_first_is_open(first, second_work)
        self.assertTrue(waited, "the second Owner must wait for the first change")
        self.assertEqual(outcome, "LookupError")  # owner2 is no longer a member once the first commits
        self.assertEqual(self.owners_left({"factory": ids["factory_id"]}), 1)

    # Catalog, Owner rename and the barrier's coverage

    def test_catalog_groups_admin_permissions_and_roles_manage_is_owner_exclusive(self) -> None:
        ids = self.seed_lifecycle()
        with self.request_session() as db:
            catalog = {item["code"]: item for item in rbac_service.list_permission_catalog(
                db, actor_user_id=ids["nobody"], factory_id=ids["factory_id"])}
        for code in ("operators.manage", "terminals.manage", "memberships.manage", "roles.manage"):
            self.assertEqual(catalog[code]["category"], "ADMIN")
        self.assertTrue(catalog["roles.manage"]["owner_exclusive"])
        self.assertFalse(catalog["operators.manage"]["owner_exclusive"])
        owner = dict(actor_user_id=ids["owner"], factory_id=ids["factory_id"])
        with self.request_session() as db:
            with self.assertRaises(ValueError):
                rbac_service.set_role_permissions(
                    db, role_id=ids["delegate_role_id"], permission_codes=["roles.manage"], reason="r", **owner)
            db.rollback()
            with self.assertRaises(ValueError):
                rbac_service.create_role(
                    db, name="X", description=None, permission_codes=["roles.manage"], reason="r", **owner)
            db.rollback()
            self.assertIn("roles.manage", rbac_service.get_effective_permissions(db, **owner).permission_codes)
        with self.assert_db_error("23514", message="exclusive to the Owner"):
            with self.request_session() as session:
                session.execute(text(
                    "INSERT INTO role_permissions (id, role_id, permission_id) "
                    "SELECT gen_random_uuid(), :r, id FROM permissions WHERE code = 'roles.manage'"),
                    {"r": ids["viewer_role_id"]})

    def test_owner_role_rename_is_audited_unique_and_keeps_its_identity(self) -> None:
        ids = self.seed_lifecycle()
        owner = dict(actor_user_id=ids["owner"], factory_id=ids["factory_id"], role_id=ids["owner_role_id"])
        with self.assertRaises(ConflictError):
            self.serve(lambda db: rbac_service.update_role(
                db, name="delegado", description=None, description_given=False, reason="r", **owner))
        self.serve(lambda db: rbac_service.update_role(
            db, name="Propietario", description=None, description_given=False, reason="branding", **owner))
        with self.Session() as session:
            role = session.get(Role, ids["owner_role_id"])
            self.assertEqual((role.name, role.system_key), ("Propietario", "OWNER"))
        with self.request_session() as db:  # the renamed role still authorizes its members
            rbac_service.list_roles(db, actor_user_id=ids["owner"], factory_id=ids["factory_id"])
        logs = [log for log in self.audit_actions({"factory": ids["factory_id"]}) if log.action == "role.updated"]
        self.assertEqual((logs[0].old_values["name"], logs[0].new_values["name"]), ("Titular", "Propietario"))
        with self.assert_db_error("55000"):
            with self.acting(ids["owner"]) as session:
                session.execute(text("UPDATE roles SET system_key = NULL WHERE id = :r"), {"r": ids["owner_role_id"]})

    def test_a_second_concurrent_deactivation_gets_a_clean_conflict(self) -> None:
        ids = self.seed_lifecycle()
        first = self.request_session()
        lifecycle_service.deactivate_factory(
            first, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="one")

        def second_work(session: Session) -> str:
            try:
                lifecycle_service.deactivate_factory(
                    session, actor_user_id=ids["owner2"], factory_id=ids["factory_id"], reason="two")
                session.commit()
                return "deactivated twice"
            except ConflictError:
                session.rollback()
                return "ConflictError"

        waited, outcome = self.run_while_first_is_open(first, second_work)
        self.assertTrue(waited, "the second deactivation must wait for the first")
        self.assertEqual(outcome, "ConflictError")
        self.assertEqual([log.action for log in self.audit_of(ids, "Factory")], ["factory.deactivated"])

    def test_membership_change_waits_for_role_changes_and_authorizes_again(self) -> None:
        ids = self.seed_lifecycle()
        first = self.request_session()
        rbac_service.set_role_permissions(
            first, actor_user_id=ids["owner"], factory_id=ids["factory_id"],
            role_id=ids["delegate_role_id"], permission_codes=[], reason="take the rights away")

        def second_work(session: Session) -> str:
            try:
                lifecycle_service.set_membership_status(
                    session, actor_user_id=ids["delegate"], factory_id=ids["factory_id"],
                    membership_id=ids["m_member"], active=False, reason="late")
                session.commit()
                return "changed"
            except PermissionError:
                session.rollback()
                return "PermissionError"

        waited, outcome = self.run_while_first_is_open(first, second_work)
        self.assertTrue(waited, "the membership change must wait for the open role change")
        self.assertEqual(outcome, "PermissionError")

    def test_only_an_owner_can_reactivate_a_factory_even_with_every_other_permission(self) -> None:
        """Direct SQL: a role holding factory.settings.manage and the admin rights is not enough."""
        ids = self.seed_lifecycle()
        with self.Session() as session:
            permission_id = session.scalar(
                select(Permission.id).where(Permission.code == "factory.settings.manage")
            )
            self.assertIsNotNone(permission_id)
            session.add(RolePermission(role_id=ids["delegate_role_id"], permission_id=permission_id))
            session.commit()
        self.serve(lambda db: lifecycle_service.deactivate_factory(
            db, actor_user_id=ids["owner"], factory_id=ids["factory_id"], reason="stop"))
        for actor in ("delegate", "nobody", "outsider", None):
            with self.subTest(actor=actor), self.assert_db_error("42501"):
                with self.acting(ids[actor] if actor else None, reason="reopen") as session:
                    session.execute(text("UPDATE factories SET status = 'ACTIVE' WHERE id = :f"),
                                    {"f": ids["factory_id"]})
        with self.Session() as session:
            self.assertEqual(session.get(Factory, ids["factory_id"]).status, "INACTIVE")
        with self.acting(ids["owner"], reason="reopen") as session:
            session.execute(text("UPDATE factories SET status = 'ACTIVE' WHERE id = :f"), {"f": ids["factory_id"]})
            session.commit()
        with self.Session() as session:
            self.assertEqual(session.get(Factory, ids["factory_id"]).status, "ACTIVE")

    def test_every_factory_scoped_table_has_the_write_barrier(self) -> None:
        expected = {
            table.name for table in Base.metadata.tables.values()
            if ("factory_id" in table.c or table.name in ("payments", "role_permissions"))
            and table.name not in ("factories", "audit_logs")
        }
        with self.engine.connect() as connection:
            guarded = set(connection.execute(text(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE t.tgname = 'traza_000_factory_active' AND n.nspname = current_schema()"
            )).scalars())
        self.assertEqual(guarded, expected)
        for table in ("factories", "audit_logs", "users", "permissions", "auth_sessions"):
            self.assertNotIn(table, guarded)
        self.assertGreaterEqual(len(guarded), 20)

    # --- Block 7A: account registration and sign-in lockout --------------------

    GOOD_PASSWORD = "Abcdefg!"

    @contextmanager
    def http_client(self):
        """The real application, with its database dependency pointed at the temp schema."""
        def override():
            session = sessionmaker(self.engine, autoflush=False, autocommit=False)()
            try:
                yield session
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        app.dependency_overrides[get_db] = override
        try:
            yield TestClient(app, raise_server_exceptions=False)
        finally:
            app.dependency_overrides.pop(get_db, None)

    def register_payload(self, **overrides) -> dict[str, str]:
        payload = {"email": "Ana.Perez@Example.com", "display_name": "Ana Pérez", "password": self.GOOD_PASSWORD}
        payload.update(overrides)
        return payload

    def account_rows(self) -> list[User]:
        with self.Session() as session:
            return list(session.scalars(select(User).order_by(User.created_at)))

    def test_registration_creates_a_normalized_active_account(self) -> None:
        with self.http_client() as client:
            response = client.post("/auth/register", json=self.register_payload(email="  Ana.Perez@Example.COM "))
        self.assertEqual(response.status_code, 201)
        rows = self.account_rows()
        self.assertEqual(len(rows), 1)
        user = rows[0]
        self.assertEqual((user.email, user.display_name, user.status), ("ana.perez@example.com", "Ana Pérez", "ACTIVE"))
        self.assertNotIn(self.GOOD_PASSWORD, user.password_hash)
        self.assertTrue(user.password_hash.startswith("scrypt$"))
        self.assertNotIn("id", response.json())
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Factory)), 0)
            self.assertEqual(session.scalar(select(func.count()).select_from(Membership)), 0)

    def test_a_registered_account_signs_in_whatever_the_email_case(self) -> None:
        with self.http_client() as client:
            client.post("/auth/register", json=self.register_payload())
            for typed in ("ana.perez@example.com", "ANA.PEREZ@EXAMPLE.COM", " Ana.Perez@Example.com "):
                with self.subTest(email=typed):
                    login = client.post("/auth/login", json={"email": typed, "password": self.GOOD_PASSWORD})
                    self.assertEqual(login.status_code, 200)
                    me = client.get("/auth/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"})
                    self.assertEqual(me.json()["email"], "ana.perez@example.com")
            wrong = client.post("/auth/login", json={"email": "ana.perez@example.com", "password": "Wrong-pass1"})
            self.assertEqual(wrong.status_code, 401)

    def test_a_repeated_email_gets_the_same_answer_and_creates_nothing(self) -> None:
        with self.http_client() as client:
            first = client.post("/auth/register", json=self.register_payload())
            existing = self.account_rows()[0]
            repeats = [
                client.post("/auth/register", json=self.register_payload()),
                client.post("/auth/register", json=self.register_payload(email="ANA.PEREZ@EXAMPLE.COM", display_name="Impostor")),
                client.post("/auth/register", json=self.register_payload(email="  ana.perez@example.com  ", password="Different1!")),
            ]
        for repeat in repeats:
            self.assertEqual(repeat.status_code, first.status_code)
            self.assertEqual(repeat.json(), first.json())
            self.assertEqual(set(repeat.headers) - {"date"}, set(first.headers) - {"date"})
        rows = self.account_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].id, rows[0].display_name, rows[0].password_hash),
                         (existing.id, existing.display_name, existing.password_hash))

    def test_validation_failures_are_422_and_never_echo_the_password(self) -> None:
        bad = {
            "weak": self.register_payload(email="w@example.com", password="abcdefgh"),
            "short": self.register_payload(email="s@example.com", password="Ab1!"),
            "email as password": self.register_payload(email="Same@Example.com", password="same@example.com"),
            "bad email": self.register_payload(email="not-an-email"),
            "blank name": self.register_payload(email="b@example.com", display_name="   "),
            "long name": self.register_payload(email="l@example.com", display_name="x" * 121),
            "missing field": {"email": "m@example.com"},
        }
        with self.http_client() as client:
            for label, payload in bad.items():
                with self.subTest(case=label):
                    response = client.post("/auth/register", json=payload)
                    self.assertEqual(response.status_code, 422)
                    self.assertNotIn(payload.get("password", "\0"), response.text)
            oversized = client.post("/auth/register", json=self.register_payload(email="o@example.com", password="Ab!" * 400))
            self.assertEqual(oversized.status_code, 422)
        self.assertEqual(self.account_rows(), [])

    def test_validation_errors_on_auth_routes_never_contain_the_password(self) -> None:
        secret = "Sup3r-Secret-Value!"
        long_secret = "Ab!" + "x" * 1100
        cases = (
            ("/auth/register", {"email": "a@example.com", "password": secret}),  # display_name missing
            ("/auth/register", {"email": "a@example.com", "display_name": "A", "password": long_secret}),
            ("/auth/register", {"display_name": "A", "password": secret}),  # email missing
            ("/auth/register", {"email": 123, "display_name": "A", "password": secret}),
            ("/auth/login", {"password": secret}),  # email missing
            ("/auth/login", {"email": "a@example.com", "password": long_secret}),
            ("/auth/login", {"email": "", "password": secret}),
        )
        with self.http_client() as client:
            for path, payload in cases:
                with self.subTest(path=path, fields=sorted(payload)):
                    response = client.post(path, json=payload)
                    self.assertEqual(response.status_code, 422)
                    for value in (secret, long_secret[:40]):
                        self.assertNotIn(value, response.text)
                    detail = response.json()["detail"]
                    self.assertTrue(detail)
                    for item in detail:
                        self.assertNotIn("input", item)
                        self.assertTrue({"loc", "msg", "type"} <= set(item))
        self.assertEqual(self.account_rows(), [])

    def test_operator_login_validation_errors_never_contain_the_pin_or_the_terminal_credential(self) -> None:
        ids = self.seed_factory()
        credential = ids["terminal_credential"]
        headers = {"X-Terminal-Credential": credential}
        base = {"factory_id": str(ids["factory_id"]), "operator_code": "OP-1", "pin": "4827"}
        cases = {
            "pin not four digits": ({**base, "pin": "48a7"}, headers),
            "pin too long": ({**base, "pin": "482799"}, headers),
            "operator code missing": ({k: v for k, v in base.items() if k != "operator_code"}, headers),
            "factory id invalid": ({**base, "factory_id": "not-a-uuid"}, headers),
            "terminal header missing": (base, {}),
        }
        with self.http_client() as client:
            for label, (payload, sent_headers) in cases.items():
                with self.subTest(case=label):
                    response = client.post("/operators/login", json=payload, headers=sent_headers)
                    self.assertEqual(response.status_code, 422)
                    for secret in (payload.get("pin"), credential, "4827"):
                        if secret:
                            self.assertNotIn(secret, response.text)
                    for item in response.json()["detail"]:
                        self.assertNotIn("input", item)
            # The route class changes nothing for valid requests.
            valid = client.post("/operators/login", json={**base, "pin": "1234"}, headers=headers)
            self.assertEqual(valid.status_code, 200)
            wrong = client.post("/operators/login", json={**base, "pin": "9999"}, headers=headers)
            self.assertEqual(wrong.status_code, 401)

    def test_the_database_rejects_emails_that_differ_only_by_case_or_spaces(self) -> None:
        with self.Session() as session:
            session.add(User(email="Ana@Example.com", display_name="Ana", password_hash="h", status="ACTIVE"))
            session.commit()
        for email in ("ana@example.com", "ANA@EXAMPLE.COM", "  ana@example.com "):
            with self.subTest(email=email), self.assert_db_error("23505", constraint="uq_users_email_normalized"):
                with self.Session() as session:
                    session.add(User(email=email, display_name="Other", password_hash="h", status="ACTIVE"))
                    session.commit()
        with self.assert_db_error("23514", constraint="ck_users_display_name_not_blank"):
            with self.Session() as session:
                session.add(User(email="blank@example.com", display_name="  ", password_hash="h", status="ACTIVE"))
                session.commit()
        with self.assert_db_error("23502"):
            with self.Session() as session:
                session.execute(text("INSERT INTO users (id, email, password_hash, status) "
                                     "VALUES (gen_random_uuid(), 'n@example.com', 'h', 'ACTIVE')"))

    def test_concurrent_registrations_of_one_email_leave_one_account(self) -> None:
        barrier = threading.Barrier(6, timeout=60)

        def attempt(index: int) -> bool:
            with self.Session() as session:
                barrier.wait(timeout=60)
                created = register_account(
                    session, email=("Race@Example.com" if index % 2 else " race@example.COM"),
                    display_name=f"Person {index}", password=self.GOOD_PASSWORD)
                session.commit()
                return created

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = [future.result(timeout=120) for future in [pool.submit(attempt, i) for i in range(6)]]
        self.assertEqual(sorted(outcomes), [False] * 5 + [True])
        self.assertEqual([row.email for row in self.account_rows()], ["race@example.com"])

    def test_a_rolled_back_registration_leaves_no_account_and_the_email_stays_free(self) -> None:
        with self.Session() as session:
            self.assertTrue(register_account(session, email="r@example.com", display_name="R", password=self.GOOD_PASSWORD))
            session.rollback()
        self.assertEqual(self.account_rows(), [])
        with self.Session() as session:
            self.assertTrue(register_account(session, email="r@example.com", display_name="R", password=self.GOOD_PASSWORD))
            session.commit()

    def test_inactive_accounts_cannot_sign_in_and_nothing_locks_them_out(self) -> None:
        with self.http_client() as client:
            client.post("/auth/register", json=self.register_payload(email="gone@example.com"))
            with self.Session() as session:
                session.execute(text("UPDATE users SET status = 'INACTIVE' WHERE email = 'gone@example.com'"))
                session.commit()
            for _ in range(8):
                response = client.post("/auth/login", json={"email": "gone@example.com", "password": self.GOOD_PASSWORD})
                self.assertEqual(response.status_code, 401)
            with self.Session() as session:
                session.execute(text("UPDATE users SET status = 'ACTIVE' WHERE email = 'gone@example.com'"))
                session.commit()
            ok = client.post("/auth/login", json={"email": "GONE@example.com", "password": self.GOOD_PASSWORD})
            self.assertEqual(ok.status_code, 200)

    def test_repeated_wrong_passwords_never_lock_a_valid_account(self) -> None:
        with self.http_client() as client:
            client.post("/auth/register", json=self.register_payload(email="steady@example.com"))
            for _ in range(12):
                wrong = client.post("/auth/login", json={"email": "steady@example.com", "password": "Wrong-pass1"})
                self.assertEqual(wrong.status_code, 401)
            ok = client.post("/auth/login", json={"email": "steady@example.com", "password": self.GOOD_PASSWORD})
            self.assertEqual(ok.status_code, 200)
        with self.engine.connect() as connection:
            tables = set(connection.execute(text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")).scalars())
        self.assertNotIn("account_login_throttles", tables)

    def test_registration_migration_backfills_names_and_refuses_duplicates(self) -> None:
        """0005 applied to a database built by 0001 to 0004, in its own temporary schema."""
        schema = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(self.url, connect_args={"options": f"-csearch_path={schema}"})
        self.addCleanup(engine.dispose)
        self.addCleanup(self._drop_schema, schema)
        with engine.begin() as connection:
            self.assertEqual(connection.execute(text("SELECT current_database(), current_schema()")).one(), ("traza_test", schema))
            with Operations.context(MigrationContext.configure(connection)):
                for name in ("0001_initial_schema.py", "0002_postgresql_triggers.py", "0003_rbac.py", "0004_lifecycle.py"):
                    self.load_revision(name).upgrade()
            connection.execute(text("INSERT INTO users (id, email, password_hash, status) VALUES "
                                    "(gen_random_uuid(), 'maria@example.com', 'h', 'ACTIVE'), "
                                    "(gen_random_uuid(), '@odd.example', 'h', 'ACTIVE')"))
            connection.execute(text("INSERT INTO users (id, email, password_hash, status) VALUES "
                                    "(gen_random_uuid(), 'Dup@Example.com', 'h', 'ACTIVE'), "
                                    "(gen_random_uuid(), 'dup@example.com ', 'h', 'ACTIVE')"))
        with self.assertRaisesRegex(Exception, "no data was changed"):
            with engine.begin() as connection:
                with Operations.context(MigrationContext.configure(connection)):
                    self.load_revision("0005_accounts.py").upgrade()
        with engine.connect() as connection:
            columns = set(connection.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'users'")).scalars())
            self.assertNotIn("display_name", columns)
            self.assertEqual(connection.execute(text("SELECT count(*) FROM users")).scalar_one(), 4)
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM users WHERE email LIKE 'dup%' OR email LIKE 'Dup%'"))
            with Operations.context(MigrationContext.configure(connection)):
                self.load_revision("0005_accounts.py").upgrade()
        with engine.connect() as connection:
            names = dict(connection.execute(text("SELECT email, display_name FROM users")).all())
            self.assertEqual(names, {"maria@example.com": "maria", "@odd.example": "User"})
            indexes = set(connection.execute(text(
                "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")).scalars())
            self.assertIn("uq_users_email_normalized", indexes)

    def load_revision(self, filename: str):
        path = os.path.join(BACKEND_ROOT, "migrations", "versions", filename)
        spec = importlib.util.spec_from_file_location(os.path.splitext(filename)[0], path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _drop_schema(self, schema: str) -> None:
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


if __name__ == "__main__":
    unittest.main()
