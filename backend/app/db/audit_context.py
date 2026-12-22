"""Transaction-local actor context consumed by PostgreSQL audit triggers."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


MEMBERSHIP_ORIGIN_SETTING = "traza.membership_origin"
MEMBERSHIP_ORIGINS = ("factory_creation", "invitation")


def set_membership_origin(session: Session, origin: str) -> None:
    """Declare, for this transaction only, why a membership is about to be inserted.

    Only backend services call this, with a constant: the value never comes from a
    request. The ``memberships`` trigger refuses an insert without a valid origin.
    """
    if origin not in MEMBERSHIP_ORIGINS:
        raise ValueError("Unknown membership origin")
    session.execute(
        text("SELECT set_config(:name, :origin, true)"),
        {"name": MEMBERSHIP_ORIGIN_SETTING, "origin": origin},
    )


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


OPERATOR_ORIGIN_SETTING = "traza.operator_origin"
OPERATOR_ORIGINS = ("activation", "reset", "key_rotation")


def set_operator_origin(session: Session, origin: str) -> None:
    """Declare, for this transaction only, why an Operator's code or PIN is about to change.

    Only backend services call this, with a constant. The ``operators`` trigger refuses a
    change of the stored code or PIN without a matching origin, and refuses replacing
    one PIN hash with another under any origin.
    """
    if origin not in OPERATOR_ORIGINS:
        raise ValueError("Unknown Operator origin")
    session.execute(
        text("SELECT set_config(:name, :origin, true)"),
        {"name": OPERATOR_ORIGIN_SETTING, "origin": origin},
    )
