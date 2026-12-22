from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="IST")

_frozen_now: ContextVar[datetime | None] = ContextVar("_frozen_now", default=None)


def now_ist() -> datetime:
    """Return the current Asia/Kolkata timezone-aware datetime (or frozen value in tests)."""
    frozen = _frozen_now.get()
    if frozen is not None:
        return frozen.astimezone(IST)
    return datetime.now(tz=IST)


@contextmanager
def freeze(dt: datetime) -> Iterator[datetime]:
    """Freeze now_ist() to the given datetime for the duration of the context."""
    target = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
    token = _frozen_now.set(target)
    try:
        yield target
    finally:
        _frozen_now.reset(token)
