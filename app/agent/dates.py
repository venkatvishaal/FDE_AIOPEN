from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.clock import IST, now_ist

WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


@dataclass(frozen=True)
class SundayConflict:
    """Returned when the requested delivery date lands on a Sunday."""

    requested: date
    next_allowed: date


def _to_ist_date(now: datetime | date | None) -> date:
    if now is None:
        return now_ist().date()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=IST).date()
        return now.astimezone(IST).date()
    return now


def day_instead_of_sunday(sunday: date, today: date) -> date:
    """Monday, or the Saturday before when Monday is past the 3-day window."""
    monday = sunday + timedelta(days=1)
    return monday if (monday - today).days <= 3 else sunday - timedelta(days=1)


def calendar_date(day: int, month: int | None, today: date) -> date | None:
    """The next "25 December", or the next 25th when no month was given. None if no such day."""
    try:
        if month is None:
            first = today.replace(day=1)
            if day < today.day:
                first = (first + timedelta(days=32)).replace(day=1)
            return first.replace(day=day)
        named = date(today.year, month, day)
        # "2 January" said in December is next year's; one just gone stays past and is refused.
        return named if (today - named).days < 180 else date(today.year + 1, month, day)
    except ValueError:
        return None


def resolve(
    *,
    day_offset: int | None = None,
    weekday: str | None = None,
    now: datetime | date | None = None,
) -> date | SundayConflict:
    """Resolve an IST delivery date within today..+3 days.

    Returns SundayConflict with the nearest bookable day if the resolved date is a Sunday.
    Raises ValueError if neither day_offset nor weekday is supplied, or out of window.
    """
    today = _to_ist_date(now)

    if day_offset is not None:
        if day_offset < 0 or day_offset > 3:
            raise ValueError(f"day_offset out of range 0..3: {day_offset}")
        target = today + timedelta(days=day_offset)
    elif weekday is not None:
        wd_key = weekday.strip().lower()[:3]
        if wd_key not in WEEKDAY_MAP:
            raise ValueError(f"Unknown weekday: {weekday}")
        wanted = WEEKDAY_MAP[wd_key]
        delta = (wanted - today.weekday()) % 7
        target = today + timedelta(days=delta)
        if delta > 3:
            raise ValueError(f"weekday outside today..+3 window: {weekday}")
    else:
        raise ValueError("Either day_offset or weekday must be provided")

    if target.weekday() == 6:  # Sunday
        return SundayConflict(requested=target, next_allowed=day_instead_of_sunday(target, today))
    return target
