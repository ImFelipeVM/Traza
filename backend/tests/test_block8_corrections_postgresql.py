"""Block 8 correction round (audit findings 1, 2, 3, 4 and 6) against real PostgreSQL."""

from __future__ import annotations

import os
import threading
import time
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from sqlalchemy import func, select, text

from tests import test_postgresql_integrity as harness

from tests import _code_keys
from tests._code_keys import random_key_entry

from app.core import operator_codes as codes
from app.db.audit_context import set_audit_context, set_operator_origin
from app.main import app, verify_stored_codes
from app.services.operator_key_check import verify_keys_against_stored_codes
from app.models import Contribution, OperatorSession


class SessionEpochAndLoginRaceTests(unittest.TestCase):
    _Integrity = harness.PostgreSQLIntegrityTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    seed_factory = _Integrity.seed_factory
    add_keyed_owner = _Integrity.add_keyed_owner
    del _Integrity

    def login(self, client, ids, pin="1234"):
        return client.post(
            "/operators/login",
            json={"factory_id": str(ids["factory_id"]), "operator_code": "OP-1", "pin": pin},
            headers={"X-Terminal-Credential": ids["terminal_credential"]},
        )

    def cycle_factory(self, ids) -> None:
        """Deactivate and reactivate the Factory (two committed transactions)."""
        owner = self.add_keyed_owner(ids)
        for status in ("INACTIVE", "ACTIVE"):
            with self.Session() as session:
                set_audit_context(session, actor_user_id=owner, reason="test cycle")
                session.execute(text("UPDATE factories SET status = :s WHERE id = :f"),
                                {"s": status, "f": ids["factory_id"]})
                session.commit()

    def contributions(self) -> int:
        with self.Session() as session:
            return session.scalar(select(func.count()).select_from(Contribution))

    def test_a_session_from_before_a_factory_cycle_cannot_register_even_while_waiting_for_a_lock(self) -> None:
        ids = self.seed_factory(total=100, target=100)
        with self.http_client() as client:
            token = self.login(client, ids).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}", "X-Terminal-Credential": ids["terminal_credential"]}
            # Another connection holds the Operation row: the request loads its session
            # (valid at that moment) and then waits for this lock.
            holder = self.Session()
            holder.execute(text("SELECT 1 FROM operations WHERE id = :o FOR UPDATE"),
                           {"o": ids["operation_id"]})
            answers: list[int] = []

            def request() -> None:
                answers.append(client.post(
                    f"/operation-variants/{ids['operation_variant_id']}/contributions",
                    headers=headers, json={"quantity": 1, "client_request_id": str(uuid4())}).status_code)

            worker = threading.Thread(target=request)
            worker.start()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:  # wait until the request is really blocked on the lock
                with self.Session() as probe:
                    waiting = probe.scalar(text(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                        "AND datname = current_database()"))
                if waiting:
                    break
                time.sleep(0.05)
            else:
                holder.rollback()
                self.fail("the request never reached the lock wait")
            self.cycle_factory(ids)  # the epoch moves while it waits
            holder.rollback()
            holder.close()
            worker.join(timeout=20)
        self.assertEqual(answers, [401])
        self.assertEqual(self.contributions(), 0)
        with self.Session() as session:  # a rejection leaves the session as it was
            self.assertEqual(session.scalar(select(func.count()).select_from(OperatorSession)
                                            .where(OperatorSession.revoked_at.is_(None))), 1)

    def test_the_comparison_is_made_by_the_service_after_it_holds_the_factory_lock(self) -> None:
        from app.services.production import register_contribution_with_status

        ids = self.seed_factory(total=100, target=100)
        with self.http_client() as client:
            self.login(client, ids)
        with self.Session() as session:
            stored = session.scalar(select(OperatorSession.factory_epoch))
        self.cycle_factory(ids)
        for epoch, expected in ((stored, PermissionError), (stored + 2, None)):
            with self.Session() as session:
                kwargs = dict(
                    factory_id=ids["factory_id"], operation_variant_id=ids["operation_variant_id"],
                    operator_id=ids["operator_id"], terminal_id=ids["terminal_id"],
                    terminal_credential_hash=harness.terminal_hash_of(ids), quantity=1,
                    session_factory_epoch=epoch,
                )
                if expected is None:
                    self.assertTrue(register_contribution_with_status(session, **kwargs)[1])
                else:
                    with self.assertRaises(expected):
                        register_contribution_with_status(session, **kwargs)
                session.commit()
        self.assertEqual(self.contributions(), 1)

    def test_ten_simultaneous_sign_ins_on_one_terminal_never_fail_and_leave_one_session(self) -> None:
        ids = self.seed_factory()
        with self.http_client() as client:
            for round_number in range(25):
                with ThreadPoolExecutor(max_workers=10) as pool:
                    codes = list(pool.map(lambda _: self.login(client, ids).status_code, range(10)))
                self.assertEqual(set(codes), {200}, (round_number, codes))
                with self.Session() as session:
                    self.assertEqual(session.scalar(select(func.count()).select_from(OperatorSession)
                                                    .where(OperatorSession.revoked_at.is_(None))), 1)

    def test_ten_second_steps_of_sign_in_race_for_the_same_terminal_without_an_integrity_error(self) -> None:
        """The second step alone, released together by a barrier, with no open session to lock."""
        from datetime import datetime, timezone

        from app.services.operator_authentication import authenticate_operator, open_operator_session

        ids = self.seed_factory()
        for round_number in range(10):
            with self.Session() as session:
                result = authenticate_operator(
                    session, factory_id=ids["factory_id"], operator_code="OP-1", pin="1234",
                    terminal_credential=ids["terminal_credential"], now=datetime.now(timezone.utc))
                session.commit()
            self.assertIsNotNone(result.operator)
            with self.Session() as session:
                session.execute(text("UPDATE operator_sessions SET revoked_at = now() WHERE revoked_at IS NULL"))
                session.commit()
            barrier = threading.Barrier(10)

            def second_step(_):
                with self.Session() as session:
                    barrier.wait(timeout=10)
                    try:
                        opened = open_operator_session(session, factory_id=ids["factory_id"], result=result)
                        session.commit()
                        return "opened" if opened else "refused"
                    except Exception as exc:  # noqa: BLE001 - the point is that nothing is raised
                        session.rollback()
                        return type(exc).__name__

            with ThreadPoolExecutor(max_workers=10) as pool:
                outcomes = list(pool.map(second_step, range(10)))
            self.assertEqual(set(outcomes), {"opened"}, (round_number, outcomes))
            with self.Session() as session:
                self.assertEqual(session.scalar(select(func.count()).select_from(OperatorSession)
                                                .where(OperatorSession.revoked_at.is_(None))), 1)


class StartupKeyCheckTests(unittest.TestCase):
    _Integrity = harness.PostgreSQLIntegrityTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    seed_factory = _Integrity.seed_factory
    del _Integrity

    def start(self) -> None:
        """What the application does at start-up, against this test's temporary schema."""
        with self.http_client():
            codes.validate_code_keys()
            verify_stored_codes()

    def use(self, enc: str, index: str) -> None:
        os.environ["TRAZA_CODE_ENC_KEYS"], os.environ["TRAZA_CODE_INDEX_KEYS"] = enc, index
        codes.reset_code_keys_cache()

    def current_keys(self) -> tuple[str, str]:
        return os.environ["TRAZA_CODE_ENC_KEYS"], os.environ["TRAZA_CODE_INDEX_KEYS"]

    def refuses(self, *fragments: str) -> str:
        with self.assertRaises(codes.CodeKeyError) as caught:
            self.start()
        message = str(caught.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)
        return message

    def test_an_empty_database_and_the_right_keys_start(self) -> None:
        self.start()  # no operators yet
        self.seed_factory()
        self.start()

    def test_wrong_missing_or_incompatible_keys_stop_the_start_with_a_clear_message(self) -> None:
        self.seed_factory()
        enc, index = self.current_keys()
        enc_id, index_id = enc.split(":")[0], index.split(":")[0]
        secrets_in_play = [enc.split(":")[1], index.split(":")[1]]
        with patch.dict(os.environ):
            cases = {
                "another cipher key under the same identifier": (random_key_entry(enc_id), index, "opens none"),
                "cipher key of another identifier only": (random_key_entry("zz"), index, "not configured"),
                "another index key under the same identifier": (enc, random_key_entry(index_id), "matches none"),
                "index key of another identifier only": (enc, random_key_entry("zz"), "not configured"),
            }
            for name, (bad_enc, bad_index, fragment) in cases.items():
                with self.subTest(name):
                    self.use(bad_enc, bad_index)
                    message = self.refuses(fragment)
                    for secret in secrets_in_play + [bad_enc.split(":")[1], bad_index.split(":")[1], "OP-1"]:
                        self.assertNotIn(secret, message)
            # Old and new keys together, new first, still cover the data.
            self.use(f"{random_key_entry('e9')},{enc}", f"{random_key_entry('i9')},{index}")
            self.start()
        codes.reset_code_keys_cache()

    def test_a_damaged_row_stops_the_start_and_the_message_hides_everything(self) -> None:
        ids = self.seed_factory()
        with self.Session() as session:
            set_operator_origin(session, "key_rotation")
            session.execute(text("UPDATE operators SET code_ciphertext = decode('00112233445566778899aabbccddeeff00', 'hex') "
                                 "WHERE id = :o"), {"o": ids["operator_id"]})
            session.commit()
        message = self.refuses("opens none")
        self.assertNotIn("OP-1", message)
        self.assertNotIn("00112233", message)

    def add_operators(self, ids, how_many: int) -> list:
        added = []
        with self.Session() as session:
            for index in range(how_many):
                operator_id = uuid4()
                _code_keys.add_operator(
                    session, operator_id=operator_id, factory_id=ids["factory_id"],
                    code=f"5500{index:04d}", name=f"Extra {index}", pin_hash=None, status="ACTIVE")
                added.append(operator_id)
            session.commit()
        return sorted(added)

    def damage(self, operator_id) -> None:
        with self.Session() as session:
            set_operator_origin(session, "key_rotation")
            session.execute(text("UPDATE operators SET code_ciphertext = decode('00112233445566778899aabbccddeeff00', 'hex') "
                                 "WHERE id = :o"), {"o": operator_id})
            session.commit()

    def test_one_damaged_row_among_readable_ones_is_a_warning_not_a_stop(self) -> None:
        ids = self.seed_factory()
        extra = self.add_operators(ids, 2)
        self.damage(extra[0])
        with self.assertLogs("traza.startup", level="WARNING") as logged:
            self.start()  # the key is right: another row opens
        text_logged = "\n".join(logged.output)
        self.assertIn("1 examined Operator code(s)", text_logged)
        self.assertNotIn("5500", text_logged)
        self.assertNotIn("OP-1", text_logged)
        # With the key wrong, nothing opens: that still stops the start.
        enc, index = self.current_keys()
        with patch.dict(os.environ):
            self.use(random_key_entry(enc.split(":")[0]), index)
            self.refuses("opens none")
        codes.reset_code_keys_cache()

    def test_a_row_outside_the_sample_is_found_by_the_full_sweep(self) -> None:
        import io
        from contextlib import redirect_stdout

        from sqlalchemy.orm import sessionmaker

        from app.commands import rotate_code_keys
        from app.services import operator_key_check

        ids = self.seed_factory()
        extra = self.add_operators(ids, 3)
        with self.Session() as session:  # a wrong digest on the last operator in the sample order
            last = session.scalar(text("SELECT operator_id FROM operator_codes ORDER BY operator_id DESC LIMIT 1"))
            set_operator_origin(session, "key_rotation")
            session.execute(text("UPDATE operator_codes SET code_index = decode(repeat('ab', 32), 'hex') "
                                 "WHERE operator_id = :o"), {"o": last})
            session.commit()
        with patch.object(operator_key_check, "SAMPLE_SIZE", 1):
            self.start()  # sampling sees only the first row: the start goes on
            with self.Session() as session:
                report = rotate_code_keys.full_check(session)
        self.assertEqual(list(report.mismatched_digests.values()), [1])
        output, code = io.StringIO(), None
        with patch.object(rotate_code_keys, "SessionLocal", sessionmaker(self.engine)), redirect_stdout(output):
            code = rotate_code_keys.main(["--status"])
        self.assertEqual(code, 2)
        self.assertIn("PROBLEM: 1 digest(s)", output.getvalue())
        self.assertNotIn("5500", output.getvalue())

    def test_the_status_sweep_is_clean_when_everything_matches(self) -> None:
        from app.commands import rotate_code_keys

        ids = self.seed_factory()
        self.add_operators(ids, 2)
        with self.Session() as session:
            report = rotate_code_keys.full_check(session)
        self.assertFalse(report.has_problems)
        self.assertEqual(sum(report.examined_encryption.values()), 3)

    def test_the_real_application_start_refuses_wrong_keys_through_its_lifespan(self) -> None:
        self.seed_factory()
        enc, index = self.current_keys()
        with self.http_client() as client:
            with client:  # the lifespan runs here, with the right keys
                self.assertEqual(client.get("/health").status_code, 200)
        with patch.dict(os.environ):
            self.use(random_key_entry(enc.split(":")[0]), index)
            with self.http_client() as client:
                with self.assertRaises(codes.CodeKeyError):
                    with client:
                        pass
        codes.reset_code_keys_cache()

    def test_the_check_only_reads(self) -> None:
        self.seed_factory()
        def snapshot():
            with self.Session() as session:
                return session.execute(text(
                    "SELECT (SELECT count(*) FROM audit_logs), (SELECT count(*) FROM operator_codes), "
                    "(SELECT count(*) FROM operators), (SELECT md5(string_agg(code_ciphertext::text, ',')) FROM operators)")).one()
        before = snapshot()
        self.start()
        self.assertEqual(before, snapshot())


if __name__ == "__main__":
    unittest.main()
