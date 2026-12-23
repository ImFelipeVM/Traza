"""Block 8, findings M4 and M5: a repeated or simultaneous request identifier never fails with 500.

Block 9 renames the field to ``client_request_id`` (unique per Factory); ``id`` is the server's own."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from sqlalchemy import func, select

from tests import test_postgresql_integrity as harness

from app.models import Contribution, OperatorSession
from app.services.production import register_contribution_with_status


class ContributionIdentifierTests(unittest.TestCase):
    _Integrity = harness.PostgreSQLIntegrityTests
    setUpClass = classmethod(_Integrity.setUpClass.__func__)
    tearDownClass = classmethod(_Integrity.tearDownClass.__func__)
    setUp = _Integrity.setUp
    tearDown = _Integrity.tearDown
    http_client = _Integrity.http_client
    seed_factory = _Integrity.seed_factory
    del _Integrity

    def sign_in(self, client, ids):
        response = client.post(
            "/operators/login",
            json={"factory_id": str(ids["factory_id"]), "operator_code": "OP-1", "pin": "1234"},
            headers={"X-Terminal-Credential": ids["terminal_credential"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['access_token']}",
                "X-Terminal-Credential": ids["terminal_credential"]}

    def contribute(self, client, ids, headers, identifier, quantity=1):
        return client.post(
            f"/operation-variants/{ids['operation_variant_id']}/contributions", headers=headers,
            json={"quantity": quantity, "client_request_id": str(identifier)},
        )

    def count(self) -> int:
        with self.Session() as session:
            return session.scalar(select(func.count()).select_from(Contribution))

    def test_a_repeat_with_the_same_data_answers_alike_and_keeps_the_session(self) -> None:
        ids = self.seed_factory(total=100, target=100)
        identifier = uuid4()
        with self.http_client() as client:
            first = self.contribute(client, ids, self.sign_in(client, ids), identifier)
            self.assertEqual((first.status_code, first.json()["session_expired"]), (201, True))
            headers = self.sign_in(client, ids)
            again = self.contribute(client, ids, headers, identifier)
            self.assertEqual(again.status_code, 201, again.text)
            self.assertEqual(again.json()["id"], first.json()["id"])
            self.assertEqual(again.json()["quantity"], first.json()["quantity"])
            self.assertFalse(again.json()["session_expired"])
            self.assertEqual(self.count(), 1)
            # The session was not consumed: it still registers something new.
            self.assertEqual(self.contribute(client, ids, headers, uuid4(), 2).status_code, 201)
        self.assertEqual(self.count(), 2)

    def test_other_data_or_another_factory_get_the_same_refusal(self) -> None:
        ids = self.seed_factory(total=100, target=100)
        identifier = uuid4()
        with self.http_client() as client:
            self.contribute(client, ids, self.sign_in(client, ids), identifier)
            different = self.contribute(client, ids, self.sign_in(client, ids), identifier, 5)
            self.assertEqual(different.status_code, 409)
        # The identifier belongs to one Factory: another Factory presenting it learns nothing (the
        # request is treated as new and, with no such variant there, ends as any unknown variant does).
        other_factory = uuid4()
        with self.Session() as session:
            with self.assertRaisesRegex(LookupError, "Available operation variant not found"):
                register_contribution_with_status(
                    session, factory_id=other_factory,
                    operation_variant_id=ids["operation_variant_id"], operator_id=ids["operator_id"],
                    terminal_id=ids["terminal_id"], terminal_credential_hash="x", quantity=1,
                    client_request_id=identifier, session_factory_epoch=0,
                )
            session.rollback()
            self.assertEqual(different.json()["detail"], "The request identifier was already used for different data")
            # The rejection left the session open for a retry.
            self.assertEqual(session.scalar(select(func.count()).select_from(OperatorSession)
                                            .where(OperatorSession.revoked_at.is_(None))), 1)

    def test_simultaneous_requests_with_one_identifier_create_one_row_and_no_500(self) -> None:
        ids = self.seed_factory(total=100, target=100)
        identifier = uuid4()

        def register(_):
            with self.Session() as session:
                created = register_contribution_with_status(
                    session, factory_id=ids["factory_id"],
                    operation_variant_id=ids["operation_variant_id"], operator_id=ids["operator_id"],
                    terminal_id=ids["terminal_id"],
                    terminal_credential_hash=harness.terminal_hash_of(ids), quantity=3,
                    client_request_id=identifier, session_factory_epoch=0,
                )[1]
                session.commit()
                return created

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(register, range(8)))
        self.assertEqual(sorted(outcomes), [False] * 7 + [True])
        self.assertEqual(self.count(), 1)


if __name__ == "__main__":
    unittest.main()
