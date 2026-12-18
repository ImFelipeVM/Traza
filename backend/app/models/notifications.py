from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKeyConstraint, Index, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_notifications_id_factory"),
        Index("ix_notifications_recipient_factory_created", "recipient_user_id", "factory_id", "created_at"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_notifications_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["recipient_user_id"],
            ["users.id"],
            name="fk_notifications_recipient_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["recipient_user_id", "factory_id"],
            ["memberships.user_id", "memberships.factory_id"],
            name="fk_notifications_recipient_membership",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    recipient_user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    type: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    is_read: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    factory: Mapped[Factory] = relationship(back_populates="notifications")
    recipient_user: Mapped[User] = relationship(
        back_populates="notifications", foreign_keys=[recipient_user_id]
    )


if TYPE_CHECKING:
    from app.models.identity import Factory, User
