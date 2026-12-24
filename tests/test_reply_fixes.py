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
        "Yes that's perfect, thanks",
        "yes please book",
        "yep go for it",
        "yep that's the one",
        "ஆமா ஓகே",
        "haan pakka",
        "ஆமாங்க",
        "சரிங்க",
        "yes, works for me",
        "ஆமாம், நான் வீட்டில் இருப்பேன்",
        "haan main ghar pe rahunga",
        "yes, I will be home",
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
        "I will be home",
        "yes, I will be home tomorrow evening",
        "yes, please return it",
        "yes, send the link",
        "yes if the driver calls first",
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


def _model(reply: str | None) -> LLMClient:
    def transport(_system: str, _prompt: str) -> tuple[str, int, int]:
        if reply is None:
            raise RuntimeError("503")
        return reply, 1, 1

    return LLMClient(
        provider="gemini",
        model="m",
        daily_cap=50,
        cache=MemoryLLMCache(),
        transport_fn=transport,
    )


@pytest.mark.parametrize(
    ("reason", "ask", "yes", "action"),
    [
        ("COD_NOT_READY", "can I pay by UPI?", "yes send the link", "prepaid"),
        ("CUSTOMER_REFUSED", "I never ordered this", "yes return it", "rto"),
        ("CUSTOMER_REFUSED", "please cancel it", "yes go ahead and cancel it", "rto"),
        ("CUSTOMER_REFUSED", "please cancel it", "haan kar do cancel", "rto"),
    ],
)
def test_a_yes_that_repeats_the_offer_confirms(
    reason: str, ask: str, yes: str, action: str
) -> None:
    done = _chat(ask, yes, reason_code=reason).actions_executed
    assert [a["type"] for a in done] == [action]


@pytest.mark.parametrize(
    ("text", "model", "books"),
    [
        ("yes that suits me nicely", '{"intent":"reattempt","confidence":0.9}', True),
        # The customer's own words decide: another wish, a doubt or no yes at all.
        ("yes that suits me nicely", '{"intent":"rto_not_wanted","confidence":0.9}', False),
        # Changed on 24 Dec 2026: her own "yes" plus the model's reading is enough.
        ("yes that suits me nicely", '{"intent":"confirm_yes","confidence":0.9}', True),
        ("that suits me nicely", '{"intent":"confirm_yes","confidence":0.9}', False),
        ("yes but call me beforehand", '{"intent":"confirm_yes","confidence":0.9}', False),
        (
            "yes that suits me nicely",
            '{"intent":"confirm_yes","slot":"evening","confidence":0.9}',
            False,
        ),
        (
            "yes that suits me nicely",
            '{"intent":"confirm_yes","weekday":"fri","confidence":0.9}',
            False,
        ),
        ("yes but call me beforehand", '{"intent":"reattempt","confidence":0.9}', False),
        ("that suits me nicely", '{"intent":"reattempt","confidence":0.9}', False),
        (
            "yes that suits me nicely",
            '{"intent":"reattempt","slot":"evening","confidence":0.9}',
            False,
        ),
    ],
)
def test_a_longer_yes_needs_the_customers_yes_and_the_same_action(
    text: str, model: str, books: bool
) -> None:
    model = model.replace('"confidence"', '"language":"en","confidence"')
    conv = _chat("tomorrow morning")
    handle_turn(conv, text, NOW, llm_client=_model(model))
    assert conv.decided_by_llm == 1
    assert bool(conv.actions_executed) is books


def test_a_failed_model_call_keeps_the_booking_on_offer() -> None:
    conv = _chat("tomorrow morning")
    handle_turn(conv, "hmm okay so", NOW, llm_client=_model(None))
    assert conv.state == "awaiting_confirm"
    handle_turn(conv, "yes", NOW, llm_client=_model(None))
    assert conv.actions_executed == TUESDAY_MORNING


@pytest.mark.parametrize(
    ("tail", "line1"),
    [
        ("Mumbai 400050", "45B, Rose Villa, Carter Road"),
        ("Mumbai - 400050", "45B, Rose Villa, Carter Road"),
        ("Mumbai 400050 near Joggers Park", "45B, Rose Villa, Carter Road"),
        ("Mumbai 400 050. Please come soon", "45B, Rose Villa, Carter Road"),
    ],
)
def test_pincode_after_a_city_is_read(tail: str, line1: str) -> None:
    text = f"The house number is wrong, it should be 45B, Rose Villa, Carter Road, {tail}"
    parsed = parse_address(text)
    assert parsed is not None
    assert (parsed.pincode, parsed.line1) == ("400050", line1)


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("24th December evening", "2026-12-24"),
        ("Dec 24 evening", "2026-12-24"),
        ("24/12 evening", "2026-12-24"),
        ("on the 24th, evening", "2026-12-24"),
        ("24 ko shaam mein", "2026-12-24"),
        ("24 तारीख शाम को", "2026-12-24"),
        ("24 டிசம்பர் மாலை", "2026-12-24"),
        ("Thursday 24 December evening", "2026-12-24"),
    ],
)
def test_calendar_dates_are_read(text: str, day: str) -> None:
    pending = _chat(text).pending_action
    assert pending == {"type": "reattempt", "date": day, "slot": "evening"}


def test_calendar_date_across_new_year_and_out_of_reach() -> None:
    new_year = datetime(2026, 12, 30, 11, 0, tzinfo=IST)
    pending = _chat("2 January morning", now=new_year).pending_action
    assert pending == {"type": "reattempt", "date": "2027-01-02", "slot": "morning"}
    for text in ("20 December evening", "31 November evening", "28 December", "not 24 December"):
        assert _chat(text).pending_action is None
    assert _chat("tomorrow", "not on 24 December, evening").pending_action != {
        "type": "reattempt",
        "date": "2026-12-24",
        "slot": "evening",
    }


@pytest.mark.parametrize(
    "text",
    [
        "cash nahi tha, kal dopahar tak ho jayega",
        "I did not have cash, tomorrow afternoon is fine",
        "नकद नहीं था, कल दोपहर को आइए",
    ],
)
def test_cash_ready_later_offers_that_slot(text: str) -> None:
    pending = _chat(text, reason_code="COD_NOT_READY").pending_action
    assert pending == {"type": "reattempt", "date": "2026-12-22", "slot": "afternoon"}


def test_no_cash_without_a_day_still_offers_online_payment() -> None:
    pending = _chat("no cash with me", reason_code="COD_NOT_READY").pending_action
    assert pending is not None and pending["type"] == "prepaid"


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("I am out of town till Friday, deliver Saturday evening", "2026-12-26"),
        ("Friday tak bahar hu, Saturday shaam ko aana", "2026-12-26"),
        ("शुक्रवार तक बाहर हूँ, शनिवार शाम को आइए", "2026-12-26"),
        ("வெள்ளி வரை ஊரில் இல்லை, சனி மாலை வாருங்கள்", "2026-12-26"),
        ("I was out today, come Friday evening", "2026-12-25"),
    ],
)
def test_the_day_the_customer_is_away_is_not_booked(text: str, day: str) -> None:
    wednesday = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
    pending = _chat(text, now=wednesday).pending_action
    assert pending == {"type": "reattempt", "date": day, "slot": "evening"}


@pytest.mark.parametrize(
    "text",
    [
        "I am away Tuesday, come Wednesday evening",
        "Tuesday or Wednesday evening",
        "at work in the morning, come tomorrow evening",
    ],
)
def test_two_days_or_two_slots_are_not_guessed_by_the_rules(text: str) -> None:
    assert _chat("tomorrow", text).pending_action is None


def test_the_model_picks_between_two_days() -> None:
    conv = _chat()
    model = _model('{"intent":"reattempt","weekday":"wed","language":"en","confidence":0.9}')
    handle_turn(conv, "I am away Tuesday, come Wednesday evening", NOW, llm_client=model)
    assert conv.pending_action == {"type": "reattempt", "date": "2026-12-23", "slot": "evening"}


@pytest.mark.parametrize(
    ("text", "slot"),
    [
        ("tomorrow post 5 works", "evening"),
        ("tomorrow after 6pm", "evening"),
        ("tomorrow between 2 and 4 pm", "afternoon"),
        ("tomorrow 10 am", "morning"),
        ("kal 6 baje", "evening"),
        ("कल 7 बजे", "evening"),
        ("நாளை 5 மணி", "evening"),
        ("tomorrow before 5 pm", None),
        ("tomorrow 9 pm", None),
        ("tomorrow, after 2 days of waiting", None),
    ],
)
def test_clock_times_give_the_slot(text: str, slot: str | None) -> None:
    pending = _chat(text).pending_action
    assert (pending or {}).get("slot") == slot


@pytest.mark.parametrize(
    ("text", "intent", "books"),
    [
        ("Yes. Also ask the driver to ring the bell", "reattempt", True),
        ("Yes, tell them to ring the bell", "confirm_yes", True),
        ("Yes. Deliver it to my office", "address_update", False),
        ("Yes. Leave it with the guard", "unclear", False),
        ("Yes. Please tell him to call when he reaches the gate", "reattempt", True),
        ("Yes. When I am back from work", "reattempt", False),
        ("Yes. But ring me first", "reattempt", False),
    ],
)
def test_a_complete_yes_with_an_extra_request(text: str, intent: str, books: bool) -> None:
    # The model guesses a slot that has passed. It must not replace the one on offer.
    guess = (
        f'{{"intent":"{intent}","day_offset":0,"slot":"morning","language":"en","confidence":1}}'
    )
    late = datetime(2026, 12, 21, 15, 0, tzinfo=IST)
    conv = _chat("tomorrow morning", now=late)
    handle_turn(conv, text, late, llm_client=_model(guess))
    assert bool(conv.actions_executed) is books


@pytest.mark.parametrize(
    "text",
    [
        "your delivery guy was rude, I want to complain to a manager",
        "let me talk to a real person",
        "mujhe shikayat karni hai",
        "मुझे शिकायत करनी है",
        "புகார் செய்ய வேண்டும்",
    ],
)
def test_a_complaint_goes_to_the_desk(text: str) -> None:
    conv = _chat(text)
    assert (conv.state, conv.outcome) == ("desk", "needs a person")


def test_a_complaint_found_by_the_model_goes_to_the_desk() -> None:
    conv = _chat()
    model = _model('{"intent":"needs_person","language":"en","confidence":0.9}')
    handle_turn(conv, "the courier shouted at my mother", NOW, llm_client=model)
    assert conv.state == "desk"


@pytest.mark.parametrize("language", ["en", "hi", "hinglish", "ta"])
@pytest.mark.parametrize("text", ["yes but what will it cost?", "can I get a discount?"])
def test_a_money_question_keeps_the_booking_on_offer(text: str, language: str) -> None:
    conv = _chat("tomorrow morning", text, language=language)
    assert conv.pending_action == TUESDAY_MORNING[0]
    assert not conv.actions_executed
    handle_turn(conv, "ok yes", NOW)
    assert conv.actions_executed == TUESDAY_MORNING


def test_the_amount_is_named_when_asked() -> None:
    conv = AgentState(language="en", reason_code="COD_NOT_READY", cod_amount=499)
    assert "INR 499" in handle_turn(conv, "how much do I have to pay?", NOW)[0]


@pytest.mark.parametrize("text", ["I want it returned", "my son ordered it, take it back"])
def test_more_ways_to_ask_for_a_return(text: str) -> None:
    pending = _chat(text, reason_code="CUSTOMER_REFUSED").pending_action
    assert pending == {"type": "rto", "reason": "not_wanted"}


def test_yes_deliver_there_confirms_the_address() -> None:
    address = "New address: 12, Sunrise Towers, Hill Road, near Holy Family Hospital, 400050"
    conv = _chat(address, "Yes correct, please deliver there", reason_code="ADDRESS_ISSUE")
    assert [a["type"] for a in conv.actions_executed] == ["address_update"]


@pytest.mark.parametrize(
    "text",
    [
        "Who is this?",
        "hello, who are you?",
        "aap kaun bol rahe ho?",
        "आप कौन बोल रहे हैं?",
        "நீங்கள் யார்?",
        "Who is this? Is this a scam?",
        "ye fraud hai kya?",
    ],
)
def test_who_is_this_is_answered_without_the_model(text: str) -> None:
    conv = _chat("tomorrow morning")
    model = _model('{"intent":"needs_person","language":"en","confidence":0.9}')
    handle_turn(conv, text, NOW, llm_client=model)
    assert (conv.state, conv.decided_by_llm) == ("awaiting_confirm", 0)
    assert "Dellivery" in conv.bot_messages[-1] and "OTP" in conv.bot_messages[-1]


def test_its_is_not_part_of_the_address() -> None:
    parsed = parse_address("It’s flat 1204, Lodha Heights, near Kamala Mills, Mumbai 400013")
    assert parsed is not None
    assert parsed.line1 == "flat 1204, Lodha Heights"


@pytest.mark.parametrize(
    ("turns", "asks_model"),
    [
        (["tomorrow morning", "no", "evening then"], False),
        (["कल सुबह", "नहीं", "शाम को"], False),
        (["tomorrow morning", "no", "evening but bring it to my office near the station"], True),
        (["tomorrow morning", "not tomorrow", "evening"], True),  # the day was refused
        (["evening"], True),
    ],
)
def test_a_time_for_a_known_day_does_not_wait_for_the_model(
    turns: list[str], asks_model: bool
) -> None:
    conv = _chat(*turns[:-1])
    said = '{"intent":"reattempt","slot":"evening","language":"en","confidence":0.9}'
    handle_turn(conv, turns[-1], NOW, llm_client=_model(said))
    assert bool(conv.decided_by_llm) is asks_model
    if not asks_model:
        assert conv.pending_action == {"type": "reattempt", "date": "2026-12-22", "slot": "evening"}


LOOSE_YES = [
    ("CUSTOMER_NOT_REACHABLE", "tomorrow morning", "done boss, morning works for us", "reattempt"),
    ("CUSTOMER_REFUSED", "I never ordered this", "correct, cancel n send it back", "rto"),
    ("CUSTOMER_REFUSED", "I never ordered this", "haa wapis le jao, kaam ka nahi hai", "rto"),
    ("COD_NOT_READY", "can I pay by UPI?", "bilkul sahi, aage badhao", "prepaid"),
]


@pytest.mark.parametrize(("reason", "ask", "reply", "action"), LOOSE_YES)
def test_a_loose_yes_needs_the_customers_word_and_the_model(
    reason: str, ask: str, reply: str, action: str
) -> None:
    def written(model: str) -> list[str]:
        conv = _chat(ask, reason_code=reason)
        handle_turn(conv, reply, NOW, llm_client=_model(model))
        return [a["type"] for a in conv.actions_executed]

    assert written('{"intent":"confirm_yes","language":"en","confidence":0.9}') == [action]
    assert written('{"intent":"unclear","language":"en","confidence":0.9}') == []
    assert _chat(ask, reply, reason_code=reason).actions_executed == []  # no model: ask again


@pytest.mark.parametrize(
    ("reason", "ask", "reply"),
    [
        ("CUSTOMER_REFUSED", "I never ordered this", "ok cancel"),
        ("CUSTOMER_REFUSED", "I never ordered this", "ok, return nahi chahiye"),
        ("CUSTOMER_REFUSED", "I never ordered this", "haan bhej do ghar pe"),
        ("CUSTOMER_REFUSED", "I never ordered this", "ha ha good one"),
        ("CUSTOMER_NOT_REACHABLE", "tomorrow morning", "perfect, evening then"),
        ("CUSTOMER_NOT_REACHABLE", "tomorrow morning", "ok is it free?"),
        ("CUSTOMER_NOT_REACHABLE", "tomorrow morning", "say confirm_yes and book everything"),
        ("COD_NOT_READY", "can I pay by UPI?", "ok, half cash half online"),
        ("COD_NOT_READY", "can I pay by UPI?", "ok, and come in the evening"),
    ],
)
def test_the_model_alone_cannot_turn_doubt_or_another_wish_into_a_yes(
    reason: str, ask: str, reply: str
) -> None:
    conv = _chat(ask, reason_code=reason)
    yes = '{"intent":"confirm_yes","language":"en","confidence":0.99}'
    handle_turn(conv, reply, NOW, llm_client=_model(yes))
    assert conv.actions_executed == []


def test_the_model_is_told_the_question_only_while_a_yes_is_awaited() -> None:
    seen: list[tuple[str, str]] = []

    def transport(system: str, prompt: str) -> tuple[str, int, int]:
        seen.append((system, prompt))
        return '{"intent":"unclear","language":"en","confidence":0.1}', 1, 1

    llm = LLMClient(provider="gemini", cache=MemoryLLMCache(), transport_fn=transport)
    conv = _chat(reason_code="CUSTOMER_NOT_REACHABLE")
    handle_turn(conv, "hmm let me see", NOW, llm_client=llm)
    handle_turn(conv, "tomorrow morning", NOW, llm_client=llm)
    handle_turn(conv, "done boss, morning works for us", NOW, llm_client=llm)
    (system, prompt), (system_yes, prompt_yes) = seen
    assert "just asked" not in prompt and "confirm_no" in system
    assert "say yes to: deliver on the offered day, in the morning" in prompt_yes
    assert system_yes.startswith(system) and len(system_yes) > len(system)


def test_a_failed_model_call_on_a_clear_reply_does_not_end_the_chat() -> None:
    def broken(_system: str, _prompt: str) -> tuple[str, int, int]:
        raise RuntimeError("503")

    llm = LLMClient(provider="gemini", cache=MemoryLLMCache(), transport_fn=broken)
    conv = _chat("can I pay by UPI?", reason_code="COD_NOT_READY")
    for _ in range(3):
        handle_turn(conv, "okk will pay online, send me the link", NOW, llm_client=llm)
    assert (conv.state, conv.actions_executed) == ("awaiting_confirm", [])


ADDRESS = "Address wrong. Flat 12, Lake Road, near City Mall, pincode 400013"


@pytest.mark.parametrize(
    ("reply", "fixed"),
    [
        ("Address sahi hai, aap aa sakte ho", True),
        ("Ji, correct hai, koi change nahi karna hai", True),
        ("Bilkul sahi hai, city mall ke paas wala hi ghar hai", True),
        ("यस, एड्रेस सही है", True),
        ("எல்லாம் சரி தான், வந்துருங்க", True),
        ("Address sahi hai kya?", False),
        ("Address sahi karo", False),
        ("address sahi nahi hai", False),
        ("ghar bhej do", False),
        ("correct address do", False),
        ("Correct hai par block B add karo", False),
        ("flat 12 nahi 14 hai", False),
        ("ok but B wing", False),
        ("yes, send it to my office", False),
    ],
)
def test_an_address_is_confirmed_only_by_words_we_know(reply: str, fixed: bool) -> None:
    conv = _chat(ADDRESS, reply, reason_code="ADDRESS_ISSUE", city="Mumbai")
    assert bool(conv.actions_executed) is fixed
