"""Migration 0009 and key rotation against real PostgreSQL (``traza_test`` only, temporary schemas)."""

from __future__ import annotations

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from tests import _code_keys
from tests import test_factories_postgresql as factories_harness
from tests import test_postgresql_integrity as harness
from tests._code_keys import random_key_entry

from app.commands import rotate_code_keys
from app.core import operator_codes as codes
from app.models import Operator, OperatorCode

OLD = ("0001_initial_schema.py", "0002_postgresql_triggers.py", "0003_rbac.py", "0004_lifecycle.py",
       "0005_accounts.py", "0006_factory_creation.py", "0007_hardening.py", "0008_invitations.py")
CADENCE = '{"unit": "WEEK", "interval": 1, "anchor_date": "2026-01-05"}'


class MigrationHarness(unittest.TestCase):
    _Integrity = harness.PostgreSQLIntegrityTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    load_revision = _Integrity.load_revision
    _drop_schema = _Integrity._drop_schema
    del _Integrity

    def setUp(self) -> None:
        _code_keys.install_random_keys()
        self.addCleanup(_code_keys.install_random_keys)
        self.schema = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.addCleanup(self._drop_schema, self.schema)
        self.engine = create_engine(self.url, connect_args={"options": f"-csearch_path={self.schema}"})
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as connection:
            self.assertEqual(
                tuple(connection.execute(text("SELECT current_database(), current_schema()")).one()),
                ("traza_test", self.schema),
            )
            with Operations.context(MigrationContext.configure(connection)):
                for name in OLD:
                    self.load_revision(name).upgrade()

    def seed_old(self, *, idle: int = 300) -> dict:
        """A Factory of the previous schema with plain codes, one of them legacy, and two open sessions."""
        ids = {name: uuid4() for name in ("factory", "other", "op1", "op2", "op3", "term", "s1", "s2")}
        with self.engine.begin() as c:
            for key, name, seconds in (("factory", "F", idle), ("other", "G", 300)):
                c.execute(text(
                    "INSERT INTO factories (id, name, status, timezone_name, production_cut_cadence, "
                    "payment_cadence, operator_session_idle_seconds) VALUES (:i, :n, 'ACTIVE', "
                    f"'America/Bogota', '{CADENCE}', '{CADENCE}', :s)"), {"i": ids[key], "n": name, "s": seconds})
            for key, factory, code in (("op1", "factory", "12345678"), ("op2", "factory", "OP-1"),
                                       ("op3", "other", "12345678")):
                c.execute(text(
                    "INSERT INTO operators (id, factory_id, operator_code, name, pin_hash, status) "
                    "VALUES (:i, :f, :c, 'N', '$argon2id$x', 'ACTIVE')"), {"i": ids[key], "f": ids[factory], "c": code})
            c.execute(text("INSERT INTO terminals (id, factory_id, name, status, credential_hash) "
                           "VALUES (:t, :f, 'T', 'ACTIVE', 'hash-1')"), {"t": ids["term"], "f": ids["factory"]})
            for key, age in (("s1", "2 hours"), ("s2", "1 hour")):
                c.execute(text(
                    "INSERT INTO operator_sessions (id, factory_id, operator_id, terminal_id, token_hash, "
                    f"created_at, last_seen_at, expires_at) VALUES (:i, :f, :o, :t, :h, now() - interval '{age}', "
                    "now(), now() + interval '1 hour')"),
                    {"i": ids[key], "f": ids["factory"], "o": ids["op1"], "t": ids["term"], "h": key * 32})
        return ids

    def upgrade(self, connection=None) -> None:
        def run(conn):
            with Operations.context(MigrationContext.configure(conn)):
                self.load_revision("0009_operators_terminals.py").upgrade()
        if connection is not None:
            return run(connection)
        with self.engine.begin() as conn:
            run(conn)

    def columns(self, table: str) -> set[str]:
        with self.engine.connect() as c:
            return {r[0] for r in c.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"),
                {"s": self.schema, "t": table})}


class Migration0009Tests(MigrationHarness):
    def test_backfill_encrypts_every_code_and_verifies_each_one(self) -> None:
        ids = self.seed_old()
        self.upgrade()
        self.assertNotIn("operator_code", self.columns("operators"))
        with self.engine.connect() as c:
            rows = c.execute(text("SELECT id, factory_id, code_ciphertext, code_enc_key_id FROM operators")).all()
            ledger = c.execute(text("SELECT operator_id, factory_id, code_index, index_key_id, retired_at "
                                    "FROM operator_codes")).all()
            nullable = c.execute(text("SELECT is_nullable FROM information_schema.columns WHERE table_schema = :s "
                                      "AND table_name = 'operators' AND column_name = 'pin_hash'"),
                                 {"s": self.schema}).scalar_one()
        self.assertEqual(nullable, "YES")
        plain = {ids["op1"]: "12345678", ids["op2"]: "OP-1", ids["op3"]: "12345678"}  # legacy kept as is
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(ledger), 3)
        for operator_id, factory_id, blob, key_id in rows:
            self.assertEqual(codes.decrypt_code(factory_id, operator_id, key_id, bytes(blob)), plain[operator_id])
            self.assertNotIn(plain[operator_id].encode(), bytes(blob))
        for operator_id, factory_id, digest, key_id, retired in ledger:
            self.assertEqual((key_id, retired), ("t1", None))
            self.assertEqual(bytes(digest), codes.code_index(factory_id, plain[operator_id])[1])
        # The same code in two Factories gives two different digests.
        digests = {bytes(r[2]) for r in ledger if plain[r[0]] == "12345678"}
        self.assertEqual(len(digests), 2)

    def test_it_closes_the_old_gaps_and_keeps_only_the_newest_open_session(self) -> None:
        ids = self.seed_old()
        self.upgrade()
        with self.engine.connect() as c:
            open_ids = [r[0] for r in c.execute(text("SELECT id FROM operator_sessions WHERE revoked_at IS NULL"))]
            # Only this test's own schema: other temporary schemas may exist at the same time.
            idle = c.execute(text(
                "SELECT k.conname FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid "
                "JOIN pg_namespace n ON n.oid = t.relnamespace "
                "WHERE n.nspname = :s AND k.conname = 'ck_factories_operator_session_idle_range'"),
                {"s": self.schema}).all()
        self.assertEqual(open_ids, [ids["s2"]])
        self.assertEqual(len(idle), 1)

    def test_the_checks_are_not_fooled_by_another_temporary_schema_that_already_has_0009(self) -> None:
        """Finding 10: a schema left by another run must not change this test's answers."""
        other = f"traza_it_{uuid4().hex}"
        with self.admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{other}"'))
        self.addCleanup(self._drop_schema, other)
        other_engine = create_engine(self.url, connect_args={"options": f"-csearch_path={other}"})
        self.addCleanup(other_engine.dispose)
        with other_engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                for name in OLD:
                    self.load_revision(name).upgrade()
            self.upgrade(connection)  # the other schema is fully migrated: it has every 0009 constraint
        self.test_it_closes_the_old_gaps_and_keeps_only_the_newest_open_session()

    def test_it_aborts_without_keys_and_changes_nothing(self) -> None:
        self.seed_old()
        before = {t: self.columns(t) for t in ("operators", "terminals", "factories")}
        for name, env in (
            ("no keys", {"TRAZA_CODE_ENC_KEYS": "", "TRAZA_CODE_INDEX_KEYS": ""}),
            ("malformed", {"TRAZA_CODE_ENC_KEYS": "k1:nope", "TRAZA_CODE_INDEX_KEYS": random_key_entry("k1")}),
        ):
            with self.subTest(name), patch.dict(os.environ, env), self.assertRaises(RuntimeError) as caught:
                self.upgrade()
            self.assertNotIn("nope", str(caught.exception).replace("is malformed", ""))
        self.assertEqual(before, {t: self.columns(t) for t in before})
        self.assertEqual(self.columns("operators") & {"operator_code"}, {"operator_code"})

    def test_it_rolls_back_whole_when_a_code_does_not_survive_encryption(self) -> None:
        self.seed_old()
        from cryptography.hazmat.primitives.ciphers import aead

        real = aead.AESGCM.decrypt
        with patch.object(aead.AESGCM, "decrypt", lambda self_, n, d, a: real(self_, n, d, a)[:-1] + b"x"):
            with self.assertRaises(RuntimeError):
                self.upgrade()
        with self.engine.connect() as c:
            plain = c.execute(text("SELECT operator_code FROM operators ORDER BY operator_code")).scalars().all()
        self.assertEqual(plain, ["12345678", "12345678", "OP-1"])  # nothing changed
        self.assertNotIn("operator_codes", self._tables())

    def test_it_refuses_an_idle_limit_it_would_have_to_change(self) -> None:
        self.seed_old(idle=7200)
        with self.assertRaisesRegex(RuntimeError, "idle limit"):
            self.upgrade()
        self.assertNotIn("operator_codes", self._tables())

    def test_the_start_up_check_refuses_a_database_without_the_0009_schema(self) -> None:
        from app.services.operator_key_check import verify_keys_against_stored_codes

        self.seed_old()
        with sessionmaker(self.engine)() as session:
            with self.assertRaisesRegex(codes.CodeKeyError, "0009_operators_terminals is not applied"):
                verify_keys_against_stored_codes(session)
        self.upgrade()
        with sessionmaker(self.engine)() as session:
            verify_keys_against_stored_codes(session)  # migrated, keys of this run: consistent

    def test_downgrade_is_refused(self) -> None:
        with self.assertRaises(RuntimeError):
            self.load_revision("0009_operators_terminals.py").downgrade()

    def _tables(self) -> set[str]:
        with self.engine.connect() as c:
            return {r[0] for r in c.execute(text(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = :s"), {"s": self.schema})}

    def test_it_builds_the_same_objects_as_the_models(self) -> None:
        self.upgrade()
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
                self.assertEqual(migrated[key], built[key])

    @staticmethod
    def _shape(engine, schema: str) -> dict:
        names = ("operator_codes", "operator_activations", "operator_auth_events")
        with engine.connect() as c:
            q = lambda sql, **p: c.execute(text(sql), {"s": schema, **p}).all()  # noqa: E731
            return {
                "columns": q("SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns "
                             "WHERE table_schema = :s AND (table_name = ANY(:n) OR (table_name = 'operators' AND "
                             "column_name IN ('code_ciphertext', 'code_enc_key_id', 'pin_hash')) OR "
                             "(table_name = 'factories' AND column_name = 'operator_session_epoch') OR "
                             "(table_name = 'operator_sessions' AND column_name = 'factory_epoch') OR "
                             "(table_name = 'operator_auth_throttles' AND column_name = 'consecutive_failures')) "
                             "ORDER BY 1, 2", n=list(names)),
                "constraints": q("SELECT conname FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid "
                                 "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = :s AND k.contype <> 'n' "
                                 "AND (t.relname = ANY(:n) OR conname LIKE 'ck_operators%' OR conname LIKE 'uq_terminals%' "
                                 "OR conname LIKE 'ck_terminals%' OR conname LIKE 'ck_factories_operator_session%' "
                                 "OR conname LIKE 'ck_operator_auth_throttles%') ORDER BY 1", n=list(names)),
                "indexes": q("SELECT indexname FROM pg_indexes WHERE schemaname = :s AND (tablename = ANY(:n) "
                             "OR indexname = 'uq_operator_sessions_terminal_open') ORDER BY 1", n=list(names)),
                "triggers": q("SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                              "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :s AND NOT t.tgisinternal "
                              "AND (c.relname = ANY(:n) OR t.tgname IN ('traza_operator_credentials_guard', "
                              "'traza_factory_status_guard_epoch', 'traza_010_session_epoch')) ORDER BY 1, 2",
                              n=list(names)),
                "functions": q("SELECT proname, regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc p "
                               "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = :s AND proname IN "
                               "('traza_guard_operator_credentials', 'traza_guard_operator_codes', "
                               "'traza_guard_operator_activations', 'traza_guard_operator_auth_events', "
                               "'traza_bump_session_epoch', 'traza_stamp_session_epoch') ORDER BY 1"),
            }


class KeyRotationTests(unittest.TestCase):
    _Integrity = harness.PostgreSQLIntegrityTests
    _Factories = factories_harness.FactoryPostgreSQLTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    PASSWORD = _Factories.PASSWORD
    BODY = _Factories.BODY
    sign_in = _Factories.sign_in
    create = _Factories.create
    del _Integrity, _Factories

    def setUp(self) -> None:  # noqa: F811
        harness.PostgreSQLIntegrityTests.setUp(self)
        self.old_enc, self.old_index = random_key_entry("e1"), random_key_entry("i1")
        self.new_enc, self.new_index = random_key_entry("e2"), random_key_entry("i2")
        self._set(self.old_enc, self.old_index)
        self.addCleanup(_code_keys.install_random_keys)

    def _set(self, enc: str, index: str) -> None:
        os.environ["TRAZA_CODE_ENC_KEYS"], os.environ["TRAZA_CODE_INDEX_KEYS"] = enc, index
        codes.reset_code_keys_cache()

    def world(self, client):
        ana = self.sign_in(client)
        factory = self.create(client, ana).json()["id"]
        terminal = client.post(f"/factories/{factory}/terminals", headers=ana, json={"name": "T"}).json()
        return ana, factory, terminal["credential"]

    def person(self, client, ana, factory, secret, name, pin):
        made = client.post(f"/factories/{factory}/operators", headers=ana, json={"name": name}).json()
        done = client.post("/operators/activate", headers={"X-Terminal-Credential": secret},
                           json={"factory_id": factory, "operator_code": made["code"], "pin": pin,
                                 "pin_confirmation": pin})
        self.assertEqual(done.status_code, 200, done.text)
        return made

    def login(self, client, factory, secret, code, pin):
        return client.post("/operators/login", headers={"X-Terminal-Credential": secret},
                           json={"factory_id": factory, "operator_code": code, "pin": pin}).status_code

    def factory_session(self):
        return sessionmaker(self.engine, expire_on_commit=False)

    def test_rotation_keeps_codes_readable_and_sign_in_working_before_during_and_after(self) -> None:
        with self.http_client() as client:
            ana, factory, secret = self.world(client)
            carlos = self.person(client, ana, factory, secret, "Carlos", "4827")
            laura = self.person(client, ana, factory, secret, "Laura", "7351")
            self.assertEqual(self.login(client, factory, secret, carlos["code"], "4827"), 200)
            # The new keys go first; the old ones stay as fallbacks.
            self._set(f"{self.new_enc},{self.old_enc}", f"{self.new_index},{self.old_index}")
            self.assertEqual(self.login(client, factory, secret, laura["code"], "7351"), 200)  # during
            before = rotate_code_keys.status(self.factory_session()())
            self.assertEqual(before["encryption"], {"e1": 2})
            changed = rotate_code_keys.rotate(self.factory_session(), batch_size=1)
            self.assertEqual(changed, 2)
            after = rotate_code_keys.status(self.factory_session()())
            self.assertEqual((after["encryption"], after["index"]), ({"e2": 2}, {"i2": 2}))
            self.assertEqual(rotate_code_keys.rotate(self.factory_session()), 0)  # idempotent
            listing = client.get(f"/factories/{factory}/operators", headers=ana).json()
            self.assertEqual(sorted(o["code"] for o in listing), sorted([carlos["code"], laura["code"]]))
            self.assertEqual(self.login(client, factory, secret, carlos["code"], "4827"), 200)  # after
            # Only now can the old keys go.
            self._set(self.new_enc, self.new_index)
            self.assertEqual(self.login(client, factory, secret, laura["code"], "7351"), 200)

    def test_an_old_key_cannot_be_dropped_while_a_current_code_uses_it(self) -> None:
        with self.http_client() as client:
            ana, factory, secret = self.world(client)
            self.person(client, ana, factory, secret, "Carlos", "4827")
            self._set(self.new_enc, self.new_index)  # old keys removed too early
            with self.assertRaises(codes.CodeKeyError):
                rotate_code_keys.rotate(self.factory_session())
            with self.assertRaises(codes.CodeKeyError):
                rotate_code_keys.require_keys_cover_data(self.factory_session()())

    def test_simultaneous_creations_stay_unique_while_a_rotation_runs(self) -> None:
        with self.http_client() as client:
            ana, factory, secret = self.world(client)
            for index in range(6):
                self.person(client, ana, factory, secret, f"Op {index}", ["4827", "7351", "9264", "5083", "3719", "6402"][index])
            self._set(f"{self.new_enc},{self.old_enc}", f"{self.new_index},{self.old_index}")

            def create(index: int):
                return client.post(f"/factories/{factory}/operators", headers=ana, json={"name": f"New {index}"})

            def rotate(_):
                return rotate_code_keys.rotate(self.factory_session(), batch_size=2)

            with ThreadPoolExecutor(max_workers=6) as pool:
                rotation = pool.submit(rotate, 0)
                created = [pool.submit(create, i) for i in range(8)]
                answers = [f.result() for f in created]
                rotation.result()
            self.assertEqual({a.status_code for a in answers}, {201})
            rotate_code_keys.rotate(self.factory_session())
        with self.Session() as session:
            ledger = session.execute(text("SELECT factory_id, index_key_id, code_index FROM operator_codes")).all()
            self.assertEqual(len(ledger), 14)
            self.assertEqual(len({(r[0], bytes(r[2])) for r in ledger}), 14)
            self.assertEqual({r[1] for r in ledger}, {"i2"})


if __name__ == "__main__":
    unittest.main()
