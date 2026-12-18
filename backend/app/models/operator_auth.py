"""Operator PIN throttling state kept outside the Operator business record."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import ARRAY, CheckConstraint, DateTime, ForeignKeyConstraint, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class OperatorAuthThrottle(Base):
    __tablename__ = "operator_auth_throttles"
    __table_args__ = (
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"],
            name="fk_operator_auth_throttles_factory", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"], ["operators.id", "operators.factory_id"],
            name="fk_operator_auth_throttles_operator_factory", ondelete="RESTRICT",
        ),
        CheckConstraint(
            "cardinality(recent_failed_at) <= 5",
            name="ck_operator_auth_throttles_recent_attempt_count",
        ),
        Index("ix_operator_auth_throttles_locked_until", "factory_id", "locked_until"),
    )

    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    # SHA-256 of a tenant-scoped Operator ID or unknown code; plaintext codes are not stored.
    credential_fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    operator_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    recent_failed_at: Mapped[list[datetime]] = mapped_column(
        ARRAY(DateTime(timezone=True)), nullable=False, server_default=text("'{}'")
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped["Factory"] = relationship(
        back_populates="operator_auth_throttles", foreign_keys=[factory_id]
    )
    operator: Mapped["Operator | None"] = relationship(
        "Operator", back_populates="auth_throttles", foreign_keys=[operator_id]
    )


if TYPE_CHECKING:
    from app.models.identity import Factory
    from app.models.production import Operator
