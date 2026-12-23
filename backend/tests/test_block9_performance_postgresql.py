"""Light performance check of the Block 9 reads: plans on a table with fifty thousand contributions.

Not a benchmark: it asserts which indexes the hot statements use and that no page of a listing takes
seconds. Temporary schema of ``traza_test`` only; triggers are switched off only while the rows are loaded.
"""

from __future__ import annotations

import json
import time
from uuid import UUID

from sqlalchemy import event, text

from tests._production_harness import ProductionHarness

from app.services import production_queries as queries

VARIANTS, PER_VARIANT = 100, 500


class PlanTests(ProductionHarness):
    def big_world(self, client):
        auth, factory = self.owner_world(client)
        batch = self.new_batch(client, auth, factory, variants=[
            {"name": f"V{n:03d}", "quantity": 1_000_000} for n in range(VARIANTS)]).json()
        made = client.post(f"/factories/{factory}/batches/{batch['id']}/operations", json={"name": "Costura"}, headers=auth)
        self.assertEqual(made.status_code, 201, made.text)
        workers = self.seed_workers(factory)
        with self.engine.begin() as connection:
            connection.execute(text("ALTER TABLE contributions DISABLE TRIGGER USER"))
            connection.execute(text(
                "INSERT INTO contributions (id, factory_id, client_request_id, operation_variant_id, operator_id, "
                "terminal_id, quantity, status, registered_at) "
                "SELECT gen_random_uuid(), :f, gen_random_uuid(), ov.id, :o, :t, 1 + (g % 5), "
                "CASE WHEN g % 10 = 0 THEN 'WITHDRAWN' ELSE 'ACTIVE' END, now() - (g * interval '1 second') "
                "FROM operation_variants ov, generate_series(1, :n) g"),
                {"f": UUID(factory), "o": workers["operator_id"], "t": workers["terminal_id"], "n": PER_VARIANT})
            connection.execute(text("ALTER TABLE contributions ENABLE TRIGGER USER"))
        # A freshly loaded table has no visibility map: VACUUM lets the covering index answer alone.
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text("VACUUM (ANALYZE) contributions"))
        return auth, UUID(factory), batch, made.json()

    def plan_of(self, statement: str, parameters: dict) -> str:
        with self.engine.connect() as connection:
            rows = connection.exec_driver_sql("EXPLAIN (FORMAT JSON) " + statement, parameters).scalar_one()
        return json.dumps(rows)

    def captured(self, work):
        seen = []

        def see(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT") and "contributions" in statement:
                seen.append((statement, parameters))
        event.listen(self.engine, "before_cursor_execute", see)
        try:
            started = time.monotonic()
            work()
            return seen, time.monotonic() - started
        finally:
            event.remove(self.engine, "before_cursor_execute", see)

    def test_the_capacity_sum_of_a_variant_uses_the_covering_index_not_a_scan_of_the_table(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, operation = self.big_world(client)
        ov = operation["variants"][0]["operation_variant_id"]
        plan = self.plan_of(
            "SELECT coalesce(sum(quantity), 0) FROM contributions WHERE operation_variant_id = %(v)s::uuid "
            "AND status = 'ACTIVE'", {"v": ov})
        self.assertIn("Index Only Scan", plan, plan)
        self.assertIn("ix_contributions_variant_status", plan)
        self.assertNotIn("Seq Scan", plan)

    def test_the_listings_answer_a_large_operation_without_seconds_per_page(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, operation = self.big_world(client)
        actor = self.user_id()
        from app.models import Membership  # noqa: F401  (the Owner is a member of the Factory)
        with self.Session() as session:
            first = queries.list_operation_contributions(
                session, actor_user_id=actor, factory_id=factory, operation_id=UUID(operation["id"]), limit=50)
            self.assertEqual(len(first.items), 50)
            self.assertIsNotNone(first.next_cursor)
            seen, elapsed = self.captured(lambda: queries.list_operation_contributions(
                session, actor_user_id=actor, factory_id=factory, operation_id=UUID(operation["id"]),
                limit=50, cursor=first.next_cursor))
            self.assertLess(elapsed, 3.0, f"a page of a large operation took {elapsed:.2f}s")
            seen, elapsed = self.captured(lambda: queries.available_operations(session, factory_id=factory))
            self.assertLess(elapsed, 3.0, f"the Operator listing took {elapsed:.2f}s")
            seen, elapsed = self.captured(lambda: queries.get_operation(
                session, actor_user_id=actor, factory_id=factory, operation_id=UUID(operation["id"])))
            self.assertLess(elapsed, 3.0, f"the operation summary took {elapsed:.2f}s")
            seen, elapsed = self.captured(lambda: queries.get_batch(
                session, actor_user_id=actor, factory_id=factory, batch_id=UUID(batch["id"])))
            self.assertLess(elapsed, 3.0, f"the order detail took {elapsed:.2f}s")

    def test_the_operator_history_index_serves_a_period_query_of_one_operator(self) -> None:
        with self.http_client() as client:
            auth, factory, batch, operation = self.big_world(client)
            with self.Session() as session:
                operator_id = session.scalar(text("SELECT id FROM operators LIMIT 1"))
        plan = self.plan_of(
            "SELECT id FROM contributions WHERE factory_id = %(f)s::uuid AND operator_id = %(o)s::uuid "
            "AND status = 'ACTIVE' AND registered_at >= now() - interval '2 minutes'",
            {"f": factory, "o": operator_id})
        self.assertIn("ix_contributions_active_operator_time", plan, plan)
