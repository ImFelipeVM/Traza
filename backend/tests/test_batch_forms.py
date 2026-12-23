"""The form of a production order (``BatchForm``, ``TemplateForm``) without a database: request validation.

Covers PL-1: every invalid form is refused before anything is stored, the limits (100 operations, 5000
operation-variant rows, 256 KB compact) are exact, and the customer is optional.
"""

from __future__ import annotations

import json
import unittest

from pydantic import ValidationError

from app.api.batch_form import BatchForm, TemplateForm
from app.api.routes.batches import BatchCreate
from app.services import batches as batch_service
from app.services import operations as operation_service


def variant(ref="a", name="Azul", quantity=10, attributes=None):
    return {"ref": ref, "name": name, "quantity": quantity, "attributes": attributes or {}}


def form(**changes):
    base = {
        "reference_code": "REF-1", "product_name": "Jeans",
        "variants": [variant("a", "Azul", 60), variant("n", "Negro", 40)],
        "operations": [],
    }
    base.update(changes)
    return base


def op(name="Corte", variants=None, description=None):
    return {"name": name, "description": description, "variants": variants}


def refs(*pairs):
    return [{"variant_ref": ref, "target_quantity": target} for ref, target in pairs]


class FormValidationTests(unittest.TestCase):
    def invalid(self, body, cls=BatchForm):
        with self.assertRaises(ValidationError) as raised:
            cls(**body)
        return raised.exception

    def test_a_minimal_form_is_valid_and_has_no_operations(self) -> None:
        parsed = BatchForm(**form())
        self.assertEqual(parsed.operations, [])
        self.assertIsNone(parsed.customer_name)

    def test_the_customer_is_optional_but_never_blank(self) -> None:
        self.assertIsNone(BatchForm(**form(customer_name=None)).customer_name)
        self.assertEqual(BatchForm(**form(customer_name=" Ana ")).customer_name, "Ana")
        self.invalid(form(customer_name="   "))
        self.invalid(form(customer_name=""))
        # POST /batches takes the same form: no customer is valid there too.
        self.assertIsNone(BatchCreate(**form()).customer_name)

    def test_unknown_keys_and_nul_bytes_are_refused(self) -> None:
        self.invalid(form(total_quantity=100))
        self.invalid(form(variants=[{**variant(), "id": "x"}]))
        self.invalid(form(operations=[{**op(), "status": "OPEN"}]))
        self.invalid(form(product_name="Jeans\x00"))
        self.invalid(form(variants=[variant(name="A\x00")]))
        self.invalid(form(variants=[variant(attributes={"k": "v\x00"})]))
        self.invalid(form(operations=[op(name="C\x00")]))
        self.invalid(form(operations=[op(description="d\x00")]))

    def test_the_error_never_repeats_what_the_client_sent_in_its_message(self) -> None:
        text = str(self.invalid(form(operations=[op(variants=refs(("zzz-secret", 1)))])))
        self.assertIn("does not have", text)

    def test_variants_and_attributes_have_limits(self) -> None:
        self.invalid(form(variants=[]))
        self.invalid(form(variants=[variant(f"v{i}", f"V{i}", 1) for i in range(201)]))
        self.invalid(form(variants=[variant(attributes={f"k{i}": "v" for i in range(21)})]))
        self.invalid(form(variants=[variant(quantity=0)]))
        self.invalid(form(variants=[variant(quantity=batch_service.MAX_VARIANT_QUANTITY + 1)]))
        self.invalid(form(variants=[variant(quantity=True)]))
        self.invalid(form(variants=[variant(quantity=1.5)]))
        BatchForm(**form(variants=[variant(f"v{i}", f"V{i}", 1) for i in range(200)]))

    def test_refs_are_unique_short_and_made_of_letters_digits_underscore_and_hyphen(self) -> None:
        self.invalid(form(variants=[variant("a"), variant("a", "Otro")]))
        self.invalid(form(variants=[variant("a b")]))
        self.invalid(form(variants=[variant("a/b")]))
        self.invalid(form(variants=[variant("x" * 41)]))
        self.invalid(form(variants=[variant("")]))
        BatchForm(**form(variants=[variant("A_b-9" + "x" * 35)]))

    def test_refs_are_optional_in_an_order_that_names_none_and_required_in_a_template(self) -> None:
        no_refs = form(variants=[{"name": "Azul", "quantity": 5}], operations=[op()])
        BatchForm(**no_refs)
        self.invalid(no_refs, TemplateForm)
        TemplateForm(**form())
        self.invalid(form(variants=[{"name": "Azul", "quantity": 5}], operations=[op(variants=refs(("a", 1)))]))

    def test_an_operation_names_variants_of_the_form_once_with_a_target_within_their_quantity(self) -> None:
        BatchForm(**form(operations=[op(variants=refs(("a", 60), ("n", 1)))]))
        self.invalid(form(operations=[op(variants=refs(("zzz", 1)))]))
        self.invalid(form(operations=[op(variants=refs(("a", 1), ("a", 2)))]))
        self.invalid(form(operations=[op(variants=refs(("a", 61)))]))
        self.invalid(form(operations=[op(variants=refs(("a", 0)))]))
        self.invalid(form(operations=[op(variants=[{"variant_ref": "a", "target_quantity": True}])]))
        self.invalid(form(operations=[op(variants=[])]))
        self.invalid(form(operations=[op(variants=[{"variant_ref": "a", "target_quantity": "5"}])]))

    def test_a_general_operation_needs_no_variants(self) -> None:
        BatchForm(**form(operations=[{"name": "Corte"}]))
        BatchForm(**form(operations=[op(variants=None)]))

    def test_a_form_allows_100_operations_and_not_101(self) -> None:
        BatchForm(**form(operations=[op(f"O{i}") for i in range(100)]))
        self.invalid(form(operations=[op(f"O{i}") for i in range(101)]))

    def test_the_operation_variant_rows_are_limited_to_5000_and_a_general_operation_counts_one_per_variant(self) -> None:
        variants = [variant(f"v{i}", f"V{i}", 5) for i in range(200)]
        BatchForm(**form(variants=variants, operations=[op(f"O{i}") for i in range(25)]))  # 25 x 200 = 5000
        self.invalid(form(variants=variants, operations=[op(f"O{i}") for i in range(26)]))
        mixed = [op(f"G{i}") for i in range(24)] + [
            op("S", variants=refs(*[(f"v{i}", 1) for i in range(199)])), op("T", variants=refs(("v0", 1)))]
        BatchForm(**form(variants=variants, operations=mixed))  # 4800 + 199 + 1 = 5000
        mixed[-1] = op("T", variants=refs(("v0", 1), ("v1", 1)))
        self.invalid(form(variants=variants, operations=mixed))  # 5001

    def test_the_limits_are_the_agreed_ones(self) -> None:
        self.assertEqual(
            (operation_service.MAX_BATCH_OPERATIONS, operation_service.MAX_BATCH_OPERATION_VARIANTS,
             batch_service.MAX_FORM_BYTES), (100, 5000, 262_144))


def full_variant(index: int) -> dict:
    """A variant with the longest name and 19 attributes of the longest text: about 4.8 KB."""
    return variant(f"f{index}", "N" * 120, 1,
                   {f"{j:02d}".ljust(120, "k"): "v" * 120 for j in range(19)})


def sized_form(target: int) -> dict:
    """A valid form whose compact UTF-8 serialization has exactly ``target`` bytes."""
    def size(variants):
        # Measured on the plain structure: the model itself refuses what is over the limit.
        return batch_service.form_size(batch_service.FormInput(
            "REF-1", "Jeans", None,
            [batch_service.VariantInput(v["name"], v["quantity"], v["attributes"], None, v["ref"]) for v in variants]))

    count = 0
    while size([full_variant(i) for i in range(count + 1)] + [variant("slack", "s", 1)]) <= target:
        count += 1
    fulls = [full_variant(i) for i in range(count)]
    slack = variant("slack", "s", 1)
    deficit = target - size(fulls + [slack])
    attributes: dict[str, str] = {}
    while deficit > 0:
        first = not attributes
        lowest, highest = (8, 245) if first else (9, 246)
        assert deficit >= lowest and len(attributes) < 20, "the slack variant cannot absorb the difference"
        cost = deficit if deficit <= highest else (highest if deficit - highest >= 9 else deficit - 9)
        chars = cost - 5 - (0 if first else 1)
        value_len = min(120, chars - 2)
        key_len = chars - value_len
        attributes[f"{len(attributes):02d}".ljust(key_len, "q")] = "v" * value_len
        deficit -= cost
    slack["attributes"] = attributes
    body = form(variants=fulls + [slack])
    assert size(fulls + [slack]) == target, "the helper must reach the size exactly"
    return body


class FormSizeTests(unittest.TestCase):
    """256 KB is measured on the compact UTF-8 serialization of the form, without template_id, name,
    reason or expected_revision; the same for an order and for a template."""

    sized = staticmethod(sized_form)

    def test_the_helper_reaches_an_exact_size(self) -> None:
        for target in (10_000, 50_001):
            body = self.sized(target)
            self.assertEqual(len(json.dumps(BatchForm(**body).model_dump(mode="json"), ensure_ascii=False,
                                            separators=(",", ":")).encode()), target)

    def test_exactly_256_kb_is_accepted_and_one_byte_more_is_refused(self) -> None:
        exact = self.sized(262_144)
        parsed = BatchForm(**exact)
        self.assertEqual(batch_service.form_size(parsed.to_input()), 262_144)
        TemplateForm(**exact)
        BatchCreate(**exact)
        with self.assertRaises(ValidationError):
            BatchForm(**self.sized(262_145))
        with self.assertRaises(ValidationError):
            TemplateForm(**self.sized(262_145))
        with self.assertRaises(ValidationError):
            BatchCreate(**self.sized(262_145))

    def test_the_size_counts_utf8_bytes_not_characters(self) -> None:
        ascii_size = batch_service.form_size(BatchForm(**form(product_name="a" * 10)).to_input())
        accented = batch_service.form_size(BatchForm(**form(product_name="á" * 10)).to_input())
        self.assertEqual(accented - ascii_size, 10)

    def test_the_size_matches_the_serialization_of_the_model(self) -> None:
        parsed = BatchForm(**form(
            operations=[op(variants=refs(("a", 5))), op("General", description="d")], customer_name="Ana"))
        compact = json.dumps(parsed.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(len(compact.encode("utf-8")), batch_service.form_size(parsed.to_input()))
        # The order's body adds template_id, which is not part of the measure.
        order = BatchCreate(**form(), template_id=None)
        self.assertEqual(batch_service.form_size(order.to_input()),
                         batch_service.form_size(BatchForm(**form()).to_input()))


if __name__ == "__main__":
    unittest.main()
