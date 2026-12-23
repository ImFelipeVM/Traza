"""PostgreSQL guards of Block 9: order and operation states, targets, availability.

The text has no percent sign, so the same statements run through SQLAlchemy ``DDL``
(test schemas) and through Alembic with ``no_parameters`` (migration 0010).

Lock rules these functions obey (Block 9 lock clarification, section 3):
 * the global order is session or membership -> batch -> operation -> BatchVariant ->
   contribution -> operator -> terminal -> OperationVariant, and the Factory only in share mode;
 * a trigger never asks for a batch ``FOR UPDATE`` (that would raise a share lock to exclusive and
   make two target changes in different operations wait for each other): batches are read
   ``FOR SHARE`` and only after the service holds them;
 * the early exit of withdrawals and quantity corrections stays: they never take an operation or batch.
"""

FUNCTIONS = (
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
)

TRIGGERS = (
    "DROP TRIGGER IF EXISTS traza_batch_identity ON batches",
    "CREATE TRIGGER traza_batch_identity BEFORE UPDATE ON batches FOR EACH ROW EXECUTE FUNCTION traza_guard_batch_identity()",
)

FUNCTIONS += (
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

TRIGGERS += (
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

# Production templates (migration 0011): a template keeps its identity and Factory, so no flow
# can move it to another Factory. Its other columns change through the service (revision check).
FUNCTIONS += (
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
)

TRIGGERS += (
    "DROP TRIGGER IF EXISTS traza_batch_template_identity ON batch_templates",
    "CREATE TRIGGER traza_batch_template_identity BEFORE UPDATE ON batch_templates FOR EACH ROW EXECUTE FUNCTION traza_guard_batch_template_identity()",
)

# Limits per production order (100 operations, 5000 OperationVariant rows). The statement-level
# trigger runs after the rows are inserted, takes one advisory lock per order (the same key for both
# tables, released at the end of the transaction) and only then counts, so two concurrent inserts into
# one order cannot both pass a count that neither sees. The lock is the last one a flow takes: no flow
# asks for another row lock while it holds it, except the audit entry that finishes the statement group.
FUNCTIONS += (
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

TRIGGERS += (
    "DROP TRIGGER IF EXISTS traza_operation_limit ON operations",
    "CREATE TRIGGER traza_operation_limit AFTER INSERT ON operations REFERENCING NEW TABLE AS inserted_operations FOR EACH STATEMENT EXECUTE FUNCTION traza_check_operation_limit()",
    "DROP TRIGGER IF EXISTS traza_operation_variant_limit ON operation_variants",
    "CREATE TRIGGER traza_operation_variant_limit AFTER INSERT ON operation_variants REFERENCING NEW TABLE AS inserted_operation_variants FOR EACH STATEMENT EXECUTE FUNCTION traza_check_operation_variant_limit()",
)
