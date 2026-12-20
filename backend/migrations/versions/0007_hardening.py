"""Hardening: Factory and membership checks, indexes, and a named capacity rejection.

Revision ID: 0007_hardening
Revises: 0006_factory_creation
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_hardening"
down_revision = "0006_factory_creation"
branch_labels = None
depends_on = None

REQUIRED_TABLES = (
    "factories", "memberships", "audit_logs", "factory_creation_requests",
    "contributions", "operation_variants",
)

# Run first. Rows are never changed here: whoever owns the data decides what they become.
INVALID_ROWS_SQL = r"""
    SELECT source, total FROM (
        SELECT 'factories with a blank name' AS source, count(*) AS total
          FROM factories WHERE name !~ '\S'
        UNION ALL
        SELECT 'factories with an unknown status', count(*)
          FROM factories WHERE status NOT IN ('ACTIVE', 'INACTIVE')
        UNION ALL
        SELECT 'memberships with an unknown status', count(*)
          FROM memberships WHERE status NOT IN ('ACTIVE', 'INACTIVE')
    ) AS checks
    WHERE total > 0
"""

SCHEMA_DDL = (
    r"ALTER TABLE factories ADD CONSTRAINT ck_factories_name_not_blank CHECK (name ~ '\S')",
    "ALTER TABLE factories ADD CONSTRAINT ck_factories_status CHECK (status IN ('ACTIVE', 'INACTIVE'))",
    "ALTER TABLE memberships ADD CONSTRAINT ck_memberships_status CHECK (status IN ('ACTIVE', 'INACTIVE'))",
    "CREATE INDEX ix_memberships_factory_role ON memberships (factory_id, role_id)",
    "CREATE INDEX ix_audit_logs_factory_created ON audit_logs (factory_id, created_at)",
    "CREATE INDEX ix_factory_creation_requests_expires_at ON factory_creation_requests (expires_at)",
)

FUNCTION_DDL = (
    r"""
    CREATE OR REPLACE FUNCTION traza_check_contribution_capacity()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        capacity bigint;
        active_total numeric;
        excluded_id uuid := NULL;
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        IF TG_OP = 'UPDATE' THEN
            excluded_id := OLD.id;
        END IF;

        SELECT target_quantity INTO capacity
          FROM operation_variants WHERE id = NEW.operation_variant_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'operation variant does not exist' USING ERRCODE = '23503';
        END IF;
        SELECT coalesce(sum(quantity), 0) INTO active_total
          FROM contributions
         WHERE operation_variant_id = NEW.operation_variant_id
           AND status = 'ACTIVE'
           AND id IS DISTINCT FROM excluded_id;
        IF NEW.status = 'ACTIVE' THEN
            active_total := active_total + NEW.quantity;
        END IF;
        IF active_total > capacity THEN
            RAISE EXCEPTION 'active contributions exceed operation variant capacity (%)', capacity
                USING ERRCODE = '23514', CONSTRAINT = 'ck_contributions_capacity';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza hardening migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError("Refusing hardening migration; required tables are missing: " + ", ".join(sorted(missing)))
    options = {"no_parameters": True}
    invalid = bind.exec_driver_sql(INVALID_ROWS_SQL, execution_options=options).fetchall()
    if invalid:
        found = ", ".join(f"{source}: {total}" for source, total in invalid)
        raise RuntimeError(f"Refusing hardening migration; no data was changed. Fix first: {found}")
    for statement in SCHEMA_DDL + FUNCTION_DDL:
        bind.exec_driver_sql(statement, execution_options=options)


def downgrade() -> None:
    raise RuntimeError("Automatic hardening downgrade is disabled; it would remove integrity guards.")
