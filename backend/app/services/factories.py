"""Creating a Factory and listing the Factories of an account."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.db.audit_context import set_audit_context, set_membership_origin
from app.models.audit import AuditLog
from app.models.factory_creation import FactoryCreationRequest
from app.models.identity import Factory, Membership, Role, User
from app.services.cadence import first_semi_month_start, validate_cadence, validate_timezone_name
from app.services.rbac import OWNER_KEY

OWNER_ROLE_NAME = "Propietario"
MAX_NAME_LENGTH = 120
MAX_KEY_LENGTH = 200
KEY_RETENTION = timedelta(hours=24)
DEFAULT_OPERATOR_IDLE_SECONDS = 5 * 60
PURGE_BATCH_SIZE = 100


class IdempotencyKeyReused(Exception):
    """The key was already used, by this account, for a different request (HTTP 409)."""


def normalize_factory_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned or len(cleaned) > MAX_NAME_LENGTH or not cleaned.isprintable():
        raise ValueError(f"Factory name must contain 1 to {MAX_NAME_LENGTH} visible characters")
    return cleaned


def _check_key(key: str) -> str:
    if not 1 <= len(key) <= MAX_KEY_LENGTH or not all("!" <= char <= "~" for char in key):
        raise ValueError(f"Idempotency-Key must be 1 to {MAX_KEY_LENGTH} visible ASCII characters")
    return key


def default_cadence(zone: ZoneInfo, now: datetime) -> dict[str, object]:
    """Calendar fortnights, starting with the first complete one, local time."""
    first = first_semi_month_start(now.astimezone(zone).date())
    return validate_cadence({"unit": "SEMI_MONTH", "anchor_date": first.isoformat()})


def purge_expired_creation_requests(session: Session, *, batch_size: int = PURGE_BATCH_SIZE) -> int:
    """Delete up to ``batch_size`` expired idempotency records; the caller commits.

    Expiry is decided by the database clock. Rows another transaction holds are
    skipped, so this never waits and never takes a key that is being renewed.
    Only the records go: the Factories they created stay.
    """
    expired = (
        select(FactoryCreationRequest.user_id, FactoryCreationRequest.idempotency_key)
        .where(FactoryCreationRequest.expires_at <= func.now())
        .order_by(FactoryCreationRequest.expires_at)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    result = session.execute(
        delete(FactoryCreationRequest)
        .where(
            tuple_(FactoryCreationRequest.user_id, FactoryCreationRequest.idempotency_key).in_(expired)
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount


def create_factory(
    session: Session,
    *,
    user_id: UUID,
    idempotency_key: str,
    name: str,
    timezone_name: str,
    now: datetime | None = None,
) -> dict[str, object]:
    """Create an ACTIVE Factory with its Owner role and the creator as Owner.

    Everything, including the idempotency record and the audit rows, is written
    in the caller's transaction; the caller commits. Repeating a key with the same
    request returns the stored answer and writes nothing. A concurrent request with
    the same key waits on the primary key until the first one commits or rolls back.
    """
    key = _check_key(idempotency_key)
    name = normalize_factory_name(name)
    zone = validate_timezone_name(timezone_name)
    request_hash = hashlib.sha256(
        json.dumps({"name": name, "timezone_name": timezone_name}, sort_keys=True).encode("ascii")
    ).hexdigest()

    # Holds off a concurrent deactivation of the account, which could otherwise
    # leave the new Factory without an active Owner.
    status = session.scalar(select(User.status).where(User.id == user_id).with_for_update(read=True))
    if status != "ACTIVE":
        raise PermissionError("Account is not active")

    same_key = (
        FactoryCreationRequest.user_id == user_id,
        FactoryCreationRequest.idempotency_key == key,
    )
    while True:
        claimed = session.execute(
            pg_insert(FactoryCreationRequest)
            .values(
                user_id=user_id,
                idempotency_key=key,
                request_hash=request_hash,
                expires_at=func.now() + KEY_RETENTION,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "idempotency_key"])
            .returning(FactoryCreationRequest.user_id)
        ).first()
        if claimed is not None:
            break
        record = session.execute(
            select(
                FactoryCreationRequest.request_hash,
                FactoryCreationRequest.response,
                FactoryCreationRequest.expires_at <= func.now(),
            )
            .where(*same_key)
            .with_for_update()
        ).one_or_none()
        if record is None:
            continue  # purged between the two statements: claim the key again
        stored_hash, response, expired = record
        if not expired:
            if stored_hash != request_hash:
                raise IdempotencyKeyReused("Idempotency-Key was already used for a different request")
            return response
        break  # an expired key is free again: its row is reused for the new Factory

    set_audit_context(session, actor_user_id=None)  # system provisioning of the Owner role
    cadence = default_cadence(zone, now or datetime.now(timezone.utc))
    factory = Factory(
        id=uuid4(),
        name=name,
        status="ACTIVE",
        timezone_name=timezone_name,
        production_cut_cadence=cadence,
        payment_cadence=dict(cadence),
        operator_session_idle_seconds=DEFAULT_OPERATOR_IDLE_SECONDS,
    )
    session.add(factory)
    session.flush()
    role = Role(id=uuid4(), factory_id=factory.id, name=OWNER_ROLE_NAME, system_key=OWNER_KEY)
    session.add(role)
    session.flush()
    set_membership_origin(session, "factory_creation")
    membership = Membership(
        id=uuid4(), user_id=user_id, factory_id=factory.id, role_id=role.id, status="ACTIVE"
    )
    session.add(membership)
    session.flush()

    settings = {
        "timezone_name": factory.timezone_name,
        "production_cut_cadence": factory.production_cut_cadence,
        "payment_cadence": factory.payment_cadence,
        "operator_session_idle_seconds": factory.operator_session_idle_seconds,
    }
    # No trigger records these inserts, so the service does, after the membership
    # exists: an audit actor must be a member of the Factory.
    session.add_all(
        AuditLog(
            factory_id=factory.id,
            actor_user_id=user_id,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            new_values=values,
        )
        for entity_type, entity_id, action, values in (
            ("Factory", factory.id, "factory.created",
             {"name": factory.name, "status": factory.status, **settings}),
            ("Role", role.id, "role.created", {"name": role.name, "system_key": OWNER_KEY}),
            ("Membership", membership.id, "membership.created",
             {"user_id": str(user_id), "role_id": str(role.id), "status": membership.status}),
        )
    )
    session.flush()
    session.refresh(factory, ["created_at"])

    response = {
        "id": str(factory.id),
        "name": factory.name,
        "status": factory.status,
        **settings,
        "created_at": factory.created_at.astimezone(timezone.utc).isoformat(),
        "role": {"id": str(role.id), "name": role.name},
        "is_owner": True,
    }
    session.execute(
        update(FactoryCreationRequest)
        .where(*same_key)
        .values(
            request_hash=request_hash,
            created_factory_id=factory.id,
            response=response,
            created_at=func.now(),
            expires_at=func.now() + KEY_RETENTION,
        )
    )
    purge_expired_creation_requests(session)
    return response


def list_factories(session: Session, *, user_id: UUID) -> list[dict[str, object]]:
    """Factories where the account has an ACTIVE membership, inactive Factories included."""
    rows = session.execute(
        select(Factory, Role.id, Role.name, Role.system_key)
        .select_from(Membership)
        .join(User, User.id == Membership.user_id)
        .join(Factory, Factory.id == Membership.factory_id)
        .join(Role, and_(Role.id == Membership.role_id, Role.factory_id == Membership.factory_id))
        .where(
            Membership.user_id == user_id,
            Membership.status == "ACTIVE",
            User.status == "ACTIVE",
        )
        .order_by(func.lower(Factory.name), Factory.id)
    ).all()
    return [
        {
            "id": str(factory.id),
            "name": factory.name,
            "status": factory.status,
            "timezone_name": factory.timezone_name,
            "created_at": factory.created_at.astimezone(timezone.utc).isoformat(),
            "role": {"id": str(role_id), "name": role_name},
            "is_owner": system_key == OWNER_KEY,
        }
        for factory, role_id, role_name, system_key in rows
    ]
