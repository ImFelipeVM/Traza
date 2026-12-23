"""Shared fixtures of the Block 9 HTTP and integration tests (temporary schema in ``traza_test`` only).

``ProductionHarness`` gives each test a clean schema, an Owner who created a Factory through the API,
ordinary members with or without ``operations.manage``, and helpers that seed production rows directly.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select

from tests import test_factories_postgresql as factories_harness
from tests import test_postgresql_integrity as harness
from tests._code_keys import operator_rows

from app.models import (
    Batch, BatchVariant, CompensationStatement, CompensationStatementItem, Contribution, Membership,
    Operation, OperationVariant, Permission, Role, RolePermission, Terminal, User,
)


class ProductionHarness(unittest.TestCase):
    _Integrity = harness.PostgreSQLIntegrityTests
    _Factories = factories_harness.FactoryPostgreSQLTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    assert_db_error = _Integrity.assert_db_error
    run_while_first_is_open = _Integrity.run_while_first_is_open
    PASSWORD = _Factories.PASSWORD
    BODY = _Factories.BODY
    sign_in = _Factories.sign_in
    create = _Factories.create
    user_id = _Factories.user_id
    del _Integrity, _Factories

    # Accounts and Factories

    def owner_world(self, client, *, email: str = "ana@example.com", key: str = "key-1") -> tuple[dict, str]:
        """Sign in, create a Factory through the API and return (headers, factory id)."""
        auth = self.sign_in(client, email)
        created = self.create(client, auth, key=key)
        self.assertEqual(created.status_code, 201, created.text)
        return auth, created.json()["id"]

    def member(self, client, factory_id: str, email: str, *, permissions: tuple[str, ...] = ()) -> dict:
        """An ordinary member whose role holds exactly the given permissions."""
        auth = self.sign_in(client, email)
        with self.Session() as session:
            role = Role(id=uuid4(), factory_id=UUID(factory_id), name=f"Role {uuid4().hex[:6]}")
            session.add(role)
            session.flush()
            for code in permissions:
                permission = session.scalar(select(Permission).where(Permission.code == code))
                if permission is None:
                    permission = Permission(id=uuid4(), code=code, description=code)
                    session.add(permission)
                    session.flush()
                session.add(RolePermission(id=uuid4(), role_id=role.id, permission_id=permission.id))
            session.add(Membership(
                user_id=session.scalar(select(User.id).where(User.email == email)),
                factory_id=UUID(factory_id), role_id=role.id, status="ACTIVE"))
            session.commit()
        return auth

    def bulk_members(self, factory_id: str, count: int, *, permissions: tuple[str, ...] = ()) -> list[UUID]:
        """``count`` distinct users sharing one role with the permissions (no sign-in: for service-level tests).

        Concurrent creations by *different* actors are the only way to exercise the Factory's own
        locks, because one actor's membership lock already serializes that actor's requests.
        """
        with self.Session() as session:
            role = Role(id=uuid4(), factory_id=UUID(factory_id), name=f"Role {uuid4().hex[:6]}")
            session.add(role)
            session.flush()
            for code in permissions:
                permission = session.scalar(select(Permission).where(Permission.code == code))
                if permission is None:
                    permission = Permission(id=uuid4(), code=code, description=code)
                    session.add(permission)
                    session.flush()
                session.add(RolePermission(id=uuid4(), role_id=role.id, permission_id=permission.id))
            users = []
            for _ in range(count):
                user = User(id=uuid4(), email=f"{uuid4().hex}@example.test", display_name="U",
                            password_hash="x", status="ACTIVE")
                session.add(user)
                session.flush()
                session.add(Membership(user_id=user.id, factory_id=UUID(factory_id), role_id=role.id,
                                       status="ACTIVE"))
                users.append(user.id)
            session.commit()
        return users

    # Production rows

    def new_batch(self, client, auth: dict, factory_id: str, **overrides):
        body = {
            "reference_code": "REF-1", "product_name": "Jeans", "customer_name": "Cliente",
            "variants": [{"name": "Azul", "quantity": 60}, {"name": "Negro", "quantity": 40}],
        }
        body.update(overrides)
        return client.post(f"/factories/{factory_id}/batches", json=body, headers=auth)

    def seed_operation(self, factory_id: str, batch_id: str, *, name: str = "Costura",
                       targets: dict[str, int] | None = None, status: str = "OPEN") -> dict:
        """An operation over the batch's variants (all of them at full quantity unless ``targets``)."""
        with self.Session() as session:
            variants = list(session.scalars(
                select(BatchVariant).where(BatchVariant.batch_id == UUID(batch_id)).order_by(BatchVariant.name)))
            operation = Operation(id=uuid4(), factory_id=UUID(factory_id), batch_id=UUID(batch_id),
                                  name=name, status=status)
            session.add(operation)
            session.flush()
            made = {}
            for variant in variants:
                target = (targets or {}).get(variant.name, variant.quantity)
                if target is None:
                    continue
                row = OperationVariant(
                    id=uuid4(), factory_id=UUID(factory_id), batch_id=UUID(batch_id),
                    operation_id=operation.id, batch_variant_id=variant.id, target_quantity=target)
                session.add(row)
                made[variant.name] = row.id
            session.commit()
            return {"operation_id": operation.id, "variants": made}

    def seed_workers(self, factory_id: str, *, operator_name: str = "Marta", terminal_name: str = "Taller") -> dict:
        with self.Session() as session:
            operator_id, terminal_id = uuid4(), uuid4()
            session.add_all(operator_rows(
                operator_code=f"OP-{uuid4().hex[:6]}", id=operator_id, factory_id=UUID(factory_id),
                name=operator_name, pin_hash="x", status="ACTIVE"))
            session.add(Terminal(id=terminal_id, factory_id=UUID(factory_id), name=terminal_name,
                                 status="ACTIVE", credential_hash=uuid4().hex))
            session.commit()
        return {"operator_id": operator_id, "terminal_id": terminal_id}

    def add_contribution(self, factory_id: str, operation_variant_id: UUID, workers: dict, quantity: int,
                         *, status: str = "ACTIVE") -> UUID:
        with self.Session() as session:
            contribution = Contribution(
                id=uuid4(), factory_id=UUID(factory_id), operation_variant_id=operation_variant_id,
                operator_id=workers["operator_id"], terminal_id=workers["terminal_id"],
                quantity=quantity, status=status)
            session.add(contribution)
            session.commit()
            return contribution.id

    def settle(self, factory_id: str, contribution_id: UUID, operator_id: UUID, quantity: int = 1) -> UUID:
        """Put a contribution in a compensation statement (what Block 10 will do); returns the statement id."""
        statement_id = uuid4()
        with self.Session() as session:
            session.add(CompensationStatement(
                id=statement_id, factory_id=UUID(factory_id), operator_id=operator_id,
                period_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
                period_end=datetime(2026, 1, 8, tzinfo=timezone.utc), total_amount=Decimal("1.00"),
                status="GENERATED", generated_by_user_id=self.user_id()))
            session.commit()
            session.add(CompensationStatementItem(
                factory_id=UUID(factory_id), statement_id=statement_id, operator_id=operator_id,
                contribution_id=contribution_id, applied_rate=Decimal("1.00"), quantity=quantity,
                amount=Decimal("1.00")))
            session.commit()
        return statement_id

    # Operators over HTTP

    PIN = "4827"

    def operator_world(self, client, auth: dict, factory_id: str, *, name: str = "Carlos") -> dict:
        """A Terminal and an activated Operator created through the API; returns what a login needs."""
        terminal = client.post(f"/factories/{factory_id}/terminals", headers=auth, json={"name": f"Tablet {uuid4().hex[:4]}"})
        self.assertEqual(terminal.status_code, 201, terminal.text)
        operator = client.post(f"/factories/{factory_id}/operators", headers=auth, json={"name": name})
        self.assertEqual(operator.status_code, 201, operator.text)
        secret = terminal.json()["credential"]
        activated = client.post(
            "/operators/activate", headers={"X-Terminal-Credential": secret},
            json={"factory_id": factory_id, "operator_code": operator.json()["code"], "pin": self.PIN,
                  "pin_confirmation": self.PIN})
        self.assertEqual(activated.status_code, 200, activated.text)
        return {"factory": factory_id, "code": operator.json()["code"], "secret": secret,
                "operator_id": UUID(operator.json()["id"]), "terminal_id": UUID(terminal.json()["id"])}

    def operator_login(self, client, world: dict) -> dict:
        response = client.post(
            "/operators/login", headers={"X-Terminal-Credential": world["secret"]},
            json={"factory_id": world["factory"], "operator_code": world["code"], "pin": self.PIN})
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['access_token']}",
                "X-Terminal-Credential": world["secret"]}

    def contribute(self, client, headers: dict, operation_variant_id, quantity: int = 1, request_id=None):
        return client.post(
            f"/operation-variants/{operation_variant_id}/contributions", headers=headers,
            json={"quantity": quantity, "client_request_id": str(request_id or uuid4())})


# Deterministic lock tests ---------------------------------------------------------------------------

import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from sqlalchemy import event, text  # noqa: E402


class Hold:
    """Stops ONE thread at a chosen statement while it keeps every lock it has taken so far.

    ``Hold(engine, "INSERT INTO contributions")`` stops the bound thread just before that statement;
    ``after=True`` stops it right after the statement ran (its row locks are then held, nothing committed).
    The thread calls ``bind()`` first, so no other thread is ever stopped. Release it with ``go.set()``.
    """

    def __init__(self, engine, marker: str, *, after: bool = False) -> None:
        self.engine, self.marker, self.after = engine, marker, after
        self.arrived, self.go = threading.Event(), threading.Event()
        self.ident: int | None = None
        self.seen = False
        self.name = "after_cursor_execute" if after else "before_cursor_execute"

    def bind(self) -> None:
        self.ident = threading.get_ident()

    def _stop(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if threading.get_ident() != self.ident or self.seen or self.marker not in statement:
            return
        self.seen = True
        self.arrived.set()
        if not self.go.wait(30):
            raise TimeoutError("the stopped flow was never released")

    def __enter__(self) -> "Hold":
        event.listen(self.engine, self.name, self._stop)
        return self

    def __exit__(self, *exc) -> None:
        self.go.set()
        event.remove(self.engine, self.name, self._stop)


class Flow:
    """Runs ``work(session)`` (or ``work()`` when ``session=False``) in its own thread and commits it."""

    def __init__(self, test, work, hold: Hold | None = None, *, session: bool = True) -> None:
        self.test, self.work, self.hold, self.with_session = test, work, hold, session
        self.pid: int | None = None
        self.result = None
        self.error: BaseException | None = None
        self.done, self.ready = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            if self.hold is not None:
                self.hold.bind()
            if not self.with_session:
                self.ready.set()
                self.result = self.work()
                return
            with self.test.Session() as session:
                self.pid = session.execute(text("SELECT pg_backend_pid()")).scalar_one()
                self.ready.set()
                try:
                    self.result = self.work(session)
                    session.commit()
                except BaseException as exc:  # noqa: BLE001 - recorded for the assertions
                    session.rollback()
                    self.error = exc
        except BaseException as exc:  # noqa: BLE001
            self.error = exc
        finally:
            self.ready.set()
            self.done.set()

    def start(self) -> "Flow":
        self.thread.start()
        self.ready.wait(15)
        return self

    def join(self, timeout: float = 30) -> None:
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise AssertionError("a flow never finished (a lock was not released)")

    @property
    def sqlstate(self) -> str | None:
        orig = getattr(self.error, "orig", None)
        return getattr(orig, "sqlstate", None)

    @property
    def message(self) -> str:
        return str(self.error) if self.error is not None else ""


def blocked_by(test, holder: Flow) -> list[int]:
    """Backends that PostgreSQL reports as waiting for the holder's backend right now."""
    with test.engine.connect() as observer:
        return list(observer.execute(
            text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid))"),
            {"h": holder.pid}).scalars())


def wait_blocked(test, holder: Flow, *others: Flow, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if blocked_by(test, holder):
            return True
        if others and all(flow.done.is_set() for flow in others):
            return False
        time.sleep(0.02)
    return False


class Trace:
    """Records, for the bound thread only, every row lock a flow asks for, in the order it asks."""

    PATTERN = re.compile(r"FROM\s+(\w+).*?\sFOR\s+(NO KEY UPDATE|UPDATE|SHARE|KEY SHARE)\b", re.DOTALL)

    def __init__(self, engine) -> None:
        self.engine = engine
        self.ident: int | None = None
        self.locks: list[tuple[str, str]] = []

    def bind(self) -> None:
        self.ident = threading.get_ident()

    def _see(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if threading.get_ident() != self.ident:
            return
        if "pg_advisory_xact_lock" in statement:
            self.locks.append(("advisory", "request"))
            return
        found = self.PATTERN.search(statement)
        if found and statement.lstrip().upper().startswith("SELECT"):
            self.locks.append((found.group(1), found.group(2)))

    def __enter__(self) -> "Trace":
        event.listen(self.engine, "before_cursor_execute", self._see)
        return self

    def __exit__(self, *exc) -> None:
        event.remove(self.engine, "before_cursor_execute", self._see)
