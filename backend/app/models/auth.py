from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class AuthSession(Base):
    """Persisted opaque administrative session; only the token digest is stored."""

    __tablename__ = "auth_sessions"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_auth_sessions_token_hash"),
        Index("ix_auth_sessions_user_revoked", "user_id", "revoked_at"),
        Index("ix_auth_sessions_expiry", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User"] = relationship(back_populates="auth_sessions")


class OperatorSession(Base):
    """One-contribution opaque session, bound to its factory Operator and Terminal."""

    __tablename__ = "operator_sessions"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_operator_sessions_token_hash"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"],
            name="fk_operator_sessions_factory", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"],
            ["operators.id", "operators.factory_id"],
            name="fk_operator_sessions_operator_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["terminal_id", "factory_id"],
            ["terminals.id", "terminals.factory_id"],
            name="fk_operator_sessions_terminal_factory",
            ondelete="RESTRICT",
        ),
        Index("ix_operator_sessions_expiry", "expires_at"),
        # A shared Terminal serves one Operator at a time: signing in revokes the previous session.
        Index(
            "uq_operator_sessions_terminal_open", "terminal_id", unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operator_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    terminal_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Copied from the Factory by a trigger at insert time, under the Factory write barrier.
    factory_epoch: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    operator: Mapped["Operator"] = relationship(
        back_populates="operator_sessions", foreign_keys=[operator_id]
    )
    terminal: Mapped["Terminal"] = relationship(
        back_populates="operator_sessions", foreign_keys=[terminal_id]
    )
    factory: Mapped["Factory"] = relationship(
        back_populates="operator_sessions", foreign_keys=[factory_id]
    )


if TYPE_CHECKING:
    from app.models.identity import Factory, User
    from app.models.production import Operator, Terminal
