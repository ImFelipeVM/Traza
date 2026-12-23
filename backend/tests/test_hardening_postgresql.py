"""Hardening round of Block 7B against real PostgreSQL, through the HTTP application.

Only ``traza_test``; one temporary schema per test, as in the other integration tests.
"""

from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import patch
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import DBAPIError

from tests import test_factories_postgresql as factories_harness
from tests import test_postgresql_integrity as harness

from app.commands import purge_idempotency_keys
from app.models import AuditLog, Factory, FactoryCreationRequest, Membership, Role
from app.services import factories as factories_service
from app.services.authorization import require_factory_permission
from app.services import lifecycle as lifecycle_service
from app.services import rbac as rbac_service

REVISIONS = ("0001_initial_schema.py", "0002_postgresql_triggers.py", "0003_rbac.py",
             "0004_lifecycle.py", "0005_accounts.py", "0006_factory_creation.py")
FOURTEEN_DAYS = {"unit": "WEEK", "interval": 2, "anchor_date": "2026-12-07"}
SEMI_MONTH = {"unit": "SEMI_MONTH"}


class HardeningPostgreSQLTests(unittest.TestCase):
    # Borrowed one by one, so that unittest does not run the other modules' tests again.
    _Integrity = harness.PostgreSQLIntegrityTests
    _Factories = factories_harness.FactoryPostgreSQLTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    load_revision = _Integrity.load_revision
    _drop_schema = _Integrity._drop_schema
    seed_factory = _Integrity.seed_factory
    run_while_first_is_open = _Integrity.run_while_first_is_open
    PASSWORD = _Factories.PASSWORD
    BODY = _Factories.BODY
    sign_in = _Factories.sign_in
    create = _Factories.create
    count = _Factories.count
    user_id = _Factories.user_id
    sql = _Factories.sql
    del _Integrity, _Factories

    def new_factory(self, client, auth, key: str = "key-1") -> str:
        response = self.create(client, auth, key=key)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def set_cadences(self, client, auth, factory_id, cut, payment, zone="America/Bogota"):
        return client.put(
            f"/factories/{factory_id}/cadence", headers=auth,
            json={"timezone_name": zone, "production_cut_cadence": cut, "payment_cadence": payment},
        )

    def cadence_period(self, client, auth, factory_id, day, kind):
        return client.get(
            f"/factories/{factory_id}/cadence-period", headers=auth,
            params={"target_date": day, "cadence_kind": kind},
        )

    def settings_of(self, factory_id: str):
        with self.Session() as session:
            factory = session.get(Factory, UUID(factory_id))
            return factory.timezone_name, factory.production_cut_cadence, factory.payment_cadence

    def client(self):
        return harness.TestClient(harness.app, raise_server_exceptions=False)

    # A1: time zones

    def test_invalid_time_zones_are_422_and_change_nothing(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            factory_id = self.new_factory(client, auth)
            before = self.settings_of(factory_id)
            for zone in ("Europe/Lon|don", "America\\Bogota", "America/Bogota.", "a<b", "Mars/Base",
                         "Factory", "UTC+0", "america/bogota"):
                with self.subTest(zone=zone):
                    response = self.set_cadences(client, auth, factory_id, SEMI_MONTH, SEMI_MONTH, zone)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(self.create(client, auth, key="other", timezone_name=zone).status_code, 422)
            self.assertEqual(self.settings_of(factory_id), before)
            ok = self.set_cadences(client, auth, factory_id, SEMI_MONTH, SEMI_MONTH, "Europe/Madrid")
            self.assertEqual(ok.status_code, 200, ok.text)

    # A2: integrity errors

    def test_an_expected_duplicate_is_409_and_an_unexpected_violation_is_500(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            factory_id = self.new_factory(client, auth)
            role = {"name": "Cortador", "permission_codes": [], "reason": "new role"}
            self.assertEqual(client.post(f"/factories/{factory_id}/roles", json=role, headers=auth).status_code, 201)
            # As if a concurrent request had taken the name after the check.
            with patch.object(rbac_service, "_name_taken", return_value=False):
                duplicate = client.post(f"/factories/{factory_id}/roles", json=role, headers=auth)
            self.assertEqual(duplicate.status_code, 409, duplicate.text)
            self.sql("ALTER TABLE factories ADD CONSTRAINT test_no_777 CHECK (operator_session_idle_seconds <> 777)")
            broken = client.put(
                f"/factories/{factory_id}/operator-session-timeout",
                json={"idle_timeout_seconds": 777}, headers=auth,
            )
            self.assertEqual(broken.status_code, 500, broken.text)

    # Extra: contribution errors

    def operator_headers(self, client, ids) -> dict[str, str]:
        terminal = {"X-Terminal-Credential": ids["terminal_credential"]}
        login = client.post(
            "/operators/login", headers=terminal,
            json={"factory_id": str(ids["factory_id"]), "operator_code": "OP-1", "pin": "1234"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        return {**terminal, "Authorization": f"Bearer {login.json()['access_token']}"}

    def test_only_the_capacity_rejection_is_reported_as_capacity(self) -> None:
        ids = self.seed_factory(total=10, target=10)
        url = f"/operation-variants/{ids['operation_variant_id']}/contributions"
        with self.http_client() as client:
            headers = self.operator_headers(client, ids)
            full = client.post(url, json={"quantity": 11, "client_request_id": str(uuid4())}, headers=headers)
            self.assertEqual((full.status_code, full.json()["detail"]),
                             (409, "Contribution conflicts with production capacity"))

            self.sql("ALTER TABLE contributions ADD CONSTRAINT test_no_7 CHECK (quantity <> 7)")
            self.assertEqual(client.post(url, json={"quantity": 7, "client_request_id": str(uuid4())}, headers=headers).status_code, 500)

            self.sql(
                "CREATE FUNCTION test_reject() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.quantity = 5 THEN RAISE EXCEPTION 'closed meanwhile' USING ERRCODE = '23514'; END IF; "
                "IF NEW.quantity = 6 THEN RAISE EXCEPTION 'unforeseen'; END IF; RETURN NEW; END $$"
            )
            self.sql("CREATE TRIGGER test_reject BEFORE INSERT ON contributions "
                     "FOR EACH ROW EXECUTE FUNCTION test_reject()")
            other = client.post(url, json={"quantity": 5, "client_request_id": str(uuid4())}, headers=headers)
            self.assertEqual((other.status_code, other.json()["detail"]),
                             (409, "Contribution is not accepted in the current state"))
            self.assertEqual(client.post(url, json={"quantity": 6, "client_request_id": str(uuid4())}, headers=headers).status_code, 500)

            # Every failure above left the session usable.
            accepted = client.post(url, json={"quantity": 4, "client_request_id": str(uuid4())}, headers=headers)
            self.assertEqual(accepted.status_code, 201, accepted.text)

    # A3: database constraints

    def test_the_database_rejects_blank_names_and_unknown_statuses(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            factory_id = self.new_factory(client, auth)
        columns = ("id, name, status, timezone_name, production_cut_cadence, payment_cadence, "
                   "operator_session_idle_seconds")
        insert = f"INSERT INTO factories ({columns}) VALUES (gen_random_uuid(), :name, :status, 'UTC', '{{}}', '{{}}', 1)"
        for values, constraint in (
            ({"name": "", "status": "ACTIVE"}, "ck_factories_name_not_blank"),
            ({"name": "   ", "status": "ACTIVE"}, "ck_factories_name_not_blank"),
            ({"name": " \t\r\n ", "status": "ACTIVE"}, "ck_factories_name_not_blank"),
            ({"name": "ok", "status": "ARCHIVED"}, "ck_factories_status"),
            ({"name": "ok", "status": "active"}, "ck_factories_status"),
        ):
            with self.subTest(values=values), self.assertRaisesRegex(Exception, constraint):
                self.sql(insert, **values)
        with self.assertRaisesRegex(Exception, "ck_factories_name_not_blank"):
            self.sql("UPDATE factories SET name = '  '")
        self.sql(insert, name="x", status="INACTIVE")
        member = ("INSERT INTO memberships (id, user_id, factory_id, role_id, status) "
                  "SELECT gen_random_uuid(), user_id, factory_id, role_id, :status FROM memberships")
        with self.assertRaisesRegex(Exception, "ck_memberships_status"):
            self.sql(member, status="PENDING")
        with self.Session() as session:
            self.assertEqual(session.scalar(select(Membership.status)), "ACTIVE")
        self.assertEqual(self.count(Factory, Factory.id == UUID(factory_id)), 1)

    def test_migration_0007_stops_on_invalid_rows_and_then_matches_the_models(self) -> None:
        schema = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(self.url, connect_args={"options": f"-csearch_path={schema}"})
        self.addCleanup(self._drop_schema, schema)
        self.addCleanup(engine.dispose)

        def upgrade(*names):
            with engine.begin() as connection:
                self.assertEqual(
                    connection.execute(text("SELECT current_database(), current_schema()")).one(),
                    ("traza_test", schema),
                )
                with Operations.context(MigrationContext.configure(connection)):
                    for name in names:
                        self.load_revision(name).upgrade()

        def describe(source, name):
            with source.connect() as connection:
                constraints = connection.execute(text(
                    "SELECT conname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
                    "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
                    "WHERE n.nspname = :s AND conname IN ('ck_factories_name_not_blank', "
                    "'ck_factories_status', 'ck_memberships_status') ORDER BY conname"
                ), {"s": name}).all()
                indexes = connection.execute(text(
                    "SELECT indexname, split_part(indexdef, ' USING ', 2) FROM pg_indexes WHERE schemaname = :s "
                    "AND indexname IN ('ix_memberships_factory_role', 'ix_audit_logs_factory_created', "
                    "'ix_factory_creation_requests_expires_at') ORDER BY indexname"
                ), {"s": name}).all()
                body = connection.execute(text(
                    "SELECT prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = :s AND proname = 'traza_check_contribution_capacity'"
                ), {"s": name}).scalar_one()
            return constraints, indexes, " ".join(body.split())

        upgrade(*REVISIONS)
        existing = ('{"unit": "WEEK", "interval": 2, "anchor_date": "2026-12-14"}')
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO factories (id, name, status, timezone_name, production_cut_cadence, "
                "payment_cadence, operator_session_idle_seconds) VALUES "
                "(gen_random_uuid(), 'Antigua', 'ACTIVE', 'UTC', CAST(:c AS jsonb), CAST(:c AS jsonb), 300), "
                "(gen_random_uuid(), '  ', 'Foo', 'UTC', CAST(:c AS jsonb), CAST(:c AS jsonb), 300)"
            ), {"c": existing})
        with self.assertRaisesRegex(Exception, "no data was changed.*blank name: 1.*unknown status: 1"):
            upgrade("0007_hardening.py")
        untouched = describe(engine, schema)
        self.assertEqual(untouched[:2], ([], []))
        self.assertNotIn("ck_contributions_capacity", untouched[2])
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM factories WHERE status = 'Foo'"))  # temporary schema
        upgrade("0007_hardening.py")
        migrated = describe(engine, schema)
        self.assertEqual((len(migrated[0]), len(migrated[1])), (3, 3))
        self.assertEqual(migrated, describe(self.engine, self.schema))
        with engine.connect() as connection:
            # Existing factories keep their cadence.
            unit = connection.execute(text(
                "SELECT DISTINCT payment_cadence->>'unit' FROM factories")).scalars().all()
        self.assertEqual(unit, ["WEEK"])

    # A4: indexes

    def test_the_new_indexes_serve_their_queries_and_duplicate_nothing(self) -> None:
        with self.engine.connect() as connection:
            rows = connection.execute(text(
                "SELECT tablename, indexname, split_part(indexdef, ' USING ', 2) FROM pg_indexes "
                "WHERE schemaname = current_schema()"
            )).all()
            shapes = [(table, definition) for table, name, definition in rows
                      if table in ("memberships", "audit_logs", "factory_creation_requests")]
            self.assertEqual(len(shapes), len(set(shapes)), shapes)
            connection.execute(text("SET LOCAL enable_seqscan = off"))
            for query, index in (
                ("SELECT 1 FROM memberships WHERE factory_id = gen_random_uuid()", "ix_memberships_factory_role"),
                ("SELECT 1 FROM audit_logs WHERE factory_id = gen_random_uuid() ORDER BY created_at",
                 "ix_audit_logs_factory_created"),
                ("SELECT 1 FROM factory_creation_requests WHERE expires_at <= now()",
                 "ix_factory_creation_requests_expires_at"),
            ):
                plan = " ".join(connection.execute(text("EXPLAIN " + query)).scalars())
                self.assertIn(index, plan, query)

    # A5: reads do not lock

    def test_reads_do_not_wait_for_a_locked_membership_and_writes_still_do(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            factory_id = self.new_factory(client, auth)
            stranger = self.sign_in(client, "ben@example.com")
            with ThreadPoolExecutor(max_workers=1) as pool:
                with self.Session() as writer:
                    writer.execute(text("SELECT id FROM memberships FOR UPDATE")).all()
                    reads = [
                        pool.submit(self.cadence_period, client, auth, factory_id, "2027-06-01", "payment"),
                        pool.submit(client.get, f"/factories/{factory_id}/notifications", headers=auth),
                    ]
                    try:
                        self.assertEqual([future.result(timeout=5).status_code for future in reads], [200, 200])
                        self.assertEqual(
                            self.cadence_period(client, stranger, factory_id, "2027-06-01", "payment").status_code, 404
                        )
                        write = pool.submit(
                            client.put, f"/factories/{factory_id}/operator-session-timeout",
                            json={"idle_timeout_seconds": 600}, headers=auth,
                        )
                        with self.assertRaises(TimeoutError):
                            write.result(timeout=1)
                    finally:
                        writer.rollback()
                    self.assertEqual(write.result(timeout=20).status_code, 200)

    def test_a_write_authorization_keeps_the_membership_locked_and_a_read_one_does_not(self) -> None:
        with self.http_client() as client:
            factory_id = self.new_factory(client, self.sign_in(client))
        lockable = text("SELECT id FROM memberships FOR UPDATE NOWAIT")
        for lock in (True, False):
            with self.subTest(lock=lock), self.Session() as session, self.Session() as other:
                require_factory_permission(
                    session, actor_user_id=self.user_id(), factory_id=UUID(factory_id),
                    permission_code="factory.settings.manage", lock=lock,
                )
                if lock:
                    with self.assertRaisesRegex(DBAPIError, "memberships"):
                        other.execute(lockable)
                else:
                    self.assertEqual(len(other.execute(lockable).all()), 1)

    # Extra: two Owners deactivating each other

    def two_owners(self, client, suffix: str):
        ana_email, ben_email = f"ana{suffix}@example.com", f"ben{suffix}@example.com"
        ana, ben = self.sign_in(client, ana_email), self.sign_in(client, ben_email)
        factory_id = self.new_factory(client, ana)
        with self.Session() as session:
            owner_role = session.scalar(select(Role).where(
                Role.factory_id == UUID(factory_id), Role.system_key == "OWNER"))
            session.add(Membership(user_id=self.user_id(ben_email), factory_id=UUID(factory_id),
                                   role_id=owner_role.id, status="ACTIVE"))
            session.commit()
        ids = {m["email"]: m["id"]
               for m in client.get(f"/factories/{factory_id}/memberships", headers=ana).json()}
        return factory_id, ((ana, ids[ben_email]), (ben, ids[ana_email]))

    def assert_one_active_owner(self, factory_id: str) -> None:
        self.assertEqual(self.count(
            Membership, Membership.factory_id == UUID(factory_id), Membership.status == "ACTIVE"), 1)
        self.assertEqual(self.count(
            AuditLog, AuditLog.factory_id == UUID(factory_id),
            AuditLog.action == "membership.status_changed"), 1)

    def deactivate_each_other(self, factory_id, pairs) -> list[int]:
        def send(pair):
            auth, target = pair
            return self.client().post(
                f"/factories/{factory_id}/memberships/{target}/deactivate",
                json={"reason": "leaving"}, headers=auth,
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            return sorted(future.result(timeout=60) for future in [pool.submit(send, pair) for pair in pairs])

    def test_two_owners_deactivating_each_other_never_deadlock(self) -> None:
        real = lifecycle_service._lock_owner_role
        with self.http_client() as client:
            for attempt in range(5):
                with self.subTest(attempt=attempt):
                    factory_id, pairs = self.two_owners(client, str(attempt))
                    # Both arrive at the mutex together, the point where they deadlocked.
                    barrier = threading.Barrier(2, timeout=30)

                    def gated(session, locked_factory):
                        barrier.wait()
                        return real(session, locked_factory)

                    with patch.object(lifecycle_service, "_lock_owner_role", gated):
                        self.assertEqual(self.deactivate_each_other(factory_id, pairs), [200, 404])
                    self.assert_one_active_owner(factory_id)
            for attempt in range(5):
                with self.subTest(free_running=attempt):
                    factory_id, pairs = self.two_owners(client, f"free{attempt}")
                    self.assertEqual(self.deactivate_each_other(factory_id, pairs), [200, 404])
                    self.assert_one_active_owner(factory_id)

    # A6 and A7: expired keys

    def keys(self) -> list[str]:
        with self.Session() as session:
            return sorted(session.scalars(select(FactoryCreationRequest.idempotency_key)))

    def expire(self, *keys: str) -> None:
        for key in keys:
            self.sql("UPDATE factory_creation_requests SET expires_at = now() - interval '1 second' "
                     "WHERE idempotency_key = :key", key=key)

    def purge(self, **options) -> int:
        return purge_idempotency_keys.main(self.Session, **options)

    def test_the_purge_deletes_only_expired_keys_in_batches(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            for number in range(6):
                self.new_factory(client, auth, key=f"k{number}")
        self.expire("k0", "k1", "k2", "k3", "k4")
        self.sql("UPDATE factory_creation_requests SET expires_at = now() + interval '1 minute' "
                 "WHERE idempotency_key = 'k5'")
        with self.Session() as holder:
            holder.execute(text("SELECT 1 FROM factory_creation_requests WHERE idempotency_key = 'k0' FOR UPDATE"))
            with self.Session() as session:
                self.assertEqual(factories_service.purge_expired_creation_requests(session, batch_size=2), 2)
                session.commit()
            self.assertEqual(self.purge(batch_size=2), 2)  # k0 is held: skipped, not waited for
        self.assertEqual(self.keys(), ["k0", "k5"])
        self.assertEqual(self.purge(), 1)
        self.assertEqual(self.purge(), 0)
        self.assertEqual(self.keys(), ["k5"])
        self.assertEqual(self.count(Factory), 6)

    def test_creating_a_factory_purges_expired_keys_and_keeps_valid_answers(self) -> None:
        with self.http_client() as client:
            ana, ben = self.sign_in(client), self.sign_in(client, "ben@example.com")
            old = self.create(client, ana, key="old").json()
            kept = self.create(client, ana, key="kept").json()
            self.expire("old")
            # A replay creates nothing, so it does not purge.
            self.assertEqual(self.create(client, ana, key="kept").json(), kept)
            self.assertEqual(self.keys(), ["kept", "old"])
            self.new_factory(client, ben, key="bens")
            self.assertEqual(self.keys(), ["bens", "kept"])
            # The original answer survives later changes of the Factory.
            self.sql("UPDATE factories SET name = 'Renombrada' WHERE id = :id", id=kept["id"])
            client.post(f"/factories/{kept['id']}/deactivate", json={"reason": "season"}, headers=ana)
            replay = self.create(client, ana, key="kept")
            self.assertEqual((replay.status_code, replay.json()), (201, kept))
            self.assertEqual(replay.json()["name"], self.BODY["name"])
            self.assertNotEqual(self.create(client, ana, key="old").json()["id"], old["id"])

    def test_a_key_purged_while_it_is_being_claimed_is_claimed_again(self) -> None:
        with self.http_client() as client:
            self.sign_in(client)
        ana = self.user_id()

        def creation(session):
            return factories_service.create_factory(
                session, user_id=ana, idempotency_key="k", name="Planta", timezone_name="UTC")

        with self.Session() as session:
            old = creation(session)
            session.commit()
        self.expire("k")
        with self.Session() as session:
            real = session.execute

            def execute(statement, *args, **kwargs):
                result = real(statement, *args, **kwargs)
                if getattr(statement, "is_insert", False) and statement.table.name == "factory_creation_requests":
                    session.execute = real
                    self.assertEqual(self.purge(), 1)  # between the claim and the read
                return result

            session.execute = execute
            new = creation(session)
            session.commit()
        self.assertNotEqual(new["id"], old["id"])
        self.assertEqual(self.keys(), ["k"])

    # B: cadences

    def test_new_factories_use_calendar_fortnights_from_the_next_complete_one(self) -> None:
        for created, first in (("2026-12-20", date(2027, 1, 1)), ("2026-12-05", date(2026, 12, 16))):
            with self.subTest(created=created):
                with self.http_client() as client:
                    auth = self.sign_in(client, f"u{created}@example.com")
                    real = factories_service.default_cadence
                    now = harness.datetime.fromisoformat(created + "T17:00:00+00:00")
                    with patch.object(factories_service, "default_cadence", lambda zone, _: real(zone, now)):
                        factory_id = self.new_factory(client, auth, key=created)
                    expected = {"unit": "SEMI_MONTH", "anchor_date": first.isoformat()}
                    self.assertEqual(self.settings_of(factory_id)[1:], (expected, expected))
                    before = first.fromordinal(first.toordinal() - 1).isoformat()
                    for kind in ("production_cut", "payment"):
                        self.assertEqual(
                            self.cadence_period(client, auth, factory_id, before, kind).status_code, 422)
                        period = self.cadence_period(client, auth, factory_id, first.isoformat(), kind)
                        self.assertEqual(period.status_code, 200, period.text)
                        self.assertEqual(period.json()["start_inclusive"], f"{first.isoformat()}T00:00:00-05:00")

    def test_cut_and_payment_cadences_are_configured_independently(self) -> None:
        with self.http_client() as client:
            auth = self.sign_in(client)
            factory_id = self.new_factory(client, auth)
            other = self.new_factory(client, auth, key="key-2")
            untouched = self.settings_of(other)

            def periods(day):
                return {
                    kind: tuple(value[:10] for value in self.cadence_period(client, auth, factory_id, day, kind).json().values())
                    for kind in ("production_cut", "payment")
                }

            changed = self.set_cadences(client, auth, factory_id, FOURTEEN_DAYS, SEMI_MONTH)
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertEqual(periods("2027-02-18"), {
                "production_cut": ("2027-02-15", "2027-03-01"), "payment": ("2027-02-16", "2027-03-01"),
            })
            self.assertEqual(periods("2028-02-20")["payment"], ("2028-02-16", "2028-03-01"))
            swapped = self.set_cadences(client, auth, factory_id, SEMI_MONTH, FOURTEEN_DAYS)
            self.assertEqual(swapped.status_code, 200, swapped.text)
            self.assertEqual(periods("2027-02-18"), {
                "production_cut": ("2027-02-16", "2027-03-01"), "payment": ("2027-02-15", "2027-03-01"),
            })
            for bad in ({"unit": "SEMI_MONTH", "interval": 1}, {"unit": "SEMI_MONTH", "anchor_date": "2027-02-10"},
                        {"unit": "WEEK"}, {"unit": "FORTNIGHT"}):
                with self.subTest(bad=bad):
                    self.assertEqual(
                        self.set_cadences(client, auth, factory_id, bad, SEMI_MONTH).status_code, 422)
            self.assertEqual(self.settings_of(other), untouched)
        self.assertEqual(
            self.count(AuditLog, AuditLog.action == "factory.cadence_updated",
                       AuditLog.factory_id == UUID(factory_id)), 2)


if __name__ == "__main__":
    unittest.main()
