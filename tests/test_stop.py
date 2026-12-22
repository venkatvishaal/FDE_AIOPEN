from __future__ import annotations

from datetime import datetime

from app.agent.parser import parse
from app.agent.state import AgentState, handle_timeout_tick, handle_turn
from app.clock import IST


def test_stop_case_insensitive_and_no_subsequent_sends() -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    for variant in ("STOP", "Stop", "stop", "  stop. "):
        conv = AgentState(language="en", reason_code="CUSTOMER_NOT_REACHABLE")
        replies = handle_turn(conv, variant, now)
        assert len(replies) == 1
        assert conv.opted_out is True
        assert conv.state == "opted_out"
        assert conv.actions_executed == [{"type": "opt_out"}]
        # Later customer message and reminder tick send NOTHING
        assert handle_turn(conv, "kal shaam", now) == []
        assert handle_timeout_tick(conv, 90) == []


def test_stop_inside_abusive_message_stays_abusive() -> None:
    res = parse("You people are useless idiots, stop wasting my time", "en")
    assert res.intent == "abusive"
