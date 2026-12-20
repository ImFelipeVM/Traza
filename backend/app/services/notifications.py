"""Factory-scoped in-app notification queries for their authenticated recipient."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import Membership
from app.models.notifications import Notification


def _require_active_membership(
    session: Session, *, recipient_user_id: UUID, factory_id: UUID, lock: bool
) -> None:
    """A write locks the membership so it cannot be revoked half way; a read does not."""
    statement = select(Membership.id).where(
        Membership.user_id == recipient_user_id,
        Membership.factory_id == factory_id,
        Membership.status == "ACTIVE",
    )
    if lock:
        statement = statement.with_for_update(read=True)
    membership = session.scalar(statement)
    if membership is None:
        raise LookupError("Factory not found")


def list_recipient_notifications(
    session: Session, *, recipient_user_id: UUID, factory_id: UUID, limit: int = 50
) -> list[Notification]:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    _require_active_membership(
        session, recipient_user_id=recipient_user_id, factory_id=factory_id, lock=False
    )
    return list(
        session.scalars(
            select(Notification)
            .where(
                Notification.recipient_user_id == recipient_user_id,
                Notification.factory_id == factory_id,
            )
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(limit)
        ).all()
    )


def mark_recipient_notification_read(
    session: Session,
    *,
    notification_id: UUID,
    recipient_user_id: UUID,
    factory_id: UUID,
) -> Notification:
    _require_active_membership(
        session, recipient_user_id=recipient_user_id, factory_id=factory_id, lock=True
    )
    notification = session.scalar(
        select(Notification)
        .where(
            Notification.id == notification_id,
            Notification.recipient_user_id == recipient_user_id,
            Notification.factory_id == factory_id,
        )
        .with_for_update()
    )
    if notification is None:
        raise LookupError("Notification not found")
    notification.is_read = True
    session.flush()
    return notification
