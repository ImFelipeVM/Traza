"""Invitations to join a Factory, and the membership origin guard.

Revision ID: 0008_invitations
Revises: 0007_hardening
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_invitations"
down_revision = "0007_hardening"
branch_labels = None
depends_on = None

REQUIRED_TABLES = ("users", "factories", "roles", "memberships")

SCHEMA_DDL = (
    """
    CREATE TABLE factory_invitations (
        id UUID NOT NULL DEFAULT gen_random_uuid(),
        factory_id UUID NOT NULL,
        invited_email VARCHAR(254) NOT NULL,
        role_id UUID,
        role_name VARCHAR NOT NULL,
        invited_by_user_id UUID NOT NULL,
        status VARCHAR NOT NULL DEFAULT 'PENDING',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        resolved_at TIMESTAMPTZ,
        resolved_by_user_id UUID,
        membership_id UUID,
        PRIMARY KEY (id),
        CONSTRAINT ck_factory_invitations_status CHECK (status IN ('PENDING', 'ACCEPTED', 'REJECTED', 'REVOKED', 'EXPIRED')),
        CONSTRAINT ck_factory_invitations_email_normalized CHECK (invited_email <> '' AND invited_email = lower(btrim(invited_email))),
        CONSTRAINT ck_factory_invitations_expiry CHECK (expires_at > created_at),
        CONSTRAINT ck_factory_invitations_open_role CHECK (role_id IS NOT NULL OR status <> 'PENDING'),
        CONSTRAINT ck_factory_invitations_resolved_at CHECK ((status = 'PENDING') = (resolved_at IS NULL)),
        CONSTRAINT ck_factory_invitations_resolved_by CHECK ((status IN ('ACCEPTED', 'REJECTED', 'REVOKED')) = (resolved_by_user_id IS NOT NULL)),
        CONSTRAINT ck_factory_invitations_membership CHECK ((status = 'ACCEPTED') = (membership_id IS NOT NULL)),
        CONSTRAINT fk_factory_invitations_factory FOREIGN KEY (factory_id) REFERENCES factories (id) ON DELETE RESTRICT,
        CONSTRAINT fk_factory_invitations_role FOREIGN KEY (role_id, factory_id) REFERENCES roles (id, factory_id) ON DELETE RESTRICT,
        CONSTRAINT fk_factory_invitations_inviter FOREIGN KEY (invited_by_user_id, factory_id) REFERENCES memberships (user_id, factory_id) ON DELETE RESTRICT,
        CONSTRAINT fk_factory_invitations_resolver FOREIGN KEY (resolved_by_user_id) REFERENCES users (id) ON DELETE RESTRICT,
        CONSTRAINT fk_factory_invitations_membership FOREIGN KEY (membership_id, factory_id) REFERENCES memberships (id, factory_id) ON DELETE RESTRICT
    )
    """,
    "CREATE UNIQUE INDEX uq_factory_invitations_pending ON factory_invitations (factory_id, invited_email) WHERE status = 'PENDING'",
    "CREATE INDEX ix_factory_invitations_email_status ON factory_invitations (invited_email, status)",
)

FUNCTION_DDL = (
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_membership_origin()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        origin text;
    BEGIN
        origin := coalesce(current_setting('traza.membership_origin', true), '');
        IF origin = 'factory_creation' THEN
            -- Only the first membership of a Factory, and it must hold the Owner role.
            IF EXISTS (SELECT 1 FROM memberships WHERE factory_id = NEW.factory_id)
               OR NOT EXISTS (
                   SELECT 1 FROM roles
                    WHERE id = NEW.role_id AND factory_id = NEW.factory_id AND system_key = 'OWNER'
               ) THEN
                RAISE EXCEPTION 'a Factory creation adds only its first Owner membership'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_memberships_origin';
            END IF;
            RETURN NEW;
        ELSIF origin = 'invitation' THEN
            -- An open, unexpired invitation to this account's e-mail, for this Factory and role.
            IF NOT EXISTS (
                SELECT 1
                  FROM factory_invitations i
                  JOIN users u ON lower(btrim(u.email)) = i.invited_email
                 WHERE u.id = NEW.user_id
                   AND i.factory_id = NEW.factory_id
                   AND i.role_id = NEW.role_id
                   AND i.status = 'PENDING'
                   AND i.expires_at > now()
            ) THEN
                RAISE EXCEPTION 'no open invitation allows this membership'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_memberships_origin';
            END IF;
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'a membership is created only by Factory creation or an accepted invitation'
            USING ERRCODE = '23514', CONSTRAINT = 'ck_memberships_origin';
    END;
    $$
    """,
)

TRIGGER_DDL = (
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON factory_invitations",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON factory_invitations FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_membership_origin ON memberships",
    "CREATE TRIGGER traza_membership_origin BEFORE INSERT ON memberships FOR EACH ROW EXECUTE FUNCTION traza_guard_membership_origin()",
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza invitations migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError("Refusing invitations migration; required tables are missing: " + ", ".join(sorted(missing)))
    for statement in SCHEMA_DDL + FUNCTION_DDL + TRIGGER_DDL:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def downgrade() -> None:
    raise RuntimeError("Automatic invitations downgrade is disabled; it would delete records.")
