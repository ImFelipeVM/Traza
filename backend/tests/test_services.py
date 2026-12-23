import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from app.services.compensation import register_adjustment, register_payment, transition_payment_status
from app.services.production import (
    correct_contribution,
    register_contribution,
    register_contribution_with_status,
    withdraw_contribution,
)
from app.services.notifications import mark_recipient_notification_read


class ServiceInputValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.session = Mock()

    def test_contribution_correction_requires_reason_and_supported_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "reason"):
            correct_contribution(
                self.session, contribution_id=uuid4(), actor_user_id=uuid4(),
                reason=" ", changes={"quantity": 3}
            )
        with self.assertRaisesRegex(ValueError, "Changes"):
            correct_contribution(
                self.session, contribution_id=uuid4(), actor_user_id=uuid4(),
                reason="Corrected", changes={"status": "WITHDRAWN"}
            )
        self.session.scalar.assert_not_called()

    def test_withdrawal_requires_reason_before_database_access(self) -> None:
        with self.assertRaisesRegex(ValueError, "reason"):
            withdraw_contribution(
                self.session, contribution_id=uuid4(), actor_user_id=uuid4(), reason=""
            )
        self.session.scalar.assert_not_called()

    def test_contribution_registration_validates_quantity_before_database_access(self) -> None:
        for quantity in (0, -1, 1_000_001, True, 1.5):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                register_contribution(
                    self.session,
                    factory_id=uuid4(),
                    operation_variant_id=uuid4(),
                    operator_id=uuid4(),
                    terminal_id=uuid4(),
                    terminal_credential_hash="hash",
                    quantity=quantity, session_factory_epoch=0,
                )
        self.session.scalar.assert_not_called()

    def test_the_session_epoch_cannot_be_left_out(self) -> None:
        for function in (register_contribution, register_contribution_with_status):
            with self.subTest(function=function.__name__), self.assertRaises(TypeError):
                function(
                    self.session, factory_id=uuid4(), operation_variant_id=uuid4(),
                    operator_id=uuid4(), terminal_id=uuid4(), terminal_credential_hash="hash",
                    quantity=1,
                )
        self.session.scalar.assert_not_called()

    def test_contribution_registration_locks_and_rereads_identity_rows(self) -> None:
        # The plain read of the variant's operation and production order, then the locked rows.
        self.session.execute.return_value.first.return_value = (uuid4(), uuid4())
        self.session.scalar.side_effect = [
            SimpleNamespace(status="OPEN"),  # production order, shared
            SimpleNamespace(status="OPEN"),  # operation, exclusive
            SimpleNamespace(status="ACTIVE"),
            SimpleNamespace(status="ACTIVE", revoked_at=None, credential_hash="hash"),
            SimpleNamespace(status="ACTIVE", operator_session_epoch=0),
            SimpleNamespace(id=uuid4(), client_request_id=uuid4(), quantity=1),
        ]
        register_contribution(
            self.session,
            factory_id=uuid4(),
            operation_variant_id=uuid4(),
            operator_id=uuid4(),
            terminal_id=uuid4(),
            terminal_credential_hash="hash",
            quantity=1, session_factory_epoch=0,
        )

        statements = [call.args[0] for call in self.session.scalar.call_args_list]
        batch, operation, *shared = statements[:5]
        self.assertTrue(batch._for_update_arg.read)  # the production order first, shared
        self.assertFalse(operation._for_update_arg.read)  # then the operation, exclusive
        for statement in shared:  # Operator, Terminal, Factory
            self.assertTrue(statement._for_update_arg.read)
            self.assertTrue(statement.get_execution_options()["populate_existing"])
        self.assertEqual(len(statements), 6)  # the last one reads the stored row back

    def test_mark_notification_read_requires_active_factory_membership(self) -> None:
        self.session.scalar.return_value = None
        with self.assertRaisesRegex(LookupError, "Factory not found"):
            mark_recipient_notification_read(
                self.session,
                notification_id=uuid4(),
                recipient_user_id=uuid4(),
                factory_id=uuid4(),
            )
        self.session.scalar.assert_called_once()
        membership_query = self.session.scalar.call_args.args[0]
        self.assertTrue(membership_query._for_update_arg.read)

    def test_payment_status_values_are_restricted(self) -> None:
        with self.assertRaisesRegex(ValueError, "PENDING or COMPLETED"):
            register_payment(
                self.session, statement_id=uuid4(), actor_user_id=uuid4(),
                amount=1, status="CANCELLED"
            )
        with self.assertRaisesRegex(ValueError, "PENDING, COMPLETED, or CANCELLED"):
            transition_payment_status(
                self.session, payment_id=uuid4(), actor_user_id=uuid4(), new_status="VOID"
            )
        self.session.scalar.assert_not_called()

    def test_cancelled_payment_cannot_be_created_directly(self) -> None:
        with self.assertRaisesRegex(ValueError, "PENDING or COMPLETED"):
            register_payment(
                self.session,
                statement_id=uuid4(),
                actor_user_id=uuid4(),
                amount=1,
                status="CANCELLED",
            )
        self.session.scalar.assert_not_called()

    def test_payment_transition_requires_reason_before_database_access(self) -> None:
        with self.assertRaisesRegex(ValueError, "reason"):
            transition_payment_status(
                self.session,
                payment_id=uuid4(),
                actor_user_id=uuid4(),
                new_status="PENDING",
                reason=" ",
            )
        self.session.scalar.assert_not_called()

    def test_adjustment_requires_a_reason_before_database_access(self) -> None:
        with self.assertRaisesRegex(ValueError, "reason"):
            register_adjustment(
                self.session, statement_id=uuid4(), actor_user_id=uuid4(),
                amount=1, reason=" "
            )
        self.session.scalar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
