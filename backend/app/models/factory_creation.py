"""Idempotency records for POST /factories."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, ForeignKeyConstraint, Index, PrimaryKeyConstraint, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.db.base import Base


class FactoryCreationRequest(Base):
    """One row per account and Idempotency-Key.

    The row is inserted and completed in the transaction that creates the Factory,
    so a committed row always has its answer and a failed attempt leaves none.
    It belongs to an account, not to a Factory: the column is deliberately not
    called factory_id, which would put the table behind the inactive-Factory barrier.
    """

    __tablename__ = "factory_creation_requests"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "idempotency_key", name="pk_factory_creation_requests"),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_factory_creation_requests_user", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["created_factory_id"], ["factories.id"],
            name="fk_factory_creation_requests_factory", ondelete="RESTRICT",
        ),
        Index("ix_factory_creation_requests_expires_at", "expires_at"),  # the purge
    )

    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_factory_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
