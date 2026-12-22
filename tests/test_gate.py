from __future__ import annotations

from datetime import datetime

from app.clock import IST
from app.policy.gate import Allow, Ask, Handoff, Refuse, decide


def test_gate_reattempt_valid_and_sunday() -> None:
    mon = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    res = decide(
        {"state": "awaiting_reply"}, {"type": "reattempt", "day_offset": 2, "slot": "morning"}, mon
    )
    assert isinstance(res, Allow)
    assert res.action == {"type": "reattempt", "date": "2026-12-23", "slot": "morning"}

    sat = datetime(2026, 12, 26, 11, 0, tzinfo=IST)
    sun = decide(
        {"state": "awaiting_reply"}, {"type": "reattempt", "day_offset": 1, "slot": "evening"}, sat
    )
    assert isinstance(sun, Ask)
    assert sun.question_key == "sunday_offer"
    assert sun.params == {"next_date": "2026-12-28", "slot": "evening"}


def test_gate_address_pincode_checks() -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    bad = decide(
        {"state": "awaiting_reply"},
        {"type": "address_update", "line1": "Flat 1", "landmark": "Park", "pincode": "41102"},
        now,
    )
    assert isinstance(bad, Ask) and bad.question_key == "ask_pincode"

    err = decide(
        {"state": "awaiting_reply"},
        {"type": "address_update", "line1": "Flat 1", "landmark": "Park", "pincode": "411021"},
        now,
        pincode_result={"error": True},
    )
    assert isinstance(err, Handoff)

    ok = decide(
        {"state": "awaiting_reply"},
        {"type": "address_update", "line1": "Flat 1", "landmark": "Park", "pincode": "411021"},
        now,
        pincode_result={"valid": True, "serviceable": True},
    )
    assert isinstance(ok, Allow)


def test_gate_blocks_promises_and_post_opt_out() -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    prom = decide(
        {"state": "awaiting_reply"},
        {"type": "reattempt", "day_offset": 1, "slot": "morning"},
        now,
        outbound_text="We will give you 10% off!",
    )
    assert isinstance(prom, Refuse) and prom.reason_key == "promise_blocked"

    stopped = decide(
        {"state": "opted_out", "opted_out": True},
        {"type": "reattempt", "day_offset": 1, "slot": "morning"},
        now,
    )
    assert isinstance(stopped, Refuse) and stopped.reason_key == "already_opted_out"
