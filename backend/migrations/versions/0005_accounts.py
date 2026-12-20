"""Accounts: a display name and an email that is unique ignoring case.

Revision ID: 0005_accounts
Revises: 0004_lifecycle
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_accounts"
down_revision = "0004_lifecycle"
branch_labels = None
depends_on = None

REQUIRED_TABLES = ("users",)

DUPLICATE_EMAILS_SQL = (
    "SELECT lower(btrim(email)) FROM users GROUP BY lower(btrim(email)) HAVING count(*) > 1"
)

SCHEMA_DDL = (
    "ALTER TABLE users ADD COLUMN display_name VARCHAR",
    "UPDATE users SET display_name = COALESCE(NULLIF(btrim(split_part(email, '@', 1)), ''), 'User') "
    "WHERE display_name IS NULL",
    "ALTER TABLE users ALTER COLUMN display_name SET NOT NULL",
    "ALTER TABLE users ADD CONSTRAINT ck_users_display_name_not_blank CHECK (btrim(display_name) <> '')",
    "CREATE UNIQUE INDEX uq_users_email_normalized ON users (lower(btrim(email)))",

)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza accounts migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError("Refusing accounts migration; required tables are missing: " + ", ".join(sorted(missing)))
    duplicated = bind.exec_driver_sql(DUPLICATE_EMAILS_SQL).fetchall()
    if duplicated:
        raise RuntimeError(
            f"Refusing accounts migration; {len(duplicated)} email(s) differ only by case or spaces. "
            "Resolve them manually first; no data was changed."
        )
    for statement in SCHEMA_DDL:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def downgrade() -> None:
    raise RuntimeError(
        "Automatic accounts downgrade is disabled; removing the unique index needs a reviewed procedure."
    )
