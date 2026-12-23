"""Production templates: revision, rules of the stored form, unique names and an optional customer.

Revision ID: 0011_batch_templates
Revises: 0010_production

Production templates (extension of Block 9): ``batch_templates`` gets ``revision`` (protection against two
administrators overwriting each other), CHECKs on what the stored form must look like, a unique name per
Factory (case-insensitive) and an identity guard; ``batches.customer_name`` stops being required, because
the customer is optional in templates and in production orders. Before creating anything it runs read-only
checks and aborts, naming only counts, when the data would break a new rule; it never corrects data.
Never apply it to a real database without Felipe's explicit approval.
"""

import sqlalchemy as sa
from alembic import op

revision = "0011_batch_templates"
down_revision = "0010_production"
branch_labels = None
depends_on = None

REQUIRED_TABLES = ("factories", "batches", "batch_templates")

CONFIGURATION_RULE = (
    "jsonb_typeof(default_configuration) = 'object' "
    "AND coalesce(jsonb_typeof(default_configuration -> 'schema_version') = 'number', false) "
    "AND coalesce((default_configuration ->> 'schema_version') ~ '^[1-9][0-9]{0,8}$', false)"
)
# The form is limited to 256 KB compact; PostgreSQL prints jsonb with spaces, hence the margin.
SIZE_RULE = "octet_length(default_configuration::text) <= 393216"

# Read-only checks: each returns the number of rows that would break the new rule.
PRECHECKS = (
    ("templates whose configuration is not a JSON object with a positive whole schema_version",
     f"SELECT count(*) FROM batch_templates WHERE NOT coalesce(({CONFIGURATION_RULE}), false)"),
    ("templates whose configuration is larger than 384 KB",
     "SELECT count(*) FROM batch_templates WHERE octet_length(default_configuration::text) > 393216"),
    ("production orders whose customer name is blank",
     "SELECT count(*) FROM batches WHERE customer_name IS NOT NULL AND btrim(customer_name) = ''"),
    ("templates with an empty name",
     "SELECT count(*) FROM batch_templates WHERE btrim(name) = ''"),
    ("templates with an empty reference",
     "SELECT count(*) FROM batch_templates WHERE btrim(reference_code) = ''"),
    ("template names that repeat inside a Factory, ignoring case",
     """SELECT count(*) FROM (
            SELECT 1 FROM batch_templates GROUP BY factory_id, lower(name) HAVING count(*) > 1) repeated"""),
)

CONSTRAINT_DDL = (
    # A constant DEFAULT fills the existing rows without firing any row trigger; it stays as the
    # default of new rows.
    "ALTER TABLE batch_templates ADD COLUMN revision INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE batch_templates ADD CONSTRAINT ck_batch_templates_revision CHECK (revision >= 1)",
    "ALTER TABLE batch_templates ADD CONSTRAINT ck_batch_templates_name CHECK (btrim(name) <> '')",
    "ALTER TABLE batch_templates ADD CONSTRAINT ck_batch_templates_reference CHECK (btrim(reference_code) <> '')",
    f"ALTER TABLE batch_templates ADD CONSTRAINT ck_batch_templates_configuration CHECK ({CONFIGURATION_RULE})",
    f"ALTER TABLE batch_templates ADD CONSTRAINT ck_batch_templates_size CHECK ({SIZE_RULE})",
    # The customer is optional: no customer is NULL, never an empty or blank text.
    "ALTER TABLE batches ALTER COLUMN customer_name DROP NOT NULL",
    "ALTER TABLE batches ADD CONSTRAINT ck_batches_customer_name CHECK (customer_name IS NULL OR btrim(customer_name) <> '')",
)

INDEX_DDL = (
    "CREATE UNIQUE INDEX uq_batch_templates_factory_name ON batch_templates (factory_id, lower(name))",
    # Counts of the OperationVariant rows of one order (limit trigger below).
    "CREATE INDEX ix_operation_variants_batch ON operation_variants (batch_id)",
)

FUNCTION_DDL = (
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_batch_template_identity()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.id IS DISTINCT FROM OLD.id OR NEW.factory_id IS DISTINCT FROM OLD.factory_id THEN
            RAISE EXCEPTION 'a production template keeps its identity and Factory'
                USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_check_operation_limit()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        one_batch uuid;
    BEGIN
        FOR one_batch IN SELECT DISTINCT batch_id FROM inserted_operations ORDER BY batch_id LOOP
            PERFORM pg_advisory_xact_lock(hashtextextended('traza.batch_limits.' || one_batch::text, 0));
            IF (SELECT count(*) FROM operations WHERE batch_id = one_batch) > 100 THEN
                RAISE EXCEPTION 'a production order allows at most 100 operations'
                    USING ERRCODE = '23514';
            END IF;
        END LOOP;
        RETURN NULL;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_check_operation_variant_limit()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        one_batch uuid;
    BEGIN
        FOR one_batch IN SELECT DISTINCT batch_id FROM inserted_operation_variants ORDER BY batch_id LOOP
            PERFORM pg_advisory_xact_lock(hashtextextended('traza.batch_limits.' || one_batch::text, 0));
            IF (SELECT count(*) FROM operation_variants WHERE batch_id = one_batch) > 5000 THEN
                RAISE EXCEPTION 'a production order allows at most 5000 operation variants'
                    USING ERRCODE = '23514';
            END IF;
        END LOOP;
        RETURN NULL;
    END;
    $$
    """,
)

TRIGGER_DDL = (
    "DROP TRIGGER IF EXISTS traza_batch_template_identity ON batch_templates",
    "CREATE TRIGGER traza_batch_template_identity BEFORE UPDATE ON batch_templates FOR EACH ROW EXECUTE FUNCTION traza_guard_batch_template_identity()",
    "DROP TRIGGER IF EXISTS traza_operation_limit ON operations",
    "CREATE TRIGGER traza_operation_limit AFTER INSERT ON operations REFERENCING NEW TABLE AS inserted_operations FOR EACH STATEMENT EXECUTE FUNCTION traza_check_operation_limit()",
    "DROP TRIGGER IF EXISTS traza_operation_variant_limit ON operation_variants",
    "CREATE TRIGGER traza_operation_variant_limit AFTER INSERT ON operation_variants REFERENCING NEW TABLE AS inserted_operation_variants FOR EACH STATEMENT EXECUTE FUNCTION traza_check_operation_variant_limit()",
)


def _run(bind, statements) -> None:
    for statement in statements:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza production templates migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError(
            "Refusing production templates migration; required tables are missing: " + ", ".join(sorted(missing))
        )
    if "revision" in {column["name"] for column in inspector.get_columns("batch_templates", schema=target_schema)}:
        raise RuntimeError("Refusing production templates migration; it appears to be applied already")
    if "batch_code_counters" not in existing:
        raise RuntimeError("Refusing production templates migration; 0010_production is not applied")

    # Read-only checks first: nothing changes unless every one of them is clean.
    problems = []
    for description, query in PRECHECKS:
        found = bind.scalar(sa.text(query))
        if found:
            problems.append(f"{found} {description}")
    if problems:
        raise RuntimeError(
            "Refusing production templates migration; review these records (none was changed): "
            + "; ".join(problems)
        )

    _run(bind, CONSTRAINT_DDL)
    _run(bind, INDEX_DDL)
    _run(bind, FUNCTION_DDL + TRIGGER_DDL)


def downgrade() -> None:
    raise RuntimeError(
        "Automatic production templates downgrade is disabled; it would discard template revisions "
        "and could not restore a required customer."
    )
