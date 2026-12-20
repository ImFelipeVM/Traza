"""Factory creation: idempotency records for POST /factories.

Revision ID: 0006_factory_creation
Revises: 0005_accounts
"""

import sqlalchemy as sa
from alembic import op

revision = "0006_factory_creation"
down_revision = "0005_accounts"
branch_labels = None
depends_on = None

REQUIRED_TABLES = ("users", "factories")

SCHEMA_DDL = (
    """
    CREATE TABLE factory_creation_requests (
        user_id UUID NOT NULL,
        idempotency_key VARCHAR(200) NOT NULL,
        request_hash VARCHAR(64) NOT NULL,
        created_factory_id UUID,
        response JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        CONSTRAINT pk_factory_creation_requests PRIMARY KEY (user_id, idempotency_key),
        CONSTRAINT fk_factory_creation_requests_user FOREIGN KEY (user_id)
            REFERENCES users (id) ON DELETE RESTRICT,
        CONSTRAINT fk_factory_creation_requests_factory FOREIGN KEY (created_factory_id)
            REFERENCES factories (id) ON DELETE RESTRICT
    )
    """,
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza factory creation migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError(
            "Refusing factory creation migration; required tables are missing: " + ", ".join(sorted(missing))
        )
    for statement in SCHEMA_DDL:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def downgrade() -> None:
    raise RuntimeError("Automatic factory creation downgrade is disabled; it would delete records.")
