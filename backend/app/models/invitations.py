"""Invitations of an account to join a Factory, addressed by e-mail."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.db.base import Base


class FactoryInvitation(Base):
    """One invitation. It is also the invitee's inbox entry: no membership is needed to see it.

    PENDING is the only open state; ACCEPTED, REJECTED, REVOKED and EXPIRED are final.
    A PENDING row whose ``expires_at`` has passed is reported as EXPIRED and is
    stored as EXPIRED the next time someone invites the same address.
    """

    __tablename__ = "factory_invitations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'ACCEPTED', 'REJECTED', 'REVOKED', 'EXPIRED')",
            name="ck_factory_invitations_status",
        ),
        CheckConstraint(
            "invited_email <> '' AND invited_email = lower(btrim(invited_email))",
            name="ck_factory_invitations_email_normalized",
        ),
        CheckConstraint("expires_at > created_at", name="ck_factory_invitations_expiry"),
        # A deleted role is detached from the history (role_name keeps what it was called),
        # but an open invitation always has one.
        CheckConstraint("role_id IS NOT NULL OR status <> 'PENDING'", name="ck_factory_invitations_open_role"),
        CheckConstraint(
            "(status = 'PENDING') = (resolved_at IS NULL)", name="ck_factory_invitations_resolved_at"
        ),
        CheckConstraint(
            "(status IN ('ACCEPTED', 'REJECTED', 'REVOKED')) = (resolved_by_user_id IS NOT NULL)",
            name="ck_factory_invitations_resolved_by",
        ),
        CheckConstraint(
            "(status = 'ACCEPTED') = (membership_id IS NOT NULL)",
            name="ck_factory_invitations_membership",
        ),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_factory_invitations_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["role_id", "factory_id"], ["roles.id", "roles.factory_id"],
            name="fk_factory_invitations_role", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["invited_by_user_id", "factory_id"], ["memberships.user_id", "memberships.factory_id"],
            name="fk_factory_invitations_inviter", ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["resolved_by_user_id"], ["users.id"], name="fk_factory_invitations_resolver",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["membership_id", "factory_id"], ["memberships.id", "memberships.factory_id"],
            name="fk_factory_invitations_membership", ondelete="RESTRICT",
        ),
        # One open invitation per address and Factory; the database settles concurrent duplicates.
        Index(
            "uq_factory_invitations_pending", "factory_id", "invited_email",
            unique=True, postgresql_where=text("status = 'PENDING'"),
        ),
        # The invitee's inbox: everything addressed to one e-mail.
        Index("ix_factory_invitations_email_status", "invited_email", "status"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4, server_default=text("gen_random_uuid()")
    )
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    invited_email: Mapped[str] = mapped_column(String(254), nullable=False)
    role_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    role_name: Mapped[str] = mapped_column(String, nullable=False)
    invited_by_user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, server_default=text("'PENDING'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by_user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    membership_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
