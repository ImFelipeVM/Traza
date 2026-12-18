"""Financial writes and advisory payment overage evaluation."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context
from app.models.compensation import CompensationAdjustment, CompensationStatement, Payment
from app.services.authorization import require_resource_permission

_PAYMENT_STATUSES = {"PENDING", "COMPLETED", "CANCELLED"}
_INITIAL_PAYMENT_STATUSES = {"PENDING", "COMPLETED"}


def _decimal_amount(value: Decimal | int | str, *, label: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite decimal number")
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{label} must be a finite decimal number") from exc
    if not amount.is_finite():
        raise ValueError(f"{label} must be a finite decimal number")
    return amount


@dataclass(frozen=True)
class PaymentOverageWarning:
    compensation_net: Decimal
    completed_payments: Decimal
    exceeds_compensation: bool


def assess_payment_overage(session: Session, *, statement_id: UUID) -> PaymentOverageWarning:
    """Compare completed payments to net compensation; this never blocks writes."""
    statement = session.scalar(
        select(CompensationStatement).where(CompensationStatement.id == statement_id)
    )
    if statement is None:
        raise LookupError("Compensation statement not found")
    adjustment_total = session.scalar(
        select(func.coalesce(func.sum(CompensationAdjustment.amount), 0)).where(
            CompensationAdjustment.statement_id == statement_id
        )
    )
    completed_total = session.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.statement_id == statement_id, Payment.status == "COMPLETED"
        )
    )
    net = Decimal(statement.total_amount) + Decimal(adjustment_total or 0)
    completed = Decimal(completed_total or 0)
    return PaymentOverageWarning(net, completed, completed > net)


def register_payment(
    session: Session,
    *,
    statement_id: UUID,
    actor_user_id: UUID,
    amount: Decimal,
    status: str = "PENDING",
    notes: str | None = None,
) -> tuple[Payment, PaymentOverageWarning]:
    """Register a payment and return a non-blocking warning when overpaid."""
    amount = _decimal_amount(amount, label="Payment amount")
    if status not in _INITIAL_PAYMENT_STATUSES:
        raise ValueError("A payment must be created as PENDING or COMPLETED")
    if amount <= 0:
        raise ValueError("Payment amount must be positive")
    factory_id = session.scalar(
        select(CompensationStatement.factory_id).where(CompensationStatement.id == statement_id)
    )
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=factory_id,
        permission_code="payments.manage",
        not_found="Compensation statement not found",
    )
    statement = session.scalar(
        select(CompensationStatement)
        .where(
            CompensationStatement.id == statement_id,
            CompensationStatement.factory_id == factory_id,
        )
        .with_for_update()
    )
    if statement is None:
        raise LookupError("Compensation statement not found")
    set_audit_context(session, actor_user_id=actor_user_id)
    payment = Payment(
        statement_id=statement.id,
        amount=amount,
        status=status,
        paid_at=datetime.now(timezone.utc) if status == "COMPLETED" else None,
        recorded_by_user_id=actor_user_id,
        notes=notes,
    )
    session.add(payment)
    session.flush()
    return payment, assess_payment_overage(session, statement_id=statement.id)


def transition_payment_status(
    session: Session,
    *,
    payment_id: UUID,
    actor_user_id: UUID,
    new_status: str,
    reason: str | None = None,
) -> tuple[Payment, PaymentOverageWarning]:
    """Transition any payment state with a reason and append an audit entry."""
    if new_status not in _PAYMENT_STATUSES:
        raise ValueError("Payment status must be PENDING, COMPLETED, or CANCELLED")
    if not reason or not reason.strip():
        raise ValueError("A payment transition reason is required")
    factory_id = session.scalar(
        select(CompensationStatement.factory_id)
        .join(Payment, Payment.statement_id == CompensationStatement.id)
        .where(Payment.id == payment_id)
    )
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=factory_id,
        permission_code="payments.manage",
        not_found="Payment not found",
    )
    payment = session.scalar(
        select(Payment).where(Payment.id == payment_id).with_for_update()
    )
    if payment is None:
        raise LookupError("Payment not found")
    statement = session.scalar(
        select(CompensationStatement)
        .where(
            CompensationStatement.id == payment.statement_id,
            CompensationStatement.factory_id == factory_id,
        )
        .with_for_update()
    )
    if statement is None:
        raise LookupError("Payment not found")
    if payment.status != new_status:
        set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
        payment.status = new_status
        payment.paid_at = datetime.now(timezone.utc) if new_status == "COMPLETED" else None
        session.flush()
    return payment, assess_payment_overage(session, statement_id=statement.id)


def register_adjustment(
    session: Session,
    *,
    statement_id: UUID,
    actor_user_id: UUID,
    amount: Decimal,
    reason: str,
    contribution_id: UUID | None = None,
) -> CompensationAdjustment:
    """Append a signed adjustment without mutating statement/item snapshots."""
    amount = _decimal_amount(amount, label="Adjustment amount")
    if not reason.strip():
        raise ValueError("An adjustment reason is required")
    factory_id = session.scalar(
        select(CompensationStatement.factory_id).where(CompensationStatement.id == statement_id)
    )
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=factory_id,
        permission_code="compensation.adjust",
        not_found="Compensation statement not found",
    )
    statement = session.scalar(
        select(CompensationStatement)
        .where(
            CompensationStatement.id == statement_id,
            CompensationStatement.factory_id == factory_id,
        )
        .with_for_update()
    )
    if statement is None:
        raise LookupError("Compensation statement not found")
    adjustment_total = session.scalar(
        select(func.coalesce(func.sum(CompensationAdjustment.amount), 0)).where(
            CompensationAdjustment.statement_id == statement.id
        )
    )
    if Decimal(statement.total_amount) + Decimal(adjustment_total or 0) + amount < 0:
        raise ValueError("Adjustment cannot make net compensation negative")
    set_audit_context(session, actor_user_id=actor_user_id, reason=reason)
    adjustment = CompensationAdjustment(
        factory_id=statement.factory_id,
        statement_id=statement.id,
        contribution_id=contribution_id,
        amount=amount,
        reason=reason,
        recorded_by_user_id=actor_user_id,
    )
    session.add(adjustment)
    session.flush()
    return adjustment
