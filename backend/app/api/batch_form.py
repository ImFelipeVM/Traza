"""The form of a production order, as the API receives and returns it.

One request class, ``BatchForm``, is the body of ``POST /batches`` (with ``template_id``) and the form of a
template, so whatever a template stores can be sent unchanged to confirm an order. Unknown keys and NUL
bytes are refused. The rules that relate the parts of a form (refs, targets, limits, 256 KB) live in
``app.services.batches.clean_form``: this module only translates, so a rule exists once.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.api.types import Reason, ShortText
from app.services import batches as batch_service
from app.services import operations as operation_service
from app.services.operations import OperationInput, OperationVariantRef

# The local key of a variant inside one form: letters, digits, "_" and "-". Never stored in production tables.
Ref = Annotated[str, StringConstraints(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")]
Quantity = Annotated[int, Field(ge=1, le=batch_service.MAX_VARIANT_QUANTITY, strict=True)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VariantForm(_Strict):
    ref: Ref | None = None
    name: ShortText
    quantity: Quantity
    attributes: dict[ShortText, ShortText] = Field(default_factory=dict, max_length=batch_service.MAX_ATTRIBUTES)


class OperationVariantForm(_Strict):
    variant_ref: Ref
    target_quantity: Quantity


class OperationForm(_Strict):
    name: ShortText
    description: Reason | None = None
    # None (or left out): a general operation that covers every variant in full.
    variants: list[OperationVariantForm] | None = Field(
        default=None, min_length=1, max_length=operation_service.MAX_OPERATION_VARIANTS)


class BatchForm(_Strict):
    """Everything a production order is created with. The customer is optional."""

    reference_code: ShortText
    product_name: ShortText
    customer_name: ShortText | None = None
    variants: list[VariantForm] = Field(min_length=1, max_length=batch_service.MAX_VARIANTS)
    operations: list[OperationForm] = Field(
        default_factory=list, max_length=operation_service.MAX_BATCH_OPERATIONS)

    # A template asks for a ref on every variant; ``POST /batches`` only when an operation names it.
    requires_refs: ClassVar[bool] = False

    @model_validator(mode="after")
    def _the_parts_agree(self):
        batch_service.clean_form(self.to_input(), require_refs=self.requires_refs)
        return self

    def to_input(self) -> batch_service.FormInput:
        return batch_service.FormInput(
            reference_code=self.reference_code,
            product_name=self.product_name,
            customer_name=self.customer_name,
            variants=[
                batch_service.VariantInput(v.name, v.quantity, dict(v.attributes), None, v.ref)
                for v in self.variants
            ],
            operations=[
                OperationInput(
                    o.name, o.description,
                    None if o.variants is None else [
                        OperationVariantRef(item.variant_ref, item.target_quantity) for item in o.variants
                    ],
                )
                for o in self.operations
            ],
        )


class TemplateForm(BatchForm):
    """The form a template stores: every variant has a ref, so operations can name them."""

    requires_refs: ClassVar[bool] = True


# Responses: the same shape, without validators.


class VariantFormBody(BaseModel):
    ref: str | None
    name: str
    quantity: int
    attributes: dict[str, str]


class OperationVariantFormBody(BaseModel):
    variant_ref: str
    target_quantity: int


class OperationFormBody(BaseModel):
    name: str
    description: str | None
    variants: list[OperationVariantFormBody] | None


class BatchFormBody(BaseModel):
    reference_code: str
    product_name: str
    customer_name: str | None
    variants: list[VariantFormBody]
    operations: list[OperationFormBody]
