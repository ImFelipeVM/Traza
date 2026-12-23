"""Production templates over HTTP and real PostgreSQL (temporary schemas of ``traza_test`` only).

PL-1 to PL-7 and PL-10 of the design: validation and its limits, the rules the database repeats, the
cycle template -> preload -> confirm, independence of the created order, atomicity, deletion, revision
protection and the audit of every administrative action. The optional customer is covered here too.
"""

from __future__ import annotations

import json
from unittest import mock
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from tests._production_harness import ProductionHarness
from tests.test_batch_forms import sized_form

from app.main import app
from app.models import (
    AuditLog, Batch, BatchTemplate, BatchVariant, Operation, OperationVariant,
)
from app.services import batch_templates as template_service
from app.services import batches as batch_service
from app.services import operations as operation_service

MANAGE = "operations.manage"


def variant(ref, name, quantity, attributes=None):
    return {"ref": ref, "name": name, "quantity": quantity, "attributes": attributes or {}}


def form(**changes):
    body = {
        "reference_code": "REF-1", "product_name": "Jeans", "customer_name": None,
        "variants": [variant("azul", "Azul", 60, {"color": "azul"}), variant("negro", "Negro", 40)],
        "operations": [
            {"name": "Corte", "description": "Corte de tela", "variants": None},
            {"name": "Costura", "description": None,
             "variants": [{"variant_ref": "azul", "target_quantity": 30}]},
        ],
    }
    body.update(changes)
    return body


class Base(ProductionHarness):
    def route(self, factory, tail):
        return f"/factories/{factory}/{tail}"

    def world(self, client, **kw):
        return self.owner_world(client, **kw)

    def make(self, client, auth, factory, name="Pantalón", **changes):
        response = client.post(self.route(factory, "batch-templates"),
                               json={"name": name, "form": form(**changes)}, headers=auth)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def replace(self, client, auth, factory, template, *, name=None, expected=None, reason="Ajuste", **changes):
        return client.put(
            self.route(factory, f"batch-templates/{template['id']}"), headers=auth,
            json={"name": name or template["name"], "form": form(**changes), "reason": reason,
                  "expected_revision": template["revision"] if expected is None else expected})

    def delete(self, client, auth, factory, template, *, expected=None, reason="Ya no se usa"):
        return client.post(
            self.route(factory, f"batch-templates/{template['id']}/delete"), headers=auth,
            json={"reason": reason, "expected_revision": template["revision"] if expected is None else expected})

    def confirm(self, client, auth, factory, template, **changes):
        """What a client does: take the preload, edit it as it likes and confirm."""
        loaded = client.get(self.route(factory, f"batch-templates/{template['id']}"), headers=auth)
        self.assertEqual(loaded.status_code, 200, loaded.text)
        body = {**loaded.json()["form"], "customer_name": "Cliente", "template_id": template["id"], **changes}
        return client.post(self.route(factory, "batches"), json=body, headers=auth)

    def audit(self, entity_id, action=None):
        with self.Session() as session:
            statement = select(AuditLog).where(AuditLog.entity_id == UUID(str(entity_id)))
            if action:
                statement = statement.where(AuditLog.action == action)
            return list(session.scalars(statement.order_by(AuditLog.created_at)))

    def rows(self, model, *where):
        with self.Session() as session:
            return session.scalar(select(func.count()).select_from(model).where(*where))

    def template_row(self, template_id):
        with self.Session() as session:
            row = session.get(BatchTemplate, UUID(str(template_id)))
            return None if row is None else (row.name, row.reference_code, row.default_configuration, row.revision)

    def counter(self):
        with self.Session() as session:
            return session.scalar(text("SELECT coalesce(max(last_value), 0) FROM batch_code_counters"))


class CustomerIsOptionalTests(Base):
    """The customer is optional in templates and in orders (migration 0011 drops the NOT NULL)."""

    def test_an_order_without_a_customer_is_created_and_stored_as_null(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            omitted = self.new_batch(client, auth, factory, customer_name=None)
            body = {"reference_code": "R", "product_name": "P", "variants": [{"name": "A", "quantity": 1}]}
            absent = client.post(self.route(factory, "batches"), json=body, headers=auth)
            listed = client.get(self.route(factory, "batches"), headers=auth)
        self.assertEqual(omitted.status_code, 201, omitted.text)
        self.assertEqual(absent.status_code, 201, absent.text)
        self.assertIsNone(omitted.json()["customer_name"])
        self.assertIsNone(absent.json()["customer_name"])
        self.assertEqual({item["customer_name"] for item in listed.json()["items"]}, {None})
        with self.Session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Batch)
                                            .where(Batch.customer_name.is_(None))), 2)
        audit = self.audit(omitted.json()["id"], "batch.created")[0]
        self.assertIsNone(audit.new_values["customer_name"])

    def test_a_blank_customer_is_a_422_and_the_database_refuses_it_too(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            for blank in ("", "   "):
                response = self.new_batch(client, auth, factory, customer_name=blank)
                self.assertEqual(response.status_code, 422, response.text)
            self.new_batch(client, auth, factory)
        self.assertEqual(self.rows(Batch), 1)
        with self.assert_db_error("23514", constraint="ck_batches_customer_name"):
            with self.engine.begin() as connection:
                connection.execute(text("UPDATE batches SET customer_name = '  '"))

    def test_editing_an_order_can_set_keep_and_clear_the_customer(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            batch = self.new_batch(client, auth, factory).json()
            url = self.route(factory, f"batches/{batch['id']}")
            kept = client.patch(url, json={"reason": "r", "product_name": "Otro"}, headers=auth)
            cleared = client.patch(url, json={"reason": "r", "customer_name": None}, headers=auth)
            set_again = client.patch(url, json={"reason": "r", "customer_name": "Nueva"}, headers=auth)
            nothing = client.patch(url, json={"reason": "r"}, headers=auth)
            clear_again = client.patch(url, json={"reason": "r", "customer_name": None}, headers=auth)
        self.assertEqual(kept.json()["customer_name"], "Cliente")
        self.assertIsNone(cleared.json()["customer_name"])
        self.assertEqual(set_again.json()["customer_name"], "Nueva")
        self.assertEqual(nothing.status_code, 422, nothing.text)
        self.assertIsNone(clear_again.json()["customer_name"])
        updated = self.audit(batch["id"], "batch.updated")
        self.assertEqual([(a.old_values["customer_name"], a.new_values["customer_name"]) for a in updated],
                         [("Cliente", "Cliente"), ("Cliente", None), (None, "Nueva"), ("Nueva", None)])

    def test_a_template_may_have_no_customer_and_its_preload_carries_null(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            with_customer = self.make(client, auth, factory, name="Con cliente", customer_name="Ana")
        self.assertIsNone(template["form"]["customer_name"])
        self.assertEqual(with_customer["form"]["customer_name"], "Ana")


class TemplateCrudTests(Base):
    def test_a_template_is_created_read_listed_and_returns_the_shape_of_the_order_body(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            created = self.make(client, auth, factory)
            fetched = client.get(self.route(factory, f"batch-templates/{created['id']}"), headers=auth)
            listed = client.get(self.route(factory, "batch-templates"), headers=auth)
        self.assertEqual(created["revision"], 1)
        self.assertEqual(fetched.json(), created)
        self.assertEqual(set(created), {"id", "name", "revision", "created_at", "form"})
        self.assertEqual(set(created["form"]),
                         {"reference_code", "product_name", "customer_name", "variants", "operations"})
        self.assertEqual(created["form"], form())
        self.assertEqual(listed.json()["items"], [{
            "id": created["id"], "name": "Pantalón", "reference_code": "REF-1", "product_name": "Jeans",
            "variant_count": 2, "operation_count": 2, "revision": 1, "created_at": created["created_at"]}])
        self.assertIsNone(listed.json()["next_cursor"])

    def test_the_list_is_paged_by_cursor_newest_first(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            names = [self.make(client, auth, factory, name=f"Plantilla {i}")["name"] for i in range(5)]
            first = client.get(self.route(factory, "batch-templates?limit=2"), headers=auth).json()
            second = client.get(self.route(factory, f"batch-templates?limit=2&cursor={first['next_cursor']}"),
                                headers=auth).json()
            last = client.get(self.route(factory, f"batch-templates?limit=2&cursor={second['next_cursor']}"),
                              headers=auth).json()
            bad = client.get(self.route(factory, "batch-templates?cursor=basura"), headers=auth)
        seen = [item["name"] for page in (first, second, last) for item in page["items"]]
        self.assertEqual(seen, list(reversed(names)))
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(bad.status_code, 422)

    def test_a_template_without_operations_is_valid(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory, operations=[])
        self.assertEqual(template["form"]["operations"], [])

    def test_names_are_unique_per_factory_ignoring_case_and_free_in_another_factory(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            other_auth, other = self.world(client, email="otra@example.com", key="key-2")
            self.make(client, auth, factory, name="Pantalón")
            same = client.post(self.route(factory, "batch-templates"),
                               json={"name": "  PANTALÓN ", "form": form()}, headers=auth)
            elsewhere = client.post(self.route(other, "batch-templates"),
                                    json={"name": "Pantalón", "form": form()}, headers=other_auth)
        self.assertEqual(same.status_code, 409, same.text)
        self.assertEqual(elsewhere.status_code, 201, elsewhere.text)
        self.assertEqual(self.rows(BatchTemplate), 2)

    def test_two_creations_of_one_name_never_end_in_a_500(self) -> None:
        """If the check of the service is passed by both, the unique index still answers 409."""
        with self.http_client() as client:
            auth, factory = self.world(client)
            self.make(client, auth, factory, name="Pantalón")
            with mock.patch.object(template_service, "_taken", return_value=False):
                raced = client.post(self.route(factory, "batch-templates"),
                                    json={"name": "pantalón", "form": form()}, headers=auth)
        self.assertEqual(raced.status_code, 409, raced.text)
        self.assertEqual(self.rows(BatchTemplate), 1)

    def test_replacing_changes_everything_and_raises_the_revision(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            changed = self.replace(client, auth, factory, template, name="Nuevo nombre",
                                   reference_code="REF-2", product_name="Camisa", customer_name="Ana",
                                   variants=[variant("u", "Única", 10)], operations=[])
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["revision"], 2)
        self.assertEqual(changed.json()["name"], "Nuevo nombre")
        self.assertEqual(changed.json()["form"]["variants"], [variant("u", "Única", 10)])
        self.assertEqual(changed.json()["form"]["operations"], [])
        self.assertEqual(self.template_row(template["id"])[0:2], ("Nuevo nombre", "REF-2"))

    def test_a_stale_revision_is_a_409_that_names_the_current_one_and_changes_nothing(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            first = self.replace(client, auth, factory, template, product_name="Primera")
            stale = self.replace(client, auth, factory, template, product_name="Segunda")
            stale_delete = self.delete(client, auth, factory, template)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"]["current_revision"], 2)
        self.assertEqual(stale_delete.status_code, 409, stale_delete.text)
        self.assertEqual(stale_delete.json()["detail"]["current_revision"], 2)
        self.assertEqual(self.template_row(template["id"])[2]["product_name"], "Primera")
        self.assertEqual(self.template_row(template["id"])[3], 2)

    def test_renaming_to_another_template_name_is_a_409_and_keeping_the_own_name_is_fine(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            self.make(client, auth, factory, name="Uno")
            two = self.make(client, auth, factory, name="Dos")
            clash = self.replace(client, auth, factory, two, name="uno")
            own = self.replace(client, auth, factory, two, name="DOS")
        self.assertEqual(clash.status_code, 409, clash.text)
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(own.json()["name"], "DOS")

    def test_editing_a_template_requires_a_reason_and_a_valid_revision(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            url = self.route(factory, f"batch-templates/{template['id']}")
            no_reason = client.put(url, json={"name": "N", "form": form(), "expected_revision": 1}, headers=auth)
            blank = client.put(url, json={"name": "N", "form": form(), "expected_revision": 1, "reason": " "},
                               headers=auth)
            no_revision = client.put(url, json={"name": "N", "form": form(), "reason": "r"}, headers=auth)
            zero = client.put(url, json={"name": "N", "form": form(), "reason": "r", "expected_revision": 0},
                              headers=auth)
            textual = client.put(url, json={"name": "N", "form": form(), "reason": "r", "expected_revision": "1"},
                                 headers=auth)
            no_reason_delete = client.post(url + "/delete", json={"expected_revision": 1}, headers=auth)
        for response in (no_reason, blank, no_revision, zero, textual, no_reason_delete):
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.template_row(template["id"])[3], 1)

    def test_the_id_of_a_template_of_another_factory_is_not_found_in_this_one(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            other_auth, other = self.world(client, email="otra@example.com", key="key-2")
            theirs = self.make(client, other_auth, other)
            missing = {"id": str(uuid4()), "name": "x", "revision": 1}
            answers = []
            for target in (theirs, missing):
                answers.append([
                    client.get(self.route(factory, f"batch-templates/{target['id']}"), headers=auth),
                    self.replace(client, auth, factory, target),
                    self.delete(client, auth, factory, target)])
        for foreign, absent in zip(*answers):
            self.assertEqual(foreign.status_code, 404, foreign.text)
            self.assertEqual(foreign.json(), absent.json())
        self.assertEqual(self.template_row(theirs["id"])[3], 1)


class TemplateValidationTests(Base):
    """PL-1: what is refused answers 422, stores nothing and does not echo the input."""

    def refused(self, changes, *, secret=None):
        with self.http_client() as client:
            auth, factory = self.world(client)
            response = client.post(self.route(factory, "batch-templates"),
                                   json={"name": "Plantilla", "form": form(**changes)}, headers=auth)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.rows(BatchTemplate), 0)
        self.assertEqual(self.rows(AuditLog, AuditLog.action == "batch_template.created"), 0)
        if secret:
            self.assertNotIn(secret, response.text)

    def test_every_invalid_form_is_a_422_and_nothing_is_stored(self) -> None:
        a, n = variant("azul", "Azul", 60), variant("negro", "Negro", 40)
        cases = {
            "duplicate ref": {"variants": [a, {**n, "ref": "azul"}]},
            "missing ref": {"variants": [{"name": "Azul", "quantity": 5}]},
            "bad ref": {"variants": [variant("a b", "Azul", 5)]},
            "unknown ref in an operation": {"operations": [
                {"name": "X", "variants": [{"variant_ref": "zzz", "target_quantity": 1}]}]},
            "repeated ref in an operation": {"operations": [
                {"name": "X", "variants": [{"variant_ref": "azul", "target_quantity": 1}] * 2}]},
            "target above the quantity": {"operations": [
                {"name": "X", "variants": [{"variant_ref": "azul", "target_quantity": 61}]}]},
            "target zero": {"operations": [
                {"name": "X", "variants": [{"variant_ref": "azul", "target_quantity": 0}]}]},
            "more than 100 operations": {"operations": [{"name": f"O{i}"} for i in range(101)]},
            "more than 5000 rows": {"variants": [variant(f"v{i}", f"V{i}", 1) for i in range(200)],
                                    "operations": [{"name": f"O{i}"} for i in range(26)]},
            "unknown key": {"total_quantity": 100},
            "NUL byte": {"product_name": "Jeans\x00"},
            "no variants": {"variants": []},
            "blank customer": {"customer_name": "  "},
        }
        for label, changes in cases.items():
            with self.subTest(label):
                self.refused(changes)

    def test_the_422_does_not_repeat_the_input(self) -> None:
        self.refused({"operations": [{"name": "X", "variants": [{"variant_ref": "secret-ref", "target_quantity": 1}]}]},
                     secret="secret-ref")

    def test_a_form_of_exactly_256_kb_is_stored_and_read_back_one_byte_more_is_refused(self) -> None:
        exact = sized_form(262_144)
        with self.http_client() as client:
            auth, factory = self.world(client)
            created = client.post(self.route(factory, "batch-templates"),
                                  json={"name": "Máxima", "form": exact}, headers=auth)
            over = client.post(self.route(factory, "batch-templates"),
                               json={"name": "Excedida", "form": sized_form(262_145)}, headers=auth)
            fetched = client.get(self.route(factory, f"batch-templates/{created.json()['id']}"), headers=auth)
            as_order = client.post(self.route(factory, "batches"), json=exact, headers=auth)
            as_order_over = client.post(self.route(factory, "batches"), json=sized_form(262_145), headers=auth)
        self.assertEqual(created.status_code, 201, created.text[:300])
        self.assertEqual(over.status_code, 422)
        self.assertEqual(fetched.json()["form"]["variants"], created.json()["form"]["variants"])
        compact = json.dumps(fetched.json()["form"], ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(len(compact.encode("utf-8")), 262_144)
        # The same form is the body of an order, with the same limit.
        self.assertEqual(as_order.status_code, 201, as_order.text[:300])
        self.assertEqual(as_order_over.status_code, 422)
        with self.Session() as session:
            stored = session.scalar(text("SELECT octet_length(default_configuration::text) FROM batch_templates"))
        self.assertGreater(stored, 262_144 - 10_000)
        self.assertLessEqual(stored, 393_216)


class TemplateRulesInTheDatabaseTests(Base):
    """What section 6 of the design puts in PostgreSQL is refused there too, by direct SQL."""

    def insert(self, factory, *, name="T", reference="R", configuration=None, revision=1):
        configuration = configuration if configuration is not None else {
            "schema_version": 1, "product_name": "P", "customer_name": None, "variants": [], "operations": []}
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO batch_templates (id, factory_id, name, reference_code, default_configuration, revision) "
                "VALUES (:i, :f, :n, :r, CAST(:c AS jsonb), :v)"),
                {"i": uuid4(), "f": UUID(factory), "n": name, "r": reference, "c": json.dumps(configuration),
                 "v": revision})

    def test_the_configuration_must_be_an_object_with_a_positive_whole_schema_version(self) -> None:
        with self.http_client() as client:
            _auth, factory = self.world(client)
        bad = {
            "array": [], "text": "x", "number": 3, "empty object": {}, "no version": {"product_name": "P"},
            "version as text": {"schema_version": "1"}, "version zero": {"schema_version": 0},
            "version negative": {"schema_version": -1}, "version fractional": {"schema_version": 1.5},
            "version null": {"schema_version": None}, "version too long": {"schema_version": 10 ** 12},
        }
        for label, configuration in bad.items():
            with self.subTest(label):
                with self.assert_db_error("23514", constraint="ck_batch_templates_configuration"):
                    self.insert(factory, name=f"T {label}", configuration=configuration)
        self.insert(factory, name="Valid", configuration={"schema_version": 7})
        self.assertEqual(self.rows(BatchTemplate), 1)

    def test_the_stored_configuration_is_limited_to_384_kb(self) -> None:
        with self.http_client() as client:
            _auth, factory = self.world(client)
        with self.assert_db_error("23514", constraint="ck_batch_templates_size"):
            self.insert(factory, configuration={"schema_version": 1, "padding": "x" * 393_300})
        self.insert(factory, configuration={"schema_version": 1, "padding": "x" * 393_000})

    def test_names_and_references_are_not_blank_and_the_revision_is_at_least_one(self) -> None:
        with self.http_client() as client:
            _auth, factory = self.world(client)
        with self.assert_db_error("23514", constraint="ck_batch_templates_name"):
            self.insert(factory, name="   ")
        with self.assert_db_error("23514", constraint="ck_batch_templates_reference"):
            self.insert(factory, reference="")
        with self.assert_db_error("23514", constraint="ck_batch_templates_revision"):
            self.insert(factory, revision=0)

    def test_a_name_is_unique_per_factory_ignoring_case(self) -> None:
        with self.http_client() as client:
            _auth, factory = self.world(client)
            _other_auth, other = self.world(client, email="otra@example.com", key="key-2")
        self.insert(factory, name="Pantalón")
        with self.assert_db_error("23505", constraint="uq_batch_templates_factory_name"):
            self.insert(factory, name="PANTALÓN")
        self.insert(other, name="Pantalón")

    def test_a_template_keeps_its_identity_and_factory(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            _other_auth, other = self.world(client, email="otra@example.com", key="key-2")
            template = self.make(client, auth, factory)
        with self.assert_db_error("55000", message="keeps its identity and Factory"):
            with self.engine.begin() as connection:
                connection.execute(text("UPDATE batch_templates SET factory_id = :f"), {"f": UUID(other)})
        with self.assert_db_error("55000", message="keeps its identity and Factory"):
            with self.engine.begin() as connection:
                connection.execute(text("UPDATE batch_templates SET id = :i"), {"i": uuid4()})
        self.assertEqual(self.template_row(template["id"])[3], 1)


class ConfirmationTests(Base):
    """PL-3 to PL-6: selecting a template, editing the preload and confirming creates an independent order."""

    def test_the_full_cycle_creates_an_order_with_the_same_variants_operations_and_targets(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            created = self.confirm(client, auth, factory, template)
            self.assertEqual(created.status_code, 201, created.text)
            batch = created.json()
            operations = {"items": client.get(self.route(factory, f"batches/{batch['id']}/operations"),
                                              headers=auth).json()}
        self.assertEqual((batch["batch_code"], batch["template_id"], batch["customer_name"]),
                         ("LOT-000001", template["id"], "Cliente"))
        self.assertEqual((batch["reference_code"], batch["product_name"], batch["total_quantity"]),
                         ("REF-1", "Jeans", 100))
        self.assertEqual([(v["name"], v["quantity"], v["attributes"]) for v in batch["variants"]],
                         [("Azul", 60, {"color": "azul"}), ("Negro", 40, {})])
        by_name = {op["name"]: op for op in operations["items"]}
        self.assertEqual(set(by_name), {"Corte", "Costura"})
        general = {v["variant_name"]: v["target_quantity"] for v in by_name["Corte"]["variants"]}
        specific = {v["variant_name"]: v["target_quantity"] for v in by_name["Costura"]["variants"]}
        self.assertEqual(general, {"Azul": 60, "Negro": 40})
        self.assertEqual(specific, {"Azul": 30})
        self.assertEqual(by_name["Corte"]["description"], "Corte de tela")
        self.assertEqual({op["status"] for op in operations["items"]}, {"OPEN"})
        with self.Session() as session:
            # The refs are the form's local keys: they are not stored in any production table.
            columns = {row[0] for row in session.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_name IN "
                "('batch_variants', 'operations', 'operation_variants', 'batches') AND table_schema = current_schema()"))}
            self.assertNotIn("ref", columns)
            self.assertNotIn("variant_ref", columns)

    def test_the_audit_of_the_creation_names_the_template_and_every_operation(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            batch = self.confirm(client, auth, factory, template).json()
        created = self.audit(batch["id"], "batch.created")
        self.assertEqual(len(created), 1)
        self.assertEqual((created[0].new_values["template_id"], created[0].new_values["operations"],
                          created[0].new_values["total_quantity"]), (template["id"], 2, 100))
        with self.Session() as session:
            entries = list(session.scalars(select(AuditLog).where(AuditLog.action == "operation.created")))
            self.assertEqual(len(entries), 2)
            self.assertEqual({e.new_values["batch_id"] for e in entries}, {batch["id"]})
            self.assertEqual({e.actor_user_id for e in entries}, {self.user_id()})
            sizes = sorted(len(e.new_values["variants"]) for e in entries)
            self.assertEqual(sizes, [1, 2])

    def test_an_order_without_a_template_may_carry_operations_too_and_old_clients_still_work(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            old = self.new_batch(client, auth, factory)
            with_ops = client.post(self.route(factory, "batches"), headers=auth, json={
                "reference_code": "R", "product_name": "P", "variants": [{"name": "A", "quantity": 4}],
                "operations": [{"name": "Corte"}]})
        self.assertEqual(old.status_code, 201, old.text)
        self.assertEqual(with_ops.status_code, 201, with_ops.text)
        self.assertEqual(self.rows(Operation), 1)
        self.assertEqual(self.rows(OperationVariant), 1)

    def test_what_the_user_edits_is_what_is_created_and_the_template_is_left_exactly_as_it_was(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            before = self.template_row(template["id"])
            edited = self.confirm(
                client, auth, factory, template, product_name="Camisa", reference_code="OTRA",
                variants=[variant("u", "Única", 7), variant("v", "Doble", 3)],
                operations=[{"name": "Solo esta", "variants": [{"variant_ref": "v", "target_quantity": 2}]}])
            unrelated = client.post(self.route(factory, "batches"), headers=auth, json={
                "reference_code": "Z", "product_name": "Otro", "template_id": template["id"],
                "variants": [{"name": "X", "quantity": 1}]})
            detail = client.get(self.route(factory, f"batch-templates/{template['id']}"), headers=auth).json()
        after = self.template_row(template["id"])
        self.assertEqual(edited.status_code, 201, edited.text)
        self.assertEqual(unrelated.status_code, 201, unrelated.text)
        self.assertEqual(before, after)
        self.assertEqual(detail, template)
        batch = edited.json()
        self.assertEqual((batch["product_name"], batch["reference_code"], batch["total_quantity"]),
                         ("Camisa", "OTRA", 10))
        self.assertEqual({v["name"] for v in batch["variants"]}, {"Única", "Doble"})
        self.assertEqual({op["name"] for op in batch["operations"]}, {"Solo esta"})

    def test_editing_or_trying_to_delete_the_template_never_changes_a_created_order(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            batch = self.confirm(client, auth, factory, template).json()
            snapshot = client.get(self.route(factory, f"batches/{batch['id']}"), headers=auth).json()
            changed = self.replace(client, auth, factory, template, product_name="Cambiada",
                                   variants=[variant("z", "Zeta", 1)], operations=[])
            refused = self.delete(client, auth, factory, changed.json())
            after = client.get(self.route(factory, f"batches/{batch['id']}"), headers=auth).json()
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(snapshot, after)

    def test_the_server_does_not_read_the_template_to_create_the_order(self) -> None:
        """Creating from a template only locks its id: no statement reads its stored configuration."""
        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            from sqlalchemy import event
            body = {**client.get(self.route(factory, f"batch-templates/{template['id']}"), headers=auth).json()["form"],
                    "template_id": template["id"], "product_name": "Otro"}
            event.listen(self.engine, "before_cursor_execute", record)
            try:
                response = client.post(self.route(factory, "batches"), json=body, headers=auth)
            finally:
                event.remove(self.engine, "before_cursor_execute", record)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["product_name"], "Otro")
        touching = [s for s in statements if "batch_templates" in s and s.lstrip().upper().startswith("SELECT")]
        # The preload (a GET) happened before the recording; during the creation only the lock is asked.
        self.assertEqual(len(touching), 1, touching)
        self.assertIn("FOR KEY SHARE", touching[0])
        self.assertFalse([s for s in statements if "default_configuration" in s])

    def test_a_foreign_or_missing_template_is_a_404_and_creates_nothing_nor_uses_a_number(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            other_auth, other = self.world(client, email="otra@example.com", key="key-2")
            theirs = self.make(client, other_auth, other)
            foreign = client.post(self.route(factory, "batches"), headers=auth, json={
                **form(), "customer_name": "C", "template_id": theirs["id"]})
            missing = client.post(self.route(factory, "batches"), headers=auth, json={
                **form(), "customer_name": "C", "template_id": str(uuid4())})
            ok = self.new_batch(client, auth, factory)
        self.assertEqual((foreign.status_code, missing.status_code), (404, 404))
        self.assertEqual(foreign.json(), missing.json())
        self.assertEqual(ok.json()["batch_code"], "LOT-000001")
        self.assertEqual(self.rows(Batch, Batch.factory_id == UUID(factory)), 1)
        self.assertEqual(self.rows(Operation), 0)

    def test_a_failure_in_the_middle_leaves_no_order_no_variants_no_operations_no_audit_and_no_number(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            calls = []
            real = operation_service.insert_operation

            def second_one_fails(*args, **kwargs):
                calls.append(1)
                if len(calls) == 2:
                    raise RuntimeError("boom")
                return real(*args, **kwargs)

            with mock.patch.object(operation_service, "insert_operation", side_effect=second_one_fails):
                refused = self.confirm(client, auth, factory, template)
            ok = self.confirm(client, auth, factory, template)
        self.assertEqual(refused.status_code, 500)
        self.assertEqual(len(calls), 2)
        self.assertEqual(ok.status_code, 201, ok.text)
        self.assertEqual(ok.json()["batch_code"], "LOT-000001")
        self.assertEqual(self.rows(Batch), 1)
        self.assertEqual(self.rows(Operation), 2)
        self.assertEqual(self.rows(AuditLog, AuditLog.action == "batch.created"), 1)
        self.assertEqual(self.rows(AuditLog, AuditLog.action == "operation.created"), 2)
        self.assertEqual(self.counter(), 1)

    def test_a_form_the_service_refuses_touches_no_row_and_no_counter(self) -> None:
        """Even when the request layer is bypassed, everything is checked in memory first."""
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
        bad = [operation_service.OperationInput("X", None, [operation_service.OperationVariantRef("a", 99)])]
        with self.Session() as session:
            with self.assertRaises(ValueError):
                batch_service.create_batch(
                    session, actor_user_id=self.user_id(), factory_id=UUID(factory), reference_code="R",
                    product_name="P", customer_name=None, template_id=UUID(template["id"]),
                    variants=[batch_service.VariantInput("A", 10, {}, None, "a")], operations=bad)
            session.rollback()
        self.assertEqual((self.rows(Batch), self.counter()), (0, 0))

    def test_a_template_does_not_bypass_the_rules_of_creation(self) -> None:
        """Selecting a template needs the same permission, the same active Factory and the same limits."""
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            plain = self.member(client, factory, "plain@example.com")
            denied = client.post(self.route(factory, "batches"), headers=plain,
                                 json={**form(), "template_id": template["id"]})
            client.post(self.route(factory, "deactivate"), json={"reason": "Cierre"}, headers=auth)
            inactive = self.confirm(client, auth, factory, template)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(inactive.status_code, 409, inactive.text)
        self.assertEqual(self.rows(Batch), 0)

    def test_targets_above_the_variant_are_refused_by_the_database_as_before(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            batch = self.confirm(client, auth, factory, template).json()
        with self.Session() as session:
            costura = session.scalar(select(Operation.id).where(Operation.name == "Costura"))
            azul = session.scalar(select(BatchVariant.id).where(BatchVariant.name == "Azul"))
        with self.assert_db_error("23514", constraint="ck_operation_variants_target_within_variant"):
            with self.engine.begin() as connection:
                connection.execute(text(
                    "UPDATE operation_variants SET target_quantity = 61 WHERE operation_id = :o AND batch_variant_id = :v"),
                    {"o": costura, "v": azul})
        self.assertEqual(batch["total_quantity"], 100)

    def test_no_route_creates_an_order_from_a_template_without_a_submitted_form(self) -> None:
        """The preload is a read: the only routes that mention templates are the five of the template
        resource, none of them inserts an order, and the only route that inserts one is POST /batches."""
        paths = app.openapi()["paths"]
        template_routes = {(method.upper(), path) for path, item in paths.items()
                           for method in item if "batch-templates" in path}
        base = "/factories/{factory_id}/batch-templates"
        self.assertEqual(template_routes, {
            ("POST", base), ("GET", base), ("GET", base + "/{template_id}"),
            ("PUT", base + "/{template_id}"), ("POST", base + "/{template_id}/delete")})
        creators = {(m.upper(), p) for p, item in paths.items() for m in item
                    if m in ("post", "put") and p.rstrip("/").endswith(("batches", "create", "from-template"))}
        self.assertEqual(creators, {("POST", "/factories/{factory_id}/batches")})
        self.assertFalse([p for p in paths if "from-template" in p or "use" in p.rsplit("/", 1)[-1]])
        # Reading a template (the preload) writes nothing.
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            before = (self.rows(Batch), self.rows(AuditLog), self.counter(), self.template_row(template["id"]))
            for _ in range(3):
                client.get(self.route(factory, f"batch-templates/{template['id']}"), headers=auth)
                client.get(self.route(factory, "batch-templates"), headers=auth)
            after = (self.rows(Batch), self.rows(AuditLog), self.counter(), self.template_row(template["id"]))
        self.assertEqual(before, after)


class DeletionTests(Base):
    def test_an_unused_template_is_deleted_with_its_audit_and_no_order_is_touched(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            keep = self.make(client, auth, factory, name="Se queda")
            gone = self.make(client, auth, factory, name="Se va")
            batch = self.new_batch(client, auth, factory).json()
            deleted = self.delete(client, auth, factory, gone, reason="Duplicada")
            missing = client.get(self.route(factory, f"batch-templates/{gone['id']}"), headers=auth)
            again = self.delete(client, auth, factory, gone)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {"id": gone["id"], "deleted": True})
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(again.status_code, 404)
        self.assertIsNone(self.template_row(gone["id"]))
        self.assertIsNotNone(self.template_row(keep["id"]))
        self.assertEqual(self.rows(Batch, Batch.id == UUID(batch["id"])), 1)
        entry, = self.audit(gone["id"], "batch_template.deleted")
        self.assertEqual((entry.reason, entry.actor_user_id, entry.entity_type), ("Duplicada", self.user_id(), "BatchTemplate"))
        self.assertEqual(entry.old_values["name"], "Se va")
        self.assertEqual(entry.old_values["revision"], 1)
        self.assertEqual(entry.old_values["form"], form())
        self.assertIsNone(entry.new_values)

    def test_a_template_that_created_an_order_cannot_be_deleted_even_if_the_order_is_cancelled(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            batch = self.confirm(client, auth, factory, template).json()
            client.post(self.route(factory, f"batches/{batch['id']}/cancel"), json={"reason": "r"}, headers=auth)
            refused = self.delete(client, auth, factory, template)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(self.template_row(template["id"])[3], 1)
        self.assertEqual(self.audit(template["id"], "batch_template.deleted"), [])

    def test_a_direct_delete_of_a_used_template_is_refused_by_the_foreign_keys(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            self.confirm(client, auth, factory, template)
        with self.assertRaises(DBAPIError) as caught:
            with self.engine.begin() as connection:
                connection.execute(text("DELETE FROM batch_templates WHERE id = :i"), {"i": UUID(template["id"])})
        self.assertIn(caught.exception.orig.sqlstate, {"23001", "23503"})  # ON DELETE RESTRICT
        self.assertIn(caught.exception.orig.diag.constraint_name,
                      {"fk_batches_template_factory", "batches_template_id_fkey"})
        self.assertIsNotNone(self.template_row(template["id"]))

    def test_the_foreign_key_loss_of_a_race_is_a_409_not_a_500(self) -> None:
        """If the count is passed with a stale view, the database still refuses and the route answers 409."""
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            self.confirm(client, auth, factory, template)
            with mock.patch.object(template_service, "_orders_using", return_value=0):
                response = self.delete(client, auth, factory, template)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIsNotNone(self.template_row(template["id"]))
        self.assertEqual(self.audit(template["id"], "batch_template.deleted"), [])


class AuditTests(Base):
    """PL-10: one entry per administrative action, with actor, Factory, old and new values and the reason."""

    def test_create_replace_and_delete_leave_one_entry_each_and_reads_leave_none(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            client.get(self.route(factory, f"batch-templates/{template['id']}"), headers=auth)
            client.get(self.route(factory, "batch-templates"), headers=auth)
            replaced = self.replace(client, auth, factory, template, product_name="Nueva", reason="Cambio de producto")
            self.delete(client, auth, factory, replaced.json(), reason="Retirada")
        entries = self.audit(template["id"])
        self.assertEqual([e.action for e in entries],
                         ["batch_template.created", "batch_template.updated", "batch_template.deleted"])
        created, updated, deleted = entries
        owner = self.user_id()
        for entry in entries:
            self.assertEqual((entry.actor_user_id, str(entry.factory_id), entry.entity_type),
                             (owner, factory, "BatchTemplate"))
        self.assertIsNone(created.old_values)
        self.assertEqual(created.new_values["form"], form())
        self.assertEqual((created.new_values["name"], created.new_values["revision"]), ("Pantalón", 1))
        self.assertEqual(updated.old_values["form"]["product_name"], "Jeans")
        self.assertEqual(updated.new_values["form"]["product_name"], "Nueva")
        self.assertEqual((updated.old_values["revision"], updated.new_values["revision"]), (1, 2))
        self.assertEqual(updated.reason, "Cambio de producto")
        self.assertEqual((deleted.old_values["revision"], deleted.reason), (2, "Retirada"))
        self.assertIsNone(deleted.new_values)

    def test_a_refused_write_leaves_no_audit_entry(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            template = self.make(client, auth, factory)
            self.replace(client, auth, factory, template, expected=9)
            self.delete(client, auth, factory, template, expected=9)
            client.post(self.route(factory, "batch-templates"), json={"name": "Pantalón", "form": form()}, headers=auth)
        self.assertEqual(len(self.audit(template["id"])), 1)
        self.assertEqual(self.rows(AuditLog, AuditLog.action.like("batch_template.%")), 1)


class LimitsPerOrderTests(Base):
    """100 operations and 5000 OperationVariant rows per order, in every flow that adds them."""

    def world_with_batch(self, client, variants=1):
        auth, factory = self.world(client)
        batch = self.new_batch(client, auth, factory, variants=[
            {"name": f"V{i:03d}", "quantity": 50} for i in range(variants)]).json()
        return auth, factory, batch

    def test_the_101st_operation_is_a_409_through_the_api_and_a_23514_by_direct_sql(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            created = client.post(self.route(factory, "batches"), headers=auth, json={
                "reference_code": "R", "product_name": "P", "variants": [{"name": "A", "quantity": 5}],
                "operations": [{"name": f"O{i}"} for i in range(100)]})
            self.assertEqual(created.status_code, 201, created.text[:300])
            batch_id = created.json()["id"]
            refused = client.post(self.route(factory, f"batches/{batch_id}/operations"),
                                  json={"name": "Una más"}, headers=auth)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("at most 100 operations", refused.json()["detail"])
        self.assertEqual(self.rows(Operation), 100)
        with self.assert_db_error("23514", message="at most 100 operations"):
            with self.engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO operations (id, factory_id, batch_id, name, status) "
                    "SELECT gen_random_uuid(), factory_id, id, 'Directa', 'OPEN' FROM batches"))
        self.assertEqual(self.rows(Operation), 100)

    def test_the_5001st_operation_variant_row_is_refused_by_every_flow_and_by_the_database(self) -> None:
        variants = [variant(f"v{i}", f"V{i:03d}", 5) for i in range(200)]
        operations = [{"name": f"G{i}"} for i in range(24)]  # 24 x 200 = 4800 rows
        operations.append({"name": "Casi", "variants": [{"variant_ref": f"v{i}", "target_quantity": 1}
                                                       for i in range(199)]})
        operations.append({"name": "Una", "variants": [{"variant_ref": "v0", "target_quantity": 1}]})
        with self.http_client() as client:
            auth, factory = self.world(client)
            created = client.post(self.route(factory, "batches"), headers=auth, json={
                "reference_code": "R", "product_name": "P", "variants": variants, "operations": operations})
            self.assertEqual(created.status_code, 201, created.text[:300])
            batch = created.json()
            self.assertEqual(self.rows(OperationVariant), 5000)
            one = next(op for op in batch["operations"] if op["name"] == "Una")
            spare = next(v["id"] for v in batch["variants"] if v["name"] == "V001")
            add = client.post(self.route(factory, f"operations/{one['id']}/variants"), headers=auth,
                              json={"batch_variant_id": spare, "target_quantity": 1})
            new_operation = client.post(self.route(factory, f"batches/{batch['id']}/operations"),
                                        json={"name": "Otra", "variants": [{"batch_variant_id": spare,
                                                                             "target_quantity": 1}]}, headers=auth)
            over_form = client.post(self.route(factory, "batches"), headers=auth, json={
                "reference_code": "R", "product_name": "P", "variants": variants,
                "operations": [{"name": f"G{i}"} for i in range(26)]})
        self.assertEqual(add.status_code, 409, add.text)
        self.assertIn("at most 5000", add.json()["detail"])
        self.assertEqual(new_operation.status_code, 409, new_operation.text)
        self.assertEqual(over_form.status_code, 422)
        self.assertEqual(self.rows(OperationVariant), 5000)
        self.assertEqual(self.rows(Operation), 26)  # the refused creation left no operation behind
        with self.assert_db_error("23514", message="at most 5000 operation variants"):
            with self.engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO operation_variants (id, factory_id, batch_id, operation_id, batch_variant_id, "
                    "target_quantity) SELECT gen_random_uuid(), o.factory_id, o.batch_id, o.id, bv.id, 1 "
                    "FROM operations o JOIN batch_variants bv ON bv.batch_id = o.batch_id "
                    "WHERE o.name = 'Una' AND bv.name = 'V001'"))
        self.assertEqual(self.rows(OperationVariant), 5000)

    def test_the_limits_are_per_order_not_per_factory(self) -> None:
        with self.http_client() as client:
            auth, factory = self.world(client)
            body = {"reference_code": "R", "product_name": "P", "variants": [{"name": "A", "quantity": 5}],
                    "operations": [{"name": f"O{i}"} for i in range(100)]}
            first = client.post(self.route(factory, "batches"), headers=auth, json=body)
            second = client.post(self.route(factory, "batches"), headers=auth, json=body)
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(self.rows(Operation), 200)

    def test_both_triggers_and_the_index_exist(self) -> None:
        with self.Session() as session:
            triggers = set(session.scalars(text(
                "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname IN "
                "('traza_operation_limit', 'traza_operation_variant_limit', 'traza_batch_template_identity')")))
            index = session.scalar(text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
                "AND indexname = 'ix_operation_variants_batch'"))
        self.assertEqual(triggers, {"traza_operation_limit", "traza_operation_variant_limit",
                                    "traza_batch_template_identity"})
        self.assertIn("(batch_id)", index)
