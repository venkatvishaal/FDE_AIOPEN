from __future__ import annotations

from datetime import datetime

import pytest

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


@pytest.mark.parametrize(
    "text",
    [
        "stop now",
        "ok stop",
        "STOP STOP",
        "stop sir",
        "stop \U0001f64f",
        "please stop this",
        "no, stop",
        "band karo",
        "stop kar do",
        "बंद करो",
        "स्टॉप",
        "நிறுத்து",
        "நிறுத்துங்கள்",
        "தயவுசெய்து நிறுத்துங்க",
    ],
)
def test_stop_with_filler_words_is_an_opt_out(text: str) -> None:
    # Address chats never reach the model, so the rules alone must catch these.
    conv = AgentState(language="en", reason_code="ADDRESS_ISSUE")
    handle_turn(conv, text, datetime(2026, 12, 21, 11, 0, tzinfo=IST))
    assert conv.actions_executed == [{"type": "opt_out"}]


@pytest.mark.parametrize(
    "text", ["stop at gate 2", "bus stop ke paas", "don't stop", "dukaan band hai", "ok", "no"]
)
def test_other_uses_of_stop_are_not_an_opt_out(text: str) -> None:
    assert parse(text).intent != "opt_out"


def test_a_wish_about_calls_with_a_booking_is_a_booking() -> None:
    for text in (
        "don't contact me before 10 am, deliver tomorrow morning",
        "stop calling, just deliver tomorrow morning",
    ):
        res = parse(text)
        assert (res.intent, res.day_offset, res.slot) == ("reattempt", 1, "morning")
    for text in (
        "don't contact me",
        "stop calling me tomorrow morning",
        "don't contact me, unsubscribe, not even tomorrow morning",
        "don't message me, deliver tomorrow morning",
    ):
        assert parse(text).intent == "opt_out"


@pytest.mark.parametrize(
    "text",
    [
        "stop messaging me",
        "please stop sending messages",
        "don't text me again",
        "no more messages, ok",
        "mujhe message karna band karo",
        "msg bhejna band kar do",
        "sms karna band kijiye",
        "message band kar dijiye",
        "मुझे मैसेज करना बंद करो",
        "मैसेज भेजना बंद करें",
        "संदेश भेजना बंद कीजिए",
        "ये मैसेज करना बंद कर दीजिए",
        "எனக்கு மெசேஜ் அனுப்புவதை நிறுத்துங்கள்",
        "மெசேஜ் பண்ணாதீங்க",
        "மெசேஜ் பண்றதை நிறுத்துங்க",
        "இனிமேல் மெசேஜ் பண்ண வேண்டாம்",
        "message pannadheenga",
        "message anuppuradha niruthunga",
    ],
)
def test_asking_to_stop_the_messages_is_an_opt_out(text: str) -> None:
    conv = AgentState(language="en", reason_code="ADDRESS_ISSUE")
    handle_turn(conv, text, datetime(2026, 12, 21, 11, 0, tzinfo=IST))
    assert conv.actions_executed == [{"type": "opt_out"}]


@pytest.mark.parametrize(
    "text",
    [
        "why so many messages?",
        "I got your message, the shop was closed",
        "send me a message before you come",
        "itne message kyun bhej rahe ho",
        "message mila, dukaan band thi",
        "message karke aana",
        "इतने मैसेज क्यों भेज रहे हो?",
        "मैसेज करना बंद मत करो",
        "मैसेज मिला, दुकान बंद थी",
        "ஏன் இவ்வளவு மெசேஜ்?",
        "வரும் முன் மெசேஜ் பண்ணுங்க",
        "மெசேஜ் வந்தது, கடை மூடி இருந்தது",
    ],
)
def test_talking_about_messages_is_not_an_opt_out(text: str) -> None:
    assert parse(text).intent != "opt_out"
