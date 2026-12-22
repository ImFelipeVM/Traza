"""Block 8 (Operators and Terminals) against real PostgreSQL, over HTTP.

Only ``traza_test``, one temporary schema per test (see the shared harness). The Operator
code keys are random keys of this run, created by ``tests/_code_keys.py``.
"""

from __future__ import annotations

import re
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from tests import test_factories_postgresql as factories_harness
from tests import test_postgresql_integrity as harness

from app.models import (
    AuditLog,
    Notification,
    Operator,
    OperatorActivation,
    OperatorAuthEvent,
    OperatorAuthThrottle,
    OperatorCode,
    OperatorSession,
    Terminal,
)
from app.services.operator_authentication import lock_minutes, operator_fingerprint

GENERIC = {"detail": "Invalid credentials"}


class OperatorsPostgreSQLTests(unittest.TestCase):
    _Integrity = harness.PostgreSQLIntegrityTests
    _Factories = factories_harness.FactoryPostgreSQLTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    load_revision = _Integrity.load_revision
    _drop_schema = _Integrity._drop_schema
    assert_db_error = _Integrity.assert_db_error
    PASSWORD = _Factories.PASSWORD
    BODY = _Factories.BODY
    sign_in = _Factories.sign_in
    create = _Factories.create
    user_id = _Factories.user_id
    sql = _Factories.sql
    del _Integrity, _Factories

    # --- Helpers ----------------------------------------------------------------

    def world(self, client) -> dict:
        """Ana owns a Factory with a Terminal. Bia manages Operators, Dan has no permission."""
        self.sql(
            "INSERT INTO permissions (id, code, description, category) VALUES "
            "(gen_random_uuid(), 'operators.manage', 'x', 'ADMIN'), "
            "(gen_random_uuid(), 'terminals.manage', 'x', 'ADMIN'), "
            "(gen_random_uuid(), 'memberships.manage', 'x', 'ADMIN')"
        )
        ana = self.sign_in(client, "ana@example.com")
        bia = self.sign_in(client, "bia@example.com")
        dan = self.sign_in(client, "dan@example.com")
        cleo = self.sign_in(client, "cleo@example.com")
        factory_id = self.create(client, ana).json()["id"]
        other_id = self.create(client, cleo, key="key-2", name="Otra").json()["id"]
        roles = {}
        for key, codes in (("manager", ["operators.manage", "terminals.manage"]), ("plain", [])):
            created = client.post(
                f"/factories/{factory_id}/roles", headers=ana,
                json={"name": key, "permission_codes": codes, "reason": "setup"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            roles[key] = created.json()["id"]
        for email, role in (("bia@example.com", "manager"), ("dan@example.com", "plain")):
            self.sql(
                "INSERT INTO memberships (id, user_id, factory_id, role_id, status) "
                "VALUES (gen_random_uuid(), :u, :f, :r, 'ACTIVE')",
                u=self.user_id(email), f=UUID(factory_id), r=UUID(roles[role]),
            )
        terminal = client.post(f"/factories/{factory_id}/terminals", headers=ana, json={"name": "Tablet 1"})
        self.assertEqual(terminal.status_code, 201, terminal.text)
        return {
            "ana": ana, "bia": bia, "dan": dan, "cleo": cleo, "factory": factory_id,
            "other": other_id, "terminal": terminal.json()["id"],
            "secret": terminal.json()["credential"],
        }

    def new_operator(self, client, w, name="Carlos", who="ana") -> dict:
        created = client.post(f"/factories/{w['factory']}/operators", headers=w[who], json={"name": name})
        self.assertEqual(created.status_code, 201, created.text)
        return created.json()

    def activate(self, client, w, code, pin="4827", confirmation=None, secret=None, factory=None):
        return client.post(
            "/operators/activate",
            json={"factory_id": factory or w["factory"], "operator_code": code, "pin": pin,
                  "pin_confirmation": confirmation or pin},
            headers={"X-Terminal-Credential": secret or w["secret"]},
        )

    def login(self, client, w, code, pin="4827", secret=None):
        return client.post(
            "/operators/login",
            json={"factory_id": w["factory"], "operator_code": code, "pin": pin},
            headers={"X-Terminal-Credential": secret or w["secret"]},
        )

    def ready_operator(self, client, w, name="Carlos", pin="4827") -> dict:
        operator = self.new_operator(client, w, name)
        self.assertEqual(self.activate(client, w, operator["code"], pin).status_code, 200)
        return operator

    def detail(self, client, w, operator_id, who="ana"):
        response = client.get(f"/factories/{w['factory']}/operators/{operator_id}", headers=w[who])
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def rows(self, model, *where):
        with self.Session() as session:
            return list(session.scalars(select(model).where(*where)))

    def throttle_of(self, w, operator_id):
        with self.Session() as session:
            return session.get(
                OperatorAuthThrottle,
                (UUID(w["factory"]), operator_fingerprint(UUID(w["factory"]), UUID(operator_id))),
            )

    def end_lock(self, w, operator_id):
        """Let a lock lapse: the lock is a timestamp, so move it into the past."""
        self.sql(
            "UPDATE operator_auth_throttles SET locked_until = now() - interval '1 second' "
            "WHERE operator_id = :o", o=UUID(operator_id),
        )

    # --- Creation, visibility and isolation ----------------------------------------

    def test_creation_shows_code_and_state_only_to_operators_manage(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w, "Carlos")
            self.assertRegex(carlos["code"], r"^\d{8}$")
            self.assertEqual((carlos["state"], carlos["status"], carlos["name"]), ("PENDING", "ACTIVE", "Carlos"))
            self.assertIsNotNone(carlos["code_expires_at"])
            self.assertNotIn("pin", " ".join(carlos))
            listing = client.get(f"/factories/{w['factory']}/operators", headers=w["ana"])
            self.assertEqual(listing.headers["cache-control"], "no-store")
            self.assertEqual([(o["name"], o["code"]) for o in listing.json()], [("Carlos", carlos["code"])])
            # A delegated manager sees it too; a member without the permission and a stranger do not.
            self.assertEqual(self.new_operator(client, w, "Laura", who="bia")["name"], "Laura")
            for who, status in (("dan", 403), ("cleo", 404)):
                with self.subTest(who=who):
                    self.assertEqual(
                        client.get(f"/factories/{w['factory']}/operators", headers=w[who]).status_code, status)
                    self.assertEqual(
                        client.post(f"/factories/{w['factory']}/operators", headers=w[who],
                                    json={"name": "X"}).status_code, status)
                    self.assertEqual(
                        client.get(f"/factories/{w['factory']}/operators/{carlos['id']}",
                                   headers=w[who]).status_code, status)
            # Another Factory never sees it, not even its existence.
            self.assertEqual(client.get(f"/factories/{w['other']}/operators/{carlos['id']}",
                                        headers=w["cleo"]).status_code, 404)

    def test_codes_are_random_unique_and_never_stored_in_clear(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            codes = [self.new_operator(client, w, f"Op {i}")["code"] for i in range(12)]
            self.assertEqual(len(set(codes)), 12)
            ordered = sorted(int(code) for code in codes)
            self.assertNotEqual([int(c) for c in codes], ordered)  # not handed out in sequence
            self.activate(client, w, codes[0])
            carlos = self.rows(Operator)[0]
        # Nothing readable: not in the operator row, the ledger, the audit trail or notifications.
        with self.engine.connect() as connection:
            dump = "\n".join(
                str(row) for table in ("operators", "operator_codes", "audit_logs", "notifications",
                                      "operator_activations", "operator_auth_events")
                for row in connection.execute(text(f"SELECT * FROM {table}")).all()
            )
        for code in codes:
            self.assertNotIn(code, dump)
        # The PIN is only four digits: looking for it in hashes, UUIDs and timestamps would match
        # by chance now and then. It is searched where a person could have written it: free-text
        # and JSON columns that are not hashes, digests, fingerprints or tokens.
        with self.engine.connect() as connection:
            readable = connection.execute(text(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = ANY(:t) "
                "AND data_type IN ('text', 'character varying', 'json', 'jsonb') "
                "AND column_name !~ '(hash|digest|fingerprint|token)'"),
                {"t": ["operators", "operator_codes", "audit_logs", "notifications",
                       "operator_activations", "operator_auth_events"]}).all()
            self.assertIn(("audit_logs", "reason"), {(r[0], r[1]) for r in readable})
            self.assertIn(("notifications", "message"), {(r[0], r[1]) for r in readable})
            for table, column, _ in readable:
                values = connection.execute(text(f'SELECT "{column}"::text FROM "{table}"')).scalars().all()
                for value in values:
                    self.assertNotIn("4827", value or "", f"{table}.{column}")
            # The PIN itself is an Argon2id hash, not the PIN.
            stored = connection.execute(text("SELECT pin_hash FROM operators WHERE pin_hash IS NOT NULL")).scalars().all()
            self.assertTrue(stored and all(h.startswith("$argon2id$") for h in stored))
        self.assertNotEqual(carlos.code_ciphertext, codes[0].encode())

    def test_eight_simultaneous_creations_yield_eight_different_codes(self) -> None:
        with self.http_client() as client:
            w = self.world(client)

            def make(index: int) -> str:
                response = client.post(f"/factories/{w['factory']}/operators", headers=w["ana"],
                                       json={"name": f"Op {index}"})
                self.assertEqual(response.status_code, 201, response.text)
                return response.json()["code"]

            with ThreadPoolExecutor(max_workers=8) as pool:
                codes = list(pool.map(make, range(8)))
        self.assertEqual(len(set(codes)), 8)
        self.assertEqual(len(self.rows(OperatorCode)), 8)

    # --- Activation ---------------------------------------------------------------

    def test_activation_sets_the_pin_once_and_the_account_can_sign_in(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w)
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 401)  # pending
            done = self.activate(client, w, carlos["code"])
            self.assertEqual((done.status_code, done.json()), (200, {"operator_name": "Carlos"}))
            self.assertEqual(self.detail(client, w, carlos["id"])["state"], "ACTIVE")
            self.assertEqual(self.activate(client, w, carlos["code"], "7351").status_code, 401)  # again
            self.end_lock(w, carlos["id"])
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 200)
        actions = [row.action for row in self.rows(AuditLog)]
        self.assertIn("operator.created", actions)
        self.assertIn("operator.activated", actions)
        notes = self.rows(Notification, Notification.type == "OPERATOR_ACTIVATED")
        self.assertEqual({n.recipient_user_id for n in notes},
                         {self.user_id("ana@example.com"), self.user_id("bia@example.com")})
        self.assertEqual(len(notes), 2)  # the Owner and the delegated manager, once each
        for note in notes:
            self.assertNotIn(carlos["code"], note.message)

    def test_trivial_pins_and_wrong_confirmation_are_clear_422_and_cost_no_attempt(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w)
            for pin in ("1234", "1111", "0000", "4321", "1212", "6969", "2580"):
                with self.subTest(pin=pin):
                    answer = self.activate(client, w, carlos["code"], pin)
                    self.assertEqual(answer.status_code, 422)
                    self.assertNotIn(pin, answer.text)
            self.assertEqual(self.activate(client, w, carlos["code"], "4827", "4828").status_code, 422)
            # A wrong code with a bad PIN is the same 422: the PIN is judged before anything else.
            self.assertEqual(self.activate(client, w, "99999999", "1111").status_code, 422)
            self.assertEqual(self.rows(OperatorAuthThrottle), [])  # nothing was reserved or counted
            self.assertEqual(self.activate(client, w, carlos["code"], "4827").status_code, 200)

    def test_every_activation_failure_is_the_same_generic_answer(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w)
            inactive = self.new_operator(client, w, "Inactiva")
            client.post(f"/factories/{w['factory']}/operators/{inactive['id']}/deactivate",
                        headers=w["ana"], json={"reason": "baja"})
            expired = self.new_operator(client, w, "Vencida")
            self.sql("ALTER TABLE operator_activations DISABLE TRIGGER traza_operator_activations_guard")
            self.sql("UPDATE operator_activations SET opened_at = now() - interval '2 days', "
                     "expires_at = now() - interval '1 day' WHERE operator_id = :o", o=UUID(expired["id"]))
            cases = {
                "unknown code": self.activate(client, w, "00000001"),
                "pending but inactive": self.activate(client, w, inactive["code"]),
                "expired window": self.activate(client, w, expired["code"]),
                "wrong terminal secret": self.activate(client, w, carlos["code"], secret="x" * 43),
                "garbage terminal secret": self.activate(client, w, carlos["code"], secret="short"),
                "foreign factory": self.activate(client, w, carlos["code"], factory=w["other"]),
            }
            for name, answer in cases.items():
                with self.subTest(name):
                    self.assertEqual((answer.status_code, answer.json()), (401, GENERIC))
            self.assertEqual(self.detail(client, w, carlos["id"])["state"], "PENDING")

    def test_activation_limits_terminal_ten_per_hour_and_factory_thirty_per_day(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w)
            for _ in range(10):
                self.assertEqual(self.activate(client, w, "00000002").status_code, 401)
            # The terminal is blocked now, even with the right code.
            self.assertEqual(self.activate(client, w, carlos["code"]).status_code, 401)
            self.assertEqual(self.detail(client, w, carlos["id"])["state"], "PENDING")
            blocked = self.rows(OperatorAuthEvent, OperatorAuthEvent.kind == "ACTIVATION_BLOCKED")
            self.assertEqual(len(blocked), 1)  # one row per terminal and hour, with a counter
            self.assertGreaterEqual(blocked[0].attempt_count, 1)
            # Free the terminal's own counter; the Factory still has 10 of its 30.
            self.sql("UPDATE operator_auth_throttles SET recent_failed_at = '{}' "
                     "WHERE operator_id IS NULL AND credential_fingerprint <> :f",
                     f=__import__("hashlib").sha256(
                         f"{w['factory']}:activation-factory:{w['factory']}".encode()).hexdigest())
            for _ in range(20):
                self.sql("UPDATE operator_auth_throttles SET recent_failed_at = '{}' "
                         "WHERE operator_id IS NULL AND credential_fingerprint <> :f",
                         f=__import__("hashlib").sha256(
                             f"{w['factory']}:activation-factory:{w['factory']}".encode()).hexdigest())
                self.assertEqual(self.activate(client, w, "00000003").status_code, 401)
            self.assertEqual(self.activate(client, w, carlos["code"]).status_code, 401)  # Factory limit
            self.assertEqual(self.detail(client, w, carlos["id"])["state"], "PENDING")
            # Only an administrator with permission lifts it, with a reason.
            self.assertEqual(client.post(f"/factories/{w['factory']}/operator-activation/unblock",
                                         headers=w["dan"], json={"reason": "x"}).status_code, 403)
            self.assertEqual(client.post(f"/factories/{w['factory']}/operator-activation/unblock",
                                         headers=w["ana"], json={"reason": ""}).status_code, 422)
            self.assertEqual(client.post(f"/factories/{w['factory']}/operator-activation/unblock",
                                         headers=w["ana"], json={"reason": "falsa alarma"}).status_code, 204)
            self.sql("UPDATE operator_auth_throttles SET recent_failed_at = '{}' WHERE operator_id IS NULL")
            self.assertEqual(self.activate(client, w, carlos["code"]).status_code, 200)

    def test_concurrent_activations_of_one_code_let_exactly_one_win(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w)
            pins = ["4827", "7351", "9264", "5083", "3719", "6402"]

            def attempt(pin: str) -> int:
                return self.activate(client, w, carlos["code"], pin).status_code

            with ThreadPoolExecutor(max_workers=6) as pool:
                statuses = sorted(pool.map(attempt, pins))
        self.assertEqual(statuses, [200, 401, 401, 401, 401, 401])
        self.assertEqual(len([a for a in self.rows(OperatorActivation) if a.completed_at]), 1)

    # --- Reset --------------------------------------------------------------------

    def test_reset_replaces_code_and_pin_keeps_history_and_signs_out(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            token = self.login(client, w, carlos["code"]).json()["access_token"]
            reset = client.post(f"/factories/{w['factory']}/operators/{carlos['id']}/reset-pin",
                                headers=w["ana"], json={"reason": "olvidó el PIN"})
            self.assertEqual(reset.status_code, 200, reset.text)
            fresh = reset.json()
            self.assertNotEqual(fresh["code"], carlos["code"])
            self.assertEqual(fresh["state"], "PENDING")
            minutes = (datetime.fromisoformat(fresh["code_expires_at"]) - datetime.now(timezone.utc)).total_seconds() / 60
            self.assertTrue(28 <= minutes <= 31, minutes)  # was activated before: 30 minutes
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 401)  # old code
            self.assertEqual(self.login(client, w, fresh["code"], "4827").status_code, 401)  # no PIN yet
            # The session of before is gone.
            self.assertEqual(client.post("/operators/logout", headers={
                "Authorization": f"Bearer {token}", "X-Terminal-Credential": w["secret"]}).status_code, 401)
            # The previous PIN is refused with the generic answer; a different one works.
            self.assertEqual(self.activate(client, w, fresh["code"], "4827").status_code, 401)
            self.assertEqual(self.activate(client, w, fresh["code"], "7351").status_code, 200)
        # History is intact: two codes (one retired), two activations, one audit entry with the reason.
        ledger = self.rows(OperatorCode)
        self.assertEqual(sorted(bool(row.retired_at) for row in ledger), [False, True])
        self.assertEqual(len(self.rows(OperatorActivation)), 2)
        reset_audit = [a for a in self.rows(AuditLog) if a.action == "operator.pin_reset"]
        self.assertEqual([a.reason for a in reset_audit], ["olvidó el PIN"])
        self.assertIsNone(self.rows(OperatorActivation, OperatorActivation.completed_at.is_not(None))[-1].previous_pin_hash)

    def test_resetting_a_never_activated_account_gives_a_day(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w)
            fresh = client.post(f"/factories/{w['factory']}/operators/{carlos['id']}/reset-pin",
                                headers=w["ana"], json={"reason": "perdió el código"}).json()
            hours = (datetime.fromisoformat(fresh["code_expires_at"]) - datetime.now(timezone.utc)).total_seconds() / 3600
            self.assertTrue(23 <= hours <= 24.1, hours)
            self.assertEqual(self.activate(client, w, carlos["code"]).status_code, 401)  # retired code

    def test_reset_needs_permission_a_reason_and_an_active_operator(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            url = f"/factories/{w['factory']}/operators/{carlos['id']}/reset-pin"
            self.assertEqual(client.post(url, headers=w["dan"], json={"reason": "x"}).status_code, 403)
            self.assertEqual(client.post(url, headers=w["cleo"], json={"reason": "x"}).status_code, 404)
            self.assertEqual(client.post(url, headers=w["ana"], json={"reason": " "}).status_code, 422)
            self.assertEqual(client.post(url, headers=w["ana"], json={"reason": "a\x00b"}).status_code, 422)
            client.post(f"/factories/{w['factory']}/operators/{carlos['id']}/deactivate",
                        headers=w["ana"], json={"reason": "baja"})
            self.assertEqual(client.post(url, headers=w["ana"], json={"reason": "x"}).status_code, 409)

    # --- Progressive lock -----------------------------------------------------------

    def test_each_failure_locks_longer_and_a_success_starts_over(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            for failure in range(1, 13):
                self.end_lock(w, carlos["id"])
                self.assertEqual(self.login(client, w, carlos["code"], "9264").status_code, 401)
                row = self.throttle_of(w, carlos["id"])
                self.assertEqual(row.consecutive_failures, failure)
                with self.engine.connect() as connection:
                    seconds = connection.execute(text(
                        "SELECT extract(epoch FROM locked_until - now()) FROM operator_auth_throttles "
                        "WHERE operator_id = :o"), {"o": UUID(carlos["id"])}).scalar_one()
                self.assertAlmostEqual(seconds, lock_minutes(failure) * 60, delta=5)
            self.assertEqual(lock_minutes(12), 1440)
            # Inside a lock even the right PIN is refused, and nothing is counted or extended.
            before = self.throttle_of(w, carlos["id"])
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 401)
            after = self.throttle_of(w, carlos["id"])
            self.assertEqual((after.consecutive_failures, after.locked_until),
                             (before.consecutive_failures, before.locked_until))
            # When the lock lapses the counter stays; only a success resets it.
            self.end_lock(w, carlos["id"])
            self.assertEqual(self.throttle_of(w, carlos["id"]).consecutive_failures, 12)
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 200)
            self.assertEqual(self.throttle_of(w, carlos["id"]).consecutive_failures, 0)
            self.assertEqual(self.login(client, w, carlos["code"], "9264").status_code, 401)
            self.assertEqual(self.throttle_of(w, carlos["id"]).consecutive_failures, 1)

    def test_unknown_codes_get_the_same_treatment_without_naming_anyone(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            self.ready_operator(client, w)
            for _ in range(3):
                self.assertEqual(self.login(client, w, "00000009", "1357").status_code, 401)
        rows = self.rows(OperatorAuthThrottle, OperatorAuthThrottle.operator_id.is_(None))
        self.assertEqual([row.consecutive_failures for row in rows if row.consecutive_failures], [1])
        events = self.rows(OperatorAuthEvent, OperatorAuthEvent.kind == "UNKNOWN_CODE")
        self.assertEqual(len(events), 1)  # one row per terminal and hour
        self.assertEqual(events[0].attempt_count, 3)
        self.assertNotIn("00000009", str([events[0].__dict__]))

    def test_eight_simultaneous_wrong_pins_count_as_one_failure(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)

            def wrong(_):
                return self.login(client, w, carlos["code"], "9264").status_code

            with ThreadPoolExecutor(max_workers=8) as pool:
                statuses = list(pool.map(wrong, range(8)))
        self.assertEqual(set(statuses), {401})
        self.assertEqual(self.throttle_of(w, carlos["id"]).consecutive_failures, 1)
        lock_events = self.rows(OperatorAuthEvent, OperatorAuthEvent.kind == "LOCK_STARTED")
        self.assertEqual(len(lock_events), 1)
        self.assertGreaterEqual(lock_events[0].attempt_count, 1)

    def test_lock_notifies_only_people_with_the_permission_and_never_shows_the_code(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            for _ in range(3):
                self.end_lock(w, carlos["id"])
                self.login(client, w, carlos["code"], "9264")
            notes = self.rows(Notification, Notification.type == "OPERATOR_AUTH_LOCKOUT")
            owners = {self.user_id("ana@example.com"), self.user_id("bia@example.com")}
            self.assertEqual(len(notes), 6)  # one lock per failure, Ana and Bia each
            self.assertEqual({n.recipient_user_id for n in notes}, owners)
            for note in notes:
                self.assertIn("Carlos", note.message)
                self.assertIn("Tablet 1", note.message)
                self.assertNotIn(carlos["code"], note.message + note.title)

    def test_manual_unblock_needs_a_reason_keeps_the_pin_and_is_audited(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            self.login(client, w, carlos["code"], "9264")
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 401)  # locked
            url = f"/factories/{w['factory']}/operators/{carlos['id']}/unblock"
            self.assertEqual(client.post(url, headers=w["dan"], json={"reason": "x"}).status_code, 403)
            self.assertEqual(client.post(url, headers=w["ana"], json={}).status_code, 422)
            self.assertEqual(client.post(url, headers=w["ana"], json={"reason": "se equivocó"}).status_code, 204)
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 200)  # same PIN
            events = client.get(f"/factories/{w['factory']}/operators/{carlos['id']}/auth-events",
                                headers=w["ana"]).json()
            kinds = [event["kind"] for event in events]
            self.assertIn("LOCK_STARTED", kinds)
            self.assertIn("UNLOCKED_MANUAL", kinds)
            self.assertEqual(client.get(f"/factories/{w['factory']}/operators/{carlos['id']}/auth-events",
                                        headers=w["dan"]).status_code, 403)

    # --- Sessions and Terminals -------------------------------------------------------

    def test_carlos_and_laura_share_a_tablet(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w, "Carlos", "4827")
            laura = self.ready_operator(client, w, "Laura", "7351")
            self.assertEqual({o["name"]: o["state"] for o in client.get(
                f"/factories/{w['factory']}/operators", headers=w["ana"]).json()},
                {"Carlos": "ACTIVE", "Laura": "ACTIVE"})
            headers = lambda token: {"Authorization": f"Bearer {token}", "X-Terminal-Credential": w["secret"]}  # noqa: E731
            first = self.login(client, w, carlos["code"], "4827")
            self.assertEqual(first.status_code, 200)
            self.assertNotIn("operator_code", first.json())
            carlos_token = first.json()["access_token"]
            second = self.login(client, w, laura["code"], "7351")
            laura_token = second.json()["access_token"]
            open_sessions = self.rows(OperatorSession, OperatorSession.revoked_at.is_(None))
            self.assertEqual(len(open_sessions), 1)  # one per terminal
            self.assertEqual(client.post("/operators/logout", headers=headers(carlos_token)).status_code, 401)
            # Deactivating Laura signs her out and stops her signing in.
            self.assertEqual(client.post(f"/factories/{w['factory']}/operators/{laura['id']}/deactivate",
                                         headers=w["ana"], json={"reason": "baja"}).status_code, 200)
            self.assertEqual(client.post("/operators/logout", headers=headers(laura_token)).status_code, 401)
            self.assertEqual(self.login(client, w, laura["code"], "7351").status_code, 401)
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 200)
            # Deactivating the Terminal signs Carlos out, rotating it invalidates the old secret.
            token = self.login(client, w, carlos["code"], "4827").json()["access_token"]
            self.assertEqual(client.post(f"/factories/{w['factory']}/terminals/{w['terminal']}/deactivate",
                                         headers=w["ana"], json={"reason": "robo"}).status_code, 200)
            self.assertEqual(client.post("/operators/logout", headers=headers(token)).status_code, 401)
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 401)
            self.assertEqual(client.post(f"/factories/{w['factory']}/terminals/{w['terminal']}/reactivate",
                                         headers=w["ana"], json={"reason": "apareció"}).status_code, 200)
            self.end_lock(w, carlos["id"])
            rotated = client.post(f"/factories/{w['factory']}/terminals/{w['terminal']}/rotate-credential",
                                  headers=w["ana"], json={"reason": "cambio"})
            self.assertEqual(rotated.status_code, 200, rotated.text)
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 401)
            self.assertEqual(self.login(client, w, carlos["code"], "4827",
                                        secret=rotated.json()["credential"]).status_code, 200)

    def test_logout_ends_the_session(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            token = self.login(client, w, carlos["code"]).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}", "X-Terminal-Credential": w["secret"]}
            self.assertEqual(client.post("/operators/logout", headers=headers).status_code, 204)
            self.assertEqual(client.post("/operators/logout", headers=headers).status_code, 401)

    def test_simultaneous_sign_ins_on_one_terminal_leave_one_session_and_no_500(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            people = [self.ready_operator(client, w, f"Op {i}", pin) for i, pin in
                      enumerate(["4827", "7351", "9264", "5083"])]
            pins = ["4827", "7351", "9264", "5083"]

            def sign_in(index: int) -> int:
                return self.login(client, w, people[index]["code"], pins[index]).status_code

            for _ in range(3):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    statuses = list(pool.map(sign_in, range(4)))
                self.assertTrue(set(statuses) <= {200, 401}, statuses)
                self.assertIn(200, statuses)
                self.assertEqual(len(self.rows(OperatorSession, OperatorSession.revoked_at.is_(None))), 1)

    def test_factory_deactivation_and_reactivation_never_revive_old_sessions(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            self.assertEqual(self.login(client, w, carlos["code"]).status_code, 200)
            tokens = []
            for _ in range(15):
                token = self.login(client, w, carlos["code"]).json()["access_token"]
                tokens.append(token)
                self.assertEqual(client.post(f"/factories/{w['factory']}/deactivate", headers=w["ana"],
                                             json={"reason": "cierre"}).status_code, 200)
                self.assertEqual(client.post(f"/factories/{w['factory']}/reactivate", headers=w["ana"],
                                             json={"reason": "abre"}).status_code, 200)
                for old in tokens:
                    answer = client.post("/operators/logout", headers={
                        "Authorization": f"Bearer {old}", "X-Terminal-Credential": w["secret"]})
                    self.assertEqual(answer.status_code, 401)
            # A session opened after the reopening works.
            fresh = self.login(client, w, carlos["code"]).json()["access_token"]
            self.assertEqual(client.post("/operators/logout", headers={
                "Authorization": f"Bearer {fresh}", "X-Terminal-Credential": w["secret"]}).status_code, 204)

    # --- Database guards -----------------------------------------------------------

    def test_the_database_alone_refuses_pin_swaps_code_edits_and_ledger_changes(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            self.login(client, w, carlos["code"], "9264")  # leaves an authentication event behind
            pending = self.new_operator(client, w, "Pendiente")
        operator_id, pending_id = UUID(carlos["id"]), UUID(pending["id"])
        with self.engine.begin() as connection:
            connection.execute(text("SET LOCAL traza.operator_origin = 'activation'"))
            with self.assertRaises(DBAPIError) as error:
                connection.execute(text("UPDATE operators SET pin_hash = 'other' WHERE id = :i"), {"i": operator_id})
        self.assertIn("another one", str(error.exception.orig))
        for statement, values in (
            ("UPDATE operators SET code_enc_key_id = 'zz' WHERE id = :i", {"i": operator_id}),
            ("UPDATE operators SET pin_hash = NULL WHERE id = :i", {"i": operator_id}),
            ("UPDATE operators SET pin_hash = 'x' WHERE id = :i", {"i": pending_id}),
            ("DELETE FROM operator_codes", {}),
            ("UPDATE operator_codes SET operator_id = operator_id, issued_at = now()", {}),
            ("DELETE FROM operator_auth_events", {}),
            ("TRUNCATE operator_codes", {}),
            ("TRUNCATE operator_activations", {}),
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(DBAPIError):
                    with self.engine.begin() as connection:
                        connection.execute(text(statement), values)

    def test_status_and_idle_limits_are_enforced_by_the_database(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            self.new_operator(client, w)
        for statement in (
            "UPDATE operators SET status = 'BORRADO'",
            "UPDATE terminals SET status = 'BORRADO'",
            "UPDATE factories SET operator_session_idle_seconds = 3601",
            "UPDATE factories SET operator_session_idle_seconds = 0",
            "INSERT INTO terminals (id, factory_id, name, status, credential_hash) "
            "SELECT gen_random_uuid(), factory_id, 'Tablet 1', 'ACTIVE', 'h' FROM terminals",
            "INSERT INTO terminals (id, factory_id, name, status, credential_hash) "
            "SELECT gen_random_uuid(), factory_id, 'Otra', 'ACTIVE', credential_hash FROM terminals",
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(DBAPIError):
                    with self.engine.begin() as connection:
                        connection.execute(text(statement))

    def test_terminal_endpoints_need_terminals_manage_and_show_the_secret_once(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            self.assertEqual(client.post(f"/factories/{w['factory']}/terminals", headers=w["dan"],
                                         json={"name": "X"}).status_code, 403)
            self.assertEqual(client.post(f"/factories/{w['factory']}/terminals", headers=w["cleo"],
                                         json={"name": "X"}).status_code, 404)
            duplicate = client.post(f"/factories/{w['factory']}/terminals", headers=w["bia"],
                                    json={"name": "Tablet 1"})
            self.assertEqual(duplicate.status_code, 409, duplicate.text)
            listing = client.get(f"/factories/{w['factory']}/terminals", headers=w["bia"])
            self.assertEqual([t["name"] for t in listing.json()], ["Tablet 1"])
            self.assertNotIn(w["secret"], listing.text)
            self.assertNotIn("credential", listing.json()[0])
            renamed = client.patch(f"/factories/{w['factory']}/terminals/{w['terminal']}", headers=w["ana"],
                                   json={"name": "Tablet A", "reason": "ubicación"})
            self.assertEqual(renamed.json()["name"], "Tablet A")
        digest_rows = self.rows(Terminal)
        self.assertNotIn(w["secret"], str([row.credential_hash for row in digest_rows]))

    def test_nul_bytes_in_operator_and_terminal_inputs_are_422_not_500(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            base = f"/factories/{w['factory']}"
            checks = (
                client.post("/operators/login", headers={"X-Terminal-Credential": w["secret"]},
                            json={"factory_id": w["factory"], "operator_code": "12\x0034", "pin": "4827"}),
                client.post(f"{base}/operators/{carlos['id']}/deactivate", headers=w["ana"],
                            json={"reason": "a\x00b"}),
                client.post(f"{base}/terminals/{w['terminal']}/rotate-credential", headers=w["ana"],
                            json={"reason": "a\x00b"}),
                client.post(f"{base}/operators", headers=w["ana"], json={"name": "a\x00b"}),
                client.post("/operators/activate", headers={"X-Terminal-Credential": w["secret"]},
                            json={"factory_id": w["factory"], "operator_code": "1\x002", "pin": "4827",
                                  "pin_confirmation": "4827"}),
            )
            for answer in checks:
                self.assertEqual(answer.status_code, 422, answer.text)
            self.assertEqual(self.detail(client, w, carlos["id"])["status"], "ACTIVE")

    def test_idle_limit_is_between_one_second_and_one_hour_over_the_api(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            for value, status in ((0, 422), (3601, 422), (2_147_483_647, 422), (3600, 200), (1, 200)):
                with self.subTest(value=value):
                    answer = client.put(f"/factories/{w['factory']}/operator-session-timeout", headers=w["ana"],
                                         json={"idle_timeout_seconds": value})
                    self.assertEqual(answer.status_code, status, answer.text)

    # --- Round 2: gaps the audit's mutations showed -----------------------------------

    def test_a_token_from_before_a_reset_stays_dead_after_the_new_activation(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            token = self.login(client, w, carlos["code"]).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}", "X-Terminal-Credential": w["secret"]}
            fresh = client.post(f"/factories/{w['factory']}/operators/{carlos['id']}/reset-pin",
                                headers=w["ana"], json={"reason": "olvidó el PIN"}).json()
            self.assertEqual(self.activate(client, w, fresh["code"], "7351").status_code, 200)
            # Active again, with a PIN: the old token must still be refused.
            self.assertEqual(client.post("/operators/logout", headers=headers).status_code, 401)
            self.assertEqual(self.login(client, w, fresh["code"], "7351").status_code, 200)

    def _first_step(self, w, code, pin):
        from app.services.operator_authentication import authenticate_operator

        with self.Session() as session:
            result = authenticate_operator(
                session, factory_id=UUID(w["factory"]), operator_code=code, pin=pin,
                terminal_credential=w["secret"], now=datetime.now(timezone.utc))
            session.commit()
        self.assertIsNotNone(result.operator)
        return result

    def _second_step(self, w, result):
        from app.services.operator_authentication import open_operator_session

        with self.Session() as session:
            opened = open_operator_session(session, factory_id=UUID(w["factory"]), result=result)
            session.commit()
        return opened

    def test_second_step_of_sign_in_refuses_after_a_reset_and_new_activation_in_between(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            result = self._first_step(w, carlos["code"], "4827")  # PIN verified...
            fresh = client.post(f"/factories/{w['factory']}/operators/{carlos['id']}/reset-pin",
                                headers=w["ana"], json={"reason": "perdió el PIN"}).json()
            self.assertEqual(self.activate(client, w, fresh["code"], "7351").status_code, 200)
            self.assertIsNone(self._second_step(w, result))  # ...but the account changed meanwhile
        self.assertEqual(self.rows(OperatorSession, OperatorSession.revoked_at.is_(None)), [])

    def test_second_step_of_sign_in_refuses_after_the_terminal_changed_in_between(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            base = f"/factories/{w['factory']}/terminals/{w['terminal']}"
            result = self._first_step(w, carlos["code"], "4827")
            rotated = client.post(f"{base}/rotate-credential", headers=w["ana"], json={"reason": "cambio"})
            self.assertEqual(rotated.status_code, 200, rotated.text)
            self.assertIsNone(self._second_step(w, result))  # the secret the PIN was checked with is gone
            self.end_lock(w, carlos["id"])
            w2 = {**w, "secret": rotated.json()["credential"]}
            result = self._first_step(w2, carlos["code"], "4827")
            self.assertEqual(client.post(f"{base}/deactivate", headers=w["ana"],
                                         json={"reason": "robo"}).status_code, 200)
            self.assertIsNone(self._second_step(w2, result))
        self.assertEqual(self.rows(OperatorSession, OperatorSession.revoked_at.is_(None)), [])

    def test_a_successful_activation_gives_its_reserved_attempt_back(self) -> None:
        pins = ["4827", "7351", "9264", "5083", "3719", "6402", "8165", "2946", "5718", "3072", "6859"]
        with self.http_client() as client:
            w = self.world(client)
            for index, pin in enumerate(pins):  # eleven good activations in one hour on one terminal
                made = self.new_operator(client, w, f"Op {index}")
                self.assertEqual(self.activate(client, w, made["code"], pin).status_code, 200, index)
        for row in self.rows(OperatorAuthThrottle, OperatorAuthThrottle.operator_id.is_(None)):
            self.assertEqual(list(row.recent_failed_at), [], row.credential_fingerprint)

    def test_attempts_inside_a_lock_raise_the_same_event_and_notify_nobody_again(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            self.login(client, w, carlos["code"], "9264")  # starts the lock
            events = self.rows(OperatorAuthEvent, OperatorAuthEvent.kind == "LOCK_STARTED")
            notes = len(self.rows(Notification, Notification.type == "OPERATOR_AUTH_LOCKOUT"))
            self.assertEqual(len(events), 1)
            first = events[0].attempt_count
            for pin in ("4827", "9264", "9264"):
                self.assertEqual(self.login(client, w, carlos["code"], pin).status_code, 401)
        events = self.rows(OperatorAuthEvent, OperatorAuthEvent.kind == "LOCK_STARTED")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].attempt_count, first + 3)
        self.assertEqual(len(self.rows(Notification, Notification.type == "OPERATOR_AUTH_LOCKOUT")), notes)

    def test_the_attempts_row_is_locked_while_an_attempt_is_judged(self) -> None:
        import time as _time

        with self.http_client() as client:
            w = self.world(client)
            carlos = self.ready_operator(client, w)
            self.login(client, w, carlos["code"], "9264")
            self.end_lock(w, carlos["id"])
            holder = self.Session()
            # Another attempt is mid-way: it holds the row (and will move the counter to 5).
            holder.execute(text("SELECT 1 FROM operator_auth_throttles WHERE operator_id = :o FOR UPDATE"),
                           {"o": UUID(carlos["id"])})
            answers: list[int] = []
            worker = threading.Thread(
                target=lambda: answers.append(self.login(client, w, carlos["code"], "9264").status_code))
            worker.start()
            _time.sleep(2.0)
            still_waiting = worker.is_alive()
            holder.execute(text("UPDATE operator_auth_throttles SET consecutive_failures = 5 "
                                "WHERE operator_id = :o"), {"o": UUID(carlos["id"])})
            holder.commit()
            holder.close()
            worker.join(timeout=20)
        self.assertTrue(still_waiting, "the attempt went on without waiting for the attempts row")
        self.assertEqual(answers, [401])
        # Read, compute and write happen under the row lock: the attempt saw 5 and made it 6.
        self.assertEqual(self.throttle_of(w, carlos["id"]).consecutive_failures, 6)

    def test_the_pin_guard_needs_an_open_window_even_with_the_activation_origin(self) -> None:
        from app.db.audit_context import set_operator_origin

        with self.http_client() as client:
            w = self.world(client)
            pending = self.new_operator(client, w, "Pendiente")
        self.sql("UPDATE operator_activations SET cancelled_at = now() WHERE operator_id = :o", o=UUID(pending["id"]))
        with self.Session() as session:
            set_operator_origin(session, "activation")
            with self.assertRaises(DBAPIError):
                session.execute(text("UPDATE operators SET pin_hash = 'x' WHERE id = :i"), {"i": UUID(pending["id"])})
            session.rollback()
        self.assertIsNone(self.rows(Operator, Operator.id == UUID(pending["id"]))[0].pin_hash)

    def test_database_errors_do_not_carry_parameter_values(self) -> None:
        from app.db.session import build_engine

        with self.http_client() as client:
            self.world(client)
        engine = build_engine(self.url, connect_args={"options": f"-csearch_path={self.schema}"})
        self.addCleanup(engine.dispose)
        sentinel = "sentinel-value-9317"
        # A statement that fails without the server echoing the value: only the driver's own
        # "[parameters: ...]" section could carry it.
        with self.assertRaises(DBAPIError) as caught:
            with engine.begin() as connection:
                connection.execute(text("INSERT INTO table_that_does_not_exist (x) VALUES (:h)"), {"h": sentinel})
        self.assertNotIn(sentinel, str(caught.exception))
        self.assertNotIn(sentinel, repr(caught.exception))

    def test_unreadable_codes_show_as_missing_without_breaking_the_list(self) -> None:
        from app.db.audit_context import set_operator_origin

        with self.http_client() as client:
            w = self.world(client)
            good = self.new_operator(client, w, "Buena")
            bad = self.new_operator(client, w, "Dañada")
            with self.Session() as session:
                set_operator_origin(session, "key_rotation")
                session.execute(text(
                    "UPDATE operators SET code_ciphertext = decode('00112233445566778899aabbccddeeff00', 'hex') "
                    "WHERE id = :o"), {"o": UUID(bad["id"])})
                session.commit()
            listing = client.get(f"/factories/{w['factory']}/operators", headers=w["ana"])
            self.assertEqual(listing.status_code, 200, listing.text)
            by_name = {o["name"]: o for o in listing.json()}
            self.assertEqual((by_name["Buena"]["code"], by_name["Buena"]["code_available"]), (good["code"], True))
            self.assertEqual((by_name["Dañada"]["code"], by_name["Dañada"]["code_available"]), (None, False))
            detail = client.get(f"/factories/{w['factory']}/operators/{bad['id']}", headers=w["ana"])
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual((detail.json()["code"], detail.json()["code_available"]), (None, False))
            self.assertNotIn("InvalidTag", detail.text)
            # The healthy account still works.
            self.assertEqual(self.activate(client, w, good["code"]).status_code, 200)

    def test_signing_in_before_activating_does_not_lock_the_account_or_warn_anyone(self) -> None:
        with self.http_client() as client:
            w = self.world(client)
            carlos = self.new_operator(client, w, "Carlos")
            inactive = self.new_operator(client, w, "Baja")
            client.post(f"/factories/{w['factory']}/operators/{inactive['id']}/deactivate",
                        headers=w["ana"], json={"reason": "baja"})
            for code in (carlos["code"], inactive["code"]):
                self.assertEqual(self.login(client, w, code, "4827").status_code, 401)  # same answer as always
            self.assertEqual(self.rows(OperatorAuthEvent, OperatorAuthEvent.kind == "LOCK_STARTED"), [])
            self.assertEqual(self.rows(Notification, Notification.type == "OPERATOR_AUTH_LOCKOUT"), [])
            for operator in (carlos, inactive):
                self.assertIsNone(self.throttle_of(w, operator["id"]))  # nothing kept against the Operator
            # Activate, and the very first real sign-in works.
            self.assertEqual(self.activate(client, w, carlos["code"]).status_code, 200)
            self.assertEqual(self.login(client, w, carlos["code"], "4827").status_code, 200)


if __name__ == "__main__":
    unittest.main()
