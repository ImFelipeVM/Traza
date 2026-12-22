"""PostgreSQL guards for Operator codes, PINs, activations and authentication events.

The text has no percent sign, so the same statements run through SQLAlchemy ``DDL``
(test schemas) and through Alembic with ``no_parameters`` (migration 0009).
"""

FUNCTIONS = (
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operator_credentials()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        origin text := coalesce(current_setting('traza.operator_origin', true), '');
    BEGIN
        IF NEW.code_ciphertext IS DISTINCT FROM OLD.code_ciphertext
           OR NEW.code_enc_key_id IS DISTINCT FROM OLD.code_enc_key_id THEN
            IF origin NOT IN ('reset', 'key_rotation') THEN
                RAISE EXCEPTION 'an Operator code changes only by a reset or a key rotation'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_operators_code_origin';
            END IF;
        END IF;
        IF NEW.pin_hash IS DISTINCT FROM OLD.pin_hash THEN
            IF OLD.pin_hash IS NULL AND NEW.pin_hash IS NOT NULL THEN
                IF origin <> 'activation' THEN
                    RAISE EXCEPTION 'a PIN is set only by an activation'
                        USING ERRCODE = '23514', CONSTRAINT = 'ck_operators_pin_origin';
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM operator_activations a
                     WHERE a.operator_id = OLD.id AND a.factory_id = OLD.factory_id
                       AND a.completed_at IS NULL AND a.cancelled_at IS NULL
                       AND a.expires_at > now()
                ) THEN
                    RAISE EXCEPTION 'no open activation allows this PIN'
                        USING ERRCODE = '23514', CONSTRAINT = 'ck_operators_pin_origin';
                END IF;
            ELSIF OLD.pin_hash IS NOT NULL AND NEW.pin_hash IS NULL THEN
                IF origin <> 'reset' THEN
                    RAISE EXCEPTION 'a PIN is cleared only by a reset'
                        USING ERRCODE = '23514', CONSTRAINT = 'ck_operators_pin_origin';
                END IF;
            ELSE
                RAISE EXCEPTION 'a PIN cannot be replaced by another one directly'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_operators_pin_origin';
            END IF;
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operator_codes()
    RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        origin text := coalesce(current_setting('traza.operator_origin', true), '');
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'issued Operator codes are never removed' USING ERRCODE = '55000';
        END IF;
        IF to_jsonb(NEW) - 'retired_at' - 'code_index' - 'index_key_id'
           <> to_jsonb(OLD) - 'retired_at' - 'code_index' - 'index_key_id' THEN
            RAISE EXCEPTION 'issued Operator codes are immutable' USING ERRCODE = '55000';
        END IF;
        IF OLD.retired_at IS NOT NULL
           AND (NEW.retired_at IS DISTINCT FROM OLD.retired_at
                OR NEW.code_index IS DISTINCT FROM OLD.code_index
                OR NEW.index_key_id IS DISTINCT FROM OLD.index_key_id) THEN
            RAISE EXCEPTION 'a retired Operator code is immutable' USING ERRCODE = '55000';
        END IF;
        IF (NEW.code_index IS DISTINCT FROM OLD.code_index
            OR NEW.index_key_id IS DISTINCT FROM OLD.index_key_id)
           AND origin <> 'key_rotation' THEN
            RAISE EXCEPTION 'a code digest changes only by a key rotation'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_operator_codes_origin';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operator_activations()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'activation records are never removed' USING ERRCODE = '55000';
        END IF;
        IF to_jsonb(NEW) - 'completed_at' - 'completed_terminal_id' - 'cancelled_at' - 'previous_pin_hash'
           <> to_jsonb(OLD) - 'completed_at' - 'completed_terminal_id' - 'cancelled_at' - 'previous_pin_hash' THEN
            RAISE EXCEPTION 'activation records are immutable' USING ERRCODE = '55000';
        END IF;
        IF (OLD.completed_at IS NOT NULL OR OLD.cancelled_at IS NOT NULL)
           AND (NEW.completed_at IS DISTINCT FROM OLD.completed_at
                OR NEW.cancelled_at IS DISTINCT FROM OLD.cancelled_at
                OR NEW.completed_terminal_id IS DISTINCT FROM OLD.completed_terminal_id
                OR (NEW.previous_pin_hash IS NOT NULL
                    AND NEW.previous_pin_hash IS DISTINCT FROM OLD.previous_pin_hash)) THEN
            RAISE EXCEPTION 'a closed activation cannot change' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_guard_operator_auth_events()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'authentication events are never removed' USING ERRCODE = '55000';
        END IF;
        IF to_jsonb(NEW) - 'attempt_count' - 'last_attempt_at'
           <> to_jsonb(OLD) - 'attempt_count' - 'last_attempt_at'
           OR NEW.attempt_count < OLD.attempt_count THEN
            RAISE EXCEPTION 'authentication events only accumulate attempts' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_bump_session_epoch()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.status IS DISTINCT FROM OLD.status THEN
            NEW.operator_session_epoch := OLD.operator_session_epoch + 1;
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_stamp_session_epoch()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        -- Runs after the Factory barrier, which already holds FOR SHARE on the Factory row.
        SELECT operator_session_epoch INTO NEW.factory_epoch FROM factories WHERE id = NEW.factory_id;
        RETURN NEW;
    END;
    $$
    """,
    r"""
    CREATE OR REPLACE FUNCTION traza_reject_operator_history_truncate()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'Operator authentication history cannot be truncated' USING ERRCODE = '55000';
        RETURN NULL;
    END;
    $$
    """,
)

TRIGGERS = (
    "DROP TRIGGER IF EXISTS traza_factory_status_guard_epoch ON factories",
    "CREATE TRIGGER traza_factory_status_guard_epoch BEFORE UPDATE OF status ON factories FOR EACH ROW EXECUTE FUNCTION traza_bump_session_epoch()",
    "DROP TRIGGER IF EXISTS traza_010_session_epoch ON operator_sessions",
    "CREATE TRIGGER traza_010_session_epoch BEFORE INSERT ON operator_sessions FOR EACH ROW EXECUTE FUNCTION traza_stamp_session_epoch()",
    "DROP TRIGGER IF EXISTS traza_operator_credentials_guard ON operators",
    "CREATE TRIGGER traza_operator_credentials_guard BEFORE UPDATE OF code_ciphertext, code_enc_key_id, pin_hash ON operators FOR EACH ROW EXECUTE FUNCTION traza_guard_operator_credentials()",
    "DROP TRIGGER IF EXISTS traza_operator_codes_guard ON operator_codes",
    "CREATE TRIGGER traza_operator_codes_guard BEFORE UPDATE OR DELETE ON operator_codes FOR EACH ROW EXECUTE FUNCTION traza_guard_operator_codes()",
    "DROP TRIGGER IF EXISTS traza_operator_codes_no_truncate ON operator_codes",
    "CREATE TRIGGER traza_operator_codes_no_truncate BEFORE TRUNCATE ON operator_codes FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_operator_history_truncate()",
    "DROP TRIGGER IF EXISTS traza_operator_activations_guard ON operator_activations",
    "CREATE TRIGGER traza_operator_activations_guard BEFORE UPDATE OR DELETE ON operator_activations FOR EACH ROW EXECUTE FUNCTION traza_guard_operator_activations()",
    "DROP TRIGGER IF EXISTS traza_operator_activations_no_truncate ON operator_activations",
    "CREATE TRIGGER traza_operator_activations_no_truncate BEFORE TRUNCATE ON operator_activations FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_operator_history_truncate()",
    "DROP TRIGGER IF EXISTS traza_operator_auth_events_guard ON operator_auth_events",
    "CREATE TRIGGER traza_operator_auth_events_guard BEFORE UPDATE OR DELETE ON operator_auth_events FOR EACH ROW EXECUTE FUNCTION traza_guard_operator_auth_events()",
    "DROP TRIGGER IF EXISTS traza_operator_auth_events_no_truncate ON operator_auth_events",
    "CREATE TRIGGER traza_operator_auth_events_no_truncate BEFORE TRUNCATE ON operator_auth_events FOR EACH STATEMENT EXECUTE FUNCTION traza_reject_operator_history_truncate()",
)
