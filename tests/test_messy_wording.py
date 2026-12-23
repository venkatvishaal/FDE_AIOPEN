"""Everyday wording from a review with unscripted messages, rules only."""

from __future__ import annotations

from datetime import datetime

import pytest

from app.agent.address import parse_address
from app.agent.language import customer_language
from app.agent.parser import parse
from app.agent.state import AgentState, handle_turn
from app.clock import IST

NOW = datetime(2026, 12, 21, 11, 0, tzinfo=IST)  # Monday


def _after(*turns: str) -> AgentState:
    conv = AgentState(language="en", reason_code="CUSTOMER_NOT_REACHABLE", city="Chennai")
    for text in turns:
        handle_turn(conv, text, NOW)
    return conv


@pytest.mark.parametrize(
    ("text", "day", "slot"),
    [
        ("நாளைக்கு சாயங்காலம் வாங்க", 1, "evening"),
        ("நாளைக்கு மறுநாள் சாயந்திரம் வாங்க", 2, "evening"),
        ("நாளன்னைக்கு மத்தியானம் வாங்க", 2, "afternoon"),
        ("naalaikku evening vaanga", 1, "evening"),
        ("nalaikku kaalaila anuppunga", 1, "morning"),
        ("naalai marunaal saayangaalam", 2, "evening"),
        ("innaikku vendam, naalaikku madhiyam vaanga", 1, "afternoon"),
        ("not tomorrow, day after in the evening", 2, "evening"),
        ("not tomorrow day after tomorrow evening", 2, "evening"),
        ("not today, tmrw evng", 1, "evening"),
        ("not the day after, tomorrow evening", 1, "evening"),
        ("tmrw mrng", 1, "morning"),
        ("day after tmrw aftn", 2, "afternoon"),
    ],
)
def test_day_and_slot(text: str, day: int, slot: str) -> None:
    got = parse(text)
    assert (got.intent, got.day_offset, got.slot) == ("reattempt", day, slot)
    assert got.confidence >= 0.7


def test_the_day_after_something_else_is_not_plus_two() -> None:
    assert parse("the day after Diwali in the evening").day_offset is None


def test_before_lunch_in_tamil_is_not_the_afternoon() -> None:
    assert parse("புதன்கிழமை மதிய சாப்பாட்டுக்கு முன்னாடி அனுப்புங்க").slot is None


def test_tamil_in_english_letters_is_answered_in_tamil_and_can_be_confirmed() -> None:
    conv = _after("naalaikku evening vaanga", "aamaa")
    assert conv.language == "ta"
    assert conv.actions_executed == [{"type": "reattempt", "date": "2026-12-22", "slot": "evening"}]


@pytest.mark.parametrize("reply", ["vendam", "aama aana vendam", "aamaa, illa"])
def test_a_tamil_no_never_books(reply: str) -> None:
    assert _after("naalaikku evening vaanga", reply).actions_executed == []


@pytest.mark.parametrize("text", ["niruthunga", "message anuppadheenga", "sms anuppa vendam"])
def test_stop_in_tamil_typed_in_english_letters(text: str) -> None:
    assert parse(text).intent == "opt_out"


def test_other_languages_keep_theirs() -> None:
    assert customer_language("kal shaam ko aana", "en") == "hinglish"
    assert customer_language("tmrw mrng", "hinglish") == "en"


@pytest.mark.parametrize(
    ("text", "landmark"),
    [
        ("Flat 12, Gandhi Nagar, mandir ke peeche, pincode 400013", "mandir ke peeche"),
        ("Flat 12, mandir ke peeche, Gandhi Nagar, pincode 400013", "mandir ke peeche"),
        ("फ्लैट 12, गांधी नगर, मंदिर के पीछे, पिनकोड 400013", "मंदिर के पीछे"),
        ("Flat 12, Gandhi Nagar, behind the temple, pincode 400013", "behind the temple"),
        ("Flat 12, Gandhi Nagar, mandir ke paas, pincode 400013", "mandir"),
    ],
)
def test_landmark(text: str, landmark: str) -> None:
    got = parse_address(text)
    assert got and (got.landmark, got.pincode) == (landmark, "400013")
    assert got.line1 in {"Flat 12, Gandhi Nagar", "फ्लैट 12, गांधी नगर"}


@pytest.mark.parametrize("lang", ["en", "hi", "hinglish", "ta"])
def test_stop_reply_is_not_limited_to_one_order(lang: str) -> None:
    conv = AgentState(language=lang, reason_code="CUSTOMER_NOT_REACHABLE")
    (reply,) = handle_turn(conv, "STOP", NOW)
    assert not any(word in reply for word in ("order", "ऑर्डर", "ஆர்டர்"))
    assert handle_turn(conv, "tomorrow evening", NOW) == []
