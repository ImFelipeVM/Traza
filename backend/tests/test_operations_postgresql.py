"""Production orders, operations and targets over HTTP and real PostgreSQL (temporary schemas only).

Covers CA-4 to CA-10 and CA-18 of the Block 9 plan, notifications and the audit of state changes.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import func, select, text

from tests._production_harness import ProductionHarness

from app.services import operations as operation_service
from app.models import (
    AuditLog, Batch, BatchVariant, Contribution, Notification, Operation, OperationNote, OperationVariant,
)

MANAGE = "operations.manage"


class Base(ProductionHarness):
    def world(self, client):
        auth, factory = self.owner_world(client)
        batch = self.new_batch(client, auth, factory).json()
        return auth, factory, batch

    def route(self, factory, tail):
        return f"/factories/{factory}/{tail}"

    def audit(self, entity_id, action=None):
        with self.Session() as session:
            statement = select(AuditLog).where(AuditLog.entity_id == UUID(str(entity_id)))
            if action:
                statement = statement.where(AuditLog.action == action)
            return list(session.scalars(statement.order_by(AuditLog.created_at)))

    def notifications(self, kind):
        with self.Session() as session:
            return list(session.scalars(select(Notification).where(Notification.type == kind)))

    def status_of(self, model, identifier):
        with self.Session() as session:
            return session.scalar(select(model.status).where(model.id == UUID(str(identifier))))


class OrderStateTests(Base):
    def test_closing_with_open_operations_needs_a_note_and_leaves_them_open(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            refused = client.post(self.route(factory, f"batches/{batch['id']}/close"), json={}, headers=auth)
            self.assertEqual(refused.status_code, 409, refused.text)
            detail = refused.json()["detail"]
            self.assertEqual([item["id"] for item in detail["pending_operations"]], [str(ops["operation_id"])])
            self.assertEqual(self.status_of(Batch, batch["id"]), "OPEN")
            closed = client.post(self.route(factory, f"batches/{batch['id']}/close"),
                                 json={"note": "Cliente pidió detener"}, headers=auth)
            self.assertEqual(closed.status_code, 200, closed.text)
            self.assertEqual(closed.json()["status"], "CLOSED")
        # CA-4: the operation stays OPEN, the note is the reason of the audit entry.
        self.assertEqual(self.status_of(Operation, ops["operation_id"]), "OPEN")
        (entry,) = self.audit(batch["id"], "batch.closed")
        self.assertEqual((entry.reason, entry.old_values["status"], entry.new_values["status"]),
                         ("Cliente pidió detener", "OPEN", "CLOSED"))
        self.assertEqual(entry.new_values["pending_operations"], [str(ops["operation_id"])])
        self.assertEqual(entry.actor_user_id, self.user_id())
        self.assertEqual(len(self.notifications("BATCH_CLOSED_WITH_PENDING")), 1)

    def test_closing_without_pending_operations_needs_no_note(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            closed = client.post(self.route(factory, f"batches/{batch['id']}/close"), json={}, headers=auth)
            self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(self.notifications("BATCH_CLOSED_WITH_PENDING"), [])
        (entry,) = self.audit(batch["id"], "batch.closed")
        self.assertIsNone(entry.reason)

    def test_reopen_and_cancel_follow_the_transitions_and_are_audited(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            path = lambda tail: self.route(factory, f"batches/{batch['id']}/{tail}")
            self.assertEqual(client.post(path("reopen"), json={"reason": "x"}, headers=auth).status_code, 409)
            self.assertEqual(client.post(path("close"), json={}, headers=auth).status_code, 200)
            self.assertEqual(client.post(path("close"), json={}, headers=auth).status_code, 409)
            self.assertEqual(client.post(path("reopen"), json={}, headers=auth).status_code, 422)
            self.assertEqual(client.post(path("reopen"), json={"reason": "Se reanuda"}, headers=auth).status_code, 200)
            cancelled = client.post(path("cancel"), json={"reason": "Pedido anulado"}, headers=auth)
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            # CA-5: a cancelled order is final.
            self.assertEqual(client.post(path("reopen"), json={"reason": "x"}, headers=auth).status_code, 409)
            self.assertEqual(client.post(path("close"), json={}, headers=auth).status_code, 409)
            self.assertEqual(client.post(path("cancel"), json={"reason": "x"}, headers=auth).status_code, 409)
        actions = [(e.action, e.reason) for e in self.audit(batch["id"]) if e.action != "batch.created"]
        self.assertEqual(actions, [("batch.closed", None), ("batch.reopened", "Se reanuda"),
                                   ("batch.cancelled", "Pedido anulado")])
        self.assertEqual(len(self.notifications("BATCH_CANCELLED")), 1)

    def test_a_transition_not_listed_is_refused_by_direct_sql(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            client.post(self.route(factory, f"batches/{batch['id']}/cancel"), json={"reason": "x"}, headers=auth)
        with self.Session() as session:
            with self.assert_db_error("55000"):
                session.execute(text("UPDATE batches SET status = 'OPEN'"))
                session.flush()
            session.rollback()
            with self.assert_db_error("55000"):
                session.execute(text("UPDATE batches SET status = 'CLOSED'"))
                session.flush()

    def test_an_order_with_active_contributions_cannot_be_cancelled_only_withdrawn_ones_can(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            workers = self.seed_workers(factory)
            kept = self.add_contribution(factory, ops["variants"]["Azul"], workers, 5)
            refused = client.post(self.route(factory, f"batches/{batch['id']}/cancel"),
                                  json={"reason": "x"}, headers=auth)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(self.status_of(Batch, batch["id"]), "OPEN")
            # The database refuses it too, whatever the service says.
            with self.Session() as session:
                session.execute(text("SELECT set_config('traza.actor_user_id', :u, true)"),
                                {"u": str(self.user_id())})
                session.execute(text("SELECT set_config('traza.reason', 'x', true)"))
                with self.assert_db_error("23514"):
                    session.execute(text("UPDATE batches SET status = 'CANCELLED'"))
                    session.flush()
            withdraw = client.post(self.route(factory, f"contributions/{kept}/withdraw"),
                                   json={"reason": "Error de captura"}, headers=auth)
            self.assertEqual(withdraw.status_code, 200, withdraw.text)
            ok = client.post(self.route(factory, f"batches/{batch['id']}/cancel"), json={"reason": "x"}, headers=auth)
            self.assertEqual(ok.status_code, 200, ok.text)

    def test_a_closed_or_cancelled_order_accepts_no_contributions_even_with_an_open_operation(self) -> None:
        """CA-6: refused by the service and by the trigger; accepted again once reopened."""
        from app.services.production import register_contribution
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            workers = self.seed_workers(factory)
            with self.Session() as session:
                terminal_hash = session.scalar(text("SELECT credential_hash FROM terminals"))
            client.post(self.route(factory, f"batches/{batch['id']}/close"), json={"note": "pausa"}, headers=auth)
            args = dict(factory_id=UUID(factory), operation_variant_id=ops["variants"]["Azul"],
                        operator_id=workers["operator_id"], terminal_id=workers["terminal_id"],
                        terminal_credential_hash=terminal_hash, quantity=1, session_factory_epoch=0)
            with self.Session() as session:
                with self.assertRaisesRegex(ValueError, "OPEN production orders"):
                    register_contribution(session, **args)
            # The trigger alone: a direct INSERT is refused as well.
            with self.Session() as session:
                with self.assert_db_error("23514", message="OPEN production orders"):
                    session.add(Contribution(
                        id=uuid4(), factory_id=UUID(factory), operation_variant_id=ops["variants"]["Azul"],
                        operator_id=workers["operator_id"], terminal_id=workers["terminal_id"],
                        quantity=1, status="ACTIVE"))
                    session.flush()
            client.post(self.route(factory, f"batches/{batch['id']}/reopen"), json={"reason": "Sigue"}, headers=auth)
            with self.Session() as session:
                created = register_contribution(session, **args)
                session.commit()
                self.assertEqual(created.status, "ACTIVE")

    def test_an_order_can_be_edited_only_while_open_and_variants_follow_the_rules(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            azul, negro = batch["variants"][0]["id"], batch["variants"][1]["id"]
            path = self.route(factory, f"batches/{batch['id']}")
            ops = self.seed_operation(factory, batch["id"], targets={"Azul": 30, "Negro": None})
            changed = client.patch(path, headers=auth, json={
                "reason": "Ajuste del cliente", "product_name": "Jeans slim",
                "variants": [{"id": azul, "name": "Azul", "quantity": 80}, {"name": "Rojo", "quantity": 20}]})
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertEqual(changed.json()["total_quantity"], 100)
            self.assertEqual(sorted(v["name"] for v in changed.json()["variants"]), ["Azul", "Rojo"])
            # Below its target, or removing a variant an operation uses, is refused.
            below = client.patch(path, headers=auth, json={
                "reason": "x", "variants": [{"id": azul, "name": "Azul", "quantity": 29}]})
            self.assertEqual(below.status_code, 409, below.text)
            self.assertEqual(self.status_of(Batch, batch["id"]), "OPEN")
            nothing = client.patch(path, headers=auth, json={"reason": "x"})
            self.assertEqual(nothing.status_code, 422)
            with self.Session() as session:
                self.assertEqual(session.scalar(select(Batch.total_quantity)), 100)
            client.post(path + "/close", json={"note": "x"}, headers=auth)
            closed = client.patch(path, headers=auth, json={"reason": "x", "product_name": "Otro"})
            self.assertEqual(closed.status_code, 409)
        updated = self.audit(batch["id"], "batch.updated")
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0].reason, "Ajuste del cliente")
        self.assertEqual(updated[0].old_values["product_name"], "Jeans")
        self.assertEqual(updated[0].new_values["product_name"], "Jeans slim")
        self.assertEqual(negro in [v["id"] for v in changed.json()["variants"]], False)
        del ops

    def test_permission_matrix_of_order_and_operation_state_changes(self) -> None:
        """CA-7: 403 without operations.manage, success with it, 404 for another Factory's resource."""
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            plain = self.member(client, factory, "plain@example.com")
            manager = self.member(client, factory, "manager@example.com", permissions=(MANAGE,))
            other, _ = self.owner_world(client, email="other@example.com", key="key-2")
            op = ops["operation_id"]
            for tail, body in ((f"batches/{batch['id']}/close", {"note": "x"}),
                               (f"operations/{op}/close", {"reason": "x"})):
                with self.subTest(tail=tail):
                    self.assertEqual(client.post(self.route(factory, tail), json=body, headers=plain).status_code, 403)
                    self.assertEqual(client.post(self.route(factory, tail), json=body, headers=other).status_code, 404)
            self.assertEqual(client.post(self.route(factory, f"operations/{op}/close"),
                                         json={"reason": "x"}, headers=manager).status_code, 200)
            self.assertEqual(client.post(self.route(factory, f"batches/{batch['id']}/close"),
                                         json={}, headers=manager).status_code, 200)


class OperationTests(Base):
    def make(self, client, auth, factory, batch, body):
        return client.post(self.route(factory, f"batches/{batch['id']}/operations"), json=body, headers=auth)

    def test_a_general_operation_covers_every_variant_in_full_and_a_specific_one_only_its_own(self) -> None:
        """CA-8."""
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            azul, negro = (v["id"] for v in batch["variants"])
            general = self.make(client, auth, factory, batch, {"name": "Costura"})
            self.assertEqual(general.status_code, 201, general.text)
            body = general.json()
            self.assertEqual({v["variant_name"]: v["target_quantity"] for v in body["variants"]},
                             {"Azul": 60, "Negro": 40})
            self.assertEqual((body["target_quantity"], body["remaining_quantity"], body["status"]), (100, 100, "OPEN"))
            specific = self.make(client, auth, factory, batch, {
                "name": "Lavado", "variants": [{"batch_variant_id": azul, "target_quantity": 25}]})
            self.assertEqual(specific.status_code, 201, specific.text)
            self.assertEqual([(v["variant_name"], v["target_quantity"]) for v in specific.json()["variants"]],
                             [("Azul", 25)])
            with self.Session() as session:
                # One Operation row per operation, however many variants it covers.
                self.assertEqual(session.scalar(select(func.count()).select_from(Operation)), 2)
                self.assertEqual(session.scalar(select(func.count()).select_from(OperationVariant)), 3)
            entry = self.audit(specific.json()["id"], "operation.created")
            self.assertEqual(len(entry), 1)
            self.assertEqual(entry[0].new_values["variants"][0]["target_quantity"], 25)
            self.assertIsNotNone(negro)

    def test_targets_above_the_variant_or_repeated_variants_are_refused(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            azul = batch["variants"][0]["id"]
            for body, expected in (
                ({"name": "A", "variants": [{"batch_variant_id": azul, "target_quantity": 61}]}, 409),
                ({"name": "A", "variants": [{"batch_variant_id": azul, "target_quantity": 0}]}, 422),
                ({"name": "A", "variants": [{"batch_variant_id": azul, "target_quantity": 1},
                                            {"batch_variant_id": azul, "target_quantity": 2}]}, 422),
                ({"name": "A", "variants": [{"batch_variant_id": str(uuid4()), "target_quantity": 1}]}, 404),
                ({"name": "  "}, 422), ({"name": "A\x00"}, 422), ({"name": "A", "variants": []}, 422),
            ):
                with self.subTest(body=body):
                    self.assertEqual(self.make(client, auth, factory, batch, body).status_code, expected)
            with self.Session() as session:
                self.assertEqual(session.scalar(select(func.count()).select_from(Operation)), 0)

    def test_the_database_keeps_targets_within_their_variant_in_both_directions(self) -> None:
        """CA-9: a target above its variant, or a variant below its targets, even with direct SQL."""
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"], targets={"Azul": 30, "Negro": 10})
        with self.Session() as session:
            with self.assert_db_error("23514", message="cannot exceed the quantity"):
                session.execute(text("UPDATE operation_variants SET target_quantity = 61 "
                                     "WHERE target_quantity = 30"))
                session.flush()
            session.rollback()
            with self.assert_db_error("23514", message="less than the largest target"):
                session.execute(text("UPDATE batch_variants SET quantity = 29 WHERE name = 'Azul'"))
                session.flush()
            session.rollback()
        del ops

    def test_a_target_changes_within_the_limits_with_reason_and_audit(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"], targets={"Azul": 30, "Negro": 10})
            workers = self.seed_workers(factory)
            ov = ops["variants"]["Azul"]
            self.add_contribution(factory, ov, workers, 20)
            path = self.route(factory, f"operation-variants/{ov}/target")
            for body, expected in (
                ({"target_quantity": 19, "reason": "x"}, 409),    # below what was contributed
                ({"target_quantity": 61, "reason": "x"}, 409),    # above the variant
                ({"target_quantity": 30, "reason": "x"}, 409),    # same value
                ({"target_quantity": 40}, 422),                   # reason is required
                ({"target_quantity": 40, "reason": "x\x00"}, 422),
                ({"target_quantity": 40, "reason": "Más piezas"}, 200),
            ):
                with self.subTest(body=body):
                    self.assertEqual(client.patch(path, json=body, headers=auth).status_code, expected)
            target = client.get(self.route(factory, f"operations/{ops['operation_id']}"), headers=auth).json()
            self.assertEqual({v["variant_name"]: v["target_quantity"] for v in target["variants"]},
                             {"Azul": 40, "Negro": 10})
            (entry,) = self.audit(ov, "operation_variant.target_changed")
            self.assertEqual((entry.old_values, entry.new_values, entry.reason),
                             ({"target_quantity": 30}, {"target_quantity": 40}, "Más piezas"))

    def test_a_variant_can_be_added_to_an_open_operation_once(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            azul, negro = (v["id"] for v in batch["variants"])
            made = self.make(client, auth, factory, batch, {
                "name": "Lavado", "variants": [{"batch_variant_id": azul, "target_quantity": 25}]}).json()
            path = self.route(factory, f"operations/{made['id']}/variants")
            self.assertEqual(client.post(path, json={"batch_variant_id": azul, "target_quantity": 5},
                                         headers=auth).status_code, 409)
            self.assertEqual(client.post(path, json={"batch_variant_id": negro, "target_quantity": 41},
                                         headers=auth).status_code, 409)
            added = client.post(path, json={"batch_variant_id": negro, "target_quantity": 40}, headers=auth)
            self.assertEqual(added.status_code, 201, added.text)
            self.assertEqual(sorted(v["variant_name"] for v in added.json()["variants"]), ["Azul", "Negro"])
            client.post(self.route(factory, f"operations/{made['id']}/close"), json={"reason": "x"}, headers=auth)
            closed = client.post(path, json={"batch_variant_id": negro, "target_quantity": 1}, headers=auth)
            self.assertEqual(closed.status_code, 409)

    def test_closing_reopening_and_cancelling_an_operation(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            workers = self.seed_workers(factory)
            kept = self.add_contribution(factory, ops["variants"]["Azul"], workers, 5)
            path = lambda tail: self.route(factory, f"operations/{ops['operation_id']}/{tail}")
            self.assertEqual(client.post(path("reopen"), json={"reason": "x"}, headers=auth).status_code, 409)
            self.assertEqual(client.post(path("close"), json={}, headers=auth).status_code, 422)
            closed = client.post(path("close"), json={"reason": "Se acabó el turno"}, headers=auth)
            self.assertEqual(closed.status_code, 200, closed.text)
            self.assertEqual(closed.json()["status"], "CLOSED")
            self.assertEqual(client.post(path("close"), json={"reason": "x"}, headers=auth).status_code, 409)
            # A closed operation keeps its contributions and refuses new ones.
            self.assertEqual(client.get(path("contributions"), headers=auth).json()["items"][0]["id"], str(kept))
            reopened = client.post(path("reopen"), json={"reason": "Falta producir"}, headers=auth)
            self.assertEqual(reopened.json()["status"], "OPEN")
            # CA-10: cancelling with an ACTIVE contribution is refused; with only withdrawn ones it works.
            self.assertEqual(client.post(path("cancel"), json={"reason": "x"}, headers=auth).status_code, 409)
            client.post(self.route(factory, f"contributions/{kept}/withdraw"), json={"reason": "Mal"}, headers=auth)
            cancelled = client.post(path("cancel"), json={"reason": "Ya no se hará"}, headers=auth)
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            self.assertEqual(client.post(path("reopen"), json={"reason": "x"}, headers=auth).status_code, 409)
        actions = [(e.action, e.reason) for e in self.audit(ops["operation_id"])]
        self.assertEqual(actions, [("operation.closed", "Se acabó el turno"),
                                   ("operation.reopened", "Falta producir"),
                                   ("operation.cancelled", "Ya no se hará")])
        closed_entry = self.audit(ops["operation_id"], "operation.closed")[0]
        self.assertEqual(closed_entry.new_values["remaining_quantity"], 95)

    def test_an_operation_cannot_be_reopened_inside_a_closed_order_and_not_created_there(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            client.post(self.route(factory, f"operations/{ops['operation_id']}/close"),
                        json={"reason": "x"}, headers=auth)
            client.post(self.route(factory, f"batches/{batch['id']}/close"), json={}, headers=auth)
            reopened = client.post(self.route(factory, f"operations/{ops['operation_id']}/reopen"),
                                   json={"reason": "x"}, headers=auth)
            self.assertEqual(reopened.status_code, 409)
            self.assertEqual(self.make(client, auth, factory, batch, {"name": "Nueva"}).status_code, 409)
        # The database says the same to a direct write.
        with self.Session() as session:
            with self.assert_db_error("23514"):
                session.add(Operation(id=uuid4(), factory_id=UUID(factory), batch_id=UUID(batch["id"]),
                                      name="Directa", status="OPEN"))
                session.flush()

    def test_notes_are_kept_per_operation_and_visible_to_members(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            path = self.route(factory, f"operations/{ops['operation_id']}/notes")
            self.assertEqual(client.post(path, json={"content": "Falta hilo"}, headers=auth).status_code, 201)
            self.assertEqual(client.post(path, json={"content": "x\x00"}, headers=auth).status_code, 422)
            plain = self.member(client, factory, "plain@example.com")
            self.assertEqual(client.post(path, json={"content": "no"}, headers=plain).status_code, 403)
            listed = client.get(path, headers=plain)
            self.assertEqual([n["content"] for n in listed.json()], ["Falta hilo"])
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(OperationNote)), 1)


    def test_notes_are_listed_oldest_first_inside_their_own_operation_and_have_a_length_limit(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            first = self.seed_operation(factory, batch["id"])
            second = self.seed_operation(factory, batch["id"], name="Lavado")
            path = self.route(factory, f"operations/{first['operation_id']}/notes")
            other = self.route(factory, f"operations/{second['operation_id']}/notes")
            for content in ("uno", "dos", "tres"):
                self.assertEqual(client.post(path, json={"content": content}, headers=auth).status_code, 201)
            self.assertEqual(client.post(other, json={"content": "ajena"}, headers=auth).status_code, 201)
            # Through the API a note is a ``Reason``: 1 to 1000 characters, whatever the service allows.
            longest = client.post(path, json={"content": "x" * 1000}, headers=auth)
            too_long = client.post(path, json={"content": "x" * 1001}, headers=auth)
            self.assertEqual((longest.status_code, too_long.status_code), (201, 422), too_long.text)
            listed = [n["content"] for n in client.get(path, headers=auth).json()]
            others = [n["content"] for n in client.get(other, headers=auth).json()]
        self.assertEqual(listed, ["uno", "dos", "tres", "x" * 1000])
        self.assertEqual(others, ["ajena"])
        # The service keeps its own ceiling of 2000 characters for callers that do not come through the API.
        with self.Session() as session:
            kept = operation_service.add_note(
                session, actor_user_id=self.user_id(), factory_id=UUID(factory),
                operation_id=first["operation_id"], content="y" * 2000)
            self.assertEqual(len(kept.content), 2000)
            with self.assertRaises(ValueError):
                operation_service.add_note(
                    session, actor_user_id=self.user_id(), factory_id=UUID(factory),
                    operation_id=first["operation_id"], content="y" * 2001)
            session.rollback()


class NotificationTests(Base):
    def test_managers_are_notified_of_closures_cancellations_and_withdrawals(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            self.member(client, factory, "plain@example.com")
            manager = self.member(client, factory, "manager@example.com",
                                   permissions=(MANAGE, "contributions.correct"))
            ops = self.seed_operation(factory, batch["id"])
            other = self.seed_operation(factory, batch["id"], name="Lavado")
            workers = self.seed_workers(factory)
            kept = self.add_contribution(factory, ops["variants"]["Azul"], workers, 5)
            client.post(self.route(factory, f"operations/{ops['operation_id']}/close"),
                        json={"reason": "x"}, headers=manager)
            client.post(self.route(factory, f"operations/{other['operation_id']}/cancel"),
                        json={"reason": "x"}, headers=manager)
            client.post(self.route(factory, f"contributions/{kept}/withdraw"),
                        json={"reason": "Mal registrado"}, headers=manager)
            client.post(self.route(factory, f"batches/{batch['id']}/cancel"), json={"reason": "x"}, headers=manager)
            owner_list = client.get(self.route(factory, "notifications"), headers=auth)
        kinds = sorted(n["type"] for n in owner_list.json()["items"]) if "items" in owner_list.json() else sorted(
            n["type"] for n in owner_list.json())
        self.assertEqual(kinds, ["BATCH_CANCELLED", "CONTRIBUTION_WITHDRAWN", "OPERATION_CANCELLED",
                                 "OPERATION_CLOSED_WITH_REMAINING"])
        with self.Session() as session:
            recipients = {n.recipient_user_id for n in session.scalars(select(Notification))}
            # Owner and the manager only: the plain member holds no operations.manage.
            self.assertEqual(len(recipients), 2)

    def test_a_failed_change_leaves_no_notification(self) -> None:
        with self.http_client() as client:
            auth, factory, batch = self.world(client)
            ops = self.seed_operation(factory, batch["id"])
            workers = self.seed_workers(factory)
            self.add_contribution(factory, ops["variants"]["Azul"], workers, 5)
            client.post(self.route(factory, f"operations/{ops['operation_id']}/cancel"),
                        json={"reason": "x"}, headers=auth)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Notification)), 0)


# Routes that are collections: they carry no id of a resource, so "a resource of another Factory" does not apply.
COLLECTION_ROUTES = {"create_batch", "list_batches", "create_template", "list_templates"}
TEMPLATE_FORM = {
    "reference_code": "R", "product_name": "P",
    "variants": [{"ref": "a", "name": "A", "quantity": 5}], "operations": [{"name": "Corte"}]}


class IsolationMatrixTests(Base):
    """CA-18: for every new route a foreign Factory looks like a missing one, a member without the permission
    gets 403, a deactivated Factory refuses writes but still answers reads, and a NUL byte is a 422."""

    def specs(self, ids):
        """(name, method, path template, body, permission needed to write or None for any member)."""
        azul = ids["azul"]
        return [
            ("create_batch", "POST", "batches", {"reference_code": "R", "product_name": "P", "customer_name": "C",
                                                 "variants": [{"name": "A", "quantity": 1}]}, "w"),
            ("update_batch", "PATCH", f"batches/{ids['batch']}", {"reason": "r", "product_name": "Q"}, "w"),
            ("close_batch", "POST", f"batches/{ids['batch']}/close", {"note": "n"}, "w"),
            ("reopen_batch", "POST", f"batches/{ids['batch']}/reopen", {"reason": "r"}, "w"),
            ("cancel_batch", "POST", f"batches/{ids['batch']}/cancel", {"reason": "r"}, "w"),
            ("create_operation", "POST", f"batches/{ids['batch']}/operations", {"name": "Nueva"}, "w"),
            ("add_variant", "POST", f"operations/{ids['operation']}/variants",
             {"batch_variant_id": ids["negro"] if ids.get("only_azul") else azul, "target_quantity": 1}, "w"),
            ("change_target", "PATCH", f"operation-variants/{ids['operation_variant']}/target",
             {"target_quantity": 5, "reason": "r"}, "w"),
            ("close_operation", "POST", f"operations/{ids['operation']}/close", {"reason": "r"}, "w"),
            ("reopen_operation", "POST", f"operations/{ids['operation']}/reopen", {"reason": "r"}, "w"),
            ("cancel_operation", "POST", f"operations/{ids['operation']}/cancel", {"reason": "r"}, "w"),
            ("add_note", "POST", f"operations/{ids['operation']}/notes", {"content": "c"}, "w"),
            ("withdraw", "POST", f"contributions/{ids['contribution']}/withdraw", {"reason": "r"}, "w"),
            ("correct", "POST", f"contributions/{ids['contribution']}/correct", {"reason": "r", "quantity": 2}, "w"),
            ("list_batches", "GET", "batches", None, "r"),
            ("get_batch", "GET", f"batches/{ids['batch']}", None, "r"),
            ("batch_operations", "GET", f"batches/{ids['batch']}/operations", None, "r"),
            ("get_operation", "GET", f"operations/{ids['operation']}", None, "r"),
            ("operation_contributions", "GET", f"operations/{ids['operation']}/contributions", None, "r"),
            ("operation_notes", "GET", f"operations/{ids['operation']}/notes", None, "r"),
            # Production templates.
            ("create_template", "POST", "batch-templates", {"name": "Nueva", "form": TEMPLATE_FORM}, "w"),
            ("replace_template", "PUT", f"batch-templates/{ids['template']}",
             {"name": "Cambiada", "form": TEMPLATE_FORM, "reason": "r", "expected_revision": 1}, "w"),
            ("delete_template", "POST", f"batch-templates/{ids['template']}/delete",
             {"reason": "r", "expected_revision": 1}, "w"),
            ("list_templates", "GET", "batch-templates", None, "r"),
            ("get_template", "GET", f"batch-templates/{ids['template']}", None, "r"),
        ]

    def world_with_everything(self, client, *, email="ana@example.com", key="key-1", only_azul=False):
        auth, factory = self.owner_world(client, email=email, key=key)
        batch = self.new_batch(client, auth, factory).json()
        ops = self.seed_operation(factory, batch["id"], targets={"Azul": 30, "Negro": None} if only_azul else None)
        workers = self.seed_workers(factory)
        contribution = self.add_contribution(factory, ops["variants"]["Azul"], workers, 3)
        template = client.post(self.route(factory, "batch-templates"), headers=auth,
                               json={"name": "Base", "form": TEMPLATE_FORM})
        self.assertEqual(template.status_code, 201, template.text)
        ids = {"batch": batch["id"], "azul": batch["variants"][0]["id"], "negro": batch["variants"][1]["id"],
               "operation": str(ops["operation_id"]), "operation_variant": str(ops["variants"]["Azul"]),
               "contribution": str(contribution), "template": template.json()["id"]}
        return auth, factory, ids

    def prepare(self, client, auth, factory, ids, name):
        """Put the world in a state where this write would succeed if the Factory were active."""
        post = lambda tail, body: self.assertEqual(
            client.post(self.route(factory, tail), json=body, headers=auth).status_code, 200)
        if name == "reopen_batch":
            post(f"batches/{ids['batch']}/close", {"note": "n"})
        elif name == "reopen_operation":
            post(f"operations/{ids['operation']}/close", {"reason": "r"})
        elif name in {"cancel_batch", "cancel_operation"}:
            post(f"contributions/{ids['contribution']}/withdraw", {"reason": "r"})

    def send(self, client, headers, method, factory, tail, body):
        return client.request(method, self.route(factory, tail), json=body, headers=headers)

    def swap_ids(self, tail, ids, replacement):
        for value in ids.values():
            tail = tail.replace(value, replacement)
        return tail

    def test_a_foreign_factory_looks_like_a_missing_one_on_every_route(self) -> None:
        with self.http_client() as client:
            auth, factory, ids = self.world_with_everything(client)
            stranger, other = self.owner_world(client, email="stranger@example.com", key="key-2")
            for name, method, tail, body, _kind in self.specs(ids):
                with self.subTest(route=name):
                    missing_ids = self.swap_ids(tail, ids, str(uuid4()))
                    foreign = self.send(client, stranger, method, factory, tail, body)
                    nonexistent = self.send(client, stranger, method, str(uuid4()), missing_ids, body)
                    self.assertEqual(foreign.status_code, 404, foreign.text)
                    self.assertEqual((foreign.status_code, foreign.json()), (nonexistent.status_code, nonexistent.json()))
                    # The id of another Factory's resource, asked in one's own Factory, is a plain 404 too.
                    own_world = {"batch": other}
                    del own_world
                    mine = self.send(client, auth, method, factory, missing_ids, body)
                    if name not in COLLECTION_ROUTES:
                        self.assertEqual(mine.status_code, 404, (name, mine.text))

    def test_a_resource_of_another_factory_answers_like_a_missing_one(self) -> None:
        with self.http_client() as client:
            auth, factory, ids = self.world_with_everything(client)
            stranger, other = self.owner_world(client, email="stranger@example.com", key="key-2")
            for name, method, tail, body, _kind in self.specs(ids):
                if name in COLLECTION_ROUTES:
                    continue
                with self.subTest(route=name):
                    inside_other = self.send(client, stranger, method, other, tail, body)
                    missing = self.send(client, stranger, method, other, self.swap_ids(tail, ids, str(uuid4())), body)
                    self.assertEqual(inside_other.status_code, 404, inside_other.text)
                    self.assertEqual(inside_other.json(), missing.json())

    def test_a_user_of_two_factories_cannot_reach_a_resource_of_one_through_the_other(self) -> None:
        """The Factory in the path must own the resource, even for someone who belongs to both."""
        with self.http_client() as client:
            auth, factory, ids = self.world_with_everything(client)
            second = self.create(client, auth, key="key-second", name="Segunda")
            self.assertEqual(second.status_code, 201, second.text)
            second_id = second.json()["id"]
            for name, method, tail, body, kind in self.specs(ids):
                if name in COLLECTION_ROUTES:
                    continue
                with self.subTest(route=name):
                    through = self.send(client, auth, method, second_id, tail, body)
                    missing = self.send(client, auth, method, second_id, self.swap_ids(tail, ids, str(uuid4())), body)
                    self.assertEqual(through.status_code, 404, through.text)
                    self.assertEqual(through.json(), missing.json())
            with self.Session() as session:
                self.assertEqual(session.scalar(select(Contribution.quantity)), 3)
                self.assertEqual(self.status_of(Batch, ids["batch"]), "OPEN")
                self.assertEqual(session.scalar(select(func.count()).select_from(AuditLog)
                                                .where(AuditLog.action.like("operation%"))), 0)

    def test_a_member_without_the_permission_gets_403_on_every_write_and_can_read(self) -> None:
        with self.http_client() as client:
            auth, factory, ids = self.world_with_everything(client)
            plain = self.member(client, factory, "plain@example.com")
            for name, method, tail, body, kind in self.specs(ids):
                with self.subTest(route=name):
                    response = self.send(client, plain, method, factory, tail, body)
                    if kind == "w":
                        self.assertEqual(response.status_code, 403, response.text)
                    else:
                        self.assertEqual(response.status_code, 200, response.text)
            with self.Session() as session:
                self.assertEqual(session.scalar(select(Contribution.quantity)), 3)
                self.assertEqual(self.status_of(Batch, ids["batch"]), "OPEN")

    def test_a_deactivated_factory_refuses_every_write_by_the_database_barrier(self) -> None:
        """Each write is prepared so that it would succeed in an active Factory; after the deactivation the
        answer must be the barrier's 409, never a state error, a 404 or a 500."""
        writes = [spec for spec in self.specs({"batch": "b", "azul": "a", "negro": "n", "operation": "o",
                                               "operation_variant": "v", "contribution": "c", "template": "t"}) if spec[4] == "w"]
        with self.http_client() as client:
            for position, (name, *_rest) in enumerate(writes):
                with self.subTest(route=name):
                    auth, factory, ids = self.world_with_everything(
                        client, email=f"owner{position}@example.com", key=f"key-{position}",
                        only_azul=name == "add_variant")
                    ids["only_azul"] = True if name == "add_variant" else None
                    self.prepare(client, auth, factory, ids, name)
                    self.assertEqual(client.post(self.route(factory, "deactivate"), json={"reason": "Cierre"},
                                                 headers=auth).status_code, 200)
                    spec = next(item for item in self.specs(ids) if item[0] == name)
                    response = self.send(client, auth, spec[1], factory, spec[2], spec[3])
                    self.assertEqual((response.status_code, response.json()["detail"]),
                                     (409, "Change conflicts with current records"))

    def test_a_deactivated_factory_still_answers_every_read(self) -> None:
        with self.http_client() as client:
            auth, factory, ids = self.world_with_everything(client)
            self.assertEqual(client.post(self.route(factory, "deactivate"), json={"reason": "Cierre"},
                                         headers=auth).status_code, 200)
            for name, method, tail, body, kind in self.specs(ids):
                if kind == "r":
                    with self.subTest(route=name):
                        self.assertEqual(self.send(client, auth, method, factory, tail, body).status_code, 200)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(Contribution.quantity)), 3)

    def test_a_nul_byte_in_any_text_is_a_422_and_changes_nothing(self) -> None:
        with self.http_client() as client:
            auth, factory, ids = self.world_with_everything(client)
            for name, method, tail, body, kind in self.specs(ids):
                if kind != "w" or body is None:
                    continue
                with self.subTest(route=name):
                    dirty = {key: (value + "\x00" if isinstance(value, str) and key not in {"batch_variant_id"}
                                   else value) for key, value in body.items()}
                    if "variants" in dirty:
                        dirty["variants"] = [{"name": "A\x00", "quantity": 1}]
                    if dirty == body:
                        continue  # no text in this body (the target and the variant are numbers and ids)
                    response = self.send(client, auth, method, factory, tail, dirty)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertNotIn("\x00", response.text)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(AuditLog)
                                            .where(AuditLog.action.in_(("batch.updated", "operation.closed")))), 0)
