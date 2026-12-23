import importlib.util
import re
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from psycopg._queries import PostgresQuery
from psycopg.adapt import Transformer
from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.db.base import Base


BACKEND_ROOT = Path(__file__).resolve().parents[1]
VERSIONS = BACKEND_ROOT / "migrations" / "versions"


def load_revision(filename: str):
    path = VERSIONS / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load Alembic revision {filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def column_ddl(create_table: str, column: str) -> str:
    """Return the definition line of one column inside a CREATE TABLE statement."""
    for line in create_table.splitlines():
        if line.strip().startswith(f"{column} "):
            return line.strip().rstrip(",")
    raise AssertionError(f"column {column} not found")


def model_column_ddl(table: str, column: str) -> str:
    ddl = CreateTable(Base.metadata.tables[table]).compile(dialect=postgresql.dialect())
    return column_ddl(str(ddl), column)


def initial_column_ddl(table: str, column: str) -> str:
    initial = load_revision("0001_initial_schema.py")
    statement = next(
        ddl for ddl in initial.TABLE_DDL if ddl.lstrip().startswith(f"CREATE TABLE {table} (")
    )
    return column_ddl(statement, column)


class MigrationStructureTests(unittest.TestCase):
    def test_initial_revision_covers_metadata_and_refuses_existing_schema(self) -> None:
        initial = load_revision("0001_initial_schema.py")
        source = (VERSIONS / "0001_initial_schema.py").read_text(encoding="utf-8")

        # factory_creation_requests comes later, from 0006, factory_invitations from 0008 and
        # batch_code_counters from 0010.
        self.assertEqual(
            set(initial.TABLE_NAMES) | {"factory_creation_requests", "factory_invitations", "operator_codes",
                                         "operator_activations", "operator_auth_events",
                                         "batch_code_counters"},
            set(Base.metadata.tables),
        )
        self.assertEqual(
            {entry[1] for entry in initial.PERMISSION_CATALOG},
            {
                "payments.manage",
                "contributions.correct",
                "compensation.adjust",
                "factory.settings.manage",
                "operations.manage",
            },
        )
        self.assertEqual(
            sum(statement.lstrip().startswith("CREATE TABLE") for statement in initial.TABLE_DDL),
            len(initial.TABLE_NAMES),
        )
        self.assertFalse(any("CREATE TRIGGER" in statement for statement in initial.TABLE_DDL))
        self.assertFalse(any("DROP TABLE" in statement for statement in initial.TABLE_DDL))
        self.assertIn("Refusing initial schema migration", source)

    def test_trigger_revision_is_separate_and_explicit(self) -> None:
        triggers = load_revision("0002_postgresql_triggers.py")

        self.assertEqual(triggers.down_revision, "0001_initial_schema")
        self.assertTrue(triggers.FUNCTION_DDL)
        self.assertTrue(triggers.TRIGGER_DDL)
        self.assertFalse(
            any("%%" in ddl for ddl in triggers.FUNCTION_DDL),
            "Raw exec_driver_sql migration must use PostgreSQL's single-% RAISE placeholders",
        )
        self.assertTrue(any("CREATE TRIGGER traza_01_contribution_operation_open" in ddl for ddl in triggers.TRIGGER_DDL))
        self.assertTrue(any("CREATE TRIGGER traza_payment_audit" in ddl for ddl in triggers.TRIGGER_DDL))
        self.assertFalse(any("DROP TABLE" in ddl for ddl in triggers.FUNCTION_DDL + triggers.TRIGGER_DDL))

    def test_trigger_upgrade_statements_are_accepted_by_psycopg(self) -> None:
        """H-01: without no_parameters, psycopg parses every % in the raw SQL."""
        triggers = load_revision("0002_postgresql_triggers.py")
        bind = MagicMock()
        bind.dialect.name = "postgresql"

        with patch.object(triggers, "op") as op, patch.object(triggers, "sa") as sa:
            op.get_bind.return_value = bind
            sa.inspect.return_value.get_table_names.return_value = list(triggers.REQUIRED_TABLES)
            triggers.upgrade()

        calls = bind.exec_driver_sql.call_args_list
        self.assertEqual(
            [call.args[0] for call in calls],
            list(triggers.FUNCTION_DDL + triggers.TRIGGER_DDL),
        )
        for call in calls:
            statement = call.args[0]
            if call.kwargs.get("execution_options", {}).get("no_parameters"):
                continue
            # SQLAlchemy otherwise passes {} to psycopg, which parses placeholders.
            with self.subTest(statement=" ".join(statement.split())[:90]):
                PostgresQuery(Transformer()).convert(statement, {})

    def test_audit_log_id_is_generated_by_the_database(self) -> None:
        """H-02: trigger inserts omit id, so the column needs a server default."""
        expected = "id UUID DEFAULT gen_random_uuid() NOT NULL"

        self.assertEqual(model_column_ddl("audit_logs", "id"), expected)
        self.assertEqual(initial_column_ddl("audit_logs", "id"), expected)

    def test_membership_created_at_is_evaluated_per_insert(self) -> None:
        """H-08: DEFAULT 'now()' is frozen at table creation; now() is not."""
        expected = "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL"

        self.assertEqual(model_column_ddl("memberships", "created_at"), expected)
        self.assertEqual(initial_column_ddl("memberships", "created_at"), expected)

    def test_every_foreign_key_targets_a_unique_key(self) -> None:
        """PostgreSQL rejects CREATE TABLE when the referenced columns are not unique."""
        missing = []
        for table in Base.metadata.tables.values():
            for foreign_key in table.foreign_key_constraints:
                target = foreign_key.elements[0].column.table
                referenced = {element.column.name for element in foreign_key.elements}
                keys = [{column.name for column in target.primary_key}]
                keys += [
                    {column.name for column in constraint.columns}
                    for constraint in target.constraints
                    if isinstance(constraint, UniqueConstraint)
                ]
                if referenced not in keys:
                    missing.append(foreign_key.name)

        self.assertEqual(sorted(missing), [])
        initial = load_revision("0001_initial_schema.py")
        operations = next(
            ddl for ddl in initial.TABLE_DDL if ddl.lstrip().startswith("CREATE TABLE operations (")
        )
        self.assertIn("CONSTRAINT uq_operations_id_factory UNIQUE (id, factory_id)", operations)


class RbacMigrationTests(unittest.TestCase):
    """0003 is an incremental revision; 0001 and 0002 are never edited for RBAC."""

    def setUp(self) -> None:
        self.rbac = load_revision("0003_rbac.py")

    def test_revision_is_chained_after_the_trigger_revision(self) -> None:
        self.assertEqual(self.rbac.down_revision, "0002_postgresql_triggers")
        self.assertEqual(self.rbac.revision, "0003_rbac")

    def test_earlier_revisions_do_not_mention_the_new_column(self) -> None:
        for name in ("0001_initial_schema.py", "0002_postgresql_triggers.py"):
            self.assertNotIn("system_key", (VERSIONS / name).read_text(encoding="utf-8"), name)

    def test_statements_are_safe_for_raw_execution(self) -> None:
        statements = self.rbac.SCHEMA_DDL + self.rbac.FUNCTION_DDL + self.rbac.TRIGGER_DDL
        self.assertFalse(any("%%" in ddl for ddl in statements))
        self.assertFalse(any("DROP TABLE" in ddl for ddl in statements))

    def test_upgrade_runs_every_statement_without_parameter_parsing(self) -> None:
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        with patch.object(self.rbac, "op") as op, patch.object(self.rbac, "sa") as sa:
            op.get_bind.return_value = bind
            sa.inspect.return_value.get_table_names.return_value = list(self.rbac.REQUIRED_TABLES)
            self.rbac.upgrade()
        calls = bind.exec_driver_sql.call_args_list
        expected = (
            self.rbac.SCHEMA_DDL + self.rbac.BACKFILL_DDL + self.rbac.FUNCTION_DDL + self.rbac.TRIGGER_DDL
        )
        self.assertEqual([call.args[0] for call in calls], list(expected))
        self.assertTrue(all(call.kwargs["execution_options"] == {"no_parameters": True} for call in calls))

    def test_metadata_installs_the_same_guards_as_the_migration(self) -> None:
        """create_all-based databases and migrated databases must not drift apart."""
        from app.db import postgresql_integrity as integrity

        def normal(sql: str) -> str:
            return " ".join(sql.replace("%%", "%").split())

        registered = {normal(sql) for sql in integrity._FUNCTIONS + integrity._TRIGGERS}
        replaced_later = {
            re.search(r"FUNCTION (\w+)\(", ddl).group(1)
            for ddl in load_revision("0004_lifecycle.py").FUNCTION_DDL
        }
        current = [
            ddl for ddl in self.rbac.FUNCTION_DDL
            if re.search(r"FUNCTION (\w+)\(", ddl).group(1) not in replaced_later
        ]
        for statement in current + list(self.rbac.TRIGGER_DDL):
            with self.subTest(statement=normal(statement)[:80]):
                self.assertIn(normal(statement), registered)

    def test_model_and_migration_agree_on_role_identity_constraints(self) -> None:
        roles = Base.metadata.tables["roles"]
        self.assertIn("system_key", roles.c)
        names = {constraint.name for constraint in roles.constraints} | {index.name for index in roles.indexes}
        self.assertTrue({"ck_roles_system_key", "ck_roles_name_not_blank"} <= names)
        self.assertTrue({"uq_roles_factory_owner", "uq_roles_factory_lower_name"} <= names)
        migration_sql = " ".join(self.rbac.SCHEMA_DDL)
        for name in ("ck_roles_system_key", "ck_roles_name_not_blank", "uq_roles_factory_owner", "uq_roles_factory_lower_name"):
            self.assertIn(name, migration_sql)


class LifecycleMigrationTests(unittest.TestCase):
    """0004 is incremental too: 0001 to 0003 are never edited for the lifecycle."""

    def setUp(self) -> None:
        self.lifecycle = load_revision("0004_lifecycle.py")

    def all_statements(self):
        m = self.lifecycle
        return tuple(m.SCHEMA_DDL + m.PERMISSION_DDL + m.OWNER_EXCLUSIVE_DDL + m.FUNCTION_DDL + m.TRIGGER_DDL)

    def test_revision_is_chained_after_rbac(self) -> None:
        self.assertEqual((self.lifecycle.revision, self.lifecycle.down_revision), ("0004_lifecycle", "0003_rbac"))

    def test_earlier_revisions_do_not_mention_the_lifecycle(self) -> None:
        for name in ("0001_initial_schema.py", "0002_postgresql_triggers.py", "0003_rbac.py"):
            text = (VERSIONS / name).read_text(encoding="utf-8")
            for word in ("owner_exclusive", "traza_000_factory_active", "operators.manage"):
                self.assertNotIn(word, text, name)

    def test_statements_are_safe_for_raw_execution(self) -> None:
        self.assertFalse(any("%%" in ddl for ddl in self.all_statements()))
        self.assertFalse(any("DROP TABLE" in ddl for ddl in self.all_statements()))

    def test_upgrade_runs_every_statement_without_parameter_parsing(self) -> None:
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        with patch.object(self.lifecycle, "op") as op, patch.object(self.lifecycle, "sa") as sa:
            op.get_bind.return_value = bind
            sa.inspect.return_value.get_table_names.return_value = list(self.lifecycle.REQUIRED_TABLES)
            self.lifecycle.upgrade()
        calls = bind.exec_driver_sql.call_args_list
        self.assertEqual([call.args[0] for call in calls], list(self.all_statements()))
        self.assertTrue(all(call.kwargs["execution_options"] == {"no_parameters": True} for call in calls))

    def test_roles_manage_is_created_owner_exclusive_in_the_admin_category(self) -> None:
        sql = " ".join(self.lifecycle.PERMISSION_DDL + self.lifecycle.OWNER_EXCLUSIVE_DDL)
        for code in ("roles.manage", "operators.manage", "terminals.manage", "memberships.manage"):
            self.assertIn(code, sql)
        self.assertIn("'ADMIN'", sql)
        self.assertIn("owner_exclusive = true WHERE code = 'roles.manage'", sql)

    def test_barrier_tables_match_the_metadata(self) -> None:
        from app.db.postgresql_integrity import _factory_barrier_statements

        in_migration = {
            re.search(r"ON (\w+) FOR EACH ROW", ddl).group(1)
            for ddl in self.lifecycle.TRIGGER_DDL if "traza_000_factory_active BEFORE" in ddl
        }
        in_metadata = {
            re.search(r"ON (\w+) FOR", sql).group(1)
            for sql in _factory_barrier_statements(Base.metadata) if sql.startswith("CREATE TRIGGER")
        }
        # factory_invitations is created, with its barrier, by 0008; the operator ledger,
        # activation and event tables by 0009; the batch code counter by 0010.
        self.assertEqual(
            in_migration
            | {"factory_invitations", "operator_codes", "operator_activations", "operator_auth_events",
               "batch_code_counters"},
            in_metadata,
        )
        self.assertEqual(in_migration, set(self.lifecycle.FACTORY_SCOPED_TABLES))
        self.assertTrue({"factories", "audit_logs", "users", "permissions"}.isdisjoint(in_migration))

    def test_a_future_table_with_factory_id_gets_the_barrier_automatically(self) -> None:
        from sqlalchemy import Column, MetaData, String, Table, Uuid
        from app.db.postgresql_integrity import _factory_barrier_statements

        metadata = MetaData()
        Table("future_things", metadata, Column("id", Uuid, primary_key=True), Column("factory_id", Uuid))
        Table("global_things", metadata, Column("id", Uuid, primary_key=True), Column("name", String))
        Table("factories", metadata, Column("id", Uuid, primary_key=True))
        statements = " ".join(_factory_barrier_statements(metadata))
        self.assertIn("ON future_things", statements)
        self.assertNotIn("global_things", statements)
        self.assertNotIn("ON factories", statements)

    def test_metadata_installs_the_same_functions_as_the_migration(self) -> None:
        from app.db import postgresql_integrity as integrity

        def normal(sql: str) -> str:
            return " ".join(sql.replace("%%", "%").split())

        registered = {normal(sql) for sql in integrity._FUNCTIONS + integrity._TRIGGERS}
        static = [d for d in self.lifecycle.FUNCTION_DDL] + [
            d for d in self.lifecycle.TRIGGER_DDL if "traza_000_factory_active" not in d
        ]
        for statement in static:
            with self.subTest(statement=normal(statement)[:80]):
                self.assertIn(normal(statement), registered)

    def test_permission_model_carries_the_new_columns(self) -> None:
        permissions = Base.metadata.tables["permissions"]
        self.assertIn("category", permissions.c)
        self.assertIn("owner_exclusive", permissions.c)
        self.assertIn("owner_exclusive", " ".join(self.lifecycle.SCHEMA_DDL))


class AccountsMigrationTests(unittest.TestCase):
    """0005 is incremental: users gain a name and a case-insensitive unique email."""

    def setUp(self) -> None:
        self.accounts = load_revision("0005_accounts.py")

    def test_revision_is_chained_after_the_lifecycle(self) -> None:
        self.assertEqual((self.accounts.revision, self.accounts.down_revision), ("0005_accounts", "0004_lifecycle"))

    def test_earlier_revisions_do_not_mention_the_accounts_objects(self) -> None:
        for name in ("0001_initial_schema.py", "0002_postgresql_triggers.py", "0003_rbac.py", "0004_lifecycle.py"):
            text = (VERSIONS / name).read_text(encoding="utf-8")
            for word in ("display_name", "uq_users_email_normalized"):
                self.assertNotIn(word, text, name)

    def test_statements_are_safe_and_never_drop_data(self) -> None:
        statements = self.accounts.SCHEMA_DDL
        self.assertFalse(any("%%" in ddl for ddl in statements))
        self.assertFalse(any(re.search(r"DROP|DELETE|TRUNCATE", ddl) for ddl in statements))

    def test_upgrade_checks_for_duplicates_before_changing_anything(self) -> None:
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        bind.exec_driver_sql.return_value.fetchall.return_value = [("a@b.co",)]
        with patch.object(self.accounts, "op") as op, patch.object(self.accounts, "sa") as sa:
            op.get_bind.return_value = bind
            sa.inspect.return_value.get_table_names.return_value = ["users"]
            with self.assertRaisesRegex(RuntimeError, "no data was changed"):
                self.accounts.upgrade()
        executed = [call.args[0] for call in bind.exec_driver_sql.call_args_list]
        self.assertEqual(executed, [self.accounts.DUPLICATE_EMAILS_SQL])

    def test_upgrade_runs_every_statement_without_parameter_parsing(self) -> None:
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        bind.exec_driver_sql.return_value.fetchall.return_value = []
        with patch.object(self.accounts, "op") as op, patch.object(self.accounts, "sa") as sa:
            op.get_bind.return_value = bind
            sa.inspect.return_value.get_table_names.return_value = ["users"]
            self.accounts.upgrade()
        calls = bind.exec_driver_sql.call_args_list[1:]
        self.assertEqual([call.args[0] for call in calls], list(self.accounts.SCHEMA_DDL))
        self.assertTrue(all(call.kwargs["execution_options"] == {"no_parameters": True} for call in calls))

    def test_model_and_migration_agree(self) -> None:
        users = Base.metadata.tables["users"]
        self.assertFalse(users.c.display_name.nullable)
        names = {c.name for c in users.constraints} | {i.name for i in users.indexes}
        self.assertTrue({"ck_users_display_name_not_blank", "uq_users_email_normalized"} <= names)
        sql = " ".join(self.accounts.SCHEMA_DDL)
        for name in ("ck_users_display_name_not_blank", "uq_users_email_normalized"):
            self.assertIn(name, sql)


if __name__ == "__main__":
    unittest.main()
