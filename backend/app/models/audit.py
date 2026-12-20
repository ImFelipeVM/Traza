from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class AuditLog(Base):
    """Append-only audit event; entity_id is polymorphic by entity_type."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_audit_logs_id_factory"),
        # Preventive: a Factory's history in time order. No endpoint reads it yet.
        Index("ix_audit_logs_factory_created", "factory_id", "created_at"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_audit_logs_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name="fk_audit_logs_actor_user", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["actor_user_id", "factory_id"],
            ["memberships.user_id", "memberships.factory_id"],
            name="fk_audit_logs_actor_membership",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4, server_default=text("gen_random_uuid()"))
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor_user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    entity_type: Mapped[str] = mapped_column(String, nullable=False)
    entity_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    old_values: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    new_values: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="audit_logs")
    actor_user: Mapped[User | None] = relationship(back_populates="audit_logs", foreign_keys=[actor_user_id])


if TYPE_CHECKING:
    from app.models.identity import Factory, User
