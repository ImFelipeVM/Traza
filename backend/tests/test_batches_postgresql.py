"""Production orders and the read-only views of operations, over HTTP and real PostgreSQL (temporary schemas only)."""

from __future__ import annotations

import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

from sqlalchemy import func, select, text

from tests._production_harness import ProductionHarness

from app.models import AuditLog, Batch, BatchTemplate, Contribution
from app.services import batches as batch_service

MANAGE = "operations.manage"


# The smallest configuration the database accepts for a template (migration 0011).
MINIMAL_CONFIGURATION = {"schema_version": 1, "product_name": "P", "customer_name": None,
                         "variants": [], "operations": []}


class CreateBatchTests(ProductionHarness):
    def test_creation_assigns_a_sequential_code_a_total_and_an_audit_entry(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            first = self.new_batch(client, auth, factory)
            second = self.new_batch(client, auth, factory, reference_code="REF-2")
        self.assertEqual(first.status_code, 201, first.text)
        body = first.json()
        self.assertEqual((body["batch_code"], body["status"], body["total_quantity"]), ("LOT-000001", "OPEN", 100))
        self.assertEqual([(v["name"], v["quantity"]) for v in body["variants"]], [("Azul", 60), ("Negro", 40)])
        self.assertEqual(body["operations"], [])
        self.assertEqual(second.json()["batch_code"], "LOT-000002")
        with self.Session() as session:
            audit = session.scalars(select(AuditLog).where(AuditLog.action == "batch.created")
                                    .order_by(AuditLog.created_at)).all()
        self.assertEqual(len(audit), 2)
        self.assertEqual(audit[0].entity_id, UUID(body["id"]))
        self.assertEqual(audit[0].actor_user_id, self.user_id())
        self.assertEqual(audit[0].new_values["batch_code"], "LOT-000001")
        self.assertEqual(audit[0].new_values["total_quantity"], 100)

    def test_the_total_always_equals_the_sum_of_the_variants(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            response = self.new_batch(client, auth, factory, variants=[{"name": "Único", "quantity": 7}])
        self.assertEqual(response.json()["total_quantity"], 7)
        with self.Session() as session:
            batch = session.scalar(select(Batch))
            self.assertEqual(batch.total_quantity, 7)

    def test_only_operations_manage_may_create_and_a_foreign_factory_looks_nonexistent(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            plain = self.member(client, factory, "ordinary@example.com")
            allowed = self.member(client, factory, "allowed@example.com", permissions=(MANAGE,))
            stranger, _other = self.owner_world(client, email="stranger@example.com", key="key-2")
            denied = self.new_batch(client, plain, factory)
            created = self.new_batch(client, allowed, factory)
            foreign = self.new_batch(client, stranger, factory)
            missing = self.new_batch(client, stranger, str(uuid4()))
            anonymous = client.post(f"/factories/{factory}/batches", json={})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual((foreign.status_code, missing.status_code), (404, 404))
        self.assertEqual(foreign.json(), missing.json())
        self.assertEqual(anonymous.status_code, 401)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Batch)), 1)

    def test_invalid_input_is_a_422_that_never_repeats_what_was_sent(self) -> None:
        bad = (
            {"variants": []},
            {"variants": [{"name": "A", "quantity": 0}]},
            {"variants": [{"name": "A", "quantity": -3}]},
            {"variants": [{"name": "A", "quantity": True}]},
            {"variants": [{"name": "A", "quantity": "5"}]},
            {"variants": [{"name": "A", "quantity": 1.5}]},
            {"variants": [{"name": "A", "quantity": 10**13}]},
            {"variants": [{"name": "", "quantity": 1}]},
            {"variants": [{"name": "A\x00B", "quantity": 1}]},
            {"variants": [{"name": "A", "quantity": 1, "attributes": {"k": "v\x00"}}]},
            {"variants": [{"name": "A", "quantity": 1, "attributes": {f"k{i}": "v" for i in range(21)}}]},
            {"reference_code": "  "},
            {"product_name": "x" * 121},
            {"customer_name": "a\x00b"},
            {"template_id": "not-a-uuid"},
        )
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            for overrides in bad:
                with self.subTest(overrides=str(overrides)[:60]):
                    response = self.new_batch(client, auth, factory, **overrides)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertNotIn("input", response.text)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Batch)), 0)

    def test_a_template_must_belong_to_the_same_factory(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            _other_auth, other = self.owner_world(client, email="other@example.com", key="key-2")
            with self.Session() as session:
                mine, theirs = uuid4(), uuid4()
                session.add_all([
                    BatchTemplate(id=mine, factory_id=UUID(factory), name="T", reference_code="R",
                                  default_configuration=MINIMAL_CONFIGURATION),
                    BatchTemplate(id=theirs, factory_id=UUID(other), name="T", reference_code="R",
                                  default_configuration=MINIMAL_CONFIGURATION)])
                session.commit()
            wrong = self.new_batch(client, auth, factory, template_id=str(theirs))
            right = self.new_batch(client, auth, factory, template_id=str(mine))
        self.assertEqual(wrong.status_code, 404)
        self.assertEqual(right.status_code, 201, right.text)
        self.assertEqual(right.json()["template_id"], str(mine))
        # The refused attempt did not use up a number.
        self.assertEqual(right.json()["batch_code"], "LOT-000001")

    def test_a_deactivated_factory_refuses_creation_but_still_answers_reads(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            self.new_batch(client, auth, factory)
            off = client.post(f"/factories/{factory}/deactivate", json={"reason": "Pausa"}, headers=auth)
            self.assertEqual(off.status_code, 200, off.text)
            refused = self.new_batch(client, auth, factory)
            listed = client.get(f"/factories/{factory}/batches", headers=auth)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()["items"]), 1)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Batch)), 1)
            self.assertEqual(session.scalar(text("SELECT last_value FROM batch_code_counters")), 1)


class BatchCodeCounterTests(ProductionHarness):
    def owner_ids(self) -> tuple[UUID, UUID]:
        with self.http_client() as client:
            _auth, factory = self.owner_world(client)
        return UUID(factory), self.user_id()

    def make(self, factory: UUID, user: UUID, *, commit: bool = True):
        session = self.Session()
        try:
            batch = batch_service.create_batch(
                session, actor_user_id=user, factory_id=factory, reference_code="R",
                product_name="P", customer_name="C",
                variants=[batch_service.VariantInput("V", 5)])
            code = batch.batch_code
            if commit:
                session.commit()
            return code
        finally:
            session.close()

    def test_twenty_simultaneous_creations_get_consecutive_unique_codes(self) -> None:
        # Twenty different actors: one actor's membership lock would serialize the requests by itself.
        factory, _owner = self.owner_ids()
        actors = self.bulk_members(str(factory), 20, permissions=(MANAGE,))
        with ThreadPoolExecutor(max_workers=20) as pool:
            codes = list(pool.map(lambda user: self.make(factory, user), actors))
        self.assertEqual(sorted(codes), [f"LOT-{n:06d}" for n in range(1, 21)])
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Batch)), 20)
            self.assertEqual(session.scalar(text("SELECT last_value FROM batch_code_counters")), 20)

    def test_a_creation_that_is_rolled_back_gives_its_number_back(self) -> None:
        factory, user = self.owner_ids()
        self.assertEqual(self.make(factory, user), "LOT-000001")
        self.assertEqual(self.make(factory, user, commit=False), "LOT-000002")  # rolled back by the close
        self.assertEqual(self.make(factory, user), "LOT-000002")

    def test_one_creation_waits_for_the_other_only_inside_the_same_factory(self) -> None:
        factory, owner = self.owner_ids()
        first, second = self.bulk_members(str(factory), 2, permissions=(MANAGE,))
        self.make(factory, owner)
        holder = self.Session()
        batch_service.create_batch(
            holder, actor_user_id=first, factory_id=factory, reference_code="R", product_name="P",
            customer_name="C", variants=[batch_service.VariantInput("V", 5)])
        waited, code = self.run_while_first_is_open(holder, lambda session: self._commit_one(session, factory, second))
        self.assertTrue(waited, "the second creation did not wait for the first one's number")
        self.assertEqual(code, "LOT-000003")

    def test_a_creation_in_another_factory_does_not_wait(self) -> None:
        with self.http_client() as client:
            _auth_a, factory_a = self.owner_world(client)
            _auth_b, factory_b = self.owner_world(client, email="bea@example.com", key="key-2")
        user_a = self.user_id()
        user_b = self.user_id("bea@example.com")
        holder = self.Session()
        batch_service.create_batch(
            holder, actor_user_id=user_a, factory_id=UUID(factory_a), reference_code="R", product_name="P",
            customer_name="C", variants=[batch_service.VariantInput("V", 5)])
        waited, code = self.run_while_first_is_open(
            holder, lambda session: self._commit_one(session, UUID(factory_b), user_b))
        self.assertFalse(waited, "a creation in another Factory must not wait for this one")
        self.assertEqual(code, "LOT-000001")

    def _commit_one(self, session, factory, user) -> str:
        batch = batch_service.create_batch(
            session, actor_user_id=user, factory_id=factory, reference_code="R", product_name="P",
            customer_name="C", variants=[batch_service.VariantInput("V", 5)])
        session.commit()
        return batch.batch_code

    def test_each_factory_counts_on_its_own(self) -> None:
        with self.http_client() as client:
            auth_a, factory_a = self.owner_world(client)
            auth_b, factory_b = self.owner_world(client, email="bea@example.com", key="key-2")
            codes = [
                self.new_batch(client, auth_a, factory_a).json()["batch_code"],
                self.new_batch(client, auth_b, factory_b).json()["batch_code"],
                self.new_batch(client, auth_a, factory_a).json()["batch_code"],
                self.new_batch(client, auth_b, factory_b).json()["batch_code"],
            ]
        self.assertEqual(codes, ["LOT-000001", "LOT-000001", "LOT-000002", "LOT-000002"])

    def test_the_format_keeps_growing_past_six_digits(self) -> None:
        self.assertEqual(batch_service.format_batch_code(7), "LOT-000007")
        self.assertEqual(batch_service.format_batch_code(1234567), "LOT-1234567")


class BatchRulesInTheDatabaseTests(ProductionHarness):
    def seeded_batch(self) -> tuple[UUID, str]:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            body = self.new_batch(client, auth, factory).json()
        return UUID(factory), body["id"]

    def test_status_values_are_limited_for_batches_and_operations(self) -> None:
        factory, batch = self.seeded_batch()
        operation = self.seed_operation(str(factory), batch)["operation_id"]
        with self.engine.connect() as connection:
            # On an UPDATE the state guards answer first (55000); the CHECK constraints stay behind them.
            for statement in (f"UPDATE batches SET status = 'ACTIVE' WHERE id = '{batch}'",
                              f"UPDATE operations SET status = 'DONE' WHERE id = '{operation}'"):
                with self.assert_db_error("55000"):
                    connection.execute(text(statement))
                connection.rollback()
            # With the guard off for one transaction (DDL is transactional) the CHECK itself is what refuses.
            for table, guard, constraint, statement in (
                ("batches", "traza_batch_status_guard", "ck_batches_status",
                 f"UPDATE batches SET status = 'ACTIVE' WHERE id = '{batch}'"),
                ("operations", "traza_operation_status_guard", "ck_operations_status",
                 f"UPDATE operations SET status = 'DONE' WHERE id = '{operation}'"),
            ):
                connection.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {guard}"))
                with self.assert_db_error("23514", constraint=constraint):
                    connection.execute(text(statement))
                connection.rollback()

    def test_a_batch_keeps_its_identity_code_factory_and_creator(self) -> None:
        factory, batch = self.seeded_batch()
        with self.engine.connect() as connection:
            for assignment in ("batch_code = 'LOT-999999'", f"created_by = '{uuid4()}'",
                               f"factory_id = '{uuid4()}'", f"id = '{uuid4()}'"):
                with self.assert_db_error("55000"):
                    connection.execute(text(f"UPDATE batches SET {assignment} WHERE id = '{batch}'"))
                connection.rollback()
            connection.execute(text(f"UPDATE batches SET customer_name = 'Nuevo' WHERE id = '{batch}'"))
            connection.commit()

    def test_a_request_identifier_is_unique_per_factory_and_may_repeat_in_another(self) -> None:
        with self.http_client() as client:
            auth_a, factory_a = self.owner_world(client)
            auth_b, factory_b = self.owner_world(client, email="bea@example.com", key="key-2")
            batch_a = self.new_batch(client, auth_a, factory_a).json()["id"]
            batch_b = self.new_batch(client, auth_b, factory_b).json()["id"]
        workers_a, workers_b = self.seed_workers(factory_a), self.seed_workers(factory_b)
        ov_a = next(iter(self.seed_operation(factory_a, batch_a)["variants"].values()))
        ov_b = next(iter(self.seed_operation(factory_b, batch_b)["variants"].values()))
        shared = uuid4()

        def add(factory, ov, workers, request_id):
            with self.Session() as session:
                session.add(Contribution(
                    id=uuid4(), factory_id=UUID(factory), client_request_id=request_id,
                    operation_variant_id=ov, operator_id=workers["operator_id"],
                    terminal_id=workers["terminal_id"], quantity=1, status="ACTIVE"))
                session.commit()

        add(factory_a, ov_a, workers_a, shared)
        add(factory_b, ov_b, workers_b, shared)  # another Factory: allowed
        with self.assert_db_error("23505", constraint="uq_contributions_factory_request"):
            add(factory_a, ov_a, workers_a, shared)
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Contribution)), 2)

    def test_the_request_identifier_of_a_stored_contribution_cannot_change(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            batch = self.new_batch(client, auth, factory).json()["id"]
        workers = self.seed_workers(factory)
        ov = next(iter(self.seed_operation(factory, batch)["variants"].values()))
        contribution = self.add_contribution(factory, ov, workers, 3)
        with self.engine.connect() as connection:
            with self.assert_db_error("55000"):
                connection.execute(text("UPDATE contributions SET client_request_id = gen_random_uuid() "
                                        f"WHERE id = '{contribution}'"))
            connection.rollback()


class ProductionQueryTests(ProductionHarness):
    def world(self, client):
        auth, factory = self.owner_world(client)
        batch = self.new_batch(client, auth, factory).json()
        operation = self.seed_operation(factory, batch["id"], targets={"Azul": 60, "Negro": 30})
        workers = self.seed_workers(factory)
        return auth, factory, batch, operation, workers

    def test_the_batch_detail_and_operation_progress_count_only_active_contributions(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, operation, workers = self.world(client)
            blue = operation["variants"]["Azul"]
            self.add_contribution(factory, blue, workers, 25)
            self.add_contribution(factory, blue, workers, 10)
            self.add_contribution(factory, blue, workers, 5, status="WITHDRAWN")
            detail = client.get(f"/factories/{factory}/batches/{batch['id']}", headers=auth).json()
            listed = client.get(f"/factories/{factory}/batches/{batch['id']}/operations", headers=auth).json()
            single = client.get(f"/factories/{factory}/operations/{operation['operation_id']}", headers=auth).json()
        self.assertEqual(detail["operations"], listed)
        self.assertEqual(listed, [single])
        self.assertEqual((single["target_quantity"], single["contributed_quantity"], single["remaining_quantity"]),
                         (90, 35, 55))
        by_name = {v["variant_name"]: v for v in single["variants"]}
        self.assertEqual((by_name["Azul"]["contributed_quantity"], by_name["Azul"]["remaining_quantity"]), (35, 25))
        self.assertEqual((by_name["Negro"]["contributed_quantity"], by_name["Negro"]["remaining_quantity"]), (0, 30))

    def test_any_member_reads_and_a_foreign_factory_or_record_looks_nonexistent(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, operation, _workers = self.world(client)
            plain = self.member(client, factory, "ordinary@example.com")
            stranger, other = self.owner_world(client, email="stranger@example.com", key="key-2")
            other_batch = self.new_batch(client, stranger, other).json()["id"]
            paths = (
                f"/batches/{batch['id']}", f"/batches/{batch['id']}/operations",
                f"/operations/{operation['operation_id']}",
                f"/operations/{operation['operation_id']}/contributions", "/batches",
            )
            for path in paths:
                with self.subTest(path=path):
                    self.assertEqual(client.get(f"/factories/{factory}{path}", headers=plain).status_code, 200)
            ghosts = {
                "batch": (f"/factories/{factory}/batches/{other_batch}", f"/factories/{factory}/batches/{uuid4()}"),
                "operation": (f"/factories/{factory}/operations/{operation['operation_id']}".replace(factory, other),
                              f"/factories/{factory}/operations/{uuid4()}"),
                "factory": (f"/factories/{factory}/batches/{batch['id']}", f"/factories/{uuid4()}/batches/{batch['id']}"),
            }
            for label, (foreign, missing) in ghosts.items():
                with self.subTest(label):
                    a, b = client.get(foreign, headers=stranger), client.get(missing, headers=stranger)
                    self.assertEqual((a.status_code, b.status_code), (404, 404))
                    if label != "operation":
                        self.assertEqual(a.json(), b.json())
            for path in (f"/batches/{batch['id']}/operations", f"/operations/{operation['operation_id']}/contributions"):
                with self.subTest(path=path):
                    self.assertEqual(client.get(f"/factories/{other}{path}", headers=stranger).status_code, 404)
            self.assertEqual(client.get(f"/factories/{factory}/batches").status_code, 401)
            listing = client.get(f"/factories/{factory}/batches", headers=stranger)
            absent = client.get(f"/factories/{uuid4()}/batches", headers=stranger)
            self.assertEqual((listing.status_code, absent.status_code), (404, 404))
            self.assertEqual(listing.json(), absent.json())

    def test_batches_are_listed_newest_first_page_by_page_without_repeats(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            made = []
            for number in range(5):
                made.append(self.new_batch(client, auth, factory, reference_code=f"R{number}").json()["batch_code"])
                time.sleep(0.01)
            seen, cursor, pages = [], None, 0
            while True:
                suffix = f"&cursor={cursor}" if cursor else ""
                page = client.get(f"/factories/{factory}/batches?limit=2{suffix}", headers=auth).json()
                seen += [item["batch_code"] for item in page["items"]]
                pages += 1
                cursor = page["next_cursor"]
                if cursor is None:
                    break
        self.assertEqual((pages, seen), (3, list(reversed(made))))

    def test_listing_filters_by_status_and_never_shows_another_factory(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            other_auth, other = self.owner_world(client, email="bea@example.com", key="key-2")
            first = self.new_batch(client, auth, factory).json()
            self.new_batch(client, auth, factory)
            self.new_batch(client, other_auth, other)
            # Closing is a state change with an audit actor: it goes through the API since Block 9.
            self.assertEqual(client.post(f"/factories/{factory}/batches/{first['id']}/close", json={},
                                         headers=auth).status_code, 200)
            closed = client.get(f"/factories/{factory}/batches?status=CLOSED", headers=auth).json()["items"]
            opened = client.get(f"/factories/{factory}/batches?status=OPEN", headers=auth).json()["items"]
            everything = client.get(f"/factories/{factory}/batches", headers=auth).json()["items"]
            unknown = client.get(f"/factories/{factory}/batches?status=ACTIVE", headers=auth)
        self.assertEqual([b["id"] for b in closed], [first["id"]])
        self.assertEqual(len(opened), 1)
        self.assertEqual(len(everything), 2)
        self.assertEqual(unknown.status_code, 422)

    def test_bad_page_parameters_are_422_not_500(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            self.new_batch(client, auth, factory)
            for query in ("limit=0", "limit=101", "limit=abc", "cursor=%25%25%25", "cursor=" + "A" * 300,
                          "cursor=bm90LWEtY3Vyc29y"):
                with self.subTest(query=query):
                    for path in ("/batches", "/operations/" + str(uuid4()) + "/contributions"):
                        response = client.get(f"/factories/{factory}{path}?{query}", headers=auth)
                        self.assertIn(response.status_code, (404, 422), (path, response.text))
                        self.assertNotEqual(response.status_code, 500)

    def test_contributions_are_listed_newest_first_with_who_and_where(self) -> None:
        with self.http_client() as client:
            auth, factory, _batch, operation, workers = self.world(client)
            blue, black = operation["variants"]["Azul"], operation["variants"]["Negro"]
            ids = [self.add_contribution(factory, ov, workers, qty, status=status)
                   for ov, qty, status in ((blue, 4, "ACTIVE"), (black, 6, "ACTIVE"), (blue, 3, "WITHDRAWN"))]
            first = client.get(f"/factories/{factory}/operations/{operation['operation_id']}/contributions?limit=2",
                               headers=auth).json()
            second = client.get(f"/factories/{factory}/operations/{operation['operation_id']}/contributions"
                                f"?limit=2&cursor={first['next_cursor']}", headers=auth).json()
        rows = first["items"] + second["items"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({row["id"] for row in rows}), 3)
        self.assertEqual({row["id"] for row in rows}, {str(i) for i in ids})
        self.assertIsNone(second["next_cursor"])
        times = [row["registered_at"] for row in rows]
        self.assertEqual(times, sorted(times, reverse=True))
        sample = rows[0]
        self.assertEqual((sample["operator_name"], sample["terminal_name"]), ("Marta", "Taller"))
        self.assertEqual({row["status"] for row in rows}, {"ACTIVE", "WITHDRAWN"})
        self.assertEqual({row["variant_name"] for row in rows}, {"Azul", "Negro"})

    def test_an_operation_without_contributions_lists_an_empty_page(self) -> None:
        with self.http_client() as client:
            auth, factory, _batch, operation, _workers = self.world(client)
            page = client.get(f"/factories/{factory}/operations/{operation['operation_id']}/contributions",
                              headers=auth).json()
        self.assertEqual(page, {"items": [], "next_cursor": None})


if __name__ == "__main__":
    unittest.main()
