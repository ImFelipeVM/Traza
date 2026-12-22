"""Operators and terminals: encrypted codes, activation, progressive lockout, one session per terminal.

Revision ID: 0009_operators_terminals
Revises: 0008_invitations

Needs the two operator-code key sets in the environment (TRAZA_CODE_ENC_KEYS and
TRAZA_CODE_INDEX_KEYS) and aborts, before touching anything, when they are missing or
malformed. Every existing plain code is encrypted, its keyed digest recorded, and then
decrypted again and compared with the original; any difference rolls everything back.
It never prints a code, a key or a PIN. Never apply it to a real database without
Felipe's explicit approval, a backup and both keys configured.
"""

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import op
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

revision = "0009_operators_terminals"
down_revision = "0008_invitations"
branch_labels = None
depends_on = None

REQUIRED_TABLES = (
    "factories", "users", "operators", "terminals", "operator_sessions", "operator_auth_throttles",
)
ENCRYPTION_KEYS_ENV = "TRAZA_CODE_ENC_KEYS"
INDEX_KEYS_ENV = "TRAZA_CODE_INDEX_KEYS"
_KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,16}$")

NEW_TABLES_DDL = (
    """
    CREATE TABLE operator_codes (
        id UUID NOT NULL DEFAULT gen_random_uuid(),
        factory_id UUID NOT NULL,
        operator_id UUID NOT NULL,
        code_index BYTEA NOT NULL,
        index_key_id VARCHAR NOT NULL,
        issued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        retired_at TIMESTAMPTZ,
        PRIMARY KEY (id),
        CONSTRAINT uq_operator_codes_factory_index UNIQUE (factory_id, index_key_id, code_index),
        CONSTRAINT fk_operator_codes_factory FOREIGN KEY (factory_id) REFERENCES factories (id) ON DELETE RESTRICT,
        CONSTRAINT fk_operator_codes_operator_factory FOREIGN KEY (operator_id, factory_id) REFERENCES operators (id, factory_id) ON DELETE RESTRICT
    )
    """,
    "CREATE UNIQUE INDEX uq_operator_codes_current ON operator_codes (operator_id) WHERE retired_at IS NULL",
    """
    CREATE TABLE operator_activations (
        id UUID NOT NULL DEFAULT gen_random_uuid(),
        factory_id UUID NOT NULL,
        operator_id UUID NOT NULL,
        kind VARCHAR NOT NULL,
        opened_by_user_id UUID NOT NULL,
        opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        completed_at TIMESTAMPTZ,
        completed_terminal_id UUID,
        cancelled_at TIMESTAMPTZ,
        previous_pin_hash VARCHAR,
        PRIMARY KEY (id),
        CONSTRAINT ck_operator_activations_kind CHECK (kind IN ('INITIAL', 'RESET')),
        CONSTRAINT ck_operator_activations_expiry CHECK (expires_at > opened_at),
        CONSTRAINT ck_operator_activations_closed_once CHECK (NOT (completed_at IS NOT NULL AND cancelled_at IS NOT NULL)),
        CONSTRAINT fk_operator_activations_factory FOREIGN KEY (factory_id) REFERENCES factories (id) ON DELETE RESTRICT,
        CONSTRAINT fk_operator_activations_operator_factory FOREIGN KEY (operator_id, factory_id) REFERENCES operators (id, factory_id) ON DELETE RESTRICT,
        CONSTRAINT fk_operator_activations_opened_by FOREIGN KEY (opened_by_user_id) REFERENCES users (id) ON DELETE RESTRICT,
        CONSTRAINT fk_operator_activations_terminal_factory FOREIGN KEY (completed_terminal_id, factory_id) REFERENCES terminals (id, factory_id) ON DELETE RESTRICT
    )
    """,
    "CREATE UNIQUE INDEX uq_operator_activations_open ON operator_activations (operator_id) WHERE completed_at IS NULL AND cancelled_at IS NULL",
    """
    CREATE TABLE operator_auth_events (
        id UUID NOT NULL DEFAULT gen_random_uuid(),
        factory_id UUID NOT NULL,
        operator_id UUID,
        terminal_id UUID,
        actor_user_id UUID,
        kind VARCHAR NOT NULL,
        occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        attempt_count INTEGER NOT NULL DEFAULT 1,
        bucket_hour TIMESTAMPTZ,
        consecutive_failures INTEGER,
        lock_seconds INTEGER,
        code_tag SMALLINT,
        reason TEXT,
        PRIMARY KEY (id),
        CONSTRAINT ck_operator_auth_events_kind CHECK (kind IN ('LOCK_STARTED', 'UNKNOWN_CODE', 'UNLOCKED_MANUAL', 'ACTIVATION_FAILED', 'ACTIVATION_BLOCKED', 'ACTIVATION_UNBLOCKED')),
        CONSTRAINT ck_operator_auth_events_attempts CHECK (attempt_count >= 1),
        CONSTRAINT fk_operator_auth_events_factory FOREIGN KEY (factory_id) REFERENCES factories (id) ON DELETE RESTRICT,
        CONSTRAINT fk_operator_auth_events_operator_factory FOREIGN KEY (operator_id, factory_id) REFERENCES operators (id, factory_id) ON DELETE RESTRICT,
        CONSTRAINT fk_operator_auth_events_terminal_factory FOREIGN KEY (terminal_id, factory_id) REFERENCES terminals (id, factory_id) ON DELETE RESTRICT,
        CONSTRAINT fk_operator_auth_events_actor FOREIGN KEY (actor_user_id) REFERENCES users (id) ON DELETE RESTRICT
    )
    """,
    "CREATE INDEX ix_operator_auth_events_operator ON operator_auth_events (operator_id, occurred_at)",
    "CREATE UNIQUE INDEX uq_operator_auth_events_bucket ON operator_auth_events (factory_id, terminal_id, kind, bucket_hour) WHERE bucket_hour IS NOT NULL",
)

OPERATORS_PREPARE_DDL = (
    "ALTER TABLE operators ADD COLUMN code_ciphertext BYTEA",
    "ALTER TABLE operators ADD COLUMN code_enc_key_id VARCHAR",
)

OPERATORS_FINISH_DDL = (
    "ALTER TABLE operators ALTER COLUMN code_ciphertext SET NOT NULL",
    "ALTER TABLE operators ALTER COLUMN code_enc_key_id SET NOT NULL",
    "ALTER TABLE operators DROP CONSTRAINT uq_operators_factory_code",
    "ALTER TABLE operators DROP COLUMN operator_code",
    "ALTER TABLE operators ALTER COLUMN pin_hash DROP NOT NULL",
    "ALTER TABLE operators ADD CONSTRAINT ck_operators_status CHECK (status IN ('ACTIVE', 'INACTIVE'))",
)

CONSTRAINT_DDL = (
    "ALTER TABLE terminals ADD CONSTRAINT uq_terminals_credential_hash UNIQUE (credential_hash)",
    "ALTER TABLE terminals ADD CONSTRAINT uq_terminals_factory_name UNIQUE (factory_id, name)",
    "ALTER TABLE terminals ADD CONSTRAINT ck_terminals_status CHECK (status IN ('ACTIVE', 'INACTIVE'))",
    "ALTER TABLE factories ADD CONSTRAINT ck_factories_operator_session_idle_range CHECK (operator_session_idle_seconds BETWEEN 1 AND 3600)",
    "ALTER TABLE operator_auth_throttles ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE operator_auth_throttles ADD CONSTRAINT ck_operator_auth_throttles_consecutive CHECK (consecutive_failures >= 0)",
    "ALTER TABLE operator_auth_throttles DROP CONSTRAINT ck_operator_auth_throttles_recent_attempt_count",
    "ALTER TABLE operator_auth_throttles ADD CONSTRAINT ck_operator_auth_throttles_recent_attempt_count CHECK (cardinality(recent_failed_at) <= 30)",
    "ALTER TABLE factories ADD COLUMN operator_session_epoch INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE operator_sessions ADD COLUMN factory_epoch INTEGER NOT NULL DEFAULT 0",
    "CREATE UNIQUE INDEX uq_operator_sessions_terminal_open ON operator_sessions (terminal_id) WHERE revoked_at IS NULL",
)

FUNCTION_DDL = (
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

TRIGGER_DDL = (
    "DROP TRIGGER IF EXISTS traza_factory_status_guard_epoch ON factories",
    "CREATE TRIGGER traza_factory_status_guard_epoch BEFORE UPDATE OF status ON factories FOR EACH ROW EXECUTE FUNCTION traza_bump_session_epoch()",
    "DROP TRIGGER IF EXISTS traza_010_session_epoch ON operator_sessions",
    "CREATE TRIGGER traza_010_session_epoch BEFORE INSERT ON operator_sessions FOR EACH ROW EXECUTE FUNCTION traza_stamp_session_epoch()",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operator_codes",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operator_codes FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operator_activations",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operator_activations FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operator_auth_events",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operator_auth_events FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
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


def _read_keys(variable: str) -> tuple[str, dict[str, bytes]]:
    raw = (os.environ.get(variable) or "").strip()
    if not raw:
        raise RuntimeError(f"{variable} is not configured; the migration did not change anything")
    keys: dict[str, bytes] = {}
    for position, entry in enumerate(raw.split(","), start=1):
        key_id, separator, encoded = entry.strip().partition(":")
        if not separator or not _KEY_ID.fullmatch(key_id) or key_id in keys:
            raise RuntimeError(f"{variable} entry {position} is malformed")
        try:
            key = base64.urlsafe_b64decode(encoded.strip() + "=" * (-len(encoded.strip()) % 4))
        except (binascii.Error, ValueError):
            raise RuntimeError(f"{variable} entry {position} is not valid base64") from None
        if len(key) != 32:
            raise RuntimeError(f"{variable} entry {position} must decode to 32 bytes")
        keys[key_id] = key
    return next(iter(keys)), keys


def _aad(factory_id: UUID, operator_id: UUID) -> bytes:
    return f"{factory_id}:{operator_id}".encode("ascii")


def _index(key: bytes, factory_id: UUID, code: str) -> bytes:
    return hmac.new(key, f"code:{factory_id}:{code}".encode("utf-8"), hashlib.sha256).digest()


def _run(bind, statements) -> None:
    for statement in statements:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def _backfill_codes(bind, enc_id, enc_keys, index_id, index_keys) -> None:
    rows = bind.execute(
        sa.text("SELECT id, factory_id, operator_code FROM operators ORDER BY id")
    ).all()
    aes = AESGCM(enc_keys[enc_id])
    for operator_id, factory_id, plain_code in rows:
        code = (plain_code or "").strip()
        if not code:
            raise RuntimeError("An Operator without a code was found; nothing was changed")
        nonce = secrets.token_bytes(12)
        blob = nonce + aes.encrypt(nonce, code.encode("utf-8"), _aad(factory_id, operator_id))
        bind.execute(
            sa.text(
                "UPDATE operators SET code_ciphertext = :blob, code_enc_key_id = :key_id WHERE id = :id"
            ),
            {"blob": blob, "key_id": enc_id, "id": operator_id},
        )
        bind.execute(
            sa.text(
                "INSERT INTO operator_codes (id, factory_id, operator_id, code_index, index_key_id) "
                "VALUES (:id, :factory, :operator, :digest, :key_id)"
            ),
            {
                "id": uuid4(), "factory": factory_id, "operator": operator_id,
                "digest": _index(index_keys[index_id], factory_id, code), "key_id": index_id,
            },
        )
    # Read every row back and decrypt it: the stored value must equal the original.
    checked = bind.execute(
        sa.text("SELECT id, factory_id, operator_code, code_ciphertext FROM operators")
    ).all()
    if len(checked) != len(rows):
        raise RuntimeError("The Operator count changed during the migration")
    for operator_id, factory_id, plain_code, blob in checked:
        blob = bytes(blob)
        opened = aes.decrypt(blob[:12], blob[12:], _aad(factory_id, operator_id)).decode("utf-8")
        if opened != (plain_code or "").strip():
            raise RuntimeError("An Operator code did not survive encryption; rolled back")
    in_ledger = bind.scalar(sa.text("SELECT count(*) FROM operator_codes"))
    if in_ledger != len(rows):
        raise RuntimeError("The code ledger does not match the Operators; rolled back")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza operators migration requires PostgreSQL")
    # Keys first: nothing is changed unless both sets are usable.
    enc_id, enc_keys = _read_keys(ENCRYPTION_KEYS_ENV)
    index_id, index_keys = _read_keys(INDEX_KEYS_ENV)
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError(
            "Refusing operators migration; required tables are missing: " + ", ".join(sorted(missing))
        )
    too_long = bind.scalar(sa.text(
        "SELECT count(*) FROM factories WHERE operator_session_idle_seconds > 3600"
    ))
    if too_long:
        raise RuntimeError(
            f"{too_long} Factory record(s) have an idle limit above 3600 seconds; "
            "review them before applying this migration"
        )

    _run(bind, NEW_TABLES_DDL + OPERATORS_PREPARE_DDL)
    # The Factory write barrier must not stop a repair of an inactive Factory's rows.
    for table in ("operators", "operator_sessions"):
        bind.exec_driver_sql(f"ALTER TABLE {table} DISABLE TRIGGER traza_000_factory_active")
    _backfill_codes(bind, enc_id, enc_keys, index_id, index_keys)
    _run(bind, OPERATORS_FINISH_DDL)
    # One open session per Terminal: keep the newest, revoke the rest.
    bind.exec_driver_sql(
        """
        UPDATE operator_sessions s SET revoked_at = now()
          FROM (
              SELECT id, row_number() OVER (
                  PARTITION BY terminal_id ORDER BY created_at DESC, id DESC) AS position
                FROM operator_sessions WHERE revoked_at IS NULL
          ) ranked
         WHERE s.id = ranked.id AND ranked.position > 1
        """,
        execution_options={"no_parameters": True},
    )
    _run(bind, CONSTRAINT_DDL)
    for table in ("operators", "operator_sessions"):
        bind.exec_driver_sql(f"ALTER TABLE {table} ENABLE TRIGGER traza_000_factory_active")
    _run(bind, FUNCTION_DDL + TRIGGER_DDL)


def downgrade() -> None:
    raise RuntimeError(
        "Automatic operators downgrade is disabled; it would destroy codes and history."
    )
