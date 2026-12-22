from __future__ import annotations

from datetime import datetime

from app.agent.state import AgentState, handle_turn
from app.clock import IST
from app.policy.hijack import check_address_change
from app.tms.fake import FakeTMS


def test_same_region_allowed_and_second_change_handoff() -> None:
    conv = {"city": "Pune", "item_name": "Kurta", "cod_amount": 499, "address_changes": 0}
    res = check_address_change(conv, "411021")
    assert res.decision == "allow"

    conv2 = dict(conv, address_changes=1)
    res2 = check_address_change(conv2, "411021")
    assert res2.decision == "handoff"
    assert res2.reason == "second_address_change"


def test_cross_region_step_up_pass_and_fail() -> None:
    conv = {
        "city": "Chennai",
        "item_name": "Wireless earbuds",
        "cod_amount": 799,
        "phone_last4": "1521",
    }
    assert check_address_change(conv, "110016").decision == "step_up"
    for answer in ("1521", "it is 1521", "१५२१"):
        assert check_address_change(conv, "110016", step_up_answer=answer).decision == "allow"
    # The chat page shows the item and COD amount, so neither proves anything.
    for answer in ("wireless earbuds", "INR 799", "1520 1521", "laptop", ""):
        failed = check_address_change(conv, "110016", step_up_answer=answer)
        assert (failed.decision, failed.reason) == ("handoff", "step_up_failed")
    no_phone = dict(conv, phone_last4="")
    assert check_address_change(no_phone, "110016", step_up_answer="").decision == "handoff"


def test_cross_region_flow_in_state_machine() -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    tms = FakeTMS()
    enqueued: list[dict] = []
    conv = AgentState(
        language="en",
        preferred_language="en",
        reason_code="ADDRESS_ISSUE",
        brand="Snitch",
        item_name="Wireless earbuds",
        cod_amount=799,
        awb_last4="0352",
        city="Chennai",
    )
    r1 = handle_turn(
        conv,
        "The address is wrong. It is Flat 1, Connaught Place, near Metro, pincode 110016",
        now,
        pincode_checker=tms.check_pincode,
        enqueue_fn=enqueued.append,
    )
    assert conv.awaiting_step_up is True
    assert "different region" in r1[0].lower()
    assert enqueued == []

    # Wrong step-up -> handoff to desk, no write
    handle_turn(
        conv,
        "shoes",
        now,
        pincode_checker=tms.check_pincode,
        enqueue_fn=enqueued.append,
    )
    assert conv.state == "desk"
    assert conv.outcome == "step_up_failed"
    assert enqueued == []
