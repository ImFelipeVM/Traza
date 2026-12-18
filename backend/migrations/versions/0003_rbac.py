"""Role-based access control: Owner identity, guards and audit triggers.

Revision ID: 0003_rbac
Revises: 0002_postgresql_triggers
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_rbac"
down_revision = "0002_postgresql_triggers"
branch_labels = None
depends_on = None

REQUIRED_TABLES = ("roles", "role_permissions", "memberships", "permissions", "audit_logs")

SCHEMA_DDL = (
    "ALTER TABLE roles ADD COLUMN system_key VARCHAR",
    "ALTER TABLE roles ADD CONSTRAINT ck_roles_system_key CHECK (system_key IS NULL OR system_key = 'OWNER')",
    "ALTER TABLE roles ADD CONSTRAINT ck_roles_name_not_blank CHECK (btrim(name) <> '')",
    "CREATE UNIQUE INDEX uq_roles_factory_owner ON roles (factory_id) WHERE system_key = 'OWNER'",
    "CREATE UNIQUE INDEX uq_roles_factory_lower_name ON roles (factory_id, lower(name))",
)

# Before this revision the Owner was recognized by the role name. Mark exactly one
# role per Factory, only where the match is unambiguous, and drop its explicit
# permission rows: the Owner now holds every permission implicitly.
BACKFILL_DDL = (
    """
    UPDATE roles SET system_key = 'OWNER'
     WHERE lower(name) = 'owner' AND system_key IS NULL
       AND factory_id IN (
           SELECT factory_id FROM roles WHERE lower(name) = 'owner'
            GROUP BY factory_id HAVING count(*) = 1
       )
    """,
    "DELETE FROM role_permissions WHERE role_id IN (SELECT id FROM roles WHERE system_key = 'OWNER')",
)

FUNCTION_DDL = (
    r"""
    CREATE OR REPLACE FUNCTION traza_assert_factory_permission(
        p_actor uuid, p_factory uuid, p_permission text
    ) RETURNS void LANGUAGE plpgsql AS $$
    BEGIN
        IF p_actor IS NULL THEN
            RAISE EXCEPTION 'active factory membership with permission % is required', p_permission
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
            RAISE EXCEPTION 'active factory membership with permission % is required', p_permission
                USING ERRCODE = '42501';
        END IF;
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
            IF OLD.system_key = 'OWNER' THEN
                RAISE EXCEPTION 'the Owner role cannot be modified' USING ERRCODE = '55000';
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
)

TRIGGER_DDL = (
    "DROP TRIGGER IF EXISTS traza_role_guard ON roles",
    "CREATE TRIGGER traza_role_guard BEFORE INSERT OR UPDATE OR DELETE ON roles FOR EACH ROW EXECUTE FUNCTION traza_guard_role()",
    "DROP TRIGGER IF EXISTS traza_role_permission_guard ON role_permissions",
    "CREATE TRIGGER traza_role_permission_guard BEFORE INSERT OR DELETE ON role_permissions FOR EACH ROW EXECUTE FUNCTION traza_guard_role_permission()",
    "DROP TRIGGER IF EXISTS traza_membership_role_guard ON memberships",
    "CREATE TRIGGER traza_membership_role_guard BEFORE UPDATE ON memberships FOR EACH ROW EXECUTE FUNCTION traza_guard_membership_role()",
    "DROP TRIGGER IF EXISTS traza_membership_active_owner ON memberships",
    "CREATE TRIGGER traza_membership_active_owner AFTER UPDATE OR DELETE ON memberships FOR EACH ROW EXECUTE FUNCTION traza_require_active_owner()",
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Traza RBAC migration requires PostgreSQL")
    target_schema = bind.scalar(sa.text("SELECT current_schema()"))
    existing = set(sa.inspect(bind).get_table_names(schema=target_schema))
    missing = set(REQUIRED_TABLES).difference(existing)
    if missing:
        raise RuntimeError("Refusing RBAC migration; required tables are missing: " + ", ".join(sorted(missing)))
    # Columns, then data, then guards, so the guards never see the backfill.
    for statement in SCHEMA_DDL + BACKFILL_DDL:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})
    for statement in FUNCTION_DDL + TRIGGER_DDL:
        bind.exec_driver_sql(statement, execution_options={"no_parameters": True})


def downgrade() -> None:
    raise RuntimeError(
        "Automatic RBAC downgrade is disabled; removing authorization guards needs a reviewed procedure."
    )
