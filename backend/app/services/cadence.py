"""Factory-local cadence validation and half-open period calculation."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, Mapping
from uuid import UUID
from zoneinfo import ZoneInfo, available_timezones

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.identity import Factory
from app.db.audit_context import set_audit_context
from app.services.authorization import require_resource_permission

# SEMI_MONTH is the calendar fortnight: days 1 to 15, and 16 to the end of the month.
_ALLOWED_UNITS = {"DAY", "WEEK", "MONTH", "SEMI_MONTH"}
_SEMI_MONTH_STARTS = (1, 16)
# Present in the tz database, but not places a Factory can be in.
_NOT_ZONES = {"Factory", "localtime"}


@dataclass(frozen=True)
class CadencePeriod:
    start: datetime
    end: datetime


def validate_timezone_name(name: str) -> ZoneInfo:
    """Accept only exact IANA keys.

    Loading the file is not enough: on Windows ``America\\Bogota`` or a trailing
    dot also open it, a Linux server would later reject the stored name, and
    some characters raise OSError.
    """
    if name.startswith(("+", "-")) or name in {"UTC+0", "GMT+0"}:
        raise ValueError("timezone_name must be an IANA identifier, not a fixed offset")
    if name in _NOT_ZONES or name not in available_timezones():
        raise ValueError("timezone_name must be a valid IANA time-zone identifier")
    return ZoneInfo(name)


def _iso_date(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError("cadence anchor_date must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("cadence anchor_date must be an ISO date") from exc
    if parsed.isoformat() != value:
        raise ValueError("cadence anchor_date must use YYYY-MM-DD format")
    return parsed


def validate_cadence(value: Mapping[str, Any]) -> dict[str, Any]:
    unit = value.get("unit")
    interval = value.get("interval")
    anchor_text = value.get("anchor_date")
    if unit not in _ALLOWED_UNITS:
        raise ValueError("cadence unit must be DAY, WEEK, MONTH, or SEMI_MONTH")
    if unit == "SEMI_MONTH":
        # Boundaries come from the calendar. anchor_date is optional and only says
        # where the first period starts.
        if interval is not None:
            raise ValueError("SEMI_MONTH cadence does not take an interval")
        if anchor_text is None:
            return {"unit": unit}
        first = _iso_date(anchor_text)
        if first.day not in _SEMI_MONTH_STARTS:
            raise ValueError("SEMI_MONTH anchor_date must be day 1 or 16")
        return {"unit": unit, "anchor_date": first.isoformat()}
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
        raise ValueError("cadence interval must be a positive integer")
    anchor = _iso_date(anchor_text)
    return {"unit": unit, "interval": interval, "anchor_date": anchor.isoformat()}


def first_semi_month_start(day: date) -> date:
    """First day of the first complete calendar fortnight from ``day`` on.

    The 1st and the 16th count as the start of their own fortnight.
    """
    if day.day in _SEMI_MONTH_STARTS:
        return day
    if day.day < 16:
        return day.replace(day=16)
    return _add_months(day.replace(day=1), 1)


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


def _semi_month_dates(target: date) -> tuple[date, date]:
    if target.day < 16:
        return target.replace(day=1), target.replace(day=16)
    return target.replace(day=16), _add_months(target.replace(day=1), 1)


def _period_dates(target: date, cadence: Mapping[str, Any]) -> tuple[date, date]:
    settings = validate_cadence(cadence)
    if settings["unit"] == "SEMI_MONTH":
        return _semi_month_dates(target)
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
    settings = validate_cadence(cadence)
    if settings["unit"] == "SEMI_MONTH" and "anchor_date" in settings:
        if local_target < date.fromisoformat(settings["anchor_date"]):
            raise ValueError("The date is before the first period of this cadence")
    start_date, end_date = _period_dates(local_target, settings)
    return CadencePeriod(
        start=_local_midnight(start_date, zone),
        end=_local_midnight(end_date, zone),
    )


def transition_period(
    last_cut_end: datetime,
    *,
    timezone_name: str,
    cadence: Mapping[str, Any],
) -> CadencePeriod:
    """The period that follows the last cut after a change of cadence.

    It starts exactly where that cut ended and ends at the next boundary of the
    new cadence, so there is neither a gap nor an overlap. No cut is generated
    yet; whatever generates them must use this for the first one after a change.
    """
    if last_cut_end.tzinfo is None:
        raise ValueError("last_cut_end must include a time zone")
    zone = validate_timezone_name(timezone_name)
    _, end_date = _period_dates(last_cut_end.astimezone(zone).date(), cadence)
    return CadencePeriod(start=last_cut_end, end=_local_midnight(end_date, zone))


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
