from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import (
    and_,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, foreign, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email", name="uq_users_email"),
        CheckConstraint("btrim(display_name) <> ''", name="ck_users_display_name_not_blank"),
        Index("uq_users_email_normalized", text("lower(btrim(email))"), unique=True),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String, nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    password_hash: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    memberships: Mapped[list[Membership]] = relationship(back_populates="user")
    notes: Mapped[list[OperationNote]] = relationship(back_populates="user")
    audit_logs: Mapped[list[AuditLog]] = relationship(back_populates="actor_user")
    created_batches: Mapped[list[Batch]] = relationship(
        back_populates="creator", foreign_keys="Batch.created_by"
    )
    generated_statements: Mapped[list[CompensationStatement]] = relationship(
        back_populates="generated_by_user",
        foreign_keys="CompensationStatement.generated_by_user_id",
    )
    recorded_adjustments: Mapped[list[CompensationAdjustment]] = relationship(
        back_populates="recorded_by_user"
    )
    recorded_payments: Mapped[list[Payment]] = relationship(back_populates="recorded_by_user")
    notifications: Mapped[list[Notification]] = relationship(
        back_populates="recipient_user", foreign_keys="Notification.recipient_user_id"
    )
    auth_sessions: Mapped[list["AuthSession"]] = relationship(back_populates="user")


class Factory(Base):
    __tablename__ = "factories"
    __table_args__ = (
        CheckConstraint("btrim(timezone_name) <> ''", name="ck_factories_timezone_not_empty"),
        CheckConstraint("operator_session_idle_seconds > 0", name="ck_factories_operator_session_idle_positive"),
        CheckConstraint(
            "operator_session_idle_seconds BETWEEN 1 AND 3600",
            name="ck_factories_operator_session_idle_range",
        ),
        CheckConstraint("jsonb_typeof(production_cut_cadence) = 'object'", name="ck_factories_cut_cadence_object"),
        CheckConstraint("jsonb_typeof(payment_cadence) = 'object'", name="ck_factories_payment_cadence_object"),
        CheckConstraint(r"name ~ '\S'", name="ck_factories_name_not_blank"),
        CheckConstraint("status IN ('ACTIVE', 'INACTIVE')", name="ck_factories_status"),
        Index("ix_factories_timezone_name", "timezone_name"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    timezone_name: Mapped[str] = mapped_column(String(64), nullable=False)
    production_cut_cadence: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    payment_cadence: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    operator_session_idle_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    # Bumped by a trigger on every status change; an Operator session is valid only while the
    # epoch it was issued under is still the Factory's one.
    operator_session_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    memberships: Mapped[list[Membership]] = relationship(
        back_populates="factory", foreign_keys="Membership.factory_id"
    )
    roles: Mapped[list[Role]] = relationship(back_populates="factory")
    operators: Mapped[list[Operator]] = relationship(back_populates="factory")
    terminals: Mapped[list[Terminal]] = relationship(back_populates="factory")
    batch_templates: Mapped[list[BatchTemplate]] = relationship(back_populates="factory")
    batches: Mapped[list[Batch]] = relationship(back_populates="factory")
    batch_variants: Mapped[list[BatchVariant]] = relationship(back_populates="factory")
    operations: Mapped[list[Operation]] = relationship(back_populates="factory")
    operation_variants: Mapped[list[OperationVariant]] = relationship(back_populates="factory")
    contributions: Mapped[list[Contribution]] = relationship(back_populates="factory")
    notes: Mapped[list[OperationNote]] = relationship(back_populates="factory")
    audit_logs: Mapped[list[AuditLog]] = relationship(back_populates="factory")
    compensation_rules: Mapped[list[CompensationRule]] = relationship(back_populates="factory")
    compensation_statements: Mapped[list[CompensationStatement]] = relationship(
        back_populates="factory"
    )
    statement_items: Mapped[list[CompensationStatementItem]] = relationship(
        back_populates="factory"
    )
    compensation_adjustments: Mapped[list[CompensationAdjustment]] = relationship(
        back_populates="factory"
    )
    notifications: Mapped[list[Notification]] = relationship(back_populates="factory")
    operator_sessions: Mapped[list["OperatorSession"]] = relationship(
        back_populates="factory", foreign_keys="OperatorSession.factory_id"
    )
    operator_auth_throttles: Mapped[list["OperatorAuthThrottle"]] = relationship(
        back_populates="factory", foreign_keys="OperatorAuthThrottle.factory_id"
    )


class Role(Base):
    __tablename__ = "roles"
    __table_args__ = (
        UniqueConstraint("id", "factory_id", name="uq_roles_id_factory"),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_roles_factory", ondelete="RESTRICT"
        ),
        CheckConstraint("system_key IS NULL OR system_key = 'OWNER'", name="ck_roles_system_key"),
        CheckConstraint("btrim(name) <> ''", name="ck_roles_name_not_blank"),
        # One Owner role per Factory (with any number of Owner members) and
        # case-insensitive unique visible names.
        Index(
            "uq_roles_factory_owner", "factory_id", unique=True,
            postgresql_where=text("system_key = 'OWNER'"),
        ),
        Index("uq_roles_factory_lower_name", "factory_id", text("lower(name)"), unique=True),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Stable identity of the one special role. The visible name never grants authority.
    system_key: Mapped[str | None] = mapped_column(String, nullable=True)

    factory: Mapped[Factory] = relationship(back_populates="roles")
    memberships: Mapped[list[Membership]] = relationship(
        back_populates="role",
        primaryjoin=lambda: and_(
            Role.id == foreign(Membership.role_id), Role.factory_id == Membership.factory_id
        ),
        foreign_keys="Membership.role_id",
    )
    role_permissions: Mapped[list[RolePermission]] = relationship(back_populates="role")


class Permission(Base):
    __tablename__ = "permissions"
    __table_args__ = (UniqueConstraint("code", name="uq_permissions_code"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    # Groups the catalog in the UI; administrative permissions use "ADMIN".
    category: Mapped[str] = mapped_column(
        String, nullable=False, default="GENERAL", server_default=text("'GENERAL'")
    )
    # Never assignable to a role other than Owner (the Owner holds it implicitly).
    owner_exclusive: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default=text("false")
    )

    role_permissions: Mapped[list[RolePermission]] = relationship(back_populates="permission")


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("user_id", "factory_id", name="uq_memberships_user_factory"),
        UniqueConstraint("id", "factory_id", name="uq_memberships_id_factory"),
        CheckConstraint("status IN ('ACTIVE', 'INACTIVE')", name="ck_memberships_status"),
        # Listing a Factory's members and the last-Owner checks filter by factory_id first.
        Index("ix_memberships_factory_role", "factory_id", "role_id"),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_memberships_user", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["factory_id"], ["factories.id"], name="fk_memberships_factory", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["role_id", "factory_id"],
            ["roles.id", "roles.factory_id"],
            name="fk_memberships_role_factory",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    factory_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    role_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    user: Mapped[User] = relationship(back_populates="memberships", foreign_keys=[user_id])
    factory: Mapped[Factory] = relationship(back_populates="memberships", foreign_keys=[factory_id])
    role: Mapped[Role] = relationship(
        back_populates="memberships",
        primaryjoin=lambda: and_(
            Role.id == foreign(Membership.role_id), Role.factory_id == Membership.factory_id
        ),
        foreign_keys=[role_id],
    )


class RolePermission(Base):
    __tablename__ = "role_permissions"
    __table_args__ = (
        UniqueConstraint("role_id", "permission_id", name="uq_role_permissions_pair"),
        ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name="fk_role_permissions_role", ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["permission_id"],
            ["permissions.id"],
            name="fk_role_permissions_permission",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    role_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    permission_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)

    role: Mapped[Role] = relationship(back_populates="role_permissions")
    permission: Mapped[Permission] = relationship(back_populates="role_permissions")


if TYPE_CHECKING:
    from app.models.auth import AuthSession, OperatorSession
    from app.models.audit import AuditLog
    from app.models.compensation import (
        CompensationAdjustment,
        CompensationRule,
        CompensationStatement,
        Payment,
    )
    from app.models.notifications import Notification
    from app.models.operator_auth import OperatorAuthThrottle
    from app.models.production import (
        Batch,
        BatchTemplate,
        BatchVariant,
        Contribution,
        Operation,
        OperationNote,
        OperationVariant,
        Operator,
        Terminal,
    )
