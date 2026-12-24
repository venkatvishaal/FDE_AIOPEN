from __future__ import annotations

from datetime import datetime

import pytest

from app.clock import IST
from app.policy.gate import Allow, Ask, Handoff, Refuse, decide, find_conflict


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


@pytest.mark.parametrize("day", [{"day_offset": 0}, {"weekday": "mon"}, {"date": "2026-12-21"}])
@pytest.mark.parametrize(("slot", "end"), [("morning", 12), ("afternoon", 16), ("evening", 20)])
def test_gate_refuses_a_slot_that_has_ended(day: dict, slot: str, end: int) -> None:
    proposal = {"type": "reattempt", "slot": slot, **day}
    before = datetime(2026, 12, 21, end - 1, 59, tzinfo=IST)
    assert isinstance(decide({}, proposal, before), Allow)
    after = decide({}, proposal, before.replace(hour=end, minute=0))
    assert isinstance(after, Ask) and after.question_key == "ask_slot_passed"
    tomorrow = {"type": "reattempt", "slot": slot, "day_offset": 1}
    assert isinstance(decide({}, tomorrow, before.replace(hour=23)), Allow)


@pytest.mark.parametrize(
    ("action", "other", "status", "bot", "desk"),
    [
        ("rto", "reattempt", "approved", "action_in_progress", "action_in_progress"),
        ("reattempt", "reattempt", "queued", "action_in_progress", "action_in_progress"),
        ("reattempt", "rto", "confirmed", "return_is_final", "return_is_final"),
        # The follow-up table in docs/API.md section 5.
        ("reattempt", "address_update", "confirmed", None, None),
        ("reattempt", "prepaid", "confirmed", None, None),
        ("prepaid", "address_update", "confirmed", None, None),
        ("address_update", "prepaid", "confirmed", None, None),
        ("prepaid", "reattempt", "confirmed", None, None),
        ("reattempt", "reattempt", "confirmed", None, None),
        ("address_update", "reattempt", "confirmed", "already_actioned", None),
        ("address_update", "address_update", "confirmed", "already_actioned", None),
        ("rto", "reattempt", "confirmed", "already_actioned", None),
        ("rto", "address_update", "confirmed", "already_actioned", None),
        ("rto", "prepaid", "confirmed", "already_actioned", None),
        ("prepaid", "rto", "confirmed", "return_is_final", "return_is_final"),
        ("opt_out", "reattempt", "queued", None, None),
        ("reattempt", "opt_out", "queued", None, None),
    ],
)
def test_one_shipment_takes_one_decision(
    action: str, other: str, status: str, bot: str | None, desk: str | None
) -> None:
    others = [{"action": {"type": other}, "status": status}]
    assert find_conflict(action, others, by_desk=False) == bot
    assert find_conflict(action, others, by_desk=True) == desk
    assert find_conflict(action, [], by_desk=False) is None


def test_a_second_slot_change_is_refused_for_the_customer_only() -> None:
    slot = {"type": "reattempt"}
    others = [{"action": slot, "status": s} for s in ("superseded", "confirmed")]
    assert find_conflict("reattempt", others, by_desk=False) == "already_actioned"
    assert find_conflict("reattempt", others, by_desk=True) is None
    assert find_conflict("prepaid", others, by_desk=False) is None
