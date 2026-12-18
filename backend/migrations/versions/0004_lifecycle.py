"""Lifecycle: inactive Factories, Operator/Terminal/membership state, last-Owner for users.

Revision ID: 0004_lifecycle
Revises: 0003_rbac
"""

import sqlalchemy as sa
from alembic import op

revision = "0004_lifecycle"
down_revision = "0003_rbac"
branch_labels = None
depends_on = None

REQUIRED_TABLES = ("factories", "permissions", "operators", "terminals", "memberships", "users", "operator_sessions", "audit_logs")

# Tables whose writes are rejected while their Factory is not ACTIVE. The metadata
# derives the same list for databases built with create_all, and a test compares them.
FACTORY_SCOPED_TABLES = (
    "batch_templates",
    "batch_variants",
    "batches",
    "compensation_adjustments",
    "compensation_rules",
    "compensation_statement_items",
    "compensation_statements",
    "contributions",
    "memberships",
    "notifications",
    "operation_notes",
    "operation_variants",
    "operations",
    "operator_auth_throttles",
    "operator_sessions",
    "operators",
    "payments",
    "role_permissions",
    "roles",
    "terminals",
)

SCHEMA_DDL = (
    "ALTER TABLE permissions ADD COLUMN category VARCHAR NOT NULL DEFAULT 'GENERAL'",
    "ALTER TABLE permissions ADD COLUMN owner_exclusive BOOLEAN NOT NULL DEFAULT false",
)

PERMISSION_DDL = (
    "INSERT INTO permissions (id, code, description, category) VALUES ('5a1c8d02-7e3b-4f96-b1d4-0e8a3c9f6d44'::uuid, 'roles.manage', 'Administer roles and their permissions. Exclusive to the Owner for now.', 'ADMIN') ON CONFLICT (code) DO UPDATE SET category = EXCLUDED.category",
    "INSERT INTO permissions (id, code, description, category) VALUES ('0b4f3f55-4d2b-4a63-9b52-7d1f2f0c1a11'::uuid, 'operators.manage', 'Activate or deactivate Operators and revoke their sessions.', 'ADMIN') ON CONFLICT (code) DO UPDATE SET category = EXCLUDED.category",
    "INSERT INTO permissions (id, code, description, category) VALUES ('3c9a1e77-8f14-4c0e-a6c2-5b7e9d2f4b22'::uuid, 'terminals.manage', 'Rotate Terminal credentials and revoke their sessions.', 'ADMIN') ON CONFLICT (code) DO UPDATE SET category = EXCLUDED.category",
    "INSERT INTO permissions (id, code, description, category) VALUES ('9e2d6b13-1a85-47f9-8d3c-2c6f0a7e5c33'::uuid, 'memberships.manage', 'Activate or deactivate memberships in this Factory.', 'ADMIN') ON CONFLICT (code) DO UPDATE SET category = EXCLUDED.category",
)

OWNER_EXCLUSIVE_DDL = (
    "UPDATE permissions SET owner_exclusive = true WHERE code = 'roles.manage'",
  )

FUNCTION_DDL = (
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
)

TRIGGER_DDL = (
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
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON batch_templates",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON batch_templates FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON batch_variants",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON batch_variants FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON batches",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON batches FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON compensation_adjustments",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON compensation_adjustments FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON compensation_rules",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON compensation_rules FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON compensation_statement_items",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON compensation_statement_items FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON compensation_statements",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON compensation_statements FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON contributions",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON contributions FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON memberships",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON memberships FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON notifications",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON notifications FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operation_notes",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operation_notes FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operation_variants",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operation_variants FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operations",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operations FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operator_auth_throttles",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operator_auth_throttles FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operator_sessions",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operator_sessions FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON operators",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON operators FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON payments",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON payments FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('payment')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON role_permissions",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON role_permissions FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('role')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON roles",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON roles FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
    "DROP TRIGGER IF EXISTS traza_000_factory_active ON terminals",
    "CREATE TRIGGER traza_000_factory_active BEFORE INSERT OR UPDATE OR DELETE ON terminals FOR EACH ROW EXECUTE FUNCTION traza_require_active_factory('factory_id')",
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza lifecycle migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError("Refusing lifecycle migration; required tables are missing: " + ", ".join(sorted(missing)))
    for statement in SCHEMA_DDL + PERMISSION_DDL + OWNER_EXCLUSIVE_DDL + FUNCTION_DDL + TRIGGER_DDL:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def downgrade() -> None:
    raise RuntimeError(
        "Automatic lifecycle downgrade is disabled; removing integrity guards needs a reviewed procedure."
    )
