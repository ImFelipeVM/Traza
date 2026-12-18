"""Authenticated retrieval and read acknowledgement for persisted notifications."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_principal
from app.db.session import get_db
from app.services.authentication import AuthenticatedPrincipal
from app.services.notifications import (
    list_recipient_notifications,
    mark_recipient_notification_read,
)

router = APIRouter(prefix="/factories/{factory_id}/notifications", tags=["notifications"])


def _serialize(item) -> dict[str, object]:
    return {
        "id": str(item.id),
        "factory_id": str(item.factory_id),
        "type": item.type,
        "title": item.title,
        "message": item.message,
        "is_read": item.is_read,
        "created_at": item.created_at.isoformat(),
    }


@router.get("")
def list_notifications(
    factory_id: UUID,
    limit: int = Query(default=50, ge=1, le=100),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> list[dict[str, object]]:
    try:
        items = list_recipient_notifications(
            db, recipient_user_id=principal.user_id, factory_id=factory_id, limit=limit
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Factory not found") from exc
    return [_serialize(item) for item in items]


@router.patch("/{notification_id}/read")
def mark_notification_read(
    factory_id: UUID,
    notification_id: UUID,
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        item = mark_recipient_notification_read(
            db,
            notification_id=notification_id,
            recipient_user_id=principal.user_id,
            factory_id=factory_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Notification not found") from exc
    db.commit()
    return _serialize(item)
