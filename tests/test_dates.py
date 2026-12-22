from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.agent.dates import SundayConflict, resolve
from app.clock import IST


def test_offsets_0_to_3_from_monday() -> None:
    mon = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    assert resolve(day_offset=0, now=mon) == date(2026, 12, 21)
    assert resolve(day_offset=1, now=mon) == date(2026, 12, 22)
    assert resolve(day_offset=2, now=mon) == date(2026, 12, 23)
    assert resolve(day_offset=3, now=mon) == date(2026, 12, 24)


def test_saturday_plus_kal_returns_sunday_conflict_monday() -> None:
    sat = datetime(2026, 12, 26, 11, 0, tzinfo=IST)
    res = resolve(day_offset=1, now=sat)
    assert isinstance(res, SundayConflict)
    assert res.requested == date(2026, 12, 27)
    assert res.next_allowed == date(2026, 12, 28)


def test_ist_boundary_near_midnight() -> None:
    # 2026-12-21 18:29 UTC == 2026-12-21 23:59 IST
    before = datetime(2026, 12, 21, 18, 29, tzinfo=UTC)
    # 2026-12-21 18:31 UTC == 2026-12-22 00:01 IST
    after = datetime(2026, 12, 21, 18, 31, tzinfo=UTC)
    assert resolve(day_offset=0, now=before) == date(2026, 12, 21)
    assert resolve(day_offset=0, now=after) == date(2026, 12, 22)


def test_weekday_and_out_of_window() -> None:
    mon = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    assert resolve(weekday="wed", now=mon) == date(2026, 12, 23)
    with pytest.raises(ValueError):
        resolve(day_offset=4, now=mon)
    with pytest.raises(ValueError):
        resolve(weekday="fri", now=mon)
