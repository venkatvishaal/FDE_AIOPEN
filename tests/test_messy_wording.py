"""Everyday wording from a review with unscripted messages, rules only."""

from __future__ import annotations

from datetime import datetime

import pytest

from app.agent.address import landmark_only, parse_address
from app.agent.language import customer_language
from app.agent.parser import is_confirm_yes, parse
from app.agent.replies import render_safe
from app.agent.state import AgentState, handle_turn
from app.clock import IST
from app.llm.client import ModelIntent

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


def test_the_wording_from_the_24_december_review() -> None:
    address = (
        "address galat hai, House 45, MG Road, Shiv Mandir ke paas, 400034 aur kal shaam ko bhejna"
    )
    conv = AgentState(language="hinglish", reason_code="ADDRESS_ISSUE", city="Mumbai")
    handle_turn(conv, address, NOW)
    assert conv.pending_action is not None and conv.pending_action["pincode"] == "400034"
    handle_turn(conv, "haan", NOW)
    assert conv.slot_offer == {"type": "reattempt", "date": "2026-12-22", "slot": "evening"}
    assert _after("मुझे मैसेज करना बंद करो").opted_out
    returned = _after("எனக்கு வேண்டாம், திருப்பி அனுப்பிடுங்க", "ஆமா")
    assert returned.actions_executed == [{"type": "rto", "reason": "not_wanted"}]
    assert _after("ஜிபே பண்ணலாமா?", "ஆமாம்").actions_executed == [{"type": "prepaid"}]


def test_an_old_yes_does_not_replace_a_slot_the_desk_booked() -> None:
    conv = AgentState(language="en", reason_code="ADDRESS_ISSUE", state="resolved")
    conv.slot_offer = {"type": "reattempt", "date": "2026-12-22", "slot": "evening"}
    booked = {"type": "reattempt", "date": "2026-12-23", "slot": "morning"}
    conv.past = [
        {"action": {"type": "address_update"}, "status": "confirmed"},
        {"action": booked, "status": "confirmed"},
    ]
    handle_turn(conv, "yes", NOW)
    assert (conv.state, conv.actions_executed) == ("resolved", [])


@pytest.mark.parametrize(
    "text",
    [
        "yess thats correct sir",
        "yeah this is the right address",
        "ok done, go ahead please",
        "sure, please call me before coming",
        "okkk bro perfect",
        "haanji ekdum sahi",
        "ha bhaiya kr do",
        "ji wahi address hai",
        "haan theek rahega, phone karke aana",
        "जी हाँ, बिल्कुल सही है भैया",
        "हाँ जी यही पता है",
        "ठीक है भाई, कर दीजिए",
        "हाँ, आने से पहले कॉल कर देना",
        "ஆமாங்க, இதுதான் சரி",
        "சரிங்க பண்ணிடுங்க",
        "ஆமா அதான் அட்ரஸ்",
        "aama idhuthaan correct",
        "ji pata sahi hai, update kar do",
        "हाँ जी, सब सही है",
        "seri anna, pannidunga",
    ],
)
def test_a_natural_yes(text: str) -> None:
    assert is_confirm_yes(text)


@pytest.mark.parametrize(
    "text",
    [
        "yes but the flat is on the 3rd floor",
        "yes if you give a discount",
        "ok wait",
        "ya what",
        "yes is it free?",
        "sure, tell me the charges first",
        "yeah right, like last time",
        "ok address do",
        "haan address sahi karo",
        "haan lekin kal nahi",
        "ha dekhte hai",
        "ji sochke batata hoon",
        "ya to kal ya parso",
        "हाँ पर अभी नहीं",
        "जी नहीं",
        "ठीक है सोचकर बताता हूँ",
        "ஆமா ஆனா இப்போ வேண்டாம்",
        "சரி யோசிச்சு சொல்றேன்",
        "seri aana innaikku mudiyadhu",
        "haan mat karo",
        "yes, don't",
        "yes is it right",
        "ha ha ok",
    ],
)
def test_a_hedged_yes_never_counts(text: str) -> None:
    assert not is_confirm_yes(text)


@pytest.mark.parametrize("reply", ["haan bhej do", "yes send it", "हाँ भेज दो", "சரி அனுப்புங்க"])
def test_a_yes_that_may_mean_bring_it_does_not_return_the_parcel(reply: str) -> None:
    assert _after("I don't want it, return it", reply).actions_executed == []


@pytest.mark.parametrize(
    "reply", ["ha cancel kr do", "haan wapas bhej do", "हाँ वापस भेज दीजिए", "ஆமா திருப்பி அனுப்பிடுங்க"]
)
def test_a_yes_that_names_the_return_does_return_it(reply: str) -> None:
    conv = _after("I don't want it, return it", reply)
    assert conv.actions_executed == [{"type": "rto", "reason": "not_wanted"}]


@pytest.mark.parametrize(
    ("reply", "books"),
    [
        ("yes, 12 Lake Road is right", True),
        ("haan Flat 12 Lake Road sahi hai", True),
        ("yes but it is flat 14", False),
        ("yes flat 14 Lake Road", False),  # another number
        ("yes, Lake Road near the temple", False),
        ("ok, address do", False),
    ],
)
def test_a_yes_that_repeats_the_address(reply: str, books: bool) -> None:
    conv = AgentState(language="en", reason_code="ADDRESS_ISSUE", city="Mumbai")
    for text in ("Address wrong. Flat 12, Lake Road, near City Mall, 400013", reply):
        handle_turn(conv, text, NOW)
    assert [a["pincode"] for a in conv.actions_executed] == (["400013"] if books else [])


@pytest.mark.parametrize("reply", ["हाँ, पर आधा नकद दूँगा", "हाँ पर अभी पैसे नहीं", "சரி ஆனா பாதி பணம் தரேன்"])
def test_yes_but_is_not_booked_even_if_the_model_agrees(reply: str) -> None:
    from app.llm.cache import MemoryLLMCache
    from app.llm.client import LLMClient

    said = '{"intent":"prepaid","language":"hi","confidence":0.9}'
    llm = LLMClient(
        provider="gemini", cache=MemoryLLMCache(), transport_fn=lambda _s, _p: (said, 1, 1)
    )
    conv = _after("I will pay online")
    handle_turn(conv, reply, NOW, llm_client=llm)
    assert conv.actions_executed == []


@pytest.mark.parametrize(
    ("text", "landmark"),
    [
        ("near Sony signal", "Sony signal"),
        ("landmark is Sony signal", "Sony signal"),
        ("yes, near Gandhi Nagar park", "Gandhi Nagar park"),
        ("Landmark: City Mall", "City Mall"),
        ("behind the bus stand", "behind the bus stand"),
        ("mandir ke paas", "mandir"),
        ("हनुमान मंदिर के पास है", "हनुमान मंदिर"),
        ("கோவில் அருகில்", "கோவில்"),
        ("landmark is wrong", None),
        ("landmark nahi hai", None),
        ("Flat 4 mandir ke paas", None),
        ("near City Mall 560034", None),
        ("near City Mall, Flat 9", None),
        ("yes", None),
        ("landmark", None),
    ],
)
def test_a_message_that_holds_only_a_landmark(text: str, landmark: str | None) -> None:
    assert landmark_only(text) == landmark


@pytest.mark.parametrize(
    ("address", "reply", "line1", "landmark"),
    [
        (
            "Flat 302, 5th Cross, HSR 600034",
            "near Sony signal",
            "Flat 302, 5th Cross, HSR",
            "Sony signal",
        ),
        (
            "Flat 302, 5th Cross, HSR 600034",
            "near HSR park",
            "Flat 302, 5th Cross, HSR",
            "HSR park",
        ),
        ("मकान नंबर 45, गांधी नगर 600034", "मंदिर के पास", "मकान नंबर 45, गांधी नगर", "मंदिर"),
    ],
)
def test_a_landmark_sent_after_the_address_is_booked(
    address: str, reply: str, line1: str, landmark: str
) -> None:
    conv = _after(address, reply)
    assert conv.state == "awaiting_confirm"
    handle_turn(conv, "yes", NOW)
    booked = conv.actions_executed[-1]
    assert (booked["line1"], booked["landmark"]) == (line1, landmark)


def test_a_landmark_between_the_street_and_the_pincode_is_kept() -> None:
    conv = _after("Flat 302, 5th Cross, HSR", "near Sony signal", "600034", "yes")
    booked = conv.actions_executed[-1]
    assert (booked["landmark"], booked["pincode"]) == ("Sony signal", "600034")


def test_never_ordered_stays_the_reason_when_the_customer_repeats_it() -> None:
    conv = _after("maine order nahi kiya", "nahi kiya bola na, wapas le jao", "haan")
    assert conv.actions_executed == [{"type": "rto", "reason": "not_ordered"}]


@pytest.mark.parametrize(
    ("text", "weekday"), [("ஞாயிற்றுக்கிழமை மாலை", "sun"), ("வியாழக்கிழமை மாலை", "thu")]
)
def test_tamil_weekdays_with_an_ending(text: str, weekday: str) -> None:
    assert parse(text).weekday == weekday


def test_a_refused_tamil_sunday_is_not_a_request_for_it() -> None:
    assert parse("ஞாயிற்றுக்கிழமை வேண்டாம்").weekday is None
    assert parse("ஞாயிற்றுக்கிழமை வேண்டாம், நாளை மாலை").day_offset == 1


def test_a_landmark_sent_instead_of_the_phone_digits_is_kept() -> None:
    conv = AgentState(
        language="en", reason_code="ADDRESS_ISSUE", city="Chennai", phone_last4="3210"
    )
    for text in ("Flat 302, 5th Cross, HSR 560034", "near Sony signal", "3210", "yes"):
        handle_turn(conv, text, NOW)
    assert conv.actions_executed[-1]["landmark"] == "Sony signal"


def test_the_model_may_answer_sunday() -> None:
    answer = {"intent": "reattempt", "weekday": "sun", "language": "ta", "confidence": 1.0}
    assert ModelIntent.model_validate(answer).weekday == "sun"


@pytest.mark.parametrize(
    "text",
    [
        "can you come next week",
        "next week morning",
        "agle hafte bhejna",
        "अगले हफ्ते भेजना",
        "அடுத்த வாரம் வாங்க",
    ],
)
def test_next_week_is_told_about_the_three_days(text: str) -> None:
    conv = _after("tomorrow morning", text)
    assert conv.bot_messages[-1] == render_safe(conv.language, "ask_day_window")
    assert conv.pending_action is None


def test_a_real_day_beats_next_week() -> None:
    assert parse("I travel next week, send it tomorrow morning").day_offset == 1


@pytest.mark.parametrize(
    ("street", "line1"),
    [
        ("12, 4th Main, Indiranagar", "12, 4th Main, Indiranagar"),
        ("मकान नंबर 45, गांधी नगर", "मकान नंबर 45, गांधी नगर"),
        ("makan no 45, Rampur", "makan no 45, Rampur"),
        ("12, காந்தி தெரு, அண்ணா நகர்", "12, காந்தி தெரு, அண்ணா நகர்"),
    ],
)
@pytest.mark.parametrize("reason", ["ADDRESS_ISSUE", "CUSTOMER_NOT_REACHABLE"])
def test_an_address_sent_in_pieces_is_booked(street: str, line1: str, reason: str) -> None:
    for pieces in (
        (street, "near City Mall", "600034"),
        ("the pincode is wrong, it should be 600034", street, "near City Mall"),
    ):
        conv = AgentState(language="en", reason_code=reason, city="Chennai")
        for text in (*pieces, "yes"):
            handle_turn(conv, text, NOW)
        assert conv.actions_executed == [
            {
                "type": "address_update",
                "line1": line1,
                "landmark": "City Mall",
                "pincode": "600034",
            }
        ]


@pytest.mark.parametrize(
    "text",
    [
        "गली में कोई नहीं आया",
        "3 बार फोन किया, गली में कोई नहीं आया",
        "कल शाम 5 बजे गली के बाहर मिलूँगा",
        "நாளை மாலை 5 மணிக்கு தெரு முனையில் நிற்பேன்",
        "kal shaam 5 baje gali ke bahar",
        "3 times I waited, nobody came, very bad",
        "25, 26, 27 ko nahi hoon",
        "फ्लैट नंबर शायद 12 नहीं है, पूछकर बताता हूँ",
    ],
)
def test_street_words_and_numbers_in_talk_are_not_an_address(text: str) -> None:
    assert parse_address(text) is None


@pytest.mark.parametrize("text", ["प्लॉट 17, गांधी नगर, पिन 226010", "பிளாட் 17, காந்தி நகர், பின் 226010"])
def test_a_short_pincode_label_is_not_part_of_the_street(text: str) -> None:
    parsed = parse_address(text)
    assert parsed is not None
    assert (parsed.line1, parsed.pincode) == (text.rsplit(",", 1)[0], "226010")
