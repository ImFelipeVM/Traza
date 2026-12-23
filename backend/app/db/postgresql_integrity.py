"""PostgreSQL-only integrity guards installed by metadata.create_all().

Alembic does not introspect PostgreSQL trigger functions. A hand-written
migration must carry these functions and triggers before this module is used
against a deployed schema.
"""

from sqlalchemy import DDL, MetaData, event

from app.db import operator_guards, production_guards


# Name the capacity trigger reports, so the API can tell it from other rejections.
CAPACITY_CONSTRAINT = "ck_contributions_capacity"

_FUNCTIONS = (
    r"""
    CREATE OR REPLACE FUNCTION traza_assert_factory_permission(
        p_actor uuid, p_factory uuid, p_permission text
    ) RETURNS void LANGUAGE plpgsql AS $$
    BEGIN
        IF p_actor IS NULL THEN
            RAISE EXCEPTION 'active factory membership with permission %% is required', p_permission
                USING ERRCODE = '42501';
        END IF;
        -- The Owner role holds every permission, including future ones.
        PERFORM 1
          FROM memberships m
          JOIN users u ON u.id = m.user_id AND u.status = 'ACTIVE'
          JOIN roles r ON r.id = m.role_id AND r.factory_id = m.factory_id
                      AND r.system_key = 'OWNER'
         WHERE m.user_id = p_actor
           AND m.factory_id = p_factory
           AND m.status = 'ACTIVE'
         FOR SHARE OF m;
        IF FOUND THEN
            RETURN;
        END IF;
        PERFORM 1
          FROM memberships m
          JOIN users u ON u.id = m.user_id AND u.status = 'ACTIVE'
          JOIN role_permissions rp ON rp.role_id = m.role_id
          JOIN permissions p ON p.id = rp.permission_id
         WHERE m.user_id = p_actor
           AND m.factory_id = p_factory
           AND m.status = 'ACTIVE'
           AND p.code = p_permission
         FOR SHARE OF m, rp, p;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'active factory membership with permission %% is required', p_permission
                USING ERRCODE = '42501';
        END IF;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_context_actor(
        p_factory uuid, p_permission text, p_reason_required boolean
    ) RETURNS uuid LANGUAGE plpgsql AS $$
    DECLARE
        actor_text text := nullif(current_setting('traza.actor_user_id', true), '');
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF actor_text IS NULL THEN
            RAISE EXCEPTION 'transaction audit actor is required' USING ERRCODE = '42501';
        END IF;
        actor_id := actor_text::uuid;
        PERFORM traza_assert_factory_permission(actor_id, p_factory, p_permission);
        IF p_reason_required AND reason_text IS NULL THEN
            RAISE EXCEPTION 'a reason is required for this change' USING ERRCODE = '23514';
        END IF;
        RETURN actor_id;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_lock_batch_variant_parent()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            PERFORM id FROM batches WHERE id = NEW.batch_id FOR UPDATE;
            RETURN NEW;
        ELSIF TG_OP = 'DELETE' THEN
            PERFORM id FROM batches WHERE id = OLD.batch_id FOR UPDATE;
            RETURN OLD;
        END IF;

        IF OLD.batch_id = NEW.batch_id THEN
            PERFORM id FROM batches WHERE id = NEW.batch_id FOR UPDATE;
        ELSIF OLD.batch_id < NEW.batch_id THEN
            PERFORM id FROM batches WHERE id = OLD.batch_id FOR UPDATE;
            PERFORM id FROM batches WHERE id = NEW.batch_id FOR UPDATE;
        ELSE
            PERFORM id FROM batches WHERE id = NEW.batch_id FOR UPDATE;
            PERFORM id FROM batches WHERE id = OLD.batch_id FOR UPDATE;
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_check_batch_variant_total(p_batch uuid)
    RETURNS void LANGUAGE plpgsql AS $$
    DECLARE
        expected_total bigint;
        variant_total numeric;
        variant_count bigint;
    BEGIN
        SELECT total_quantity INTO expected_total FROM batches WHERE id = p_batch;
        IF NOT FOUND THEN
            RETURN;
        END IF;
        SELECT count(*), coalesce(sum(quantity), 0)
          INTO variant_count, variant_total
          FROM batch_variants WHERE batch_id = p_batch;
        IF variant_count < 1 OR variant_total <> expected_total THEN
            RAISE EXCEPTION 'batch %% requires variants summing to total_quantity (%%)', p_batch, expected_total
                USING ERRCODE = '23514';
        END IF;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_validate_batch_variants()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_TABLE_NAME = 'batches' THEN
            IF TG_OP <> 'DELETE' THEN
                PERFORM traza_check_batch_variant_total(NEW.id);
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.id IS DISTINCT FROM NEW.id THEN
                PERFORM traza_check_batch_variant_total(OLD.id);
            END IF;
        ELSE
            IF TG_OP <> 'INSERT' THEN
                PERFORM traza_check_batch_variant_total(OLD.batch_id);
            END IF;
            IF TG_OP <> 'DELETE' AND (TG_OP <> 'UPDATE' OR OLD.batch_id IS DISTINCT FROM NEW.batch_id) THEN
                PERFORM traza_check_batch_variant_total(NEW.batch_id);
            ELSIF TG_OP = 'UPDATE' THEN
                PERFORM traza_check_batch_variant_total(NEW.batch_id);
            END IF;
        END IF;
        RETURN NULL;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_lock_contribution_capacity_parent()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            PERFORM id FROM operation_variants WHERE id = NEW.operation_variant_id FOR UPDATE;
            RETURN NEW;
        ELSIF TG_OP = 'DELETE' THEN
            PERFORM id FROM operation_variants WHERE id = OLD.operation_variant_id FOR UPDATE;
            RETURN OLD;
        END IF;

        IF OLD.operation_variant_id = NEW.operation_variant_id THEN
            PERFORM id FROM operation_variants WHERE id = NEW.operation_variant_id FOR UPDATE;
        ELSIF OLD.operation_variant_id < NEW.operation_variant_id THEN
            PERFORM id FROM operation_variants WHERE id = OLD.operation_variant_id FOR UPDATE;
            PERFORM id FROM operation_variants WHERE id = NEW.operation_variant_id FOR UPDATE;
        ELSE
            PERFORM id FROM operation_variants WHERE id = NEW.operation_variant_id FOR UPDATE;
            PERFORM id FROM operation_variants WHERE id = OLD.operation_variant_id FOR UPDATE;
        END IF;
        RETURN NEW;
    END;
    $$
    """,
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
            RAISE EXCEPTION 'active contributions exceed operation variant capacity (%%)', capacity
                USING ERRCODE = '23514', CONSTRAINT = 'ck_contributions_capacity';
        END IF;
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
    CREATE OR REPLACE FUNCTION traza_check_operation_target()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        active_total numeric;
    BEGIN
        SELECT coalesce(sum(quantity), 0) INTO active_total
          FROM contributions
         WHERE operation_variant_id = NEW.id AND status = 'ACTIVE';
        IF active_total > NEW.target_quantity THEN
            RAISE EXCEPTION 'target quantity cannot be lower than active contributions (%%)', active_total
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_check_statement_item_operator()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        statement_factory uuid;
        statement_operator uuid;
        contribution_factory uuid;
        contribution_operator uuid;
    BEGIN
        SELECT factory_id, operator_id INTO statement_factory, statement_operator
          FROM compensation_statements WHERE id = NEW.statement_id FOR SHARE;
        SELECT factory_id, operator_id INTO contribution_factory, contribution_operator
          FROM contributions WHERE id = NEW.contribution_id FOR SHARE;
        IF statement_factory IS NULL OR contribution_factory IS NULL
           OR statement_factory <> NEW.factory_id OR contribution_factory <> NEW.factory_id
           OR statement_operator <> NEW.operator_id OR contribution_operator <> NEW.operator_id THEN
            RAISE EXCEPTION 'statement item contribution must belong to the statement Operator and Factory'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_check_adjustment()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        statement_factory uuid;
        statement_operator uuid;
        original_amount numeric;
        prior_adjustments numeric;
        actor_id uuid;
        contribution_factory uuid;
        contribution_operator uuid;
    BEGIN
        SELECT factory_id, operator_id, total_amount
          INTO statement_factory, statement_operator, original_amount
          FROM compensation_statements WHERE id = NEW.statement_id FOR UPDATE;
        IF NOT FOUND OR statement_factory <> NEW.factory_id THEN
            RAISE EXCEPTION 'adjustment must reference a statement in the same Factory' USING ERRCODE = '23514';
        END IF;
        actor_id := traza_context_actor(statement_factory, 'compensation.adjust', true);
        IF actor_id <> NEW.recorded_by_user_id THEN
            RAISE EXCEPTION 'adjustment recorder must match transaction audit actor' USING ERRCODE = '42501';
        END IF;
        IF NEW.contribution_id IS NOT NULL THEN
            SELECT factory_id, operator_id INTO contribution_factory, contribution_operator
              FROM contributions WHERE id = NEW.contribution_id FOR SHARE;
            IF contribution_factory IS DISTINCT FROM statement_factory
               OR contribution_operator IS DISTINCT FROM statement_operator THEN
                RAISE EXCEPTION 'adjustment contribution must belong to statement Operator and Factory'
                    USING ERRCODE = '23514';
            END IF;
        END IF;
        SELECT coalesce(sum(amount), 0) INTO prior_adjustments
          FROM compensation_adjustments WHERE statement_id = NEW.statement_id;
        IF original_amount + prior_adjustments + NEW.amount < 0 THEN
            RAISE EXCEPTION 'adjustment cannot make compensation total negative' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_audit_adjustment_insert()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
    BEGIN
        actor_id := traza_context_actor(NEW.factory_id, 'compensation.adjust', true);
        IF actor_id <> NEW.recorded_by_user_id THEN
            RAISE EXCEPTION 'adjustment recorder must match transaction audit actor' USING ERRCODE = '42501';
        END IF;
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            NEW.factory_id, actor_id, 'CompensationAdjustment', NEW.id,
            'compensation.adjustment_recorded', NULL,
            jsonb_build_object(
                'statement_id', NEW.statement_id,
                'contribution_id', NEW.contribution_id,
                'amount', NEW.amount
            ),
            NEW.reason, NEW.created_at
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_check_payment_and_audit_transition()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        statement_factory uuid;
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        SELECT factory_id INTO statement_factory
          FROM compensation_statements WHERE id = NEW.statement_id FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'compensation statement does not exist' USING ERRCODE = '23503';
        END IF;
        actor_id := traza_context_actor(
            statement_factory,
            'payments.manage',
            TG_OP = 'UPDATE' AND OLD.status IS DISTINCT FROM NEW.status
        );
        IF TG_OP = 'INSERT' THEN
            IF actor_id <> NEW.recorded_by_user_id THEN
                RAISE EXCEPTION 'payment recorder must match transaction audit actor' USING ERRCODE = '42501';
            END IF;
            IF NEW.status = 'CANCELLED' THEN
                RAISE EXCEPTION 'payments must enter CANCELLED through an audited transition' USING ERRCODE = '23514';
            END IF;
        ELSE
            IF OLD.id IS DISTINCT FROM NEW.id OR
               OLD.statement_id IS DISTINCT FROM NEW.statement_id OR
               OLD.amount IS DISTINCT FROM NEW.amount OR
               OLD.recorded_by_user_id IS DISTINCT FROM NEW.recorded_by_user_id OR
               OLD.notes IS DISTINCT FROM NEW.notes THEN
                RAISE EXCEPTION 'payment identity, amount and notes are immutable; create a separately audited record'
                    USING ERRCODE = '55000';
            END IF;
        END IF;
        IF TG_OP = 'UPDATE' AND OLD.status IS NOT DISTINCT FROM NEW.status
           AND OLD.paid_at IS DISTINCT FROM NEW.paid_at THEN
            RAISE EXCEPTION 'paid_at may change only with a payment status transition'
                USING ERRCODE = '55000';
        END IF;

        IF TG_OP = 'INSERT' THEN
            INSERT INTO audit_logs (
                factory_id, actor_user_id, entity_type, entity_id, action,
                old_values, new_values, reason, created_at
            ) VALUES (
                statement_factory, actor_id, 'Payment', NEW.id, 'payment.recorded',
                NULL, jsonb_build_object('status', NEW.status, 'amount', NEW.amount), NULL, now()
            );
        ELSIF OLD.status IS DISTINCT FROM NEW.status THEN
            INSERT INTO audit_logs (
                factory_id, actor_user_id, entity_type, entity_id, action,
                old_values, new_values, reason, created_at
            ) VALUES (
                statement_factory, actor_id, 'Payment', NEW.id, 'payment.status_changed',
                jsonb_build_object('status', OLD.status),
                jsonb_build_object('status', NEW.status), reason_text, now()
            );
        END IF;
        RETURN NEW;
    END;
    $$
    """,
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
    CREATE OR REPLACE FUNCTION traza_audit_factory_cadence_update()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        action_name text;
    BEGIN
        IF OLD.timezone_name IS NOT DISTINCT FROM NEW.timezone_name
           AND OLD.production_cut_cadence IS NOT DISTINCT FROM NEW.production_cut_cadence
           AND OLD.payment_cadence IS NOT DISTINCT FROM NEW.payment_cadence
           AND OLD.operator_session_idle_seconds IS NOT DISTINCT FROM NEW.operator_session_idle_seconds THEN
            RETURN NEW;
        END IF;
        actor_id := traza_context_actor(NEW.id, 'factory.settings.manage', false);
        IF OLD.timezone_name IS DISTINCT FROM NEW.timezone_name
           OR OLD.production_cut_cadence IS DISTINCT FROM NEW.production_cut_cadence
           OR OLD.payment_cadence IS DISTINCT FROM NEW.payment_cadence THEN
            action_name := 'factory.cadence_updated';
        ELSE
            action_name := 'factory.operator_session_timeout_updated';
        END IF;
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            NEW.id, actor_id, 'Factory', NEW.id, action_name,
            jsonb_build_object(
                'timezone_name', OLD.timezone_name,
                'production_cut_cadence', OLD.production_cut_cadence,
                'payment_cadence', OLD.payment_cadence,
                'operator_session_idle_seconds', OLD.operator_session_idle_seconds
            ),
            jsonb_build_object(
                'timezone_name', NEW.timezone_name,
                'production_cut_cadence', NEW.production_cut_cadence,
                'payment_cadence', NEW.payment_cadence,
                'operator_session_idle_seconds', NEW.operator_session_idle_seconds
            ),
            null, now()
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_reject_historical_mutation()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '%% rows are immutable; append a new historical record instead', TG_TABLE_NAME
            USING ERRCODE = '55000';
        RETURN NULL;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_reject_audit_truncate()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'audit_logs are append-only and cannot be truncated'
            USING ERRCODE = '55000';
        RETURN NULL;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_context_owner(
        p_factory uuid, p_reason_required boolean
    ) RETURNS uuid LANGUAGE plpgsql AS $$
    DECLARE
        actor_text text := nullif(current_setting('traza.actor_user_id', true), '');
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF actor_text IS NULL THEN
            RAISE EXCEPTION 'transaction audit actor is required' USING ERRCODE = '42501';
        END IF;
        actor_id := actor_text::uuid;
        PERFORM 1
          FROM memberships m
          JOIN users u ON u.id = m.user_id AND u.status = 'ACTIVE'
          JOIN roles r ON r.id = m.role_id AND r.factory_id = m.factory_id
                      AND r.system_key = 'OWNER'
         WHERE m.user_id = actor_id AND m.factory_id = p_factory AND m.status = 'ACTIVE';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'active factory Owner is required' USING ERRCODE = '42501';
        END IF;
        IF p_reason_required AND reason_text IS NULL THEN
            RAISE EXCEPTION 'a reason is required for this change' USING ERRCODE = '23514';
        END IF;
        RETURN actor_id;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_role()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
        permission_codes jsonb;
    BEGIN
        IF TG_OP = 'INSERT' THEN
            -- Without an actor this is system provisioning of a Factory's roles.
            IF nullif(current_setting('traza.actor_user_id', true), '') IS NULL THEN
                RETURN NEW;
            END IF;
            actor_id := traza_context_owner(NEW.factory_id, true);
            INSERT INTO audit_logs (
                factory_id, actor_user_id, entity_type, entity_id, action,
                old_values, new_values, reason, created_at
            ) VALUES (
                NEW.factory_id, actor_id, 'Role', NEW.id, 'role.created', NULL,
                jsonb_build_object('name', NEW.name, 'description', NEW.description),
                reason_text, now()
            );
            RETURN NEW;
        ELSIF TG_OP = 'UPDATE' THEN
            IF NEW.system_key IS DISTINCT FROM OLD.system_key
               OR NEW.factory_id IS DISTINCT FROM OLD.factory_id THEN
                RAISE EXCEPTION 'role identity is immutable' USING ERRCODE = '55000';
            END IF;
            IF NEW.name IS NOT DISTINCT FROM OLD.name
               AND NEW.description IS NOT DISTINCT FROM OLD.description THEN
                RETURN NEW;
            END IF;
            actor_id := traza_context_owner(OLD.factory_id, true);
            INSERT INTO audit_logs (
                factory_id, actor_user_id, entity_type, entity_id, action,
                old_values, new_values, reason, created_at
            ) VALUES (
                OLD.factory_id, actor_id, 'Role', OLD.id, 'role.updated',
                jsonb_build_object('name', OLD.name, 'description', OLD.description),
                jsonb_build_object('name', NEW.name, 'description', NEW.description),
                reason_text, now()
            );
            RETURN NEW;
        END IF;
        IF OLD.system_key = 'OWNER' THEN
            RAISE EXCEPTION 'the Owner role cannot be deleted' USING ERRCODE = '55000';
        END IF;
        actor_id := traza_context_owner(OLD.factory_id, true);
        SELECT coalesce(jsonb_agg(p.code ORDER BY p.code), '[]'::jsonb)
          INTO permission_codes
          FROM role_permissions rp JOIN permissions p ON p.id = rp.permission_id
         WHERE rp.role_id = OLD.id;
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.factory_id, actor_id, 'Role', OLD.id, 'role.deleted',
            jsonb_build_object(
                'name', OLD.name, 'description', OLD.description,
                'permission_codes', permission_codes
            ),
            NULL, reason_text, now()
        );
        RETURN OLD;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_role_permission()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        role_factory uuid;
        role_key text;
        permission_code text;
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF TG_OP = 'INSERT' THEN
            SELECT factory_id, system_key INTO role_factory, role_key
              FROM roles WHERE id = NEW.role_id;
            IF NOT FOUND THEN
                RETURN NEW;
            END IF;
            IF role_key = 'OWNER' THEN
                RAISE EXCEPTION 'the Owner role holds every permission implicitly'
                    USING ERRCODE = '23514';
            END IF;
            IF EXISTS (SELECT 1 FROM permissions WHERE id = NEW.permission_id AND owner_exclusive) THEN
                RAISE EXCEPTION 'this permission is exclusive to the Owner role' USING ERRCODE = '23514';
            END IF;
            IF nullif(current_setting('traza.actor_user_id', true), '') IS NULL THEN
                RETURN NEW;
            END IF;
            actor_id := traza_context_owner(role_factory, true);
            SELECT code INTO permission_code FROM permissions WHERE id = NEW.permission_id;
            INSERT INTO audit_logs (
                factory_id, actor_user_id, entity_type, entity_id, action,
                old_values, new_values, reason, created_at
            ) VALUES (
                role_factory, actor_id, 'Role', NEW.role_id, 'role.permission_granted', NULL,
                jsonb_build_object('permission_code', permission_code), reason_text, now()
            );
            RETURN NEW;
        END IF;
        SELECT factory_id INTO role_factory FROM roles WHERE id = OLD.role_id;
        IF NOT FOUND THEN
            -- Cascade from deleting the Role, which audits its permission codes.
            RETURN OLD;
        END IF;
        actor_id := traza_context_owner(role_factory, true);
        SELECT code INTO permission_code FROM permissions WHERE id = OLD.permission_id;
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            role_factory, actor_id, 'Role', OLD.role_id, 'role.permission_revoked',
            jsonb_build_object('permission_code', permission_code), NULL, reason_text, now()
        );
        RETURN OLD;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_membership_role()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF NEW.user_id IS DISTINCT FROM OLD.user_id
           OR NEW.factory_id IS DISTINCT FROM OLD.factory_id THEN
            RAISE EXCEPTION 'membership identity is immutable' USING ERRCODE = '55000';
        END IF;
        IF NEW.role_id IS NOT DISTINCT FROM OLD.role_id THEN
            RETURN NEW;
        END IF;
        actor_id := traza_context_owner(OLD.factory_id, true);
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.factory_id, actor_id, 'Membership', OLD.id, 'membership.role_changed',
            jsonb_build_object('user_id', OLD.user_id, 'role_id', OLD.role_id),
            jsonb_build_object('user_id', NEW.user_id, 'role_id', NEW.role_id),
            reason_text, now()
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_require_active_owner()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        was_owner boolean;
    BEGIN
        SELECT (r.system_key = 'OWNER') INTO was_owner FROM roles r WHERE r.id = OLD.role_id;
        IF OLD.status <> 'ACTIVE' OR NOT coalesce(was_owner, false) THEN
            RETURN NULL;
        END IF;
        IF TG_OP = 'UPDATE' AND NEW.status = 'ACTIVE' AND NEW.role_id = OLD.role_id THEN
            RETURN NULL;
        END IF;
        -- Concurrent changes queue here. The check below then reads a fresh
        -- snapshot, so two Owners cannot both remove the other.
        PERFORM 1 FROM roles
         WHERE factory_id = OLD.factory_id AND system_key = 'OWNER'
           FOR NO KEY UPDATE;
        IF NOT EXISTS (
            SELECT 1
              FROM memberships m
              JOIN users u ON u.id = m.user_id AND u.status = 'ACTIVE'
              JOIN roles r ON r.id = m.role_id AND r.factory_id = m.factory_id
                          AND r.system_key = 'OWNER'
             WHERE m.factory_id = OLD.factory_id AND m.status = 'ACTIVE'
        ) THEN
            RAISE EXCEPTION 'a Factory must keep at least one active Owner'
                USING ERRCODE = '23514';
        END IF;
        RETURN NULL;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_require_active_factory()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        row_json jsonb;
        target_factory uuid;
        factory_status text;
    BEGIN
        IF TG_OP = 'DELETE' THEN
            row_json := to_jsonb(OLD);
        ELSE
            row_json := to_jsonb(NEW);
        END IF;
        IF TG_ARGV[0] = 'payment' THEN
            SELECT factory_id INTO target_factory FROM compensation_statements
             WHERE id = (row_json->>'statement_id')::uuid;
        ELSIF TG_ARGV[0] = 'role' THEN
            SELECT factory_id INTO target_factory FROM roles
             WHERE id = (row_json->>'role_id')::uuid;
        ELSE
            target_factory := (row_json->>'factory_id')::uuid;
        END IF;
        IF target_factory IS NOT NULL THEN
            -- Shared lock: writers run together, but deactivation waits for them
            -- and later writers wait for (and then fail after) the deactivation.
            SELECT status INTO factory_status FROM factories
             WHERE id = target_factory FOR SHARE;
            IF FOUND AND factory_status <> 'ACTIVE' THEN
                RAISE EXCEPTION 'the Factory is not active' USING ERRCODE = '55000';
            END IF;
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_factory_status()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
            IF OLD.status <> 'ACTIVE' THEN
                RAISE EXCEPTION 'the Factory is not active' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END IF;
        IF NEW.status NOT IN ('ACTIVE', 'INACTIVE') THEN
            RAISE EXCEPTION 'unknown Factory status' USING ERRCODE = '23514';
        END IF;
        IF to_jsonb(NEW) - 'status' <> to_jsonb(OLD) - 'status' THEN
            RAISE EXCEPTION 'a status change cannot modify other Factory data' USING ERRCODE = '23514';
        END IF;
        actor_id := traza_context_owner(OLD.id, true);
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.id, actor_id, 'Factory', OLD.id,
            CASE WHEN NEW.status = 'ACTIVE' THEN 'factory.reactivated' ELSE 'factory.deactivated' END,
            jsonb_build_object('status', OLD.status), jsonb_build_object('status', NEW.status),
            reason_text, now()
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operator_status()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
    BEGIN
        IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
            RETURN NEW;
        END IF;
        actor_id := traza_context_actor(OLD.factory_id, 'operators.manage', true);
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.factory_id, actor_id, 'Operator', OLD.id,
            CASE WHEN NEW.status = 'ACTIVE' THEN 'operator.reactivated' ELSE 'operator.deactivated' END,
            jsonb_build_object('status', OLD.status), jsonb_build_object('status', NEW.status),
            reason_text, now()
        );
        IF NEW.status <> 'ACTIVE' THEN
            -- Sessions are locked before the Operator row, like a contribution does.
            UPDATE operator_sessions SET revoked_at = now()
             WHERE operator_id = OLD.id AND revoked_at IS NULL;
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_terminal()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
        rotated boolean := NEW.credential_hash IS DISTINCT FROM OLD.credential_hash;
        state_changed boolean := NEW.status IS DISTINCT FROM OLD.status
                                 OR NEW.revoked_at IS DISTINCT FROM OLD.revoked_at;
    BEGIN
        IF NOT rotated AND NOT state_changed THEN
            RETURN NEW;
        END IF;
        actor_id := traza_context_actor(OLD.factory_id, 'terminals.manage', true);
        IF rotated THEN
            -- Never copy credential hashes into the audit trail.
            INSERT INTO audit_logs (
                factory_id, actor_user_id, entity_type, entity_id, action,
                old_values, new_values, reason, created_at
            ) VALUES (
                OLD.factory_id, actor_id, 'Terminal', OLD.id, 'terminal.credential_rotated',
                NULL, jsonb_build_object('credential_rotated', true), reason_text, now()
            );
        END IF;
        IF state_changed THEN
            INSERT INTO audit_logs (
                factory_id, actor_user_id, entity_type, entity_id, action,
                old_values, new_values, reason, created_at
            ) VALUES (
                OLD.factory_id, actor_id, 'Terminal', OLD.id, 'terminal.status_changed',
                jsonb_build_object('status', OLD.status, 'revoked', OLD.revoked_at IS NOT NULL),
                jsonb_build_object('status', NEW.status, 'revoked', NEW.revoked_at IS NOT NULL),
                reason_text, now()
            );
        END IF;
        IF rotated OR NEW.status <> 'ACTIVE' OR NEW.revoked_at IS NOT NULL THEN
            UPDATE operator_sessions SET revoked_at = now()
             WHERE terminal_id = OLD.id AND revoked_at IS NULL;
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_membership_status()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        actor_id uuid;
        reason_text text := nullif(btrim(current_setting('traza.reason', true)), '');
        target_is_owner boolean;
    BEGIN
        IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
            RETURN NEW;
        END IF;
        IF NEW.status NOT IN ('ACTIVE', 'INACTIVE') THEN
            RAISE EXCEPTION 'unknown membership status' USING ERRCODE = '23514';
        END IF;
        actor_id := traza_context_actor(OLD.factory_id, 'memberships.manage', true);
        SELECT (system_key = 'OWNER') INTO target_is_owner FROM roles WHERE id = OLD.role_id;
        IF coalesce(target_is_owner, false) THEN
            -- Delegated administrators cannot suspend an Owner.
            PERFORM traza_context_owner(OLD.factory_id, true);
        END IF;
        INSERT INTO audit_logs (
            factory_id, actor_user_id, entity_type, entity_id, action,
            old_values, new_values, reason, created_at
        ) VALUES (
            OLD.factory_id, actor_id, 'Membership', OLD.id, 'membership.status_changed',
            jsonb_build_object('user_id', OLD.user_id, 'status', OLD.status),
            jsonb_build_object('user_id', NEW.user_id, 'status', NEW.status),
            reason_text, now()
        );
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_require_active_owner_for_user()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        owned record;
    BEGIN
        IF OLD.status <> 'ACTIVE' OR NEW.status = 'ACTIVE' THEN
            RETURN NULL;
        END IF;
        -- Factories are locked in id order, so users that own several Factories
        -- cannot deadlock each other.
        FOR owned IN
            SELECT m.factory_id
              FROM memberships m
              JOIN roles r ON r.id = m.role_id AND r.factory_id = m.factory_id
                          AND r.system_key = 'OWNER'
             WHERE m.user_id = OLD.id AND m.status = 'ACTIVE'
             ORDER BY m.factory_id
        LOOP
            PERFORM 1 FROM roles
             WHERE factory_id = owned.factory_id AND system_key = 'OWNER'
               FOR NO KEY UPDATE;
            IF NOT EXISTS (
                SELECT 1
                  FROM memberships m
                  JOIN users u ON u.id = m.user_id AND u.status = 'ACTIVE'
                  JOIN roles r ON r.id = m.role_id AND r.factory_id = m.factory_id
                              AND r.system_key = 'OWNER'
                 WHERE m.factory_id = owned.factory_id AND m.status = 'ACTIVE'
            ) THEN
                RAISE EXCEPTION 'a Factory must keep at least one active Owner'
                    USING ERRCODE = '23514';
            END IF;
        END LOOP;
        RETURN NULL;
    END;
    $$
    """,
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

_FUNCTIONS = _FUNCTIONS + operator_guards.FUNCTIONS + production_guards.FUNCTIONS

_TRIGGERS = (
    "DROP TRIGGER IF EXISTS traza_batch_variant_parent_lock ON batch_variants",
    "CREATE TRIGGER traza_batch_variant_parent_lock BEFORE INSERT OR UPDATE OR DELETE ON batch_variants FOR EACH ROW EXECUTE FUNCTION traza_lock_batch_variant_parent()",
    "DROP TRIGGER IF EXISTS traza_batch_total_check ON batches",
    "CREATE CONSTRAINT TRIGGER traza_batch_total_check AFTER INSERT OR UPDATE OR DELETE ON batches DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION traza_validate_batch_variants()",
    "DROP TRIGGER IF EXISTS traza_batch_variant_total_check ON batch_variants",
    "CREATE CONSTRAINT TRIGGER traza_batch_variant_total_check AFTER INSERT OR UPDATE OR DELETE ON batch_variants DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION traza_validate_batch_variants()",
    # PostgreSQL executes same-kind triggers in name order. The parent lock
    # must run before the capacity aggregate is read.
    "DROP TRIGGER IF EXISTS traza_00_contribution_parent_lock ON contributions",
    "CREATE TRIGGER traza_00_contribution_parent_lock BEFORE INSERT OR UPDATE OR DELETE ON contributions FOR EACH ROW EXECUTE FUNCTION traza_lock_contribution_capacity_parent()",
    "DROP TRIGGER IF EXISTS traza_contribution_capacity_check ON contributions",
    "CREATE TRIGGER traza_contribution_capacity_check BEFORE INSERT OR UPDATE ON contributions FOR EACH ROW EXECUTE FUNCTION traza_check_contribution_capacity()",
    "DROP TRIGGER IF EXISTS traza_01_contribution_operation_open ON contributions",
    "CREATE TRIGGER traza_01_contribution_operation_open BEFORE INSERT OR UPDATE ON contributions FOR EACH ROW EXECUTE FUNCTION traza_check_contribution_operation_open()",
    "DROP TRIGGER IF EXISTS traza_operation_target_check ON operation_variants",
    "CREATE TRIGGER traza_operation_target_check BEFORE UPDATE OF target_quantity ON operation_variants FOR EACH ROW EXECUTE FUNCTION traza_check_operation_target()",
    "DROP TRIGGER IF EXISTS traza_statement_item_operator_check ON compensation_statement_items",
    "CREATE TRIGGER traza_statement_item_operator_check BEFORE INSERT OR UPDATE ON compensation_statement_items FOR EACH ROW EXECUTE FUNCTION traza_check_statement_item_operator()",
    "DROP TRIGGER IF EXISTS traza_adjustment_balance_check ON compensation_adjustments",
    "CREATE TRIGGER traza_adjustment_balance_check BEFORE INSERT ON compensation_adjustments FOR EACH ROW EXECUTE FUNCTION traza_check_adjustment()",
    "DROP TRIGGER IF EXISTS traza_adjustment_audit_insert ON compensation_adjustments",
    "CREATE TRIGGER traza_adjustment_audit_insert AFTER INSERT ON compensation_adjustments FOR EACH ROW EXECUTE FUNCTION traza_audit_adjustment_insert()",
    "DROP TRIGGER IF EXISTS traza_payment_balance_and_audit ON payments",
    "DROP TRIGGER IF EXISTS traza_payment_audit ON payments",
    "CREATE TRIGGER traza_payment_audit BEFORE INSERT OR UPDATE ON payments FOR EACH ROW EXECUTE FUNCTION traza_check_payment_and_audit_transition()",
    "DROP TRIGGER IF EXISTS traza_payment_immutable ON payments",
    "CREATE TRIGGER traza_payment_immutable BEFORE DELETE ON payments FOR EACH ROW EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_payment_no_truncate ON payments",
    "CREATE TRIGGER traza_payment_no_truncate BEFORE TRUNCATE ON payments FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_contribution_audit ON contributions",
    "CREATE TRIGGER traza_contribution_audit AFTER UPDATE ON contributions FOR EACH ROW EXECUTE FUNCTION traza_check_contribution_update()",
    "DROP TRIGGER IF EXISTS traza_factory_cadence_audit ON factories",
    "CREATE TRIGGER traza_factory_cadence_audit AFTER UPDATE OF timezone_name, production_cut_cadence, payment_cadence, operator_session_idle_seconds ON factories FOR EACH ROW EXECUTE FUNCTION traza_audit_factory_cadence_update()",
    "DROP TRIGGER IF EXISTS traza_contribution_no_delete ON contributions",
    "CREATE TRIGGER traza_contribution_no_delete BEFORE DELETE ON contributions FOR EACH ROW EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_contribution_no_truncate ON contributions",
    "CREATE TRIGGER traza_contribution_no_truncate BEFORE TRUNCATE ON contributions FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_statement_immutable ON compensation_statements",
    "CREATE TRIGGER traza_statement_immutable BEFORE UPDATE OR DELETE ON compensation_statements FOR EACH ROW EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_statement_no_truncate ON compensation_statements",
    "CREATE TRIGGER traza_statement_no_truncate BEFORE TRUNCATE ON compensation_statements FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_statement_item_immutable ON compensation_statement_items",
    "CREATE TRIGGER traza_statement_item_immutable BEFORE UPDATE OR DELETE ON compensation_statement_items FOR EACH ROW EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_statement_item_no_truncate ON compensation_statement_items",
    "CREATE TRIGGER traza_statement_item_no_truncate BEFORE TRUNCATE ON compensation_statement_items FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_adjustment_immutable ON compensation_adjustments",
    "CREATE TRIGGER traza_adjustment_immutable BEFORE UPDATE OR DELETE ON compensation_adjustments FOR EACH ROW EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_adjustment_no_truncate ON compensation_adjustments",
    "CREATE TRIGGER traza_adjustment_no_truncate BEFORE TRUNCATE ON compensation_adjustments FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_audit_immutable ON audit_logs",
    "CREATE TRIGGER traza_audit_immutable BEFORE UPDATE OR DELETE ON audit_logs FOR EACH ROW EXECUTE FUNCTION traza_reject_historical_mutation()",
    "DROP TRIGGER IF EXISTS traza_audit_no_truncate ON audit_logs",
    "CREATE TRIGGER traza_audit_no_truncate BEFORE TRUNCATE ON audit_logs FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_audit_truncate()",
    "DROP TRIGGER IF EXISTS traza_role_guard ON roles",
    "CREATE TRIGGER traza_role_guard BEFORE INSERT OR UPDATE OR DELETE ON roles FOR EACH ROW EXECUTE FUNCTION traza_guard_role()",
    "DROP TRIGGER IF EXISTS traza_role_permission_guard ON role_permissions",
    "CREATE TRIGGER traza_role_permission_guard BEFORE INSERT OR DELETE ON role_permissions FOR EACH ROW EXECUTE FUNCTION traza_guard_role_permission()",
    "DROP TRIGGER IF EXISTS traza_membership_role_guard ON memberships",
    "CREATE TRIGGER traza_membership_role_guard BEFORE UPDATE ON memberships FOR EACH ROW EXECUTE FUNCTION traza_guard_membership_role()",
    "DROP TRIGGER IF EXISTS traza_membership_active_owner ON memberships",
    "CREATE TRIGGER traza_membership_active_owner AFTER UPDATE OR DELETE ON memberships FOR EACH ROW EXECUTE FUNCTION traza_require_active_owner()",
    "DROP TRIGGER IF EXISTS traza_factory_status_guard ON factories",
    "CREATE TRIGGER traza_factory_status_guard BEFORE UPDATE ON factories FOR EACH ROW EXECUTE FUNCTION traza_guard_factory_status()",
    "DROP TRIGGER IF EXISTS traza_operator_status_guard ON operators",
    "CREATE TRIGGER traza_operator_status_guard BEFORE UPDATE OF status ON operators FOR EACH ROW EXECUTE FUNCTION traza_guard_operator_status()",
    "DROP TRIGGER IF EXISTS traza_terminal_guard ON terminals",
    "CREATE TRIGGER traza_terminal_guard BEFORE UPDATE OF status, credential_hash, revoked_at ON terminals FOR EACH ROW EXECUTE FUNCTION traza_guard_terminal()",
    "DROP TRIGGER IF EXISTS traza_membership_status_guard ON memberships",
    "CREATE TRIGGER traza_membership_status_guard BEFORE UPDATE OF status ON memberships FOR EACH ROW EXECUTE FUNCTION traza_guard_membership_status()",
    "DROP TRIGGER IF EXISTS traza_user_active_owner ON users",
    "CREATE TRIGGER traza_user_active_owner AFTER UPDATE OF status ON users FOR EACH ROW EXECUTE FUNCTION traza_require_active_owner_for_user()",
    "DROP TRIGGER IF EXISTS traza_membership_origin ON memberships",
    "CREATE TRIGGER traza_membership_origin BEFORE INSERT ON memberships FOR EACH ROW EXECUTE FUNCTION traza_guard_membership_origin()",
) + operator_guards.TRIGGERS + production_guards.TRIGGERS


def _factory_barrier_statements(metadata: MetaData) -> list[str]:
    """One write barrier per Factory-scoped table, derived from the metadata.

    A table added later with a factory_id column is covered automatically.
    """
    exempt = {"factories", "audit_logs"}
    indirect = {"payments": "payment", "role_permissions": "role"}
    statements: list[str] = []
    for name in sorted(metadata.tables):
        if name in exempt:
            continue
        if "factory_id" in metadata.tables[name].c:
            mode = "factory_id"
        elif name in indirect:
            mode = indirect[name]
        else:
            continue
        statements.append(f"DROP TRIGGER IF EXISTS traza_000_factory_active ON {name}")
        statements.append(
            f"CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON {name} "
            f"FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('{mode}')"
        )
    return statements


def _install_factory_barriers(target, connection, **_kw) -> None:
    if connection.dialect.name != "postgresql":
        return
    for statement in _factory_barrier_statements(target):
        connection.execute(DDL(statement))


def register_postgresql_integrity(metadata: MetaData) -> None:
    """Register DB-level guards for PostgreSQL metadata creation."""
    for statement in _FUNCTIONS + _TRIGGERS:
        event.listen(
            metadata,
            "after_create",
            DDL(statement).execute_if(dialect="postgresql"),
        )
    event.listen(metadata, "after_create", _install_factory_barriers)
