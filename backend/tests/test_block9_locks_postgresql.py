"""Deterministic lock crossings of Block 9 (Ernesto's section 4 of the lock clarification).

Each test stops one flow at a chosen statement while it keeps its locks (``Hold``), starts the other flow,
checks with ``pg_blocking_pids`` whether it waits, releases the first and asserts the results. No test may
end in a deadlock (SQLSTATE 40P01). Temporary schemas of ``traza_test`` only.
"""

from __future__ import annotations

import re
import time
from uuid import UUID, uuid4

from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from tests._production_harness import Flow, Hold, ProductionHarness, blocked_by, wait_blocked

from app.models import Batch, Contribution, Operation, OperationVariant, OperatorSession
from app.services import batches as batch_service
from app.services import lifecycle
from app.services import operations as operation_service
from app.services.production import (
    correct_contribution,
    register_contribution_with_status,
    withdraw_contribution,
)
from app.services.rbac import ConflictError

MANAGE, CORRECT = "operations.manage", "contributions.correct"


class LockTests(ProductionHarness):
    def lworld(self, client, *, targets=None, variants=None, actors=6):
        auth, factory = self.owner_world(client)
        extra = {"variants": variants} if variants else {}
        batch = self.new_batch(client, auth, factory, **extra).json()
        ops = self.seed_operation(factory, batch["id"], targets=targets)
        workers = self.seed_workers(factory)
        with self.Session() as session:
            hashed = session.scalar(text("SELECT credential_hash FROM terminals WHERE id = :t"),
                                    {"t": workers["terminal_id"]})
        world = {
            "auth": auth, "factory": UUID(factory), "factory_text": factory, "batch": UUID(batch["id"]),
            "variants": {v["name"]: UUID(v["id"]) for v in batch["variants"]}, "ops": ops,
            "ov": ops["variants"], "op": ops["operation_id"], "workers": workers, "hash": hashed,
            "owner": self.user_id(), "actors": self.bulk_members(factory, actors, permissions=(MANAGE, CORRECT)),
        }
        return world

    # Flows (each one is the real service call of the flow it names) ----------------------------------

    def register(self, w, ov=None, quantity=1, request_id=None):
        return lambda session: register_contribution_with_status(
            session, factory_id=w["factory"], operation_variant_id=ov or w["ov"]["Azul"],
            operator_id=w["workers"]["operator_id"], terminal_id=w["workers"]["terminal_id"],
            terminal_credential_hash=w["hash"], quantity=quantity, session_factory_epoch=0,
            client_request_id=request_id)

    def close_operation(self, w, actor, op=None):
        return lambda session: operation_service.close_operation(
            session, actor_user_id=actor, factory_id=w["factory"], operation_id=op or w["op"], reason="r")

    def reopen_operation(self, w, actor, op=None):
        return lambda session: operation_service.reopen_operation(
            session, actor_user_id=actor, factory_id=w["factory"], operation_id=op or w["op"], reason="r")

    def cancel_operation(self, w, actor, op=None):
        return lambda session: operation_service.cancel_operation(
            session, actor_user_id=actor, factory_id=w["factory"], operation_id=op or w["op"], reason="r")

    def close_batch(self, w, actor):
        return lambda session: batch_service.close_batch(
            session, actor_user_id=actor, factory_id=w["factory"], batch_id=w["batch"], note="n")

    def reopen_batch(self, w, actor):
        return lambda session: batch_service.reopen_batch(
            session, actor_user_id=actor, factory_id=w["factory"], batch_id=w["batch"], reason="r")

    def cancel_batch(self, w, actor):
        return lambda session: batch_service.cancel_batch(
            session, actor_user_id=actor, factory_id=w["factory"], batch_id=w["batch"], reason="r")

    def create_operation(self, w, actor):
        return lambda session: operation_service.create_operation(
            session, actor_user_id=actor, factory_id=w["factory"], batch_id=w["batch"], name="Nueva")

    def add_variant(self, w, actor, op=None, variant="Negro", target=1):
        return lambda session: operation_service.add_operation_variant(
            session, actor_user_id=actor, factory_id=w["factory"], operation_id=op or w["op"],
            batch_variant_id=w["variants"][variant], target_quantity=target)

    def change_target(self, w, actor, ov, target):
        return lambda session: operation_service.change_target(
            session, actor_user_id=actor, factory_id=w["factory"], operation_variant_id=ov,
            target_quantity=target, reason="r")

    def edit_variants(self, w, actor, azul, negro=40):
        def work(session):
            return batch_service.update_batch(
                session, actor_user_id=actor, factory_id=w["factory"], batch_id=w["batch"], reason="r",
                variants=[batch_service.VariantInput("Azul", azul, {}, w["variants"]["Azul"]),
                          batch_service.VariantInput("Negro", negro, {}, w["variants"]["Negro"])])
        return work

    def edit_product(self, w, actor):
        return lambda session: batch_service.update_batch(
            session, actor_user_id=actor, factory_id=w["factory"], batch_id=w["batch"], reason="r",
            product_name="Otro")

    def withdraw(self, w, actor, contribution):
        return lambda session: withdraw_contribution(
            session, contribution_id=contribution, actor_user_id=actor, reason="r", factory_id=w["factory"])

    def correct(self, w, actor, contribution, **changes):
        return lambda session: correct_contribution(
            session, contribution_id=contribution, actor_user_id=actor, reason="r", changes=changes,
            factory_id=w["factory"])

    def deactivate(self, w, actor):
        return lambda session: lifecycle.deactivate_factory(
            session, actor_user_id=actor, factory_id=w["factory"], reason="r")

    # Machinery ---------------------------------------------------------------------------------------

    def cross(self, first, hold, second, *, blocks=True, session_second=True):
        """Start ``first`` stopped at ``hold``, then ``second``; release and return both flows."""
        a = Flow(self, first, hold).start()
        self.assertTrue(hold.arrived.wait(20), "the first flow never reached its stop: " + str(a.error))
        b = Flow(self, second, session=session_second).start()
        if blocks:
            self.assertTrue(wait_blocked(self, a, b), f"the second flow should wait for the first ({b.error})")
            self.assertFalse(b.done.is_set())
        else:
            self.assertTrue(b.done.wait(20), "the second flow should not have waited for the first")
        hold.go.set()
        a.join()
        b.join()
        for flow in (a, b):
            self.assertNotEqual(flow.sqlstate, "40P01", f"deadlock: {flow.error}")
        return a, b

    def count(self, model, *where):
        with self.Session() as session:
            return session.scalar(select(func.count()).select_from(model).where(*where))

    def status(self, model, identifier):
        with self.Session() as session:
            return session.scalar(select(model.status).where(model.id == identifier))

    def hold(self, marker, after=False):
        return Hold(self.engine, marker, after=after)


class RegistrationCrossings(LockTests):
    def test_1a_a_registration_before_its_insert_makes_the_closing_of_its_operation_wait(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client)
        with self.hold("INSERT INTO contributions") as hold:
            a, b = self.cross(self.register(w), hold, self.close_operation(w, w["actors"][0]))
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        self.assertEqual(self.count(Contribution, Contribution.status == "ACTIVE"), 1)
        self.assertEqual(self.status(Operation, w["op"]), "CLOSED")

    def test_1b_a_closing_after_its_update_makes_the_registration_wait_and_then_refuse_it(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client)
            operator = self.operator_world(client, w["auth"], w["factory_text"])
            headers = self.operator_login(client, operator)
            with self.hold("UPDATE operations SET", after=True) as hold:
                a, b = self.cross(
                    self.close_operation(w, w["actors"][0]), hold,
                    lambda: self.contribute(client, headers, w["ov"]["Azul"], 1), session_second=False)
            self.assertIsNone(a.error, a.error)
            self.assertEqual(b.result.status_code, 409, b.result.text)
            self.assertEqual(self.count(Contribution), 0)
            with self.Session() as session:  # the session is intact
                self.assertEqual(session.scalar(select(func.count()).select_from(OperatorSession)
                                                .where(OperatorSession.revoked_at.is_(None))), 1)

    def test_1c_closing_the_order_makes_the_registration_wait_at_the_order_and_refuse_it(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client)
            operator = self.operator_world(client, w["auth"], w["factory_text"])
            headers = self.operator_login(client, operator)
            with self.hold("UPDATE batches SET", after=True) as hold:
                a, b = self.cross(
                    self.close_batch(w, w["actors"][0]), hold,
                    lambda: self.contribute(client, headers, w["ov"]["Azul"], 1), session_second=False)
            self.assertIsNone(a.error, a.error)
            self.assertEqual(b.result.status_code, 409, b.result.text)
            self.assertEqual(self.count(Contribution), 0)
            with self.Session() as session:
                self.assertEqual(session.scalar(select(func.count()).select_from(OperatorSession)
                                                .where(OperatorSession.revoked_at.is_(None))), 1)
            self.assertEqual(self.status(Batch, w["batch"]), "CLOSED")

    def test_1d_a_registration_after_its_insert_makes_the_cancellation_of_the_operation_wait_and_fail(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client)
        with self.hold("INSERT INTO contributions", after=True) as hold:
            a, b = self.cross(self.register(w), hold, self.cancel_operation(w, w["actors"][0]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, ConflictError)
        self.assertEqual(self.status(Operation, w["op"]), "OPEN")
        self.assertEqual(self.count(Contribution, Contribution.status == "ACTIVE"), 1)


class WithdrawalCrossings(LockTests):
    def full_world(self, client):
        """Azul has a target of 10 and is full with one contribution of 10."""
        w = self.lworld(client, targets={"Azul": 10, "Negro": None})
        w["full"] = self.add_contribution(w["factory_text"], w["ov"]["Azul"], w["workers"], 10)
        return w

    def test_2a_a_withdrawal_with_a_full_variant_makes_the_registration_wait_and_then_it_fits(self) -> None:
        with self.http_client() as client:
            w = self.full_world(client)
        with self.hold("UPDATE contributions SET", after=True) as hold:
            a, b = self.cross(self.withdraw(w, w["actors"][0], w["full"]), hold, self.register(w, quantity=10))
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        self.assertEqual(sorted(c.status for c in self.rows()), ["ACTIVE", "WITHDRAWN"])

    def rows(self):
        with self.Session() as session:
            return list(session.scalars(select(Contribution)))

    def test_2b_a_registration_after_its_insert_makes_a_withdrawal_in_the_same_variant_wait(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 20, "Negro": None})
            other = self.add_contribution(w["factory_text"], w["ov"]["Azul"], w["workers"], 5)
        with self.hold("INSERT INTO contributions", after=True) as hold:
            a, b = self.cross(self.register(w, quantity=3), hold, self.withdraw(w, w["actors"][0], other))
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        self.assertEqual(sorted(c.status for c in self.rows()), ["ACTIVE", "WITHDRAWN"])

    def two_c(self, first_name, second_name):
        """Closing an operation or an order never blocks a withdrawal or a quantity correction."""
        with self.http_client() as client:
            w = self.lworld(client)
            row = self.add_contribution(w["factory_text"], w["ov"]["Azul"], w["workers"], 5)
        first = (self.close_operation(w, w["actors"][0]) if first_name == "operation"
                 else self.close_batch(w, w["actors"][0]))
        marker = "UPDATE operations SET" if first_name == "operation" else "UPDATE batches SET"
        second = (self.withdraw(w, w["actors"][1], row) if second_name == "withdraw"
                  else self.correct(w, w["actors"][1], row, quantity=4))
        with self.hold(marker, after=True) as hold:
            a, b = self.cross(first, hold, second, blocks=False)
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(Contribution.status)),
                             "WITHDRAWN" if second_name == "withdraw" else "ACTIVE")
            self.assertEqual(session.scalar(select(Contribution.quantity)), 5 if second_name == "withdraw" else 4)

    def test_2c_closing_an_operation_does_not_block_a_withdrawal(self) -> None:
        self.two_c("operation", "withdraw")

    def test_2c_closing_an_operation_does_not_block_a_quantity_correction(self) -> None:
        self.two_c("operation", "correct")

    def test_2c_closing_an_order_does_not_block_a_withdrawal(self) -> None:
        self.two_c("order", "withdraw")

    def test_2c_closing_an_order_does_not_block_a_quantity_correction(self) -> None:
        self.two_c("order", "correct")


class CorrectionCrossings(LockTests):
    def moving_world(self, client):
        """Two operations of one order; a contribution of 4 sits in the first, the second is the destination."""
        w = self.lworld(client, targets={"Azul": 30, "Negro": 10})
        dest = self.seed_operation(w["factory_text"], str(w["batch"]), name="Lavado", targets={"Azul": 30, "Negro": None})
        w["dest_op"], w["dest_ov"] = dest["operation_id"], dest["variants"]["Azul"]
        w["moving"] = self.add_contribution(w["factory_text"], w["ov"]["Azul"], w["workers"], 4)
        return w

    def test_3a_a_registration_holding_the_destination_operation_does_not_let_a_correction_take_the_contribution(self) -> None:
        """Regression of the deadlock: the correction must wait at the destination operation WITHOUT holding
        the contribution, so a withdrawal of that contribution is not blocked meanwhile."""
        with self.http_client() as client:
            w = self.moving_world(client)
        with self.hold("INSERT INTO contributions") as hold:
            a = Flow(self, self.register(w, ov=w["dest_ov"], quantity=2), hold).start()
            self.assertTrue(hold.arrived.wait(20))
            b = Flow(self, self.correct(w, w["actors"][0], w["moving"], operation_variant_id=w["dest_ov"])).start()
            self.assertTrue(wait_blocked(self, a, b), "the correction should wait for the destination operation")
            # A withdrawal of the very contribution is not blocked by the waiting correction.
            c = Flow(self, self.withdraw(w, w["actors"][1], w["moving"])).start()
            self.assertTrue(c.done.wait(15), "the waiting correction is holding the contribution (old order)")
            hold.go.set()
            a.join(), b.join(), c.join()
        for flow in (a, b, c):
            self.assertNotEqual(flow.sqlstate, "40P01", flow.error)
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(c.error, c.error)
        # The correction found the contribution withdrawn: refused, nothing moved.
        self.assertIsInstance(b.error, ConflictError)
        with self.Session() as session:
            moved = session.scalar(select(Contribution).where(Contribution.quantity == 4))
            self.assertEqual((moved.status, moved.operation_variant_id), ("WITHDRAWN", self.moving_ov(w)))

    def moving_ov(self, w):
        return w["ov"]["Azul"]

    def three_b(self, second_name):
        with self.http_client() as client:
            w = self.moving_world(client)
        second = (self.register(w, ov=w["dest_ov"], quantity=2) if second_name == "register"
                  else self.close_operation(w, w["actors"][1], op=w["dest_op"]))
        with self.hold("UPDATE contributions SET", after=True) as hold:
            a, b = self.cross(self.correct(w, w["actors"][0], w["moving"], operation_variant_id=w["dest_ov"]),
                              hold, second)
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        with self.Session() as session:
            moved = session.scalar(select(Contribution).where(Contribution.quantity == 4))
            self.assertEqual(moved.operation_variant_id, w["dest_ov"])

    def test_3b_a_correction_with_a_change_of_variant_makes_a_registration_in_the_destination_wait(self) -> None:
        self.three_b("register")

    def test_3b_a_correction_with_a_change_of_variant_makes_the_closing_of_the_destination_wait(self) -> None:
        self.three_b("close")

    def test_3c_a_target_change_and_a_quantity_correction_in_the_same_variant_take_turns(self) -> None:
        # (i) the target is lowered first; the correction then waits at the variant and ends below the target.
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
            row = self.add_contribution(w["factory_text"], w["ov"]["Azul"], w["workers"], 4)
        with self.hold("UPDATE operation_variants SET", after=True) as hold:
            a, b = self.cross(self.change_target(w, w["actors"][0], w["ov"]["Azul"], 6), hold,
                              self.correct(w, w["actors"][1], row, quantity=8))
        self.assertIsNone(a.error, a.error)
        self.assertEqual((b.sqlstate, self.status(Contribution, row)), ("23514", "ACTIVE"), b.error)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(Contribution.quantity)), 4)

    def test_3c_the_other_way_a_correction_holding_the_variant_makes_a_lower_target_wait_and_fail(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
            row = self.add_contribution(w["factory_text"], w["ov"]["Azul"], w["workers"], 4)
        with self.hold("UPDATE contributions SET", after=True) as hold:
            a, b = self.cross(self.correct(w, w["actors"][0], row, quantity=8), hold,
                              self.change_target(w, w["actors"][1], w["ov"]["Azul"], 6))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, ConflictError)  # the service counts after the wait: 8 > 6
        with self.Session() as session:
            self.assertEqual(session.scalar(select(OperationVariant.target_quantity)
                                            .where(OperationVariant.id == w["ov"]["Azul"])), 10)


# (name, statement the flow is stopped before, builder of the flow, preparation of the world)
def _flows():
    def seeded_closed_operation(test, w):
        with test.Session() as session:
            operation_service.close_operation(session, actor_user_id=w["owner"], factory_id=w["factory"],
                                              operation_id=w["op"], reason="r")
            session.commit()

    def seeded_closed_batch(test, w):
        with test.Session() as session:
            batch_service.close_batch(session, actor_user_id=w["owner"], factory_id=w["factory"],
                                      batch_id=w["batch"], note="n")
            session.commit()

    return {
        "register": ("INSERT INTO contributions", lambda t, w, who: t.register(w), None),
        "close_operation": ("UPDATE operations SET", lambda t, w, who: t.close_operation(w, who), None),
        "reopen_operation": ("UPDATE operations SET", lambda t, w, who: t.reopen_operation(w, who), seeded_closed_operation),
        "cancel_operation": ("UPDATE operations SET", lambda t, w, who: t.cancel_operation(w, who), None),
        "close_batch": ("UPDATE batches SET", lambda t, w, who: t.close_batch(w, who), None),
        "reopen_batch": ("UPDATE batches SET", lambda t, w, who: t.reopen_batch(w, who), seeded_closed_batch),
        "cancel_batch": ("UPDATE batches SET", lambda t, w, who: t.cancel_batch(w, who), None),
        "create_operation": ("INSERT INTO operations", lambda t, w, who: t.create_operation(w, who), None),
        "add_variant": ("INSERT INTO operation_variants", lambda t, w, who: t.add_variant(w, who, target=1), None),
        "change_target": ("UPDATE operation_variants SET",
                          lambda t, w, who: t.change_target(w, who, w["ov"]["Azul"], 5), None),
        "edit_product": ("UPDATE batches SET", lambda t, w, who: t.edit_product(w, who), None),
        "edit_variants": ("UPDATE batch_variants SET", lambda t, w, who: t.edit_variants(w, who, 50), None),
        "withdraw": ("UPDATE contributions SET", lambda t, w, who: t.withdraw(w, who, w["row"]), None),
        "correct_quantity": ("UPDATE contributions SET", lambda t, w, who: t.correct(w, who, w["row"], quantity=3), None),
        "correct_variant": ("UPDATE contributions SET",
                            lambda t, w, who: t.correct(w, who, w["row"], operation_variant_id=w["dest_ov"]), None),
    }


FLOWS = _flows()


# Flows that already hold the Factory (shared) when they are stopped: the deactivation waits for them and they
# succeed. All the others have not touched the Factory yet: the deactivation commits and their first write
# is refused by the barrier of the database with 55000. Neither group may ever end in 40P01.
HOLD_THE_FACTORY = {"register", "add_variant", "change_target", "edit_variants"}
NO_ROW_WORLD = {"cancel_operation", "cancel_batch"}  # they need an operation without ACTIVE contributions


class DeactivationCrossings(LockTests):
    """4a to 4c: every production flow against a Factory deactivation in progress."""

    def run_flow(self, name, *, owner_is_actor):
        marker, build, prepare = FLOWS[name]
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 10, "Negro": None})
            dest = self.seed_operation(w["factory_text"], str(w["batch"]), name="Destino",
                                       targets={"Azul": 10, "Negro": None})
            w["dest_ov"] = dest["variants"]["Azul"]
            if name not in NO_ROW_WORLD:
                w["row"] = self.add_contribution(w["factory_text"], w["ov"]["Azul"], w["workers"], 2)
        if prepare:
            prepare(self, w)
        actor = w["owner"] if owner_is_actor else w["actors"][0]
        with self.hold(marker) as hold:
            a = Flow(self, build(self, w, actor), hold).start()
            self.assertTrue(hold.arrived.wait(20), a.error)
            b = Flow(self, self.deactivate(w, w["owner"])).start()
            waited = wait_blocked(self, a, b, timeout=5)
            hold.go.set()
            a.join(), b.join()
        for flow in (a, b):
            self.assertNotEqual(flow.sqlstate, "40P01", f"deadlock in {name}: {flow.error}")
        self.assertIsNone(b.error, b.error)  # the deactivation itself always ends
        with self.Session() as session:
            from app.models import Factory
            self.assertEqual(session.scalar(select(Factory.status)), "INACTIVE")
        if name in HOLD_THE_FACTORY:
            self.assertTrue(waited, f"{name}: the deactivation should wait for a flow that holds the Factory")
            self.assertIsNone(a.error, a.error)
        else:
            self.assertFalse(waited, f"{name}: nothing was held on the Factory")
            self.assertEqual(a.sqlstate, "55000", a.error)
            self.assertIn("the Factory is not active", str(a.error))


def _install():
    for flow in FLOWS:
        for owner in (False, True):
            def test(self, flow=flow, owner=owner):
                self.run_flow(flow, owner_is_actor=owner)
            test.__doc__ = f"{flow} against a Factory deactivation, {'Owner' if owner else 'another member'} as actor."
            setattr(DeactivationCrossings, f"test_4_{flow}_{'owner' if owner else 'other'}", test)


_install()


class BatchVariantCrossings(LockTests):
    """5a to 5c: changing the variants of an order, and targets in different operations."""

    def vworld(self, client):
        w = self.lworld(client, targets={"Azul": 30, "Negro": None})
        w["op2"] = self.seed_operation(w["factory_text"], str(w["batch"]), name="Lavado", targets={"Azul": 30, "Negro": None})
        return w

    def five_a(self, second_name):
        with self.http_client() as client:
            w = self.vworld(client)
        seconds = {
            "register": lambda: self.register(w),
            "change_target": lambda: self.change_target(w, w["actors"][1], w["ov"]["Azul"], 40),
            "create_operation": lambda: self.create_operation(w, w["actors"][1]),
            "add_variant": lambda: self.add_variant(w, w["actors"][1], target=1),
            "close_operation": lambda: self.close_operation(w, w["actors"][1]),
        }
        with self.hold("UPDATE batch_variants SET", after=True) as hold:
            a, b = self.cross(self.edit_variants(w, w["actors"][0], 50), hold, seconds[second_name]())
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        with self.Session() as session:
            from app.models import BatchVariant
            self.assertEqual(session.scalar(select(BatchVariant.quantity).where(BatchVariant.name == "Azul")), 50)

    def test_5a_changing_the_variants_makes_a_registration_wait_at_the_order(self) -> None:
        self.five_a("register")

    def test_5a_changing_the_variants_makes_a_target_change_wait_at_the_order(self) -> None:
        self.five_a("change_target")

    def test_5a_changing_the_variants_makes_the_creation_of_an_operation_wait_at_the_order(self) -> None:
        self.five_a("create_operation")

    def test_5a_changing_the_variants_makes_adding_a_variant_to_an_operation_wait_at_the_order(self) -> None:
        self.five_a("add_variant")

    def test_5a_changing_the_variants_makes_the_closing_of_an_operation_wait_at_the_order(self) -> None:
        self.five_a("close_operation")

    def test_5b_lowering_a_variant_first_makes_a_higher_target_fail_afterwards(self) -> None:
        with self.http_client() as client:
            w = self.vworld(client)
        with self.hold("UPDATE batch_variants SET", after=True) as hold:
            a, b = self.cross(self.edit_variants(w, w["actors"][0], 50), hold,
                              self.change_target(w, w["actors"][1], w["ov"]["Azul"], 55))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, ConflictError)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(OperationVariant.target_quantity)
                                            .where(OperationVariant.id == w["ov"]["Azul"])), 30)

    def test_5b_raising_a_target_first_makes_a_lower_variant_fail_afterwards_by_the_database(self) -> None:
        with self.http_client() as client:
            w = self.vworld(client)
        with self.hold("UPDATE operation_variants SET", after=True) as hold:
            a, b = self.cross(self.change_target(w, w["actors"][1], w["ov"]["Azul"], 55), hold,
                              self.edit_variants(w, w["actors"][0], 40))
        self.assertIsNone(a.error, a.error)
        self.assertEqual(b.sqlstate, "23514", b.error)
        with self.Session() as session:
            from app.models import BatchVariant
            self.assertEqual(session.scalar(select(BatchVariant.quantity).where(BatchVariant.name == "Azul")), 60)
            self.assertEqual(session.scalar(select(OperationVariant.target_quantity)
                                            .where(OperationVariant.id == w["ov"]["Azul"])), 55)

    def test_5c_target_changes_in_two_operations_of_one_order_do_not_wait_for_each_other(self) -> None:
        with self.http_client() as client:
            w = self.vworld(client)
        other_ov = w["op2"]["variants"]["Azul"]
        with self.hold("UPDATE operation_variants SET", after=True) as hold:
            a, b = self.cross(self.change_target(w, w["actors"][0], w["ov"]["Azul"], 35), hold,
                              self.change_target(w, w["actors"][1], other_ov, 36), blocks=False)
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)
        with self.Session() as session:
            self.assertEqual(sorted(session.scalars(select(OperationVariant.target_quantity)
                                                    .where(OperationVariant.batch_variant_id == w["variants"]["Azul"]))),
                             [35, 36])


class OrderOfLocks(LockTests):
    """6: one run of each flow, checking the order in which it asks for locks, and the order of the triggers."""

    def traced(self, work):
        from tests._production_harness import Trace
        trace = Trace(self.engine)
        flow_holder = {}

        def traced_work(session):
            trace.bind()
            return work(session)

        with trace:
            flow = Flow(self, traced_work).start()
            flow.join()
        self.assertIsNone(flow.error, flow.error)
        return trace.locks

    MEMBERSHIP = [("memberships", "NO KEY UPDATE")]

    def admin_locks(self, work):
        """The locks of an administrative flow without the two membership lines every one of them starts with."""
        locks = self.traced(work)
        self.assertEqual(locks[:2], self.MEMBERSHIP * 2, locks)
        return locks[2:]

    def test_6_registration_and_the_administrative_flows_take_their_locks_in_the_agreed_order(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client, targets={"Azul": 30, "Negro": 10})
            w["op2"] = self.seed_operation(w["factory_text"], str(w["batch"]), name="Otra",
                                           targets={"Azul": 30, "Negro": None})
            w["op3"] = self.seed_operation(w["factory_text"], str(w["batch"]), name="Tercera",
                                           targets={"Azul": 5, "Negro": None})
            actor = w["actors"][0]
            # Registration: advisory lock of the request, order, operation, operator, terminal, Factory.
            registered = {}

            def register_and_keep(session):
                row, _created = self.register(w, request_id=uuid4())(session)
                registered["id"] = row.id
            self.assertEqual(self.traced(register_and_keep), [
                ("advisory", "request"), ("batches", "SHARE"), ("operations", "UPDATE"),
                ("operators", "SHARE"), ("terminals", "SHARE"), ("factories", "SHARE")])
            row = registered["id"]
            self.assertEqual(self.admin_locks(self.add_variant(w, actor, op=w["op2"]["operation_id"], target=5)), [
                ("batches", "SHARE"), ("operations", "UPDATE"), ("batch_variants", "SHARE")])
            self.assertEqual(self.admin_locks(self.change_target(w, actor, w["ov"]["Azul"], 31)), [
                ("batches", "SHARE"), ("operations", "UPDATE"), ("batch_variants", "SHARE"),
                ("operation_variants", "UPDATE")])
            self.assertEqual(self.admin_locks(
                self.correct(w, actor, row, operation_variant_id=w["op2"]["variants"]["Azul"])), [
                ("batches", "SHARE"), ("operations", "UPDATE"), ("contributions", "UPDATE")])
            for work in (self.correct(w, actor, row, quantity=3), self.withdraw(w, actor, row)):
                # No operation and no order: only the contribution (the trigger takes the variant).
                self.assertEqual(self.admin_locks(work), [("contributions", "UPDATE")])
            self.assertEqual(self.admin_locks(self.close_operation(w, actor)), [
                ("batches", "SHARE"), ("operations", "UPDATE")])
            self.assertEqual(self.admin_locks(self.reopen_operation(w, actor)), [
                ("batches", "SHARE"), ("operations", "UPDATE")])
            self.assertEqual(self.admin_locks(self.cancel_operation(w, actor, op=w["op3"]["operation_id"])), [
                ("batches", "SHARE"), ("operations", "UPDATE")])
            self.assertEqual(self.admin_locks(self.edit_variants(w, actor, 70)), [
                ("batches", "UPDATE"), ("batch_variants", "UPDATE"), ("batch_variants", "SHARE")])
            self.assertEqual(self.admin_locks(self.create_operation(w, actor)), [
                ("batches", "SHARE"), ("batch_variants", "SHARE")])

    def test_6_cancelling_an_order_takes_the_order_then_every_operation(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client)
            w["op2"] = self.seed_operation(w["factory_text"], str(w["batch"]), name="Otra")
            self.assertEqual(self.admin_locks(self.cancel_batch(w, w["actors"][0])), [
                ("batches", "UPDATE"), ("operations", "UPDATE")])

    def test_6_closing_an_order_takes_only_the_order(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client)
            self.assertEqual(self.admin_locks(self.close_batch(w, w["actors"][0])), [("batches", "UPDATE")])

    def test_6_the_triggers_of_a_contribution_fire_in_the_agreed_order_and_none_asks_for_an_order_for_update(self) -> None:
        with self.http_client() as client:
            self.lworld(client)
        with self.engine.connect() as connection:
            names = list(connection.execute(text(
                "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE c.relname = 'contributions' AND c.relnamespace = current_schema()::regnamespace "
                "AND NOT t.tgisinternal AND (t.tgtype & 2) = 2 AND (t.tgtype & 1) = 1 AND (t.tgtype & 20) > 0 "
                "ORDER BY t.tgname")).scalars())
            self.assertEqual([n for n in names if n.startswith("traza_") and "audit" not in n], [
                "traza_000_factory_active", "traza_00_contribution_parent_lock",
                "traza_01_contribution_operation_open", "traza_contribution_capacity_check"])
            sources = connection.execute(text(
                "SELECT c.relname, p.proname, p.prosrc FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_proc p ON p.oid = t.tgfoid WHERE NOT t.tgisinternal "
                "AND c.relnamespace = current_schema()::regnamespace "
                "AND c.relname IN ('contributions', 'operation_variants')")).all()
        self.assertTrue(sources)
        for table, function, source in sources:
            with self.subTest(table=table, function=function):
                # Rule 5: a trigger on these tables never raises a share lock on an order to exclusive.
                self.assertIsNone(re.search(r"FROM\s+batches\b[^;]*FOR\s+UPDATE", source, re.DOTALL | re.IGNORECASE))


class StateChangeCrossings(LockTests):
    """CA-13, reopening against cancelling: the order of the states is the order of the locks and the audit says so."""

    def closed_world(self, client, *, order: bool):
        w = self.lworld(client)
        with self.Session() as session:
            if order:
                batch_service.close_batch(session, actor_user_id=w["owner"], factory_id=w["factory"],
                                          batch_id=w["batch"], note="n")
            else:
                operation_service.close_operation(session, actor_user_id=w["owner"], factory_id=w["factory"],
                                                  operation_id=w["op"], reason="r")
            session.commit()
        return w

    def actions(self, entity_id):
        from app.models import AuditLog
        with self.Session() as session:
            return [a for (a,) in session.execute(
                select(AuditLog.action).where(AuditLog.entity_id == entity_id).order_by(AuditLog.created_at))
                    if a.endswith(("closed", "reopened", "cancelled"))]

    def test_two_reopenings_of_an_operation_one_wins_the_other_is_a_409_and_one_audit_entry(self) -> None:
        with self.http_client() as client:
            w = self.closed_world(client, order=False)
        with self.hold("UPDATE operations SET", after=True) as hold:
            a, b = self.cross(self.reopen_operation(w, w["actors"][0]), hold, self.reopen_operation(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, ConflictError)
        self.assertEqual(self.actions(w["op"]), ["operation.closed", "operation.reopened"])

    def test_two_reopenings_of_an_order_one_wins_the_other_is_a_409_and_one_audit_entry(self) -> None:
        with self.http_client() as client:
            w = self.closed_world(client, order=True)
        with self.hold("UPDATE batches SET", after=True) as hold:
            a, b = self.cross(self.reopen_batch(w, w["actors"][0]), hold, self.reopen_batch(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, ConflictError)
        self.assertEqual(self.actions(w["batch"]), ["batch.closed", "batch.reopened"])

    def test_a_cancellation_waiting_for_a_reopening_sees_the_reopened_operation_and_the_audit_keeps_the_order(self) -> None:
        with self.http_client() as client:
            w = self.closed_world(client, order=False)
        with self.hold("UPDATE operations SET", after=True) as hold:
            a, b = self.cross(self.reopen_operation(w, w["actors"][0]), hold, self.cancel_operation(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsNone(b.error, b.error)  # nothing ACTIVE: it cancels the operation that was just reopened
        self.assertEqual(self.actions(w["op"]), ["operation.closed", "operation.reopened", "operation.cancelled"])
        self.assertEqual(self.status(Operation, w["op"]), "CANCELLED")

    def test_a_reopening_waiting_for_a_cancellation_finds_it_cancelled_and_is_refused(self) -> None:
        with self.http_client() as client:
            w = self.lworld(client)
        with self.hold("UPDATE operations SET", after=True) as hold:
            a, b = self.cross(self.cancel_operation(w, w["actors"][0]), hold, self.reopen_operation(w, w["actors"][1]))
        self.assertIsNone(a.error, a.error)
        self.assertIsInstance(b.error, ConflictError)
        self.assertEqual(self.actions(w["op"]), ["operation.cancelled"])
