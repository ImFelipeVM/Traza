"""Factory-local cadence validation and half-open period calculation."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, Mapping
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import Factory
from app.db.audit_context import set_audit_context
from app.services.authorization import require_resource_permission

_ALLOWED_UNITS = {"DAY", "WEEK", "MONTH"}


@dataclass(frozen=True)
class CadencePeriod:
    start: datetime
    end: datetime


def validate_timezone_name(name: str) -> ZoneInfo:
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("timezone_name must be a valid IANA time-zone identifier") from exc
    if name.startswith(("+", "-")) or name in {"UTC+0", "GMT+0"}:
        raise ValueError("timezone_name must be an IANA identifier, not a fixed offset")
    return zone


def validate_cadence(value: Mapping[str, Any]) -> dict[str, Any]:
    unit = value.get("unit")
    interval = value.get("interval")
    anchor_text = value.get("anchor_date")
    if unit not in _ALLOWED_UNITS:
        raise ValueError("cadence unit must be DAY, WEEK, or MONTH")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
        raise ValueError("cadence interval must be a positive integer")
    if not isinstance(anchor_text, str):
        raise ValueError("cadence anchor_date must be an ISO date")
    try:
        anchor = date.fromisoformat(anchor_text)
    except ValueError as exc:
        raise ValueError("cadence anchor_date must be an ISO date") from exc
    if anchor.isoformat() != anchor_text:
        raise ValueError("cadence anchor_date must use YYYY-MM-DD format")
    return {"unit": unit, "interval": interval, "anchor_date": anchor.isoformat()}


def _add_months(value: date, months: int) -> date:
    month_index = value.year * 12 + value.month - 1 + months
    year, month_index = divmod(month_index, 12)
    if not 1 <= year <= 9999:
        raise ValueError("Cadence period falls outside the supported date range")
    month = month_index + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _add_days(value: date, days: int) -> date:
    try:
        return value + timedelta(days=days)
    except OverflowError as exc:
        raise ValueError("Cadence period falls outside the supported date range") from exc


def _period_dates(target: date, cadence: Mapping[str, Any]) -> tuple[date, date]:
    settings = validate_cadence(cadence)
    anchor = date.fromisoformat(settings["anchor_date"])
    unit, interval = settings["unit"], settings["interval"]
    if unit == "DAY":
        step = interval
        periods = (target - anchor).days // step
        start = _add_days(anchor, periods * step)
        return start, _add_days(start, step)
    if unit == "WEEK":
        step = interval * 7
        periods = (target - anchor).days // step
        start = _add_days(anchor, periods * step)
        return start, _add_days(start, step)

    month_delta = (target.year - anchor.year) * 12 + target.month - anchor.month
    periods = month_delta // interval
    start = _add_months(anchor, periods * interval)
    if start > target:
        periods -= 1
        start = _add_months(anchor, periods * interval)
    end = _add_months(anchor, (periods + 1) * interval)
    return start, end


def _local_midnight(day: date, zone: ZoneInfo) -> datetime:
    naive = datetime.combine(day, time.min)
    exact: list[datetime] = []
    forward: list[datetime] = []
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=zone, fold=fold)
        round_trip = candidate.astimezone(timezone.utc).astimezone(zone)
        round_trip_naive = round_trip.replace(tzinfo=None)
        if round_trip_naive == naive:
            exact.append(candidate)
        elif round_trip_naive > naive:
            forward.append(round_trip)
    if exact:
        # For an ambiguous local midnight, choose the earlier real instant.
        return min(exact, key=lambda item: item.astimezone(timezone.utc))
    if forward:
        # A daylight-saving gap (or skipped local date) advances to the first
        # valid local instant following the nonexistent boundary.
        return min(forward, key=lambda item: item.astimezone(timezone.utc))
    raise ValueError(f"No valid local time exists on or after {day.isoformat()} in {zone.key}")


def period_for_date(
    target: date | datetime,
    *,
    timezone_name: str,
    cadence: Mapping[str, Any],
) -> CadencePeriod:
    zone = validate_timezone_name(timezone_name)
    if isinstance(target, datetime):
        local_target = target.astimezone(zone).date() if target.tzinfo else target.date()
    else:
        local_target = target
    start_date, end_date = _period_dates(local_target, cadence)
    return CadencePeriod(
        start=_local_midnight(start_date, zone),
        end=_local_midnight(end_date, zone),
    )


def set_factory_cadences(
    session: Session,
    *,
    factory_id: UUID,
    actor_user_id: UUID,
    timezone_name: str,
    production_cut_cadence: Mapping[str, Any],
    payment_cadence: Mapping[str, Any],
) -> Factory:
    """Authorize the actor, then persist both independent cadences."""
    validate_timezone_name(timezone_name)
    cut_settings = validate_cadence(production_cut_cadence)
    payment_settings = validate_cadence(payment_cadence)
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=factory_id,
        permission_code="factory.settings.manage",
        not_found="Factory not found",
    )
    factory = session.scalar(
        select(Factory).where(Factory.id == factory_id).with_for_update()
    )
    if factory is None:
        raise LookupError("Factory not found")
    set_audit_context(session, actor_user_id=actor_user_id)
    factory.timezone_name = timezone_name
    factory.production_cut_cadence = cut_settings
    factory.payment_cadence = payment_settings
    session.flush()
    return factory


def factory_period_for_date(
    factory: Factory,
    *,
    target: date | datetime,
    cadence_kind: Literal["production_cut", "payment"],
) -> CadencePeriod:
    """Calculate a half-open period using the selected Factory-local cadence."""
    if cadence_kind == "production_cut":
        cadence = factory.production_cut_cadence
    elif cadence_kind == "payment":
        cadence = factory.payment_cadence
    else:
        raise ValueError("cadence_kind must be production_cut or payment")
    return period_for_date(target, timezone_name=factory.timezone_name, cadence=cadence)


def set_operator_session_idle_timeout(
    session: Session,
    *,
    factory_id: UUID,
    actor_user_id: UUID,
    timeout_seconds: int,
) -> Factory:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 2_147_483_647
    ):
        raise ValueError("Operator session idle timeout must fit a positive PostgreSQL INTEGER")
    require_resource_permission(
        session,
        actor_user_id=actor_user_id,
        factory_id=factory_id,
        permission_code="factory.settings.manage",
        not_found="Factory not found",
    )
    factory = session.scalar(
        select(Factory).where(Factory.id == factory_id).with_for_update()
    )
    if factory is None:
        raise LookupError("Factory not found")
    set_audit_context(session, actor_user_id=actor_user_id)
    factory.operator_session_idle_seconds = timeout_seconds
    session.flush()
    return factory
