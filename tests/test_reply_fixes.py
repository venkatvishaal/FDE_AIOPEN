"""How the agent reads yes, half-given slots, pincodes and languages, and what it opens with."""

from __future__ import annotations

from datetime import datetime

import pytest

from app.agent.address import parse_address
from app.agent.language import customer_language
from app.agent.replies import first_message
from app.agent.state import AgentState, handle_timeout_tick, handle_turn
from app.clock import IST
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient
from app.policy import brands
from app.policy.brands import BrandConfig

NOW = datetime(2026, 12, 21, 11, 0, tzinfo=IST)  # Monday
TUESDAY_MORNING = [{"type": "reattempt", "date": "2026-12-22", "slot": "morning"}]


def _chat(*turns: str, now: datetime = NOW, **kwargs: str) -> AgentState:
    conv = AgentState(**{"language": "en", "reason_code": "CUSTOMER_NOT_REACHABLE", **kwargs})
    for turn in turns:
        handle_turn(conv, turn, now)
    return conv


@pytest.mark.parametrize(
    "yes",
    [
        "Yes, book it",
        "yes please go ahead",
        "Yes, tomorrow morning is fine",
        "haan kar do",
        "हाँ, बुक कर दो",
        "ஆமா",
        "ஆம், சரியாக உள்ளது",
        "👍🏽",
        "Perfect, done",
    ],
)
def test_everyday_yes_books(yes: str) -> None:
    assert _chat("tomorrow morning", yes).actions_executed == TUESDAY_MORNING


@pytest.mark.parametrize(
    "text",
    [
        "yes but not now",
        "yes, tomorrow evening",
        "is this right?",
        "do it later",
        "great, but who is this?",
        "book it for my friend",
        "👍 but later",
    ],
)
def test_a_hedged_or_different_yes_does_not_book(text: str) -> None:
    assert _chat("tomorrow morning", text).actions_executed == []


@pytest.mark.parametrize(
    ("turns", "date", "slot"),
    [
        (("tomorrow", "evening"), "2026-12-22", "evening"),
        (("evening", "tomorrow"), "2026-12-22", "evening"),
        (("कल", "शाम"), "2026-12-22", "evening"),
        (("tomorrow morning", "No, evening"), "2026-12-22", "evening"),
    ],
)
def test_a_slot_given_in_two_messages(turns: tuple[str, ...], date: str, slot: str) -> None:
    assert _chat(*turns).pending_action == {"type": "reattempt", "date": date, "slot": slot}


@pytest.mark.parametrize("second", ["not tomorrow, evening", "25 December evening"])
def test_an_earlier_day_is_not_reused_after_another_was_meant(second: str) -> None:
    assert _chat("tomorrow", second).pending_action is None


def test_sunday_offers_a_day_inside_the_window() -> None:
    saturday = datetime(2026, 12, 26, 11, 0, tzinfo=IST)
    thursday = datetime(2026, 12, 24, 11, 0, tzinfo=IST)
    for now, offered in ((saturday, "2026-12-28"), (thursday, "2026-12-26")):
        action = _chat("Sunday morning", now=now).pending_action
        assert action is not None and action["date"] == offered


def test_pincode_with_more_text_after_it() -> None:
    parsed = parse_address(
        "Flat 302, Shanti Apartments, near SBI ATM, pincode is 400013. Please come"
    )
    assert parsed is not None
    assert (parsed.line1, parsed.pincode) == ("Flat 302, Shanti Apartments", "400013")

    conv = _chat("Flat 302, Shanti Apartments, near SBI ATM", reason_code="ADDRESS_ISSUE")
    assert "6-digit pincode" in conv.bot_messages[-1] and "()" not in conv.bot_messages[-1]


def test_yes_after_a_new_address_does_not_confirm_the_old_offer() -> None:
    conv = _chat("tomorrow morning", "my address is Flat 302, Shanti Apartments", "yes")
    assert conv.actions_executed == []


@pytest.mark.parametrize(
    ("text", "current", "expected"),
    [
        ("please deliver tomorrow morning", "hi", "en"),
        ("कल सुबह", "en", "hi"),
        ("நாளை காலை", "en", "ta"),
        ("kal subah bhej do", "en", "hinglish"),
        ("evening", "hi", "en"),
        ("yes", "ta", "ta"),
        ("400013", "hi", "hi"),
    ],
)
def test_reply_language_follows_the_customer(text: str, current: str, expected: str) -> None:
    assert customer_language(text, current) == expected


def test_each_reason_gets_its_own_opener_in_each_language() -> None:
    reasons = (
        "ADDRESS_ISSUE",
        "COD_NOT_READY",
        "CUSTOMER_REFUSED",
        "FUTURE_DELIVERY_REQUESTED",
        "",
    )
    facts = {"brand": "Plum", "item": "Serum", "cod_amount": 599, "awb_last4": "0003"}
    texts = {
        first_message(lg, r, **facts) for lg in ("en", "hi", "hinglish", "ta") for r in reasons
    }
    assert len(texts) == 20


def test_silent_customer_gets_one_reminder_and_nothing_more() -> None:
    conv = _chat()
    assert len(handle_timeout_tick(conv, 65)) == 1
    assert handle_timeout_tick(conv, 125) == []
    assert (conv.state, conv.outcome) == ("desk", "no_reply")


def test_brand_limits_actions_and_languages_but_never_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    limited = BrandConfig(allowed_actions=frozenset({"reattempt"}), languages=frozenset({"en"}))
    monkeypatch.setitem(brands.BRANDS, "Plum", limited)
    conv = _chat("I will pay online", brand="Plum")
    assert (conv.state, conv.outcome) == ("desk", "not_allowed_for_brand")
    assert _chat("कल सुबह", brand="Plum").language == "en"
    assert _chat("STOP", brand="Plum").actions_executed == [{"type": "opt_out"}]


def test_model_fills_the_slot_but_does_not_replace_the_day_the_rules_read() -> None:
    reply = (
        '{"intent":"reattempt","day_offset":0,"slot":"morning","language":"en","confidence":0.9}'
    )
    llm = LLMClient(
        provider="gemini", cache=MemoryLLMCache(), transport_fn=lambda _s, _p: (reply, 1, 1)
    )
    conv = _chat()
    handle_turn(conv, "Wednesday, sometime before lunch", NOW, llm_client=llm)
    assert conv.pending_action == {"type": "reattempt", "date": "2026-12-23", "slot": "morning"}
