from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class Operator(Base):
    __tablename__ = "operators"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_operators_id_factory"),
        CheckConstraint("status IN ('ACTIVE', 'INACTIVE')", name="ck_operators_status"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_operators_factory", ondelete="RESTRICT"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # The code is stored encrypted (nonce || ciphertext || tag) with the id of the key
    # that sealed it. Its keyed lookup digest lives in ``operator_codes``, which also
    # keeps every retired code's digest so none is ever assigned again.
    code_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    code_enc_key_id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    # Empty while the account is pending activation (the Operator has no PIN yet).
    pin_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="operators")
    contributions: Mapped[list[Contribution]] = relationship(
        back_populates="operator", foreign_keys="Contribution.operator_id"
    )
    compensation_statements: Mapped[list[CompensationStatement]] = relationship(
        back_populates="operator", foreign_keys="CompensationStatement.operator_id"
    )
    statement_items: Mapped[list[CompensationStatementItem]] = relationship(
        back_populates="operator", foreign_keys="CompensationStatementItem.operator_id"
    )
    operator_sessions: Mapped[list["OperatorSession"]] = relationship(
        back_populates="operator", foreign_keys="OperatorSession.operator_id"
    )
    auth_throttles: Mapped[list["OperatorAuthThrottle"]] = relationship(
        back_populates="operator", foreign_keys="OperatorAuthThrottle.operator_id"
    )


class Terminal(Base):
    __tablename__ = "terminals"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_terminals_id_factory"),
        UniqueConstraint("credential_hash", name="uq_terminals_credential_hash"),
        UniqueConstraint("factory_id", "name", name="uq_terminals_factory_name"),
        CheckConstraint("status IN ('ACTIVE', 'INACTIVE')", name="ck_terminals_status"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_terminals_factory", ondelete="RESTRICT"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    credential_hash: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    factory: Mapped[Factory] = relationship(back_populates="terminals")
    contributions: Mapped[list[Contribution]] = relationship(
        back_populates="terminal", foreign_keys="Contribution.terminal_id"
    )
    operator_sessions: Mapped[list["OperatorSession"]] = relationship(
        back_populates="terminal", foreign_keys="OperatorSession.terminal_id"
    )


class BatchTemplate(Base):
    """A reusable form that preloads the creation of a production order.

    ``name`` identifies the template and is never copied to an order; ``reference_code`` preloads
    the order's reference; ``default_configuration`` holds the rest (versioned JSON, see
    ``app.services.batch_templates``). A batch keeps only ``template_id`` as provenance: it never
    reads the template again. ``revision`` rises with every edit and protects against two
    administrators overwriting each other.
    """

    __tablename__ = "batch_templates"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_batch_templates_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_batch_templates_factory", ondelete="RESTRICT"
        ),
        CheckConstraint("revision >= 1", name="ck_batch_templates_revision"),
        CheckConstraint("btrim(name) <> ''", name="ck_batch_templates_name"),
        CheckConstraint("btrim(reference_code) <> ''", name="ck_batch_templates_reference"),
        CheckConstraint(
            "jsonb_typeof(default_configuration) = 'object' "
            "AND coalesce(jsonb_typeof(default_configuration -> 'schema_version') = 'number', false) "
            "AND coalesce((default_configuration ->> 'schema_version') ~ '^[1-9][0-9]{0,8}$', false)",
            name="ck_batch_templates_configuration",
        ),
        CheckConstraint("octet_length(default_configuration::text) <= 393216", name="ck_batch_templates_size"),
        Index("uq_batch_templates_factory_name", "factory_id", text("lower(name)"), unique=True),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    reference_code: Mapped[str] = mapped_column(String, nullable=False)
    default_configuration: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="batch_templates")
    batches: Mapped[list[Batch]] = relationship(
        back_populates="template", foreign_keys="Batch.template_id"
    )


class BatchCodeCounter(Base):
    """Last sequential batch number issued in a Factory (``LOT-000001`` and so on).

    The service increments it in the same transaction that creates the batch, so a
    failed creation gives its number back and two creations never share one.
    """

    __tablename__ = "batch_code_counters"
    __table_args__ = (
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_batch_code_counters_factory", ondelete="RESTRICT"
        ),
        CheckConstraint("last_value >= 0", name="ck_batch_code_counters_value"),
    )

    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    last_value: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_batches_id_factory"),
        UniqueConstraint("factory_id", "batch_code", name="uq_batches_factory_code"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_batches_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["template_id", "factory_id"],
            ["batch_templates.id", "batch_templates.factory_id"],
            name="fk_batches_template_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by", "factory_id"],
            ["memberships.user_id", "memberships.factory_id"],
            name="fk_batches_creator_membership",
            ondelete="RESTRICT",
        ),
        CheckConstraint("total_quantity > 0", name="ck_batches_total_quantity_positive"),
        CheckConstraint("status IN ('OPEN', 'CLOSED', 'CANCELLED')", name="ck_batches_status"),
        CheckConstraint("customer_name IS NULL OR btrim(customer_name) <> ''", name="ck_batches_customer_name"),
        Index("ix_batches_factory_status_created", "factory_id", "status", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    batch_code: Mapped[str] = mapped_column(String, nullable=False)
    template_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("batch_templates.id", ondelete="RESTRICT"), nullable=True
    )
    reference_code: Mapped[str] = mapped_column(String, nullable=False)
    product_name: Mapped[str] = mapped_column(String, nullable=False)
    customer_name: Mapped[str | None] = mapped_column(String, nullable=True)
    total_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_by: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="batches")
    template: Mapped[BatchTemplate | None] = relationship(
        back_populates="batches", foreign_keys=[template_id]
    )
    creator: Mapped[User] = relationship(back_populates="created_batches", foreign_keys=[created_by])
    variants: Mapped[list[BatchVariant]] = relationship(
        back_populates="batch", foreign_keys="BatchVariant.batch_id"
    )
    operations: Mapped[list[Operation]] = relationship(
        back_populates="batch", foreign_keys="Operation.batch_id"
    )


class BatchVariant(Base):
    __tablename__ = "batch_variants"
    __table_args__ = (
        UniqueConstraint("id", "batch_id", "factory_id", name="uq_batch_variants_id_batch_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_batch_variants_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["batch_id"], ["batches.id"], name="fk_batch_variants_batch", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["batch_id", "factory_id"],
            ["batches.id", "batches.factory_id"],
            name="fk_batch_variants_batch_factory",
            ondelete="RESTRICT",
        ),
        Index("ix_batch_variants_batch", "batch_id"),
        CheckConstraint("quantity > 0", name="ck_batch_variants_quantity_positive"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)

    factory: Mapped[Factory] = relationship(back_populates="batch_variants")
    batch: Mapped[Batch] = relationship(back_populates="variants", foreign_keys=[batch_id])
    operation_variants: Mapped[list[OperationVariant]] = relationship(
        back_populates="batch_variant", foreign_keys="OperationVariant.batch_variant_id"
    )


class Operation(Base):
    __tablename__ = "operations"
    __table_args__ = (
        UniqueConstraint("id", "batch_id", "factory_id", name="uq_operations_id_batch_factory"),
        UniqueConstraint("id", "factory_id", name="uq_operations_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_operations_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["batch_id"], ["batches.id"], name="fk_operations_batch", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["batch_id", "factory_id"],
            ["batches.id", "batches.factory_id"],
            name="fk_operations_batch_factory",
            ondelete="RESTRICT",
        ),
        CheckConstraint("status IN ('OPEN', 'CLOSED', 'CANCELLED')", name="ck_operations_status"),
        Index("ix_operations_batch_status", "batch_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="operations")
    batch: Mapped[Batch] = relationship(back_populates="operations", foreign_keys=[batch_id])
    operation_variants: Mapped[list[OperationVariant]] = relationship(
        back_populates="operation", foreign_keys="OperationVariant.operation_id"
    )
    notes: Mapped[list[OperationNote]] = relationship(
        back_populates="operation", foreign_keys="OperationNote.operation_id"
    )
    compensation_rules: Mapped[list[CompensationRule]] = relationship(
        back_populates="operation", foreign_keys="CompensationRule.operation_id"
    )


class OperationVariant(Base):
    __tablename__ = "operation_variants"
    __table_args__ = (
        UniqueConstraint(
            "operation_id", "batch_variant_id", name="uq_operation_variants_operation_variant"
        ),
        UniqueConstraint("id", "factory_id", name="uq_operation_variants_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_operation_variants_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["batch_id"], ["batches.id"], name="fk_operation_variants_batch", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operation_id"], ["operations.id"], name="fk_operation_variants_operation", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["batch_variant_id"],
            ["batch_variants.id"],
            name="fk_operation_variants_batch_variant",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["batch_id", "factory_id"],
            ["batches.id", "batches.factory_id"],
            name="fk_operation_variants_batch_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operation_id", "batch_id", "factory_id"],
            ["operations.id", "operations.batch_id", "operations.factory_id"],
            name="fk_operation_variants_operation_batch_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["batch_variant_id", "batch_id", "factory_id"],
            ["batch_variants.id", "batch_variants.batch_id", "batch_variants.factory_id"],
            name="fk_operation_variants_variant_batch_factory",
            ondelete="RESTRICT",
        ),
        CheckConstraint("target_quantity > 0", name="ck_operation_variants_target_positive"),
        Index("ix_operation_variants_batch", "batch_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    batch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    batch_variant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    target_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="operation_variants")
    operation: Mapped[Operation] = relationship(
        back_populates="operation_variants", foreign_keys=[operation_id]
    )
    batch_variant: Mapped[BatchVariant] = relationship(
        back_populates="operation_variants", foreign_keys=[batch_variant_id]
    )
    contributions: Mapped[list[Contribution]] = relationship(
        back_populates="operation_variant", foreign_keys="Contribution.operation_variant_id"
    )


class Contribution(Base):
    __tablename__ = "contributions"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_contributions_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_contributions_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operation_variant_id"],
            ["operation_variants.id"],
            name="fk_contributions_operation_variant",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id"], ["operators.id"], name="fk_contributions_operator", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["terminal_id"], ["terminals.id"], name="fk_contributions_terminal", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operation_variant_id", "factory_id"],
            ["operation_variants.id", "operation_variants.factory_id"],
            name="fk_contributions_operation_variant_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"],
            ["operators.id", "operators.factory_id"],
            name="fk_contributions_operator_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["terminal_id", "factory_id"],
            ["terminals.id", "terminals.factory_id"],
            name="fk_contributions_terminal_factory",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("factory_id", "client_request_id", name="uq_contributions_factory_request"),
        Index(
            "ix_contributions_variant_status", "operation_variant_id", "status",
            postgresql_include=["quantity"],
        ),
        Index(
            "ix_contributions_active_operator_time", "factory_id", "operator_id", "registered_at",
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        CheckConstraint("quantity > 0", name="ck_contributions_quantity_positive"),
        CheckConstraint("quantity <= 1000000", name="ck_contributions_quantity_max"),
        CheckConstraint(
            "status IN ('ACTIVE', 'WITHDRAWN')", name="ck_contributions_status"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # Chosen by the client for each submission; the idempotency key, unique per Factory.
    # ``id`` is always the server's own identifier of the stored contribution.
    client_request_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, default=uuid4
    )
    operation_variant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operator_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    terminal_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="contributions")
    operation_variant: Mapped[OperationVariant] = relationship(
        back_populates="contributions", foreign_keys=[operation_variant_id]
    )
    operator: Mapped[Operator] = relationship(back_populates="contributions", foreign_keys=[operator_id])
    terminal: Mapped[Terminal] = relationship(back_populates="contributions", foreign_keys=[terminal_id])
    statement_item: Mapped[CompensationStatementItem | None] = relationship(
        back_populates="contribution",
        uselist=False,
        foreign_keys="CompensationStatementItem.contribution_id",
    )
    compensation_adjustments: Mapped[list[CompensationAdjustment]] = relationship(
        back_populates="contribution",
        foreign_keys="CompensationAdjustment.contribution_id",
    )


class OperationNote(Base):
    __tablename__ = "operation_notes"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_operation_notes_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_operation_notes_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operation_id"], ["operations.id"], name="fk_operation_notes_operation", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_operation_notes_user", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operation_id", "factory_id"],
            ["operations.id", "operations.factory_id"],
            name="fk_operation_notes_operation_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["user_id", "factory_id"],
            ["memberships.user_id", "memberships.factory_id"],
            name="fk_operation_notes_user_membership",
            ondelete="RESTRICT",
        ),
        Index("ix_operation_notes_operation_created", "operation_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="notes")
    operation: Mapped[Operation] = relationship(back_populates="notes", foreign_keys=[operation_id])
    user: Mapped[User] = relationship(back_populates="notes", foreign_keys=[user_id])


if TYPE_CHECKING:
    from app.models.audit import AuditLog
    from app.models.compensation import (
        CompensationAdjustment,
        CompensationRule,
        CompensationStatement,
        CompensationStatementItem,
    )
    from app.models.identity import Factory, User
    from app.models.auth import OperatorSession
    from app.models.operator_auth import OperatorAuthThrottle
