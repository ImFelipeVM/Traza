"""Transaction-local actor context consumed by PostgreSQL audit triggers."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


def set_audit_context(
    session: Session, *, actor_user_id: UUID | None, reason: str | None = None
) -> None:
    """Set actor/reason for the current transaction without persisting secrets.

    Call this after the transaction has started and before a correction, payment
    status change, or compensation adjustment. PostgreSQL triggers independently
    check the actor's active factory membership and required permission.
    """
    session.execute(
        text("SELECT set_config('traza.actor_user_id', :actor_id, true)"),
        {"actor_id": str(actor_user_id) if actor_user_id is not None else ""},
    )
    session.execute(
        text("SELECT set_config('traza.reason', :reason, true)"),
        {"reason": reason or ""},
    )
