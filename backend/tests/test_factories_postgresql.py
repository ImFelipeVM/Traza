"""Block 7B against real PostgreSQL, through the real HTTP application.

Same safety rules and temporary-schema harness as the other integration tests:
only ``traza_test``, one ``traza_it_<uuid>`` schema per test, dropped afterwards.
"""

from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, select, text

from tests import test_postgresql_integrity as harness

from app.models import (
    AuditLog,
    Factory,
    FactoryCreationRequest,
    Membership,
    Role,
    RolePermission,
    User,
)
from app.services.authorization import require_factory_permission
from app.services.cadence import first_semi_month_start
from app.services.factories import create_factory

CREATED_TABLES = (Factory, Role, Membership, AuditLog, FactoryCreationRequest)


class FactoryPostgreSQLTests(unittest.TestCase):
    # Borrowed one by one: subclassing, or naming the class at module level, would rerun its tests.
    _Base = harness.PostgreSQLIntegrityTests
    setUpClass = classmethod(_Base.setUpClass.__func__)
    tearDownClass = classmethod(_Base.tearDownClass.__func__)
    setUp = _Base.setUp
    tearDown = _Base.tearDown
    http_client = _Base.http_client
    load_revision = _Base.load_revision
    _drop_schema = _Base._drop_schema
    run_while_first_is_open = _Base.run_while_first_is_open

    PASSWORD = "Segura-clave1"
    BODY = {"name": "Jeans del Sur", "timezone_name": "America/Bogota"}

    # Helpers

    def sign_in(self, client, email: str = "ana@example.com") -> dict[str, str]:
        registered = client.post(
            "/auth/register", json={"email": email, "display_name": "Ana", "password": self.PASSWORD}
        )
        self.assertEqual(registered.status_code, 201, registered.text)
        login = client.post("/auth/login", json={"email": email, "password": self.PASSWORD})
        self.assertEqual(login.status_code, 200, login.text)
        return {"Authorization": f"Bearer {login.json()['access_token']}"}

    def create(self, client, auth, key: str | None = "key-1", **overrides):
        headers = dict(auth)
        if key is not None:
            headers["Idempotency-Key"] = key
        return client.post("/factories", json={**self.BODY, **overrides}, headers=headers)

    def count(self, model, *where) -> int:
        with self.Session() as session:
            return session.scalar(select(func.count()).select_from(model).where(*where))

    def assert_nothing_created(self) -> None:
        for model in CREATED_TABLES:
            self.assertEqual(self.count(model), 0, model.__tablename__)

    def user_id(self, email: str = "ana@example.com") -> UUID:
        with self.Session() as session:
            return session.scalar(select(User.id).where(User.email == email))

    def sql(self, statement: str, **values) -> None:
        with self.engine.begin() as connection:
            connection.execute(text(statement), values)

    def add_member(self, factory_id: str, email: str, *, status: str = "ACTIVE") -> None:
        """Provision an ordinary (non-Owner) member directly."""
        with self.Session() as session:
            role = Role(id=uuid4(), factory_id=UUID(factory_id), name=f"Member {uuid4().hex[:6]}")
            session.add(role)
            session.flush()
            session.add(Membership(
                user_id=self.user_id(email), factory_id=UUID(factory_id), role_id=role.id, status=status
            ))
            session.commit()

    # Creation

    def test_creation_writes_factory_owner_membership_and_audit_together(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            response = self.create(client, auth, name="  Jeans   del Sur ")
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        ana = self.user_id()
        with self.Session() as session:
            factory = session.scalar(select(Factory))
            role = session.scalar(select(Role))
            membership = session.scalar(select(Membership))
            audits = {row.action: row for row in session.scalars(select(AuditLog))}
            local_day = session.execute(text(
                "SELECT (created_at AT TIME ZONE timezone_name)::date FROM factories"
            )).scalar_one()
        cadence = {"unit": "SEMI_MONTH", "anchor_date": first_semi_month_start(local_day).isoformat()}
        self.assertEqual(
            (factory.name, factory.status, factory.timezone_name, factory.operator_session_idle_seconds),
            ("Jeans del Sur", "ACTIVE", "America/Bogota", 300),
        )
        self.assertEqual((factory.production_cut_cadence, factory.payment_cadence), (cadence, cadence))
        self.assertEqual((role.factory_id, role.name, role.system_key), (factory.id, "Propietario", "OWNER"))
        self.assertEqual(
            (membership.user_id, membership.factory_id, membership.role_id, membership.status),
            (ana, factory.id, role.id, "ACTIVE"),
        )
        self.assertEqual(self.count(RolePermission), 0)
        self.assertEqual(set(audits), {"factory.created", "role.created", "membership.created"})
        for action, entity in (("factory.created", factory.id), ("role.created", role.id),
                               ("membership.created", membership.id)):
            self.assertEqual(
                (audits[action].actor_user_id, audits[action].factory_id, audits[action].entity_id),
                (ana, factory.id, entity),
            )
        self.assertEqual(audits["factory.created"].new_values["operator_session_idle_seconds"], 300)
        self.assertEqual(audits["role.created"].new_values["system_key"], "OWNER")
        self.assertEqual(body["id"], str(factory.id))
        self.assertEqual(body["role"], {"id": str(role.id), "name": "Propietario"})
        self.assertEqual(
            (body["status"], body["is_owner"], body["payment_cadence"], body["production_cut_cadence"]),
            ("ACTIVE", True, cadence, cadence),
        )

    def test_the_creator_owns_the_factory_by_system_key_not_by_role_name(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            factory_id = self.create(client, auth).json()["id"]
            role_id = client.get(f"/factories/{factory_id}/roles", headers=auth).json()[0]["id"]
            renamed = client.patch(
                f"/factories/{factory_id}/roles/{role_id}",
                json={"name": "Jefa de planta", "reason": "local wording"}, headers=auth,
            )
            self.assertEqual(renamed.status_code, 200, renamed.text)
            listed = client.get("/factories", headers=auth).json()
            self.assertEqual((listed[0]["role"]["name"], listed[0]["is_owner"]), ("Jefa de planta", True))
            # Owner-only and permission-guarded routes work without any permission rows.
            self.assertEqual(client.get(f"/factories/{factory_id}/memberships", headers=auth).status_code, 200)
            timeout = client.put(
                f"/factories/{factory_id}/operator-session-timeout",
                json={"idle_timeout_seconds": 600}, headers=auth,
            )
            self.assertEqual(timeout.status_code, 200, timeout.text)
        with self.Session() as session:
            require_factory_permission(
                session, actor_user_id=self.user_id(), factory_id=UUID(factory_id),
                permission_code="payments.manage",
            )
        with self.assertRaisesRegex(Exception, "Owner role cannot be deleted"):
            self.sql("DELETE FROM roles WHERE system_key = 'OWNER'")
        with self.http_client() as client:
            own = client.get(f"/factories/{factory_id}/memberships", headers=auth).json()[0]["id"]
            last = client.post(
                f"/factories/{factory_id}/memberships/{own}/deactivate",
                json={"reason": "leaving"}, headers=auth,
            )
            self.assertEqual(last.status_code, 409, last.text)

    def test_names_may_repeat_and_there_is_no_factory_limit(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            ids = set()
            for number in range(25):
                response = self.create(client, auth, key=f"key-{number}")
                self.assertEqual(response.status_code, 201, response.text)
                ids.add(response.json()["id"])
            self.assertEqual(len(ids), 25)
            self.assertEqual(len(client.get("/factories", headers=auth).json()), 25)

    def test_requests_without_identity_key_or_valid_body_create_nothing(self) -> None:
        with self.http_client() as client:
            self.assertEqual(self.create(client, {}).status_code, 401)
            self.assertEqual(client.get("/factories").status_code, 401)
            self.assertEqual(self.create(client, {"Authorization": "Bearer " + "x" * 43}).status_code, 401)
            auth = self.sign_in(client)
            missing = self.create(client, auth, key=None)
            self.assertEqual(missing.status_code, 400)
            self.assertIn("Idempotency-Key", missing.json()["detail"])
            for key in ("", "with space", "k" * 201):
                with self.subTest(key=key[:12]):
                    self.assertEqual(self.create(client, auth, key=key).status_code, 422)
            for overrides in ({"name": ""}, {"name": "   "}, {"name": "x" * 121}, {"name": "a\u0000b"},
                              {"timezone_name": ""}, {"timezone_name": "Mars/Base"},
                              {"timezone_name": "America\\Bogota"}, {"timezone_name": "Europe/Lon|don"},
                              {"timezone_name": "x" * 65}, {"status": "INACTIVE"}, {"name": 5}):
                with self.subTest(overrides=str(overrides)[:40]):
                    response = self.create(client, auth, **overrides)
                    self.assertEqual(response.status_code, 422, response.text)
            for body in ({"name": "x"}, {"timezone_name": "UTC"}):
                response = client.post("/factories", json=body, headers={**auth, "Idempotency-Key": "k"})
                self.assertEqual(response.status_code, 422)
            client.post("/auth/logout", headers=auth)
            self.assertEqual(self.create(client, auth).status_code, 401)
        self.assert_nothing_created()

    # Atomicity

    def test_a_failure_at_any_step_leaves_nothing_and_the_same_key_can_retry(self) -> None:
        self.sql(
            "CREATE FUNCTION test_fail() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'forced test failure'; END $$"
        )
        steps = {
            "factory": "BEFORE INSERT ON factories",
            "role": "BEFORE INSERT ON roles",
            "membership": "BEFORE INSERT ON memberships",
            "audit": "BEFORE INSERT ON audit_logs",
            "last audit row": "BEFORE INSERT ON audit_logs FOR EACH ROW "
                              "WHEN (NEW.action = 'membership.created')",
            "idempotency record": "BEFORE UPDATE ON factory_creation_requests",
        }
        with self.http_client() as client:
            auth = self.sign_in(client)
            for label, clause in steps.items():
                table = clause.split(" ON ")[1].split()[0]
                if "FOR EACH ROW" not in clause:
                    clause += " FOR EACH ROW"
                with self.subTest(step=label):
                    self.sql(f"CREATE TRIGGER test_fail {clause} EXECUTE FUNCTION test_fail()")
                    try:
                        self.assertEqual(self.create(client, auth).status_code, 500)
                        self.assert_nothing_created()
                    finally:
                        self.sql(f"DROP TRIGGER test_fail ON {table}")
            # A failure at COMMIT, after every statement succeeded.
            self.sql(
                "CREATE CONSTRAINT TRIGGER test_fail AFTER INSERT ON factories "
                "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION test_fail()"
            )
            self.assertEqual(self.create(client, auth).status_code, 500)
            self.assert_nothing_created()
            self.sql("DROP TRIGGER test_fail ON factories")
            self.assertEqual(self.create(client, auth).status_code, 201)
        self.assertEqual(
            [self.count(model) for model in CREATED_TABLES], [1, 1, 1, 3, 1]
        )

    # Idempotency

    def test_the_same_request_returns_the_original_answer_and_a_different_one_conflicts(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            first = self.create(client, auth)
            again = self.create(client, auth)
            spaced = self.create(client, auth, name=" Jeans  del Sur ")
            self.assertEqual([r.status_code for r in (first, again, spaced)], [201, 201, 201])
            self.assertEqual(again.json(), first.json())
            self.assertEqual(spaced.json(), first.json())
            for overrides in ({"name": "Otra"}, {"name": "jeans del sur"}, {"timezone_name": "UTC"}):
                with self.subTest(overrides=overrides):
                    self.assertEqual(self.create(client, auth, **overrides).status_code, 409)
            # The stored answer is the original one, even after the Factory changes.
            factory_id = first.json()["id"]
            stopped = client.post(
                f"/factories/{factory_id}/deactivate", json={"reason": "season"}, headers=auth
            )
            self.assertEqual(stopped.status_code, 200, stopped.text)
            replay = self.create(client, auth)
            self.assertEqual((replay.status_code, replay.json()), (201, first.json()))
        self.assertEqual([self.count(model) for model in (Factory, Role, Membership)], [1, 1, 1])
        self.assertEqual(self.count(AuditLog, AuditLog.action.like("%.created")), 3)

    def test_keys_belong_to_one_account(self) -> None:
        with self.http_client() as client:
            ana, ben = self.sign_in(client), self.sign_in(client, "ben@example.com")
            first = self.create(client, ana)
            other = self.create(client, ben)
            different = self.create(client, ben, key="key-2", name="Otra")
            self.assertEqual([r.status_code for r in (first, other, different)], [201, 201, 201])
            self.assertNotEqual(first.json()["id"], other.json()["id"])
            # Each account keeps its own stored answer for the shared key.
            self.assertEqual(self.create(client, ana).json(), first.json())
            self.assertEqual(self.create(client, ben).json(), other.json())
        self.assertEqual(self.count(Factory), 3)

    def test_a_key_is_kept_for_24_hours_and_is_free_afterwards(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            first = self.create(client, auth).json()
            with self.Session() as session:
                record = session.scalar(select(FactoryCreationRequest))
                self.assertEqual(record.expires_at - record.created_at, timedelta(hours=24))
            self.sql("UPDATE factory_creation_requests SET expires_at = now() + interval '1 minute'")
            self.assertEqual(self.create(client, auth, name="Otra").status_code, 409)
            self.sql("UPDATE factory_creation_requests SET expires_at = now() - interval '1 second'")
            second = self.create(client, auth, name="Otra")
            self.assertEqual(second.status_code, 201, second.text)
            self.assertNotEqual(second.json()["id"], first["id"])
            self.assertEqual(self.create(client, auth, name="Otra").json(), second.json())
        self.assertEqual(self.count(Factory), 2)
        with self.Session() as session:
            record = session.scalar(select(FactoryCreationRequest))
            self.assertEqual(str(record.created_factory_id), second.json()["id"])
            self.assertEqual(record.expires_at - record.created_at, timedelta(hours=24))

    def concurrent_requests(self, auth, bodies) -> list:
        barrier = threading.Barrier(len(bodies), timeout=60)

        def send(body):
            with self.http_client_shared() as client:
                barrier.wait()
                return client.post("/factories", json=body, headers={**auth, "Idempotency-Key": "same"})

        with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
            return [future.result(timeout=120) for future in [pool.submit(send, body) for body in bodies]]

    def http_client_shared(self):
        """A client for one thread; the database override stays installed by the caller."""
        from contextlib import nullcontext

        return nullcontext(harness.TestClient(harness.app, raise_server_exceptions=False))

    def test_eight_simultaneous_requests_with_one_key_create_one_factory(self) -> None:
        for attempt in range(3):
            with self.subTest(attempt=attempt), self.http_client() as client:
                auth = self.sign_in(client, f"race{attempt}@example.com")
                before = self.count(Factory)
                responses = self.concurrent_requests(auth, [self.BODY] * 8)
                self.assertEqual([r.status_code for r in responses], [201] * 8, [r.text for r in responses])
                self.assertEqual(len({r.json()["id"] for r in responses}), 1)
                self.assertEqual(self.count(Factory), before + 1)
        self.assertEqual([self.count(model) for model in (Role, Membership, AuditLog)], [3, 3, 9])

    def test_simultaneous_different_bodies_under_one_key_leave_one_winner(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            bodies = [{**self.BODY, "name": f"Planta {number}"} for number in range(8)]
            responses = self.concurrent_requests(auth, bodies)
        self.assertEqual(sorted(r.status_code for r in responses), [201] + [409] * 7)
        self.assertEqual(self.count(Factory), 1)

    def creation(self, session, user_id, key: str = "k"):
        return create_factory(
            session, user_id=user_id, idempotency_key=key, name="Planta", timezone_name="UTC"
        )

    def test_a_second_request_waits_for_the_first_and_replays_it(self) -> None:
        with self.http_client() as client:
            self.sign_in(client)
        ana = self.user_id()

        def second(session):
            answer = self.creation(session, ana)
            session.commit()
            return answer

        with self.Session() as first:
            original = self.creation(first, ana)
            waited, replay = self.run_while_first_is_open(first, second)
        self.assertTrue(waited)
        self.assertEqual(replay, original)
        self.assertEqual(self.count(Factory), 1)

    def test_a_second_request_takes_over_when_the_first_rolls_back(self) -> None:
        with self.http_client() as client:
            self.sign_in(client)
        ana = self.user_id()
        started = threading.Event()

        def second():
            with self.Session() as session:
                started.set()
                answer = self.creation(session, ana)
                session.commit()
                return answer

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.Session() as first:
                abandoned = self.creation(first, ana)
                future = pool.submit(second)
                self.assertTrue(started.wait(timeout=5))
                self.assertFalse(self.finishes_within(future, 0.5))
                first.rollback()
            answer = future.result(timeout=10)
        self.assertNotEqual(answer["id"], abandoned["id"])
        self.assertEqual(self.count(Factory), 1)

    @staticmethod
    def finishes_within(future, seconds: float) -> bool:
        from concurrent.futures import wait

        return bool(wait([future], timeout=seconds).done)

    def test_two_requests_on_an_expired_key_create_one_new_factory(self) -> None:
        with self.http_client() as client:
            self.sign_in(client)
        ana = self.user_id()
        with self.Session() as session:
            old = self.creation(session, ana)
            session.commit()
        self.sql("UPDATE factory_creation_requests SET expires_at = now() - interval '1 second'")

        def second(session):
            answer = self.creation(session, ana)
            session.commit()
            return answer

        with self.Session() as first:
            renewed = self.creation(first, ana)
            waited, replay = self.run_while_first_is_open(first, second)
        self.assertTrue(waited)
        self.assertEqual(replay, renewed)
        self.assertNotEqual(renewed["id"], old["id"])
        self.assertEqual(self.count(Factory), 2)

    # Account deactivated while creating

    def test_creation_waits_for_a_deactivation_and_then_refuses(self) -> None:
        with self.http_client() as client:
            self.sign_in(client)
        ana = self.user_id()

        def second(session):
            try:
                self.creation(session, ana)
            except PermissionError:
                return "refused"
            session.commit()
            return "created"

        with self.Session() as first:
            first.execute(text("UPDATE users SET status = 'INACTIVE'"))
            waited, outcome = self.run_while_first_is_open(first, second)
        self.assertEqual((waited, outcome), (True, "refused"))
        self.assert_nothing_created()

    def test_a_deactivation_cannot_leave_a_new_factory_without_an_owner(self) -> None:
        with self.http_client() as client:
            self.sign_in(client)
        ana = self.user_id()

        def deactivate(session):
            try:
                session.execute(text("UPDATE users SET status = 'INACTIVE'"))
                session.commit()
            except Exception as error:  # the last-Owner guard
                return str(error.orig.sqlstate)
            return "deactivated"

        with self.Session() as first:
            self.creation(first, ana)
            waited, outcome = self.run_while_first_is_open(first, deactivate)
        self.assertEqual((waited, outcome), (True, "23514"))

    # Listing and isolation

    def test_listing_shows_only_the_factories_of_the_account(self) -> None:
        with self.http_client() as client:
            ana, ben = self.sign_in(client), self.sign_in(client, "ben@example.com")
            eva = self.sign_in(client, "eva@example.com")
            zeta = self.create(client, ana, key="1", name="zeta").json()["id"]
            alfa = self.create(client, ana, key="2", name="Alfa").json()["id"]
            bens = self.create(client, ben, key="3", name="De Ben").json()["id"]
            self.assertEqual(client.get("/factories", headers=eva).json(), [])
            stopped = client.post(f"/factories/{zeta}/deactivate", json={"reason": "closed"}, headers=ana)
            self.assertEqual(stopped.status_code, 200, stopped.text)

            listed = client.get("/factories", headers=ana).json()
            self.assertEqual([item["id"] for item in listed], [alfa, zeta])
            self.assertEqual([item["status"] for item in listed], ["ACTIVE", "INACTIVE"])
            self.assertEqual(
                set(listed[0]),
                {"id", "name", "status", "timezone_name", "created_at", "role", "is_owner"},
            )
            self.assertEqual([item["id"] for item in client.get("/factories", headers=ben).json()], [bens])
            # Another account's Factory stays indistinguishable from a missing one.
            foreign = client.get(f"/factories/{alfa}/roles", headers=ben)
            missing = client.get(f"/factories/{uuid4()}/roles", headers=ben)
            self.assertEqual((foreign.status_code, foreign.json()), (missing.status_code, missing.json()))
            self.assertEqual(foreign.status_code, 404)

            self.add_member(alfa, "eva@example.com")
            self.add_member(bens, "eva@example.com", status="INACTIVE")
            evas = client.get("/factories", headers=eva).json()
            self.assertEqual([(item["id"], item["is_owner"]) for item in evas], [(alfa, False)])

    # Migration

    def test_migration_0006_matches_the_model(self) -> None:
        """0006 applied on a database built by 0001 to 0005, in its own temporary schema."""
        schema = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(self.url, connect_args={"options": f"-csearch_path={schema}"})
        self.addCleanup(self._drop_schema, schema)
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            self.assertEqual(
                connection.execute(text("SELECT current_database(), current_schema()")).one(),
                ("traza_test", schema),
            )
            with Operations.context(MigrationContext.configure(connection)):
                for name in ("0001_initial_schema.py", "0002_postgresql_triggers.py", "0003_rbac.py",
                             "0004_lifecycle.py", "0005_accounts.py", "0006_factory_creation.py"):
                    self.load_revision(name).upgrade()

        def shape(source, name: str):
            with source.connect() as connection:
                columns = connection.execute(text(
                    "SELECT column_name, data_type, character_maximum_length, is_nullable, column_default "
                    "FROM information_schema.columns WHERE table_schema = :schema "
                    "AND table_name = 'factory_creation_requests' ORDER BY column_name"
                ), {"schema": name}).all()
                constraints = connection.execute(text(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'factory_creation_requests'::regclass ORDER BY conname"
                )).all()
                triggers = connection.execute(text(
                    "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal "
                    "AND tgrelid = 'factory_creation_requests'::regclass"
                )).all()
            return columns, constraints, triggers

        migrated = shape(engine, schema)
        self.assertEqual(len(migrated[0]), 7)
        self.assertEqual(migrated, shape(self.engine, self.schema))


if __name__ == "__main__":
    unittest.main()
