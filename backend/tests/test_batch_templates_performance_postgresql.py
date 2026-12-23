"""PL-12: the largest legal order and template, created in one request, answer in under two seconds.

Limits under test (approved by Felipe): 100 operations, 5,000 OperationVariant rows and 256 KB per order.
Not a benchmark: the assertion is the 2 s budget, and the measured times are printed so they can be reported.
Temporary schema of ``traza_test`` only.
"""

from __future__ import annotations

import sys
import time
from uuid import UUID

from sqlalchemy import func, select

from tests._production_harness import ProductionHarness

from app.models import Operation, OperationVariant
from app.services import batches as batch_service

BUDGET = 2.0
VARIANTS = 200
OPERATIONS = 25  # 25 x 200 = 5,000 rows


def variants(count=VARIANTS, ref=lambda i: f"v{i:03d}"):
    return [{"ref": ref(i), "name": f"Variante {i:03d}", "quantity": 1000, "attributes": {"color": "azul"}}
            for i in range(count)]


def general_form():
    """25 general operations: every one covers the 200 variants, the server picks the targets (5,000 rows)."""
    return {"reference_code": "REF-G", "product_name": "Jeans", "variants": variants(),
            "operations": [{"name": f"Operación {i:02d}", "description": "Paso general"} for i in range(OPERATIONS)]}


def specific_form():
    """25 operations that list the 200 variants one by one with a target each (5,000 rows, the largest request)."""
    return {"reference_code": "REF-E", "product_name": "Jeans", "variants": variants(),
            "operations": [{"name": f"Operación {i:02d}",
                            "variants": [{"variant_ref": f"v{j:03d}", "target_quantity": 1 + (i + j) % 1000}
                                         for j in range(VARIANTS)]} for i in range(OPERATIONS)]}


class LargestOrderTests(ProductionHarness):
    def timed(self, label, call):
        started = time.monotonic()
        response = call()
        elapsed = time.monotonic() - started
        print(f"\n[PL-12] {label}: {elapsed:.3f} s", file=sys.stderr)
        self.assertLess(elapsed, BUDGET, f"{label} took {elapsed:.2f}s (budget {BUDGET}s)")
        return response

    def assert_rows(self, factory, batch_id, operations=OPERATIONS, rows=OPERATIONS * VARIANTS):
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Operation)
                                            .where(Operation.batch_id == UUID(batch_id))), operations)
            self.assertEqual(session.scalar(select(func.count()).select_from(OperationVariant)
                                            .where(OperationVariant.batch_id == UUID(batch_id))), rows)

    def test_the_forms_fit_the_limits_they_are_meant_to_measure(self) -> None:
        for build in (general_form, specific_form):
            form = batch_service.FormInput(
                "R", "P", None,
                [batch_service.VariantInput(v["name"], v["quantity"], v["attributes"], None, v["ref"])
                 for v in build()["variants"]],
                [batch_service.OperationInput(
                    op["name"], op.get("description"),
                    None if "variants" not in op else
                    [batch_service.OperationVariantRef(v["variant_ref"], v["target_quantity"]) for v in op["variants"]])
                 for op in build()["operations"]])
            size = batch_service.form_size(form)
            print(f"\n[PL-12] {build.__name__}: {size} bytes ({size / 262_144:.0%} of 256 KB)", file=sys.stderr)
            self.assertLessEqual(size, batch_service.MAX_FORM_BYTES)
        # The specific case is the large one: it is what the 256 KB limit protects against.
        self.assertGreater(len(str(specific_form())), len(str(general_form())))

    def test_an_order_of_5000_rows_with_general_operations_is_created_in_under_two_seconds(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            response = self.timed("POST /batches, 25 general operations x 200 variants",
                                  lambda: client.post(f"/factories/{factory}/batches", json=general_form(),
                                                      headers=auth))
            self.assertEqual(response.status_code, 201, response.text[:500])
            self.assert_rows(factory, response.json()["id"])

    def test_an_order_of_5000_rows_with_specific_targets_is_created_in_under_two_seconds(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            response = self.timed("POST /batches, 25 specific operations x 200 variants",
                                  lambda: client.post(f"/factories/{factory}/batches", json=specific_form(),
                                                      headers=auth))
            self.assertEqual(response.status_code, 201, response.text[:500])
            self.assert_rows(factory, response.json()["id"])

    def test_the_largest_template_is_saved_read_and_confirmed_in_under_two_seconds_each(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            form = specific_form()
            saved = self.timed("POST /batch-templates, 25 specific operations x 200 variants",
                               lambda: client.post(f"/factories/{factory}/batch-templates", headers=auth,
                                                   json={"name": "Grande", "form": form}))
            self.assertEqual(saved.status_code, 201, saved.text[:500])
            template_id = saved.json()["id"]
            read = self.timed("GET /batch-templates/{id} (preload)",
                              lambda: client.get(f"/factories/{factory}/batch-templates/{template_id}", headers=auth))
            self.assertEqual(read.status_code, 200)
            body = {**read.json()["form"], "template_id": template_id}
            created = self.timed("POST /batches from the template",
                                 lambda: client.post(f"/factories/{factory}/batches", json=body, headers=auth))
            self.assertEqual(created.status_code, 201, created.text[:500])
            self.assert_rows(factory, created.json()["id"])
            edited = self.timed("PUT /batch-templates/{id}",
                                lambda: client.put(f"/factories/{factory}/batch-templates/{template_id}", headers=auth,
                                                   json={"name": "Grande", "form": form, "reason": "r",
                                                         "expected_revision": 1}))
            self.assertEqual(edited.status_code, 200, edited.text[:500])

    def test_the_lists_of_templates_do_not_read_the_configuration_of_each_one(self) -> None:
        with self.http_client() as client:
            auth, factory = self.owner_world(client)
            for index in range(8):
                saved = client.post(f"/factories/{factory}/batch-templates", headers=auth,
                                    json={"name": f"Grande {index}", "form": specific_form()})
                self.assertEqual(saved.status_code, 201, saved.text[:300])
            listed = self.timed("GET /batch-templates, 8 templates of about 240 KB each",
                                lambda: client.get(f"/factories/{factory}/batch-templates", headers=auth))
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(len(listed.json()["items"]), 8)
            # The summary never carries the configuration: the list stays small however large each template is.
            self.assertLess(len(listed.content), 20_000)
