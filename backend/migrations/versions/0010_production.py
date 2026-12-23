"""Production: batch codes, order and operation states, request identifiers and indexes.

Revision ID: 0010_production
Revises: 0009_operators_terminals

Block 9 (production): CHECKs of states, the batch code counter, ``client_request_id`` on
contributions, the guards of order and operation states, targets and availability, and the
indexes. Before creating anything it runs read-only checks and aborts, naming only counts,
when the data would break a new rule; it never corrects data. Never apply it to a real
database without Felipe's explicit approval; it takes exclusive table locks and rewrites
``contributions`` while it runs.
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_production"
down_revision = "0009_operators_terminals"
branch_labels = None
depends_on = None

REQUIRED_TABLES = (
    "factories", "users", "batches", "batch_variants", "operations", "operation_variants",
    "contributions", "operation_notes",
)

# Read-only checks: each returns the number of rows that would break the new rule.
PRECHECKS = (
    ("batches with a status other than OPEN, CLOSED or CANCELLED",
     "SELECT count(*) FROM batches WHERE status NOT IN ('OPEN', 'CLOSED', 'CANCELLED')"),
    ("operations with a status other than OPEN, CLOSED or CANCELLED",
     "SELECT count(*) FROM operations WHERE status NOT IN ('OPEN', 'CLOSED', 'CANCELLED')"),
    ("LOT-n codes whose number repeats inside a Factory (for example LOT-1 and LOT-000001)",
     """SELECT count(*) FROM (
            SELECT factory_id, substring(batch_code from '^LOT-([0-9]{1,18})$')::bigint AS n
              FROM batches WHERE batch_code ~ '^LOT-[0-9]{1,18}$'
             GROUP BY 1, 2 HAVING count(*) > 1) repeated"""),
    ("operation variants whose target is above the quantity of their batch variant",
     """SELECT count(*) FROM operation_variants ov
          JOIN batch_variants bv ON bv.id = ov.batch_variant_id
         WHERE ov.target_quantity > bv.quantity"""),
    ("CANCELLED operations or production orders that still have ACTIVE contributions",
     """SELECT count(DISTINCT x.id) FROM (
            SELECT o.id FROM operations o
              JOIN operation_variants ov ON ov.operation_id = o.id
              JOIN contributions c ON c.operation_variant_id = ov.id AND c.status = 'ACTIVE'
             WHERE o.status = 'CANCELLED'
            UNION ALL
            SELECT b.id FROM batches b
              JOIN operation_variants ov ON ov.batch_id = b.id
              JOIN contributions c ON c.operation_variant_id = ov.id AND c.status = 'ACTIVE'
             WHERE b.status = 'CANCELLED') x"""),
    ("LOT-n codes with more than 18 digits",
     "SELECT count(*) FROM batches WHERE batch_code ~ '^LOT-[0-9]{19,}$'"),
)

NEW_TABLE_DDL = (
    """
    CREATE TABLE batch_code_counters (
        factory_id UUID NOT NULL,
        last_value BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (factory_id),
        CONSTRAINT fk_batch_code_counters_factory FOREIGN KEY (factory_id) REFERENCES factories (id) ON DELETE RESTRICT,
        CONSTRAINT ck_batch_code_counters_value CHECK (last_value >= 0)
    )
    """,
    # Seeded from the codes that already follow the LOT-n form; other formats are left alone.
    """
    INSERT INTO batch_code_counters (factory_id, last_value)
    SELECT factory_id, max(substring(batch_code from '^LOT-([0-9]{1,18})$')::bigint)
      FROM batches WHERE batch_code ~ '^LOT-[0-9]{1,18}$' GROUP BY factory_id
    """,
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON batch_code_counters",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON batch_code_counters FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
)

CONSTRAINT_DDL = (
    "ALTER TABLE batches ADD CONSTRAINT ck_batches_status CHECK (status IN ('OPEN', 'CLOSED', 'CANCELLED'))",
    "ALTER TABLE operations ADD CONSTRAINT ck_operations_status CHECK (status IN ('OPEN', 'CLOSED', 'CANCELLED'))",
    # A DEFAULT fills the existing rows without firing any row trigger (an UPDATE would hit the
    # audit trigger and the Factory write barrier); it is removed right after.
    "ALTER TABLE contributions ADD COLUMN client_request_id UUID NOT NULL DEFAULT gen_random_uuid()",
    "ALTER TABLE contributions ALTER COLUMN client_request_id DROP DEFAULT",
    "ALTER TABLE contributions ADD CONSTRAINT uq_contributions_factory_request UNIQUE (factory_id, client_request_id)",
)

INDEX_DDL = (
    "DROP INDEX ix_contributions_variant_status",
    "CREATE INDEX ix_contributions_variant_status ON contributions (operation_variant_id, status) INCLUDE (quantity)",
    "CREATE INDEX ix_contributions_active_operator_time ON contributions (factory_id, operator_id, registered_at) WHERE status = 'ACTIVE'",
    "CREATE INDEX ix_batches_factory_status_created ON batches (factory_id, status, created_at, id)",
    "CREATE INDEX ix_operations_batch_status ON operations (batch_id, status)",
    "CREATE INDEX ix_operation_notes_operation_created ON operation_notes (operation_id, created_at)",
)

FUNCTION_DDL = (
    r"""
    CREATE OR REPLACE FUNCTION traza_check_contribution_update()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF to_jsonb(OLD) IS NOT DISTINCT FROM to_jsonb(NEW) THEN
            RETURN NEW;
        END IF;
        IF OLD.id IS DISTINCT FROM NEW.id OR OLD.factory_id IS DISTINCT FROM NEW.factory_id
           OR OLD.client_request_id IS DISTINCT FROM NEW.client_request_id THEN
            RAISE EXCEPTION 'contribution identity and factory are immutable' USING ERRCODE = '55000';
        END IF;
        -- A contribution already in a compensation statement is not changed. Through the services the
        -- contribution is taken FOR UPDATE first, which waits for a concurrent statement line (its foreign
        -- key holds KEY SHARE on the contribution), and this check then sees the committed line. A direct
        -- UPDATE only takes NO KEY UPDATE, which does not wait for an uncommitted line, so the statement
        -- generator (Block 10) must lock the contributions before inserting its lines.
        IF EXISTS (SELECT 1 FROM compensation_statement_items WHERE contribution_id = OLD.id) THEN
            RAISE EXCEPTION 'a contribution already in a compensation statement cannot be changed here'
                USING ERRCODE = '55000';
        END IF;
        actor_id := traza_context_actor(OLD.factory_id, 'contributions.correct', true);
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.factory_id, actor_id, 'Contribution', OLD.id,
            CASE WHEN OLD.status IS DISTINCT FROM NEW.status AND NEW.status = 'WITHDRAWN'
                 THEN 'contribution.withdrawn' ELSE 'contribution.corrected' END,
            to_jsonb(OLD), to_jsonb(NEW), reason_text, now()
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_check_contribution_operation_open()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        target_operation uuid;
        target_batch uuid;
        batch_status text;
        operation_status text;
    BEGIN
        -- Availability applies to new ACTIVE contributions. Once accepted,
        -- corrections and withdrawals remain possible after an operation closes.
        -- This early exit must stay: those flows never take an operation or a batch.
        IF TG_OP = 'UPDATE' AND NEW.operation_variant_id = OLD.operation_variant_id
           AND (NEW.status = 'WITHDRAWN' OR OLD.status = 'ACTIVE') THEN
            RETURN NEW;
        END IF;
        IF NEW.status <> 'ACTIVE' THEN
            RETURN NEW;
        END IF;
        SELECT o.id, o.batch_id INTO target_operation, target_batch
          FROM operation_variants ov
          JOIN operations o ON o.id = ov.operation_id
         WHERE ov.id = NEW.operation_variant_id
           AND ov.factory_id = NEW.factory_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'operation variant does not exist in this Factory' USING ERRCODE = '23503';
        END IF;
        -- Shared locks, batch before operation: the service already holds both.
        SELECT status INTO batch_status FROM batches WHERE id = target_batch FOR SHARE;
        IF batch_status <> 'OPEN' THEN
            RAISE EXCEPTION 'contributions are accepted only for OPEN production orders' USING ERRCODE = '23514';
        END IF;
        SELECT status INTO operation_status FROM operations WHERE id = target_operation FOR SHARE;
        IF operation_status <> 'OPEN' THEN
            RAISE EXCEPTION 'contributions are accepted only for OPEN operations' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_batch_identity()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.id IS DISTINCT FROM OLD.id
           OR NEW.factory_id IS DISTINCT FROM OLD.factory_id
           OR NEW.batch_code IS DISTINCT FROM OLD.batch_code
           OR NEW.created_by IS DISTINCT FROM OLD.created_by THEN
            RAISE EXCEPTION 'a batch keeps its identity, code, Factory and creator'
                USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_batch_status()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        pending uuid[];
        action_name text;
        new_state jsonb := jsonb_build_object('status', NEW.status);
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
            RETURN NEW;
        END IF;
        IF NOT (
            (OLD.status = 'OPEN' AND NEW.status IN ('CLOSED', 'CANCELLED'))
            OR (OLD.status = 'CLOSED' AND NEW.status = 'OPEN')
        ) THEN
            RAISE EXCEPTION 'this change of state of a production order is not allowed'
                USING ERRCODE = '55000';
        END IF;
        SELECT coalesce(array_agg(id ORDER BY id), '{}') INTO pending
          FROM operations WHERE batch_id = OLD.id AND status = 'OPEN';
        IF NEW.status = 'CLOSED' THEN
            action_name := 'batch.closed';
            new_state := new_state || jsonb_build_object('pending_operations', to_jsonb(pending));
        ELSIF NEW.status = 'OPEN' THEN
            action_name := 'batch.reopened';
        ELSE
            action_name := 'batch.cancelled';
            IF EXISTS (
                SELECT 1 FROM operation_variants ov
                  JOIN contributions c ON c.operation_variant_id = ov.id AND c.status = 'ACTIVE'
                 WHERE ov.batch_id = OLD.id
            ) THEN
                RAISE EXCEPTION 'a production order with active contributions cannot be cancelled'
                    USING ERRCODE = '23514';
            END IF;
        END IF;
        -- Closing an order with pending operations needs a note; reopening and cancelling need a reason.
        actor_id := traza_context_actor(
            OLD.factory_id, 'operations.manage', NEW.status <> 'CLOSED' OR cardinality(pending) > 0);
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.factory_id, actor_id, 'Batch', OLD.id, action_name,
            jsonb_build_object('status', OLD.status), new_state, reason_text, now()
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operation_insert()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        batch_status text;
    BEGIN
        IF NEW.status <> 'OPEN' THEN
            RAISE EXCEPTION 'an operation is created OPEN' USING ERRCODE = '23514';
        END IF;
        SELECT status INTO batch_status
          FROM batches WHERE id = NEW.batch_id AND factory_id = NEW.factory_id FOR SHARE;
        IF batch_status IS DISTINCT FROM 'OPEN' THEN
            RAISE EXCEPTION 'an operation is created only in an OPEN production order'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operation_status()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        batch_status text;
        action_name text;
        new_state jsonb := jsonb_build_object('status', NEW.status);
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
            RETURN NEW;
        END IF;
        IF NOT (
            (OLD.status = 'OPEN' AND NEW.status IN ('CLOSED', 'CANCELLED'))
            OR (OLD.status = 'CLOSED' AND NEW.status = 'OPEN')
        ) THEN
            RAISE EXCEPTION 'this change of state of an operation is not allowed'
                USING ERRCODE = '55000';
        END IF;
        IF NEW.status = 'CLOSED' THEN
            action_name := 'operation.closed';
            new_state := new_state || jsonb_build_object('remaining_quantity', (
                SELECT coalesce(sum(ov.target_quantity), 0) - coalesce((
                    SELECT sum(c.quantity) FROM contributions c
                      JOIN operation_variants x ON x.id = c.operation_variant_id
                     WHERE x.operation_id = OLD.id AND c.status = 'ACTIVE'), 0)
                  FROM operation_variants ov WHERE ov.operation_id = OLD.id));
        ELSIF NEW.status = 'OPEN' THEN
            action_name := 'operation.reopened';
            SELECT status INTO batch_status FROM batches WHERE id = OLD.batch_id FOR SHARE;
            IF batch_status IS DISTINCT FROM 'OPEN' THEN
                RAISE EXCEPTION 'an operation is reopened only while its production order is OPEN'
                    USING ERRCODE = '23514';
            END IF;
        ELSE
            action_name := 'operation.cancelled';
            IF EXISTS (
                SELECT 1 FROM operation_variants ov
                  JOIN contributions c ON c.operation_variant_id = ov.id AND c.status = 'ACTIVE'
                 WHERE ov.operation_id = OLD.id
            ) THEN
                RAISE EXCEPTION 'an operation with active contributions cannot be cancelled'
                    USING ERRCODE = '23514';
            END IF;
        END IF;
        actor_id := traza_context_actor(OLD.factory_id, 'operations.manage', true);
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.factory_id, actor_id, 'Operation', OLD.id, action_name,
            jsonb_build_object('status', OLD.status), new_state, reason_text, now()
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operation_variant_target()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        variant_quantity bigint;
    BEGIN
        SELECT quantity INTO variant_quantity FROM batch_variants WHERE id = NEW.batch_variant_id FOR SHARE;
        IF variant_quantity IS NULL OR NEW.target_quantity > variant_quantity THEN
            RAISE EXCEPTION 'the target of an operation cannot exceed the quantity of its variant'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_operation_variants_target_within_variant';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_batch_variant_floor()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        highest bigint;
    BEGIN
        PERFORM 1 FROM operation_variants WHERE batch_variant_id = NEW.id FOR SHARE;
        SELECT max(target_quantity) INTO highest FROM operation_variants WHERE batch_variant_id = NEW.id;
        IF highest IS NOT NULL AND NEW.quantity < highest THEN
            RAISE EXCEPTION 'a variant cannot hold less than the largest target set on it'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_batch_variants_quantity_covers_targets';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)

TRIGGER_DDL = (
    "DROP TRIGGER IF EXISTS traza_batch_identity ON batches",
    "CREATE TRIGGER traza_batch_identity BEFORE UPDATE ON batches FOR EACH ROW EXECUTE FUNCTION traza_guard_batch_identity()",
    "DROP TRIGGER IF EXISTS traza_batch_status_guard ON batches",
    "CREATE TRIGGER traza_batch_status_guard BEFORE UPDATE OF status ON batches FOR EACH ROW EXECUTE FUNCTION traza_guard_batch_status()",
    "DROP TRIGGER IF EXISTS traza_operation_insert_guard ON operations",
    "CREATE TRIGGER traza_operation_insert_guard BEFORE INSERT ON operations FOR EACH ROW EXECUTE FUNCTION traza_guard_operation_insert()",
    "DROP TRIGGER IF EXISTS traza_operation_status_guard ON operations",
    "CREATE TRIGGER traza_operation_status_guard BEFORE UPDATE OF status ON operations FOR EACH ROW EXECUTE FUNCTION traza_guard_operation_status()",
    "DROP TRIGGER IF EXISTS traza_operation_variant_target_guard ON operation_variants",
    "CREATE TRIGGER traza_operation_variant_target_guard BEFORE INSERT OR UPDATE OF target_quantity, batch_variant_id ON operation_variants FOR EACH ROW EXECUTE FUNCTION traza_guard_operation_variant_target()",
    "DROP TRIGGER IF EXISTS traza_batch_variant_quantity_floor ON batch_variants",
    "CREATE TRIGGER traza_batch_variant_quantity_floor BEFORE UPDATE OF quantity ON batch_variants FOR EACH ROW EXECUTE FUNCTION traza_guard_batch_variant_floor()",
)


def _run(bind, statements) -> None:
    for statement in statements:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza production migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError(
            "Refusing production migration; required tables are missing: " + ", ".join(sorted(missing))
        )
    columns = {column["name"] for column in sa.inspect(bind).get_columns("contributions", schema=target_schema)}
    if "client_request_id" in columns or "batch_code_counters" in existing:
        raise RuntimeError("Refusing production migration; part of it appears to be applied already")

    # Read-only checks first: nothing changes unless every one of them is clean.
    problems = []
    for description, query in PRECHECKS:
        found = bind.scalar(sa.text(query))
        if found:
            problems.append(f"{found} {description}")
    if problems:
        raise RuntimeError(
            "Refusing production migration; review these records (none was changed): " + "; ".join(problems)
        )

    _run(bind, NEW_TABLE_DDL)
    _run(bind, CONSTRAINT_DDL)
    _run(bind, INDEX_DDL)
    _run(bind, FUNCTION_DDL + TRIGGER_DDL)


def downgrade() -> None:
    raise RuntimeError(
        "Automatic production downgrade is disabled; it would destroy request identifiers and history."
    )
