from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    CHAR,
    BigInteger,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class CompensationRule(Base):
    __tablename__ = "compensation_rules"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_compensation_rules_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_compensation_rules_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operation_id"], ["operations.id"], name="fk_compensation_rules_operation", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operation_id", "factory_id"],
            ["operations.id", "operations.factory_id"],
            name="fk_compensation_rules_operation_factory",
            ondelete="RESTRICT",
        ),
        CheckConstraint("rate > 0", name="ck_compensation_rules_rate_positive"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    calculation_type: Mapped[str] = mapped_column(String, nullable=False)
    # Unspecified precision/scale is intentional until currency and rounding are approved.
    rate: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True), nullable=False)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    effective_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="compensation_rules")
    operation: Mapped[Operation] = relationship(
        back_populates="compensation_rules", foreign_keys=[operation_id]
    )


class CompensationStatement(Base):
    __tablename__ = "compensation_statements"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_compensation_statements_id_factory"),
        UniqueConstraint(
            "id", "factory_id", "operator_id", name="uq_compensation_statements_id_factory_operator"
        ),
        UniqueConstraint(
            "factory_id",
            "operator_id",
            "period_start",
            "period_end",
            name="uq_compensation_statements_factory_operator_period",
        ),
        ForeignKeyConstraint(
            ["factory_id"],
            ["factories.id"],
            name="fk_compensation_statements_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id"],
            ["operators.id"],
            name="fk_compensation_statements_operator",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"],
            ["operators.id", "operators.factory_id"],
            name="fk_compensation_statements_operator_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["generated_by_user_id"],
            ["users.id"],
            name="fk_compensation_statements_generator_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["generated_by_user_id", "factory_id"],
            ["memberships.user_id", "memberships.factory_id"],
            name="fk_compensation_statements_generator_membership",
            ondelete="RESTRICT",
        ),
        CheckConstraint("period_end > period_start", name="ck_compensation_statements_period_order"),
        CheckConstraint("total_amount >= 0", name="ck_compensation_statements_total_nonnegative"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operator_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Unspecified precision/scale is intentional until currency and rounding are approved.
    total_amount: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    generated_by_user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="compensation_statements")
    operator: Mapped[Operator] = relationship(
        back_populates="compensation_statements", foreign_keys=[operator_id]
    )
    generated_by_user: Mapped[User | None] = relationship(
        back_populates="generated_statements", foreign_keys=[generated_by_user_id]
    )
    items: Mapped[list[CompensationStatementItem]] = relationship(
        back_populates="statement", foreign_keys="CompensationStatementItem.statement_id"
    )
    adjustments: Mapped[list[CompensationAdjustment]] = relationship(
        back_populates="statement", foreign_keys="CompensationAdjustment.statement_id"
    )
    payments: Mapped[list[Payment]] = relationship(back_populates="statement")


class CompensationStatementItem(Base):
    __tablename__ = "compensation_statement_items"
    __table_args__ = (
        UniqueConstraint("contribution_id", name="uq_compensation_statement_items_contribution"),
        UniqueConstraint("id", "factory_id", name="uq_compensation_statement_items_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"],
            ["factories.id"],
            name="fk_compensation_statement_items_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["statement_id"],
            ["compensation_statements.id"],
            name="fk_compensation_statement_items_statement",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["statement_id", "factory_id", "operator_id"],
            [
                "compensation_statements.id",
                "compensation_statements.factory_id",
                "compensation_statements.operator_id",
            ],
            name="fk_statement_items_statement_factory_operator",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"],
            ["operators.id", "operators.factory_id"],
            name="fk_statement_items_operator_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["contribution_id"],
            ["contributions.id"],
            name="fk_compensation_statement_items_contribution",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["contribution_id", "factory_id"],
            ["contributions.id", "contributions.factory_id"],
            name="fk_compensation_statement_items_contribution_factory",
            ondelete="RESTRICT",
        ),
        CheckConstraint("applied_rate > 0", name="ck_statement_items_rate_positive"),
        CheckConstraint("quantity > 0", name="ck_statement_items_quantity_positive"),
        CheckConstraint("amount > 0", name="ck_statement_items_amount_positive"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    statement_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # Snapshot key: keeps the original statement Operator if Contribution is later corrected.
    operator_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    contribution_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    applied_rate: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True), nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True), nullable=False)
    # Nullable because the approved source leaves currency selection unresolved.
    currency: Mapped[str | None] = mapped_column(CHAR(3), nullable=True)

    factory: Mapped[Factory] = relationship(back_populates="statement_items")
    statement: Mapped[CompensationStatement] = relationship(
        back_populates="items", foreign_keys=[statement_id]
    )
    operator: Mapped[Operator] = relationship(
        back_populates="statement_items", foreign_keys=[operator_id]
    )
    contribution: Mapped[Contribution] = relationship(
        back_populates="statement_item", foreign_keys=[contribution_id]
    )


class CompensationAdjustment(Base):
    __tablename__ = "compensation_adjustments"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_compensation_adjustments_id_factory"),
        Index("ix_compensation_adjustments_statement", "statement_id"),
        ForeignKeyConstraint(
            ["factory_id"],
            ["factories.id"],
            name="fk_compensation_adjustments_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["statement_id"],
            ["compensation_statements.id"],
            name="fk_compensation_adjustments_statement",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["statement_id", "factory_id"],
            ["compensation_statements.id", "compensation_statements.factory_id"],
            name="fk_compensation_adjustments_statement_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["contribution_id", "factory_id"],
            ["contributions.id", "contributions.factory_id"],
            name="fk_compensation_adjustments_contribution_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["recorded_by_user_id"],
            ["users.id"],
            name="fk_compensation_adjustments_recorder_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["recorded_by_user_id", "factory_id"],
            ["memberships.user_id", "memberships.factory_id"],
            name="fk_compensation_adjustments_recorder_membership",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    statement_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    contribution_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_by_user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="compensation_adjustments")
    statement: Mapped[CompensationStatement] = relationship(
        back_populates="adjustments", foreign_keys=[statement_id]
    )
    contribution: Mapped[Contribution | None] = relationship(
        back_populates="compensation_adjustments", foreign_keys=[contribution_id]
    )
    recorded_by_user: Mapped[User] = relationship(
        back_populates="recorded_adjustments", foreign_keys=[recorded_by_user_id]
    )


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["statement_id"],
            ["compensation_statements.id"],
            name="fk_payments_statement",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["recorded_by_user_id"],
            ["users.id"],
            name="fk_payments_recorder_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0", name="ck_payments_amount_positive"),
        Index("ix_payments_statement_status", "statement_id", "status"),
        CheckConstraint("status IN ('PENDING', 'COMPLETED', 'CANCELLED')", name="ck_payments_status"),
        CheckConstraint(
            "(status IN ('PENDING', 'CANCELLED') AND paid_at IS NULL) OR "
            "(status = 'COMPLETED' AND paid_at IS NOT NULL)",
            name="ck_payments_paid_at_matches_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    # Deliberately no factory_id/operator_id; both are derived through the statement.
    statement_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recorded_by_user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    statement: Mapped[CompensationStatement] = relationship(back_populates="payments")
    recorded_by_user: Mapped[User] = relationship(back_populates="recorded_payments")


if TYPE_CHECKING:
    from app.models.identity import Factory, User
    from app.models.production import Contribution, Operation, Operator
