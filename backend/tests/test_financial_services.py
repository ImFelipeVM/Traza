import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from app.models.compensation import CompensationStatement, Payment
from app.services.compensation import assess_payment_overage, register_payment


class PaymentWarningTests(unittest.TestCase):
    def test_overage_is_advisory_and_does_not_reject_payment(self) -> None:
        statement = SimpleNamespace(id=uuid4(), factory_id=uuid4(), total_amount=Decimal("100"))
        membership = SimpleNamespace(id=uuid4())
        db = Mock()
        # factory_id, membership, locked statement, then the warning's three reads
        db.scalar.side_effect = [
            statement.factory_id, membership, statement, statement, Decimal("0"), Decimal("125")
        ]

        payment, warning = register_payment(
            db,
            statement_id=statement.id,
            actor_user_id=uuid4(),
            amount=Decimal("125"),
            status="COMPLETED",
        )

        self.assertIsInstance(payment, Payment)
        self.assertEqual(payment.status, "COMPLETED")
        self.assertTrue(warning.exceeds_compensation)
        self.assertEqual(warning.completed_payments, Decimal("125"))
        db.flush.assert_called_once()

    def test_warning_query_counts_only_completed_payments(self) -> None:
        statement_id = uuid4()
        statement = SimpleNamespace(id=statement_id, total_amount=Decimal("100"))
        db = Mock()
        db.scalar.side_effect = [statement, Decimal("10"), Decimal("100")]

        warning = assess_payment_overage(db, statement_id=statement_id)

        self.assertFalse(warning.exceeds_compensation)
        self.assertEqual(warning.compensation_net, Decimal("110"))
        payment_query = db.scalar.call_args_list[2].args[0]
        compiled = payment_query.compile(dialect=postgresql.dialect())
        self.assertIn("payments.status =", str(compiled))
        self.assertIn("COMPLETED", compiled.params.values())
        self.assertFalse(any(value in {"PENDING", "CANCELLED"} for value in compiled.params.values()))

    def test_http_schemas_do_not_accept_actor_identity(self) -> None:
        from app.api.routes.auth import LoginRequest
        from app.api.routes.factory_settings import FactoryCadenceUpdate
        from app.api.routes.payments import PaymentCreate, PaymentTransition

        for schema in (LoginRequest, PaymentCreate, PaymentTransition, FactoryCadenceUpdate):
            self.assertNotIn("actor_user_id", schema.model_fields)
            self.assertNotIn("recorded_by_user_id", schema.model_fields)


if __name__ == "__main__":
    unittest.main()
