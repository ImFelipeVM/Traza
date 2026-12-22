"""Operator PIN throttling state kept outside the Operator business record."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from uuid import uuid4

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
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
            "cardinality(recent_failed_at) <= 30",
            name="ck_operator_auth_throttles_recent_attempt_count",
        ),
        CheckConstraint(
            "consecutive_failures >= 0", name="ck_operator_auth_throttles_consecutive"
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
    # Failed PIN attempts since the last successful sign-in. A lock ending does not
    # reset it; only a success does. The lock length grows with it.
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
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


class OperatorCode(Base):
    """Every code an Operator ever had, as a keyed digest only (never the code)."""

    __tablename__ = "operator_codes"
    __table_args__ = (
        UniqueConstraint(
            "factory_id", "index_key_id", "code_index", name="uq_operator_codes_factory_index"
        ),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_operator_codes_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"], ["operators.id", "operators.factory_id"],
            name="fk_operator_codes_operator_factory", ondelete="RESTRICT",
        ),
        Index(
            "uq_operator_codes_current", "operator_id", unique=True,
            postgresql_where=text("retired_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operator_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    code_index: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    index_key_id: Mapped[str] = mapped_column(String, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Lets the unit of work insert the Operator before its ledger row.
    operator: Mapped["Operator"] = relationship(
        foreign_keys=[operator_id, factory_id], overlaps="factory_id,operator_id"
    )


class OperatorActivation(Base):
    """One window in which an Operator's code may be used to set a PIN."""

    __tablename__ = "operator_activations"
    __table_args__ = (
        CheckConstraint("kind IN ('INITIAL', 'RESET')", name="ck_operator_activations_kind"),
        CheckConstraint("expires_at > opened_at", name="ck_operator_activations_expiry"),
        CheckConstraint(
            "NOT (completed_at IS NOT NULL AND cancelled_at IS NOT NULL)",
            name="ck_operator_activations_closed_once",
        ),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_operator_activations_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"], ["operators.id", "operators.factory_id"],
            name="fk_operator_activations_operator_factory", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["opened_by_user_id"], ["users.id"], name="fk_operator_activations_opened_by",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["completed_terminal_id", "factory_id"], ["terminals.id", "terminals.factory_id"],
            name="fk_operator_activations_terminal_factory", ondelete="RESTRICT",
        ),
        Index(
            "uq_operator_activations_open", "operator_id", unique=True,
            postgresql_where=text("completed_at IS NULL AND cancelled_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operator_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    opened_by_user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_terminal_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Argon2id hash of the PIN being replaced, kept only until the new PIN is set.
    previous_pin_hash: Mapped[str | None] = mapped_column(String, nullable=True)


class OperatorAuthEvent(Base):
    """Bounded audit of Operator sign-in and activation attempts. Never holds a code or PIN."""

    __tablename__ = "operator_auth_events"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('LOCK_STARTED', 'UNKNOWN_CODE', 'UNLOCKED_MANUAL', "
            "'ACTIVATION_FAILED', 'ACTIVATION_BLOCKED', 'ACTIVATION_UNBLOCKED')",
            name="ck_operator_auth_events_kind",
        ),
        CheckConstraint("attempt_count >= 1", name="ck_operator_auth_events_attempts"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_operator_auth_events_factory",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["operator_id", "factory_id"], ["operators.id", "operators.factory_id"],
            name="fk_operator_auth_events_operator_factory", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["terminal_id", "factory_id"], ["terminals.id", "terminals.factory_id"],
            name="fk_operator_auth_events_terminal_factory", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name="fk_operator_auth_events_actor",
            ondelete="RESTRICT",
        ),
        Index("ix_operator_auth_events_operator", "operator_id", "occurred_at"),
        Index(
            "uq_operator_auth_events_bucket", "factory_id", "terminal_id", "kind", "bucket_hour",
            unique=True, postgresql_where=text("bucket_hour IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    operator_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    terminal_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    actor_user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    last_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    # Set only on aggregated rows (unknown codes, failed activations): one per terminal and hour.
    bucket_hour: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lock_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Two bytes of a keyed digest: shows that the same unknown code repeats, nothing more.
    code_tag: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


if TYPE_CHECKING:
    from app.models.identity import Factory
    from app.models.production import Operator
