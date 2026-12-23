"""Deterministic lock crossings of the production templates and of the per-order limits.

Same technique as ``test_block9_locks_postgresql``: ``Hold`` stops one flow at a chosen statement while it
keeps its locks, the second flow starts, ``pg_blocking_pids`` says whether it waits, and the results are
asserted. No test may end in a deadlock (SQLSTATE 40P01). Temporary schemas of ``traza_test`` only.

Lock order of the new flows (membership always first, the Factory only shared and last):
  create an order from a template: template FOR KEY SHARE -> code counter -> new rows;
  edit a template: template FOR NO KEY UPDATE; delete a template: template FOR UPDATE, then the count of orders;
  an insert into ``operations`` or ``operation_variants``: per-order advisory lock at the end of the statement.
"""

from __future__ import annotations

import threading
from uuid import UUID, uuid4

from sqlalchemy import func, select, text

from tests._production_harness import Flow, Hold, Trace, blocked_by, wait_blocked
from tests.test_block9_locks_postgresql import LockTests, MANAGE

from app.api.errors import database_http_error
from app.models import Batch, BatchTemplate, Operation, OperationVariant
from app.services import batch_templates as template_service
from app.services import batches as batch_service
from app.services import lifecycle
from app.services import operations as operation_service
from app.services.operations import OperationInput
from app.services.rbac import ConflictError


def tform(name="A"):
    return batch_service.FormInput(
        "REF", "Producto", None, [batch_service.VariantInput(name, 10, {}, None, "a")],
        [OperationInput("Corte")])


class TemplateLockTests(LockTests):
    def tworld(self, client, actors=6):
        auth, factory = self.owner_world(client)
        created = client.post(
            f"/factories/{factory}/batch-templates", headers=auth, json={"name": "Base", "form": {
                "reference_code": "R", "product_name": "P", "variants": [{"ref": "a", "name": "A", "quantity": 10}],
                "operations": [{"name": "Corte"}]}})
        self.assertEqual(created.status_code, 201, created.text)
        return {"auth": auth, "factory": UUID(factory), "factory_text": factory, "owner": self.user_id(),
                "template": UUID(created.json()["id"]),
                "actors": self.bulk_members(factory, actors, permissions=(MANAGE,))}

    # Flows -------------------------------------------------------------------------------------------

    def order_from_template(self, w, actor, template=None):
        return lambda session: batch_service.create_batch(
            session, actor_user_id=actor, factory_id=w["factory"], reference_code="R", product_name="P",
            customer_name=None, template_id=template or w["template"],
            variants=[batch_service.VariantInput("A", 10, {}, None, "a")],
            operations=[OperationInput("Corte"), OperationInput("Costura")])

    def create_tpl(self, w, actor, name="Otra"):
        return lambda session: template_service.create_template(
            session, actor_user_id=actor, factory_id=w["factory"], name=name, form=tform())

    def edit_tpl(self, w, actor, revision=1, name="Editada"):
        return lambda session: template_service.update_template(
            session, actor_user_id=actor, factory_id=w["factory"], template_id=w["template"], name=name,
            form=tform(), reason="r", expected_revision=revision)

    def delete_tpl(self, w, actor, revision=1, template=None):
        return lambda session: template_service.delete_template(
            session, actor_user_id=actor, factory_id=w["factory"], template_id=template or w["template"],
            reason="r", expected_revision=revision)

    def template_state(self, w):
        with self.Session() as session:
            row = session.get(BatchTemplate, w["template"])
            return None if row is None else (row.name, row.revision)

    def counter(self):
        with self.Session() as session:
            return session.scalar(text("SELECT coalesce(max(last_value), 0) FROM batch_code_counters"))

    def advisory_locks(self, flow):
        with self.engine.connect() as connection:
            return list(connection.execute(text(
                "SELECT granted FROM pg_locks WHERE locktype = 'advisory' AND pid = :p"), {"p": flow.pid}).scalars())


COUNTER = "INSERT INTO batch_code_counters"


class TemplateCrossings(TemplateLockTests):
    """PL-8 a to g."""

    def test_8a_an_order_being_created_makes_the_deletion_wait_and_the_deletion_then_finds_it_used(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold(COUNTER) as hold:
            a, b = self.cross(self.order_from_template(w, w["actors"][0]), hold, self.delete_tpl(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, ConflictError)
        self.assertIn("cannot be deleted", str(b.error))
        self.assertEqual(self.template_state(w), ("Base", 1))
        self.assertEqual(self.count(Batch), 1)

    def test_8b_a_deletion_in_progress_makes_the_creation_wait_and_the_creation_then_finds_no_template(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("WHERE batches.template_id") as hold:
            a, b = self.cross(self.delete_tpl(w, w["actors"][0]), hold, self.order_from_template(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, LookupError)
        self.assertIsNone(self.template_state(w))
        # No order, no variants, no operations, no number used up.
        self.assertEqual((self.count(Batch), self.count(Operation), self.counter()), (0, 0, 0))

    def test_8c_an_edit_in_progress_does_not_make_the_creation_wait(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("UPDATE batch_templates SET") as hold:
            a, b = self.cross(self.edit_tpl(w, w["actors"][0]), hold, self.order_from_template(w, w["actors"][1]),
                              blocks=False)
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        self.assertEqual(self.template_state(w), ("Editada", 2))
        self.assertEqual(self.count(Batch), 1)

    def test_8d_an_order_being_created_does_not_make_the_edit_wait(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold(COUNTER) as hold:
            a, b = self.cross(self.order_from_template(w, w["actors"][0]), hold, self.edit_tpl(w, w["actors"][1]),
                              blocks=False)
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        self.assertEqual(self.template_state(w), ("Editada", 2))
        self.assertEqual(self.count(Batch), 1)

    def test_8e_two_edits_of_the_same_revision_one_wins_and_the_other_is_told_the_new_revision(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("UPDATE batch_templates SET") as hold:
            a, b = self.cross(self.edit_tpl(w, w["actors"][0], name="Primera"), hold,
                              self.edit_tpl(w, w["actors"][1], name="Segunda"))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, template_service.RevisionConflict)
        self.assertEqual(b.error.current_revision, 2)
        self.assertEqual(self.template_state(w), ("Primera", 2))
        self.assertEqual(self.count(BatchTemplate), 1)

    def test_8f_an_edit_in_progress_makes_a_deletion_wait_and_the_deletion_then_sees_the_new_revision(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("UPDATE batch_templates SET") as hold:
            a, b = self.cross(self.edit_tpl(w, w["actors"][0]), hold, self.delete_tpl(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, template_service.RevisionConflict)
        self.assertEqual(self.template_state(w), ("Editada", 2))

    def test_8f_a_deletion_in_progress_makes_an_edit_wait_and_the_edit_then_finds_no_template(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("DELETE FROM batch_templates") as hold:
            a, b = self.cross(self.delete_tpl(w, w["actors"][0]), hold, self.edit_tpl(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, LookupError)
        self.assertIsNone(self.template_state(w))

    def test_8g_two_creations_of_one_name_one_wins_and_the_other_hits_the_unique_index(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("INSERT INTO batch_templates", after=True) as hold:
            a, b = self.cross(self.create_tpl(w, w["actors"][0], "Misma"), hold,
                              self.create_tpl(w, w["actors"][1], "misma"))
        self.assertIsNone(a.error, a.error)
        self.assertEqual(b.sqlstate, "23505", b.error)
        self.assertIn("uq_batch_templates_factory_name", str(b.error))
        self.assertEqual(self.count(BatchTemplate), 2)  # the base one and the winner
        # The route turns that into a 409, never a 500.
        self.assertEqual(database_http_error(b.error, forbidden="f", conflict="c").status_code, 409)

    def test_8g_two_creations_of_different_names_do_not_wait_for_each_other(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("INSERT INTO batch_templates", after=True) as hold:
            a, b = self.cross(self.create_tpl(w, w["actors"][0], "Una"), hold, self.create_tpl(w, w["actors"][1], "Otra"),
                              blocks=False)
        self.assertEqual((a.error, b.error), (None, None))
        self.assertEqual(self.count(BatchTemplate), 3)

    def test_8g_two_orders_from_one_template_both_succeed_with_consecutive_numbers(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        with self.hold("UPDATE batch_code_counters", after=True) as hold:
            a, b = self.cross(self.order_from_template(w, w["actors"][0]), hold,
                              self.order_from_template(w, w["actors"][1]))
        self.assertEqual((a.error, b.error), (None, None))
        with self.Session() as session:
            codes = sorted(session.scalars(select(Batch.batch_code)))
        self.assertEqual(codes, ["LOT-000001", "LOT-000002"])


class TemplateDeactivationCrossings(TemplateLockTests):
    """PL-8 h: every template flow against a Factory deactivation, in both directions.

    A flow stopped before its first write has not touched the Factory: the deactivation commits and the write
    is refused by the barrier (55000). A flow stopped after a write already holds the Factory shared: the
    deactivation waits for it and both succeed. Neither may end in a deadlock."""

    CASES = {
        # name: (marker, after, holds_the_factory, builder)
        "create_template_before": ("INSERT INTO batch_templates", False, False, "create_tpl"),
        "create_template_after": ("INSERT INTO batch_templates", True, True, "create_tpl"),
        "edit_template_before": ("UPDATE batch_templates SET", False, False, "edit_tpl"),
        "edit_template_after": ("UPDATE batch_templates SET", True, True, "edit_tpl"),
        "delete_template_before": ("DELETE FROM batch_templates", False, False, "delete_tpl"),
        "delete_template_after": ("DELETE FROM batch_templates", True, True, "delete_tpl"),
        "order_from_template_before_the_counter": (COUNTER, False, False, "order_from_template"),
        "order_from_template_after_the_counter": ("INSERT INTO batches", False, True, "order_from_template"),
    }

    def run_case(self, name, *, owner_is_actor):
        marker, after, holds, builder = self.CASES[name]
        with self.http_client() as client:
            w = self.tworld(client)
        actor = w["owner"] if owner_is_actor else w["actors"][0]
        with self.hold(marker, after=after) as hold:
            a = Flow(self, getattr(self, builder)(w, actor), hold).start()
            self.assertTrue(hold.arrived.wait(20), a.error)
            deactivation = Flow(self, lambda session: lifecycle.deactivate_factory(
                session, actor_user_id=w["owner"], factory_id=w["factory"], reason="r")).start()
            waited = wait_blocked(self, a, deactivation, timeout=5)
            hold.go.set()
            a.join(), deactivation.join()
        for flow in (a, deactivation):
            self.assertNotEqual(flow.sqlstate, "40P01", f"deadlock in {name}: {flow.error}")
        self.assertIsNone(deactivation.error, deactivation.error)
        with self.Session() as session:
            from app.models import Factory
            self.assertEqual(session.scalar(select(Factory.status)), "INACTIVE")
        if holds:
            self.assertTrue(waited, f"{name}: the deactivation should wait for a flow that holds the Factory")
            self.assertIsNone(a.error, a.error)
        else:
            self.assertFalse(waited, f"{name}: nothing was held on the Factory")
            self.assertEqual(a.sqlstate, "55000", a.error)
            self.assertIn("the Factory is not active", str(a.error))


def _install():
    for case in TemplateDeactivationCrossings.CASES:
        for owner in (False, True):
            def test(self, case=case, owner=owner):
                self.run_case(case, owner_is_actor=owner)
            test.__doc__ = f"{case} against a Factory deactivation, {'Owner' if owner else 'another member'} as actor."
            setattr(TemplateDeactivationCrossings, f"test_8h_{case}_{'owner' if owner else 'other'}", test)


_install()


class FullTrace(Trace):
    """The row locks of ``Trace`` plus the counter update and the inserts that show where each flow writes."""

    WRITES = (("UPDATE batch_code_counters", ("batch_code_counters", "UPDATE")),
              ("INSERT INTO batches", ("batches", "INSERT")),
              ("INSERT INTO batch_templates", ("batch_templates", "INSERT")),
              ("INSERT INTO operations", ("operations", "INSERT")),
              ("INSERT INTO operation_variants", ("operation_variants", "INSERT")))

    def _see(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if threading.get_ident() != self.ident:
            return
        head = statement.lstrip()
        for prefix, entry in self.WRITES:
            if head.startswith(prefix):
                self.locks.append(entry)
                return
        super()._see(conn, cursor, statement, parameters, context, executemany)


class OrderOfTemplateLocks(TemplateLockTests):
    """PL-9: the measured order of each template flow, and where the advisory lock of the limits is taken."""

    MEMBERSHIP = [("memberships", "NO KEY UPDATE")] * 2

    def traced(self, work):
        trace = FullTrace(self.engine)

        def traced_work(session):
            trace.bind()
            return work(session)

        with trace:
            flow = Flow(self, traced_work).start()
            flow.join()
        self.assertIsNone(flow.error, flow.error)
        self.assertEqual(trace.locks[:2], self.MEMBERSHIP, trace.locks)
        return trace.locks[2:]

    def test_9_every_template_flow_takes_membership_first_and_then_its_locks_in_the_agreed_order(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        actor = w["actors"][0]
        self.assertEqual(self.traced(self.order_from_template(w, actor)), [
            ("batch_templates", "KEY SHARE"), ("batch_code_counters", "UPDATE"), ("batches", "INSERT"),
            ("operations", "INSERT"), ("operation_variants", "INSERT"),
            ("operations", "INSERT"), ("operation_variants", "INSERT")])
        self.assertEqual(self.traced(self.create_tpl(w, actor, "Borrable")), [("batch_templates", "INSERT")])
        self.assertEqual(self.traced(self.edit_tpl(w, actor)), [("batch_templates", "NO KEY UPDATE")])
        with self.Session() as session:
            spare = session.scalar(select(BatchTemplate.id).where(BatchTemplate.name == "Borrable"))
        self.assertEqual(self.traced(self.delete_tpl(w, actor, template=spare)), [("batch_templates", "UPDATE")])

    def test_9_an_order_without_a_template_never_asks_for_a_template_lock(self) -> None:
        with self.http_client() as client:
            w = self.tworld(client)
        work = lambda session: batch_service.create_batch(  # noqa: E731
            session, actor_user_id=w["actors"][0], factory_id=w["factory"], reference_code="R",
            product_name="P", customer_name=None,
            variants=[batch_service.VariantInput("A", 10, {}, None, "a")], operations=[])
        self.assertEqual(self.traced(work), [("batch_code_counters", "UPDATE"), ("batches", "INSERT")])

    def test_9_the_advisory_lock_of_the_limits_is_taken_when_an_operation_or_a_variant_is_inserted(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        actor = w["actors"][0]
        with self.hold("INSERT INTO operations") as before:
            a = Flow(self, self.create_operation(w, actor), before).start()
            self.assertTrue(before.arrived.wait(20), a.error)
            self.assertEqual(self.advisory_locks(a), [])
            before.go.set()
            a.join()
        self.assertIsNone(a.error, a.error)
        with self.hold("INSERT INTO operations", after=True) as after:
            a = Flow(self, self.create_operation(w, actor), after).start()
            self.assertTrue(after.arrived.wait(20), a.error)
            self.assertEqual(self.advisory_locks(a), [True])
            after.go.set()
            a.join()
        with self.hold("INSERT INTO operation_variants", after=True) as added:
            a = Flow(self, self.add_variant(w, actor), added).start()
            self.assertTrue(added.arrived.wait(20), a.error)
            self.assertEqual(self.advisory_locks(a), [True])
            added.go.set()
            a.join()
        self.assertIsNone(a.error, a.error)
        # Nothing keeps the lock after the transaction.
        with self.engine.connect() as connection:
            self.assertEqual(connection.execute(text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid <> pg_backend_pid() "
                "AND pid IN (SELECT pid FROM pg_stat_activity WHERE datname = current_database())")).scalar_one(), 0)

    def test_9_the_new_triggers_ask_for_no_row_lock_on_an_order_or_an_operation(self) -> None:
        with self.http_client() as client:
            self.lworld(client)
        with self.engine.connect() as connection:
            sources = connection.execute(text(
                "SELECT p.proname, p.prosrc FROM pg_proc p WHERE p.pronamespace = current_schema()::regnamespace "
                "AND p.proname IN ('traza_check_operation_limit', 'traza_check_operation_variant_limit', "
                "'traza_guard_batch_template_identity')")).all()
        self.assertEqual(len(sources), 3)
        for name, source in sources:
            with self.subTest(name):
                self.assertNotRegex(source.upper(), r"FOR\s+(NO KEY\s+)?UPDATE|FOR\s+(KEY\s+)?SHARE")


class LimitCrossings(TemplateLockTests):
    """The per-order limits under concurrency: two inserts that would both pass a count neither can see."""

    def filled_world(self, client, operations: int):
        w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        with self.Session() as session:
            session.add_all(Operation(id=uuid4(), factory_id=w["factory"], batch_id=w["batch"],
                                      name=f"Extra {i}", status="OPEN") for i in range(operations - 1))
            session.commit()
        self.assertEqual(self.count(Operation, Operation.batch_id == w["batch"]), operations)
        return w

    def test_two_creations_of_the_100th_operation_one_wins_and_the_other_is_a_409(self) -> None:
        with self.http_client() as client:
            w = self.filled_world(client, 99)
        with self.hold("INSERT INTO operations", after=True) as hold:
            a, b = self.cross(self.create_operation(w, w["actors"][0]), hold, self.create_operation(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertEqual(b.sqlstate, "23514", b.error)
        self.assertIn("at most 100 operations", str(b.error))
        self.assertEqual(database_http_error(b.error, forbidden="f", conflict="c").status_code, 409)
        self.assertEqual(self.count(Operation, Operation.batch_id == w["batch"]), 100)

    def test_two_additions_of_the_5000th_operation_variant_row_one_wins_and_the_other_is_a_409(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            batch = self.new_batch(client, auth, factory, variants=[
                {"name": f"V{i:03d}", "quantity": 5} for i in range(200)]).json()
        w = {"factory": UUID(factory), "batch": UUID(batch["id"]), "actors": self.bulk_members(
            factory, 3, permissions=(MANAGE,)), "variants": {v["name"]: UUID(v["id"]) for v in batch["variants"]}}
        ordered = sorted(w["variants"].items())  # (name, id)
        with self.Session() as session:
            def operation(name):
                row = Operation(id=uuid4(), factory_id=w["factory"], batch_id=w["batch"], name=name, status="OPEN")
                session.add(row)
                session.flush()
                return row

            def cover(op, variants):
                session.add_all(OperationVariant(
                    id=uuid4(), factory_id=w["factory"], batch_id=w["batch"], operation_id=op.id,
                    batch_variant_id=vid, target_quantity=1) for _name, vid in variants)
                session.flush()

            for index in range(24):
                cover(operation(f"G{index}"), ordered)  # 24 x 200 = 4800
            wide = operation("Ancha")
            cover(wide, ordered[:198])  # 4998
            narrow = operation("Estrecha")
            cover(narrow, ordered[:1])  # 4999
            session.commit()
            w["wide"], w["narrow"] = wide.id, narrow.id
        self.assertEqual(self.count(OperationVariant, OperationVariant.batch_id == w["batch"]), 4999)
        add_narrow = lambda session: operation_service.add_operation_variant(  # noqa: E731
            session, actor_user_id=w["actors"][0], factory_id=w["factory"], operation_id=w["narrow"],
            batch_variant_id=ordered[1][1], target_quantity=1)
        add_wide = lambda session: operation_service.add_operation_variant(  # noqa: E731
            session, actor_user_id=w["actors"][1], factory_id=w["factory"], operation_id=w["wide"],
            batch_variant_id=ordered[199][1], target_quantity=1)
        with self.hold("INSERT INTO operation_variants", after=True) as hold:
            a, b = self.cross(add_narrow, hold, add_wide)
        self.assertIsNone(a.error, a.error)
        self.assertEqual(b.sqlstate, "23514", b.error)
        self.assertIn("at most 5000 operation variants", str(b.error))
        self.assertEqual(self.count(OperationVariant, OperationVariant.batch_id == w["batch"]), 5000)

    def test_a_creation_of_an_operation_makes_the_addition_of_a_variant_wait_and_both_succeed(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        with self.hold("INSERT INTO operations", after=True) as hold:
            a, b = self.cross(self.create_operation(w, w["actors"][0]), hold, self.add_variant(w, w["actors"][1]))
        self.assertEqual((a.error, b.error), (None, None))
        self.assertEqual(self.count(Operation, Operation.batch_id == w["batch"]), 2)

    def test_the_addition_of_a_variant_makes_the_creation_of_an_operation_wait_and_both_succeed(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        with self.hold("INSERT INTO operation_variants", after=True) as hold:
            a, b = self.cross(self.add_variant(w, w["actors"][0]), hold, self.create_operation(w, w["actors"][1]))
        self.assertEqual((a.error, b.error), (None, None))
        self.assertEqual(self.count(Operation, Operation.batch_id == w["batch"]), 2)

    def test_a_change_of_target_does_not_wait_for_a_creation_of_an_operation(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        with self.hold("INSERT INTO operations", after=True) as hold:
            a, b = self.cross(self.create_operation(w, w["actors"][0]), hold,
                              self.change_target(w, w["actors"][1], w["ov"]["Azul"], 5), blocks=False)
        self.assertEqual((a.error, b.error), (None, None))

    def change_of_variants_after(self, marker):
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        first = (self.create_operation(w, w["actors"][0]) if marker.endswith("operations")
                 else self.add_variant(w, w["actors"][0]))
        with self.hold(marker, after=True) as hold:
            # Raising a quantity is always allowed: the first flow already holds the order shared.
            a, b = self.cross(first, hold, self.edit_variants(w, w["actors"][1], 70))
        self.assertEqual((a.error, b.error), (None, None), marker)

    def test_a_change_of_the_variants_waits_for_a_creation_of_an_operation_at_the_order(self) -> None:
        self.change_of_variants_after("INSERT INTO operations")

    def test_a_change_of_the_variants_waits_for_the_addition_of_a_variant_at_the_order(self) -> None:
        self.change_of_variants_after("INSERT INTO operation_variants")

    def test_a_creation_of_an_operation_after_the_variants_changed_still_respects_the_target_rule(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        with self.hold("UPDATE batch_variants SET", after=True) as hold:
            a, b = self.cross(self.edit_variants(w, w["actors"][0], 70), hold, self.create_operation(w, w["actors"][1]))
        self.assertEqual((a.error, b.error), (None, None))
        with self.Session() as session:
            targets = sorted(session.scalars(select(OperationVariant.target_quantity)
                                             .where(OperationVariant.batch_id == w["batch"])))
        # The new general operation covers the variants as they are after the edit (Azul is now 70).
        self.assertIn(70, targets)
