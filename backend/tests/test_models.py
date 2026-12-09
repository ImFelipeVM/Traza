import unittest

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import create_mock_engine
from sqlalchemy.orm import configure_mappers

from app.db.base import Base
from app.models import (
    AuditLog,
    Batch,
    BatchTemplate,
    CompensationAdjustment,
    CompensationStatement,
    Contribution,
    Factory,
    Membership,
    Notification,
    Operator,
    OperationVariant,
    Payment,
    Terminal,
    User,
)


class ModelMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configure_mappers()

    def test_every_approved_model_is_registered(self) -> None:
        self.assertEqual(
            set(Base.metadata.tables),
            {
                "users",
                "factories",
                "memberships",
                "roles",
                "permissions",
                "role_permissions",
                "operators",
                "terminals",
                "batch_templates",
                "batches",
                "batch_variants",
                "operations",
                "operation_variants",
                "contributions",
                "operation_notes",
                "audit_logs",
                "compensation_rules",
                "compensation_statements",
                "compensation_statement_items",
                "compensation_adjustments",
                "payments",
                "notifications",
            },
        )

    def test_relationships_resolve(self) -> None:
        self.assertEqual(Factory.notifications.property.mapper.class_, Notification)
        self.assertEqual(User.notifications.property.mapper.class_, Notification)
        self.assertEqual(Batch.template.property.mapper.class_, BatchTemplate)
        self.assertEqual(Operator.contributions.property.mapper.class_, Contribution)
        self.assertEqual(
            CompensationStatement.adjustments.property.mapper.class_,
            CompensationAdjustment,
        )
        self.assertEqual(Payment.statement.property.mapper.class_, CompensationStatement)

    def test_postgresql_metadata_creation_compiles_without_database(self) -> None:
        statements: list[str] = []
        engine = create_mock_engine(
            "postgresql+psycopg://",
            lambda statement, *args, **kwargs: statements.append(
                str(statement.compile(dialect=postgresql.dialect()))
            ),
        )
        Base.metadata.create_all(engine)
        self.assertEqual(len(statements), len(Base.metadata.tables))
        self.assertTrue(any('CREATE TABLE batches' in sql for sql in statements))


class ModelConstraintTests(unittest.TestCase):
    @staticmethod
    def constraints(model: type) -> list[object]:
        return list(model.__table__.constraints)

    def test_batch_code_is_unique_per_factory_and_template_is_optional(self) -> None:
        self.assertIn("factory_id", Batch.__table__.c)
        self.assertTrue(Batch.__table__.c.template_id.nullable)
        self.assertTrue(
            any(
                isinstance(constraint, UniqueConstraint)
                and {column.name for column in constraint.columns}
                == {"factory_id", "batch_code"}
                for constraint in self.constraints(Batch)
            )
        )

    def test_contribution_status_and_quantity_are_database_checked(self) -> None:
        checks = [
            str(constraint.sqltext)
            for constraint in self.constraints(Contribution)
            if isinstance(constraint, CheckConstraint)
        ]
        self.assertTrue(any("ACTIVE" in check and "WITHDRAWN" in check for check in checks))
        self.assertIn("quantity > 0", checks)

    def test_tenant_composite_foreign_keys_are_present(self) -> None:
        fks = [
            constraint
            for constraint in self.constraints(Contribution)
            if isinstance(constraint, ForeignKeyConstraint)
        ]
        self.assertTrue(
            any(
                [element.parent.name for element in fk.elements]
                == ["operation_variant_id", "factory_id"]
                for fk in fks
            )
        )
        self.assertTrue(
            any(
                [element.parent.name for element in fk.elements]
                == ["operator_id", "factory_id"]
                for fk in fks
            )
        )
        operation_variant_fks = [
            constraint
            for constraint in self.constraints(OperationVariant)
            if isinstance(constraint, ForeignKeyConstraint)
        ]
        self.assertTrue(
            any(
                [element.parent.name for element in fk.elements]
                == ["operation_id", "batch_id", "factory_id"]
                for fk in operation_variant_fks
            )
        )
        batch_fks = [
            constraint
            for constraint in self.constraints(Batch)
            if isinstance(constraint, ForeignKeyConstraint)
        ]
        self.assertTrue(
            any(
                [element.parent.name for element in fk.elements]
                == ["created_by", "factory_id"]
                for fk in batch_fks
            )
        )
        notification_fks = [
            constraint
            for constraint in self.constraints(Notification)
            if isinstance(constraint, ForeignKeyConstraint)
        ]
        self.assertTrue(
            any(
                [element.parent.name for element in fk.elements]
                == ["recipient_user_id", "factory_id"]
                for fk in notification_fks
            )
        )

    def test_pin_hash_and_terminal_credentials_are_separate(self) -> None:
        self.assertIn("pin_hash", Operator.__table__.c)
        self.assertNotIn("pin", Operator.__table__.c)
        self.assertIn("credential_hash", Terminal.__table__.c)

    def test_payments_only_reference_compensation_statement(self) -> None:
        self.assertIn("statement_id", Payment.__table__.c)
        self.assertNotIn("factory_id", Payment.__table__.c)
        self.assertNotIn("operator_id", Payment.__table__.c)

    def test_statement_item_and_audit_history_constraints_exist(self) -> None:
        statement_uniques = [
            constraint
            for constraint in self.constraints(CompensationStatement)
            if isinstance(constraint, UniqueConstraint)
        ]
        self.assertTrue(
            any(
                {column.name for column in constraint.columns}
                == {"factory_id", "operator_id", "period_start", "period_end"}
                for constraint in statement_uniques
            )
        )
        self.assertIn("old_values", AuditLog.__table__.c)
        self.assertIn("new_values", AuditLog.__table__.c)
        self.assertIn("reason", AuditLog.__table__.c)
        self.assertIn("amount", CompensationAdjustment.__table__.c)
        self.assertIn("recipient_user_id", Notification.__table__.c)
        self.assertIn("email", User.__table__.c)
        self.assertIn("factory_id", Membership.__table__.c)


if __name__ == "__main__":
    unittest.main()
