"""Registering, withdrawing and correcting contributions in the Block 9 world (temporary schemas only).

Covers CA-6, CA-11, CA-12 (functional part), CA-14, CA-15 (the part that stays in the backend),
CA-16, CA-17 and CA-19 of the plan.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from tests._production_harness import ProductionHarness

from app.db.postgresql_integrity import CAPACITY_CONSTRAINT
from app.models import AuditLog, Contribution, OperatorSession
from app.services.production import register_contribution_with_status

CORRECT = "contributions.correct"


class Base(ProductionHarness):
    def setup_world(self, client, *, email="ana@example.com", key="key-1", targets=None, variants=None):
        auth, factory = self.owner_world(client, email=email, key=key)
        extra = {"variants": variants} if variants else {}
        batch = self.new_batch(client, auth, factory, **extra).json()
        ops = self.seed_operation(factory, batch["id"], targets=targets)
        operator = self.operator_world(client, auth, factory)
        return auth, factory, batch, ops, operator

    def contributions(self):
        with self.Session() as session:
            return list(session.scalars(select(Contribution).order_by(Contribution.registered_at)))

    def terminal_hash(self, world):
        with self.Session() as session:
            return session.scalar(text("SELECT credential_hash FROM terminals WHERE id = :t"), {"t": world["terminal_id"]})

    def register(self, factory, ov, world, quantity=1, request_id=None, epoch=0):
        with self.Session() as session:
            row, created = register_contribution_with_status(
                session, factory_id=UUID(factory), operation_variant_id=ov, operator_id=world["operator_id"],
                terminal_id=world["terminal_id"], terminal_credential_hash=self.terminal_hash(world),
                quantity=quantity, session_factory_epoch=epoch, client_request_id=request_id)
            session.commit()
            return row.id, created


class RegistrationTests(Base):
    def test_the_server_assigns_the_id_and_the_session_is_consumed_only_by_a_new_contribution(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client)
            headers = self.operator_login(client, operator)
            request_id = uuid4()
            first = self.contribute(client, headers, ops["variants"]["Azul"], 5, request_id)
            self.assertEqual(first.status_code, 201, first.text)
            body = first.json()
            self.assertEqual((body["client_request_id"], body["session_expired"]), (str(request_id), True))
            self.assertNotEqual(body["id"], str(request_id))
            # The same request again, from a new session: the same contribution, session untouched.
            headers = self.operator_login(client, operator)
            again = self.contribute(client, headers, ops["variants"]["Azul"], 5, request_id)
            self.assertEqual((again.status_code, again.json()["id"], again.json()["session_expired"]),
                             (201, body["id"], False))
            self.assertEqual(self.contribute(client, headers, ops["variants"]["Azul"], 2).status_code, 201)
        self.assertEqual(len(self.contributions()), 2)

    def test_the_request_identifier_is_required_and_the_quantity_is_bounded(self) -> None:
        """CA-14 (omitted: 422) and CA-15 (1,000,001 is always refused)."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client)
            headers = self.operator_login(client, operator)
            path = f"/operation-variants/{ops['variants']['Azul']}/contributions"
            for body in ({"quantity": 1}, {"quantity": 1_000_001, "client_request_id": str(uuid4())},
                         {"quantity": 0, "client_request_id": str(uuid4())},
                         {"quantity": True, "client_request_id": str(uuid4())},
                         {"quantity": 1.5, "client_request_id": str(uuid4())},
                         {"quantity": 1, "client_request_id": "not-a-uuid"}):
                with self.subTest(body=body):
                    self.assertEqual(client.post(path, json=body, headers=headers).status_code, 422)
            # Nothing was consumed: the session still registers.
            self.assertEqual(self.contribute(client, headers, ops["variants"]["Azul"], 1).status_code, 201)

    def test_a_closed_order_or_operation_refuses_the_contribution_and_keeps_the_session(self) -> None:
        """CA-6 and the functional part of CA-12: 409, no row, session intact; accepted again once reopened."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client)
            headers = self.operator_login(client, operator)
            ov = ops["variants"]["Azul"]
            close_operation = lambda: client.post(f"/factories/{factory}/operations/{ops['operation_id']}/close",
                                                  json={"reason": "x"}, headers=auth)
            self.assertEqual(close_operation().status_code, 200)
            self.assertEqual(self.contribute(client, headers, ov).status_code, 409)
            client.post(f"/factories/{factory}/operations/{ops['operation_id']}/reopen", json={"reason": "x"}, headers=auth)
            client.post(f"/factories/{factory}/batches/{batch['id']}/close", json={"note": "x"}, headers=auth)
            self.assertEqual(self.contribute(client, headers, ov).status_code, 409)
            self.assertEqual(self.contributions(), [])
            client.post(f"/factories/{factory}/batches/{batch['id']}/reopen", json={"reason": "x"}, headers=auth)
            self.assertEqual(self.contribute(client, headers, ov).status_code, 201)  # the same session

    def test_a_contribution_beyond_the_remaining_quantity_is_a_409_and_keeps_the_session(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client, targets={"Azul": 10, "Negro": None})
            headers = self.operator_login(client, operator)
            ov = ops["variants"]["Azul"]
            self.assertEqual(self.contribute(client, headers, ov, 11).status_code, 409)
            self.assertEqual(self.contribute(client, headers, ov, 10).status_code, 201)
            headers = self.operator_login(client, operator)
            self.assertEqual(self.contribute(client, headers, ov, 1).status_code, 409)

    def test_listing_the_available_operations_changes_nothing_about_the_session(self) -> None:
        """CA-19."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client, targets={"Azul": 10, "Negro": 5})
            full = self.seed_operation(factory, batch["id"], name="Lleno", targets={"Azul": 3, "Negro": None})
            self.add_contribution(factory, full["variants"]["Azul"], operator, 3)
            closed = self.seed_operation(factory, batch["id"], name="Cerrada")
            client.post(f"/factories/{factory}/operations/{closed['operation_id']}/close",
                        json={"reason": "x"}, headers=auth)
            headers = self.operator_login(client, operator)
            with self.Session() as session:
                before = session.execute(select(OperatorSession.expires_at, OperatorSession.revoked_at)).one()
            time.sleep(0.05)
            listed = client.get("/operator/operations", headers=headers)
            self.assertEqual(listed.status_code, 200, listed.text)
            with self.Session() as session:
                after = session.execute(select(OperatorSession.expires_at, OperatorSession.revoked_at)).one()
            self.assertEqual(tuple(before), tuple(after))
            self.assertIsNone(after.revoked_at)
            (entry,) = listed.json()
            self.assertEqual((entry["operation_name"], entry["batch_code"]), ("Costura", "LOT-000001"))
            self.assertEqual({v["variant_name"]: v["remaining_quantity"] for v in entry["variants"]},
                             {"Azul": 10, "Negro": 5})
            # No targets, customers or other people's data for an Operator.
            self.assertNotIn("customer", listed.text.lower())
            self.assertNotIn("target_quantity", listed.text)
            self.assertEqual(self.contribute(client, headers, ops["variants"]["Azul"], 1).status_code, 201)
            self.assertEqual(client.get("/operator/operations").status_code, 401)

    def test_the_same_identifier_in_another_factory_is_another_contribution_and_reveals_nothing(self) -> None:
        """CA-14: per-Factory uniqueness; different data in the same Factory is a 409."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client)
            other_auth, other_factory = self.owner_world(client, email="other@example.com", key="key-2")
            other_batch = self.new_batch(client, other_auth, other_factory).json()
            other_ops = self.seed_operation(other_factory, other_batch["id"])
            other_operator = self.operator_world(client, other_auth, other_factory, name="Otra")
            shared = uuid4()
            mine = self.contribute(client, self.operator_login(client, operator), ops["variants"]["Azul"], 4, shared)
            theirs = self.contribute(client, self.operator_login(client, other_operator),
                                     other_ops["variants"]["Azul"], 9, shared)
            self.assertEqual((mine.status_code, theirs.status_code), (201, 201), theirs.text)
            self.assertNotEqual(mine.json()["id"], theirs.json()["id"])
            self.assertEqual(theirs.json()["quantity"], 9)
            different = self.contribute(client, self.operator_login(client, operator), ops["variants"]["Azul"], 5, shared)
            self.assertEqual((different.status_code, different.json()["detail"]),
                             (409, "The request identifier was already used for different data"))

    def test_a_retry_with_the_id_a_client_chose_before_the_migration_returns_the_original(self) -> None:
        """CA-14: such a contribution has ``id`` equal to the request id the client keeps retrying with."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client)
            legacy = uuid4()
            with self.Session() as session:
                session.add(Contribution(
                    id=legacy, factory_id=UUID(factory), operation_variant_id=ops["variants"]["Azul"],
                    operator_id=operator["operator_id"], terminal_id=operator["terminal_id"], quantity=4,
                    status="ACTIVE"))
                session.commit()
            again = self.contribute(client, self.operator_login(client, operator), ops["variants"]["Azul"], 4, legacy)
            self.assertEqual((again.status_code, again.json()["id"], again.json()["session_expired"]),
                             (201, str(legacy), False))
            different = self.contribute(client, self.operator_login(client, operator), ops["variants"]["Azul"], 7, legacy)
            self.assertEqual(different.status_code, 409)
        self.assertEqual(len(self.contributions()), 1)

    def test_the_older_id_lookup_never_finds_a_contribution_of_another_factory(self) -> None:
        """CA-14: the search by ``id`` is limited to the Factory of the caller; a foreign row does not exist for it."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client)
            other_auth, other_factory = self.owner_world(client, email="other@example.com", key="key-2")
            other_batch = self.new_batch(client, other_auth, other_factory).json()
            other_ops = self.seed_operation(other_factory, other_batch["id"])
            other_operator = self.operator_world(client, other_auth, other_factory, name="Otra")
            foreign = uuid4()  # the ``id`` of a contribution that belongs to the other Factory
            with self.Session() as session:
                session.add(Contribution(
                    id=foreign, factory_id=UUID(other_factory), operation_variant_id=other_ops["variants"]["Azul"],
                    operator_id=other_operator["operator_id"], terminal_id=other_operator["terminal_id"],
                    quantity=9, status="ACTIVE"))
                session.commit()
            mine = self.contribute(client, self.operator_login(client, operator), ops["variants"]["Azul"], 4, foreign)
            # Not the foreign row, not a 409, and nothing of the foreign row in the answer: a new contribution.
            self.assertEqual((mine.status_code, mine.json()["session_expired"]), (201, True), mine.text)
            self.assertNotEqual(mine.json()["id"], str(foreign))
            self.assertEqual(mine.json()["quantity"], 4)
            # In its own Factory the same identifier does find the row (the positive control).
            home = self.contribute(client, self.operator_login(client, other_operator),
                                   other_ops["variants"]["Azul"], 9, foreign)
            self.assertEqual((home.status_code, home.json()["id"], home.json()["session_expired"]),
                             (201, str(foreign), False), home.text)
        rows = {(str(row.factory_id), row.quantity) for row in self.contributions()}
        self.assertEqual(rows, {(factory, 4), (other_factory, 9)})

    def test_ten_simultaneous_requests_with_one_identifier_leave_one_row(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(client)
        shared = uuid4()
        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(
                lambda _: self.register(factory, ops["variants"]["Azul"], operator, 3, shared), range(10)))
        self.assertEqual(sorted(created for _id, created in outcomes), [False] * 9 + [True])
        self.assertEqual(len({identifier for identifier, _created in outcomes}), 1)
        self.assertEqual(len(self.contributions()), 1)

    def test_twenty_threads_of_ten_against_a_target_of_one_hundred_accept_exactly_ten(self) -> None:
        """CA-11: ten accepted, the rest rejected by capacity, never over the target, never a 500."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.setup_world(
                client, targets={"Azul": 100, "Negro": None},
                variants=[{"name": "Azul", "quantity": 120}, {"name": "Negro", "quantity": 40}])

        def attempt(_):
            try:
                self.register(factory, ops["variants"]["Azul"], operator, 10)
                return "accepted"
            except DBAPIError as error:
                return error.orig.diag.constraint_name or error.orig.sqlstate

        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(attempt, range(20)))
        self.assertEqual(results.count("accepted"), 10, results)
        self.assertEqual(set(results) - {"accepted"}, {CAPACITY_CONSTRAINT})
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.sum(Contribution.quantity))), 100)


class WithdrawAndCorrectTests(Base):
    def route(self, factory, tail):
        return f"/factories/{factory}/{tail}"

    def audit(self, contribution_id, action=None):
        with self.Session() as session:
            statement = select(AuditLog).where(AuditLog.entity_id == UUID(str(contribution_id)))
            if action:
                statement = statement.where(AuditLog.action == action)
            return list(session.scalars(statement.order_by(AuditLog.created_at)))

    def small_world(self, client, **kwargs):
        auth, factory, batch, ops, operator = self.setup_world(client, targets={"Azul": 10, "Negro": 10}, **kwargs)
        return auth, factory, batch, ops, operator

    def test_withdrawing_keeps_the_row_the_reason_and_the_actor_and_frees_capacity(self) -> None:
        """CA-16."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            ov = ops["variants"]["Azul"]
            kept = self.add_contribution(factory, ov, operator, 10)  # the variant is full
            with self.Session() as session:
                full = register_contribution_with_status
                with self.assertRaises(DBAPIError):
                    full(session, factory_id=UUID(factory), operation_variant_id=ov,
                         operator_id=operator["operator_id"], terminal_id=operator["terminal_id"],
                         terminal_credential_hash=self.terminal_hash(operator), quantity=1, session_factory_epoch=0)
                    session.commit()
            withdrawn = client.post(self.route(factory, f"contributions/{kept}/withdraw"),
                                    json={"reason": "Pieza defectuosa"}, headers=auth)
            self.assertEqual((withdrawn.status_code, withdrawn.json()["status"]), (200, "WITHDRAWN"), withdrawn.text)
            self.assertEqual(client.post(self.route(factory, f"contributions/{kept}/withdraw"),
                                         json={"reason": "otra vez"}, headers=auth).status_code, 409)
            # The capacity is free again and the row is still there.
            self.assertEqual(self.contribute(client, self.operator_login(client, operator), ov, 10).status_code, 201)
        statuses = sorted(row.status for row in self.contributions())
        self.assertEqual(statuses, ["ACTIVE", "WITHDRAWN"])
        (entry,) = self.audit(kept, "contribution.withdrawn")
        self.assertEqual((entry.reason, entry.actor_user_id, entry.old_values["status"], entry.new_values["status"]),
                         ("Pieza defectuosa", self.user_id(), "ACTIVE", "WITHDRAWN"))

    def test_a_correction_changes_the_quantity_inside_capacity_and_is_audited_with_old_and_new_values(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            ov = ops["variants"]["Azul"]
            row = self.add_contribution(factory, ov, operator, 4)
            path = self.route(factory, f"contributions/{row}/correct")
            for body, expected in (
                ({"reason": "r", "quantity": 11}, 409),         # beyond the target
                ({"reason": "r"}, 422), ({"quantity": 5}, 422),    # nothing to change / no reason
                ({"reason": "r", "quantity": 0}, 422), ({"reason": "r\x00", "quantity": 5}, 422),
                ({"reason": "r", "quantity": 5, "status": "ACTIVE"}, 422),  # a status is never accepted
                ({"reason": "Conteo mal hecho", "quantity": 6}, 200),
            ):
                with self.subTest(body=body):
                    self.assertEqual(client.post(path, json=body, headers=auth).status_code, expected)
        (entry,) = self.audit(row, "contribution.corrected")
        self.assertEqual((entry.old_values["quantity"], entry.new_values["quantity"], entry.reason),
                         (4, 6, "Conteo mal hecho"))

    def test_a_withdrawn_contribution_is_never_corrected_or_made_active_again(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            row = self.add_contribution(factory, ops["variants"]["Azul"], operator, 4, status="ACTIVE")
            client.post(self.route(factory, f"contributions/{row}/withdraw"), json={"reason": "x"}, headers=auth)
            response = client.post(self.route(factory, f"contributions/{row}/correct"),
                                   json={"reason": "x", "quantity": 3}, headers=auth)
            self.assertEqual(response.status_code, 409)

    def test_withdrawing_and_correcting_still_work_after_the_order_or_operation_closes(self) -> None:
        """CA-16, the closed cases: accepted with reason and audit."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            ov = ops["variants"]["Azul"]
            first = self.add_contribution(factory, ov, operator, 4)
            second = self.add_contribution(factory, ov, operator, 3)
            client.post(self.route(factory, f"operations/{ops['operation_id']}/close"), json={"reason": "x"}, headers=auth)
            self.assertEqual(client.post(self.route(factory, f"contributions/{first}/correct"),
                                         json={"reason": "Ajuste", "quantity": 5}, headers=auth).status_code, 200)
            client.post(self.route(factory, f"batches/{batch['id']}/close"), json={"note": "x"}, headers=auth)
            self.assertEqual(client.post(self.route(factory, f"contributions/{second}/withdraw"),
                                         json={"reason": "Retiro"}, headers=auth).status_code, 200)
            self.assertEqual(client.post(self.route(factory, f"contributions/{first}/correct"),
                                         json={"reason": "Otro ajuste", "quantity": 6}, headers=auth).status_code, 200)
        self.assertEqual(len(self.audit(first, "contribution.corrected")), 2)
        self.assertEqual(len(self.audit(second, "contribution.withdrawn")), 1)

    def test_a_correction_that_moves_to_a_variant_in_a_closed_operation_or_order_is_refused(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            other = self.seed_operation(factory, batch["id"], name="Lavado", targets={"Azul": 10, "Negro": None})
            row = self.add_contribution(factory, ops["variants"]["Azul"], operator, 4)
            path = self.route(factory, f"contributions/{row}/correct")
            body = {"reason": "Se registró en la operación equivocada", "operation_variant_id": str(other["variants"]["Azul"])}
            client.post(self.route(factory, f"operations/{other['operation_id']}/close"), json={"reason": "x"}, headers=auth)
            refused = client.post(path, json=body, headers=auth)
            self.assertEqual((refused.status_code, refused.json()["detail"]),
                             (409, "Contributions can only be moved into an OPEN operation"))
            client.post(self.route(factory, f"operations/{other['operation_id']}/reopen"), json={"reason": "x"}, headers=auth)
            client.post(self.route(factory, f"batches/{batch['id']}/close"), json={"note": "x"}, headers=auth)
            refused = client.post(path, json=body, headers=auth)
            self.assertEqual((refused.status_code, refused.json()["detail"]),
                             (409, "Contributions can only be moved into an OPEN production order"))
            client.post(self.route(factory, f"batches/{batch['id']}/reopen"), json={"reason": "x"}, headers=auth)
            moved = client.post(path, json=body, headers=auth)
            self.assertEqual(moved.status_code, 200, moved.text)
            self.assertEqual(moved.json()["operation_variant_id"], str(other["variants"]["Azul"]))
            # An unknown destination, or one of another Factory, is the same 404.
            unknown = client.post(path, json={**body, "operation_variant_id": str(uuid4())}, headers=auth)
            self.assertEqual(unknown.status_code, 404)

    def test_a_contribution_in_a_statement_cannot_be_withdrawn_or_corrected_not_even_by_sql(self) -> None:
        """CA-17."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            row = self.add_contribution(factory, ops["variants"]["Azul"], operator, 4)
            self.settle(factory, row, operator["operator_id"], 4)
            for tail, body in (("withdraw", {"reason": "x"}), ("correct", {"reason": "x", "quantity": 3})):
                with self.subTest(route=tail):
                    response = client.post(self.route(factory, f"contributions/{row}/{tail}"), json=body, headers=auth)
                    self.assertEqual((response.status_code, response.json()["detail"]),
                                     (409, "The contribution is already part of a compensation statement"))
        with self.Session() as session:
            session.execute(text("SELECT set_config('traza.actor_user_id', :u, true)"), {"u": str(self.user_id())})
            session.execute(text("SELECT set_config('traza.reason', 'x', true)"))
            for statement in ("UPDATE contributions SET status = 'WITHDRAWN'", "UPDATE contributions SET quantity = 3"):
                with self.subTest(statement=statement):
                    with self.assert_db_error("55000", message="compensation statement"):
                        session.execute(text(statement))
                        session.flush()
                    session.rollback()
                    session.execute(text("SELECT set_config('traza.actor_user_id', :u, true)"), {"u": str(self.user_id())})
                    session.execute(text("SELECT set_config('traza.reason', 'x', true)"))
        self.assertEqual([c.status for c in self.contributions()], ["ACTIVE"])

    def test_a_contribution_in_a_statement_refuses_changes_of_operator_terminal_and_variant_by_sql_too(self) -> None:
        """CA-17: the trigger guards every column of the row, not only the status and the quantity."""
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            second = self.operator_world(client, auth, factory, name="Otra")
            row = self.add_contribution(factory, ops["variants"]["Azul"], operator, 4)
            self.settle(factory, row, operator["operator_id"], 4)
        changes = (
            ("operator_id", second["operator_id"]),
            ("terminal_id", second["terminal_id"]),
            ("operation_variant_id", ops["variants"]["Negro"]),
        )
        with self.Session() as session:
            for column, value in changes:
                with self.subTest(column=column):
                    session.execute(text("SELECT set_config('traza.actor_user_id', :u, true)"), {"u": str(self.user_id())})
                    session.execute(text("SELECT set_config('traza.reason', 'x', true)"))
                    with self.assert_db_error("55000", message="compensation statement"):
                        session.execute(text(f"UPDATE contributions SET {column} = :v WHERE id = :i"),
                                        {"v": value, "i": row})
                        session.flush()
                    session.rollback()
        (stored,) = self.contributions()
        self.assertEqual((stored.operator_id, stored.terminal_id, stored.operation_variant_id, stored.status),
                         (operator["operator_id"], operator["terminal_id"], ops["variants"]["Azul"], "ACTIVE"))

    def test_withdrawing_and_correcting_need_contributions_correct(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, ops, operator = self.small_world(client)
            row = self.add_contribution(factory, ops["variants"]["Azul"], operator, 4)
            manager_only = self.member(client, factory, "manager@example.com", permissions=("operations.manage",))
            corrector = self.member(client, factory, "corrector@example.com", permissions=(CORRECT,))
            self.assertEqual(client.post(self.route(factory, f"contributions/{row}/withdraw"),
                                         json={"reason": "x"}, headers=manager_only).status_code, 403)
            self.assertEqual(client.post(self.route(factory, f"contributions/{row}/withdraw"),
                                         json={"reason": "x"}, headers=corrector).status_code, 200)
