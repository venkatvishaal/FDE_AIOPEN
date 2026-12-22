from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.clock import now_ist

LOCK_DURATION_MINUTES = 15


def is_locked_by_other(
    lock_by: str | None,
    lock_until: datetime | None,
    user: str,
    now: datetime | None = None,
) -> bool:
    """Return True if another desk user holds an unexpired lock."""
    if not lock_by or lock_until is None:
        return False
    ts = now if now is not None else now_ist()
    return lock_until > ts and lock_by != user


def holds_lock(
    lock_by: str | None,
    lock_until: datetime | None,
    user: str,
    now: datetime | None = None,
) -> bool:
    """Return True if `user` holds an unexpired takeover lock."""
    if not lock_by or lock_until is None:
        return False
    ts = now if now is not None else now_ist()
    return lock_until > ts and lock_by == user


def lock_expiry(now: datetime | None = None) -> datetime:
    ts = now if now is not None else now_ist()
    return ts + timedelta(minutes=LOCK_DURATION_MINUTES)


def compute_lock_update(
    conv: dict[str, Any],
    user: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return updated lock metadata or raise PermissionError if locked by another user."""
    ts = now if now is not None else now_ist()
    if is_locked_by_other(conv.get("lock_by"), conv.get("lock_until"), user, now=ts):
        raise PermissionError("locked_by_other")
    return {
        "owner": "desk",
        "lock_by": user,
        "lock_until": lock_expiry(ts),
    }
