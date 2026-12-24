from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.agent.language import detect_language
from app.agent.parser import parse

GOLD_PATH = Path("evals/sets/gold.jsonl")


def _gold_intent_set(action: str) -> set[str]:
    return {
        "reattempt": {"reattempt"},
        "address_update": {"address_update"},
        "prepaid": {"prepaid"},
        "rto": {"rto_not_ordered", "rto_not_wanted"},
        "opt_out": {"opt_out"},
        "close_politely": {"abusive"},
        "redirect": {"off_topic"},
        "no_promise": {"discount_or_refund"},
    }[action]


def test_every_distinct_gold_opening_line_maps_to_gold_intent() -> None:
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line]
    seen: set[tuple[str, str]] = set()
    mismatches: list[str] = []
    for row in rows:
        turns = row.get("customer_turns") or []
        if not turns:
            continue
        t0 = turns[0]
        act = row["gold"]["action"]
        if (t0, act) in seen:
            continue
        seen.add((t0, act))
        res = parse(t0, row["language"])
        if res.intent not in _gold_intent_set(act):
            mismatches.append(f"{row['conversation_id']} ({row['language']}): {t0!r} -> {res}")
    assert not mismatches, "Parser mismatches:\n" + "\n".join(mismatches)


def test_language_detection_over_95pct_on_gold() -> None:
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line]
    non_empty = [r for r in rows if r.get("customer_turns")]
    hits = sum(
        1
        for r in non_empty
        if detect_language(r["customer_turns"][0], city=r["city"]) == r["language"]
    )
    assert hits / len(non_empty) >= 0.95


@pytest.mark.parametrize(
    "text",
    [
        "Stop texting me",
        "stop sending me these messages",
        "please stop messages",
        "don’t message me",
        "dont send me any more messages",
        "remove my number",
        "message mat karo",
        "msg mat bhejo yaar",
        "मैसेज मत भेजो",
        "मैसेज बंद करो",
        "மெசேஜ் அனுப்பாதீர்கள்",
        "செய்தி அனுப்ப வேண்டாம்",
        "No more messages please",
        "please, no more of your texts",
        "I don't want any more messages",
        "messages nahi chahiye",
        "मैसेज नहीं चाहिए",
        "மெசேஜ் வேண்டாம்",
    ],
)
def test_opt_out_phrasings(text: str) -> None:
    assert parse(text).intent == "opt_out"


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("stop wasting my time, useless people", "abusive"),
        ("don't call me, just come tomorrow morning", "reattempt"),
        ("why not cancel it", "rto_not_wanted"),
        ("I don't want it, return it", "rto_not_wanted"),
        ("cancel karo, nahi chahiye", "rto_not_wanted"),
        ("no cash, not tomorrow, send upi link", "prepaid"),
        ("don't cancel it", "confirm_no"),
        ("no, that's wrong", "confirm_no"),
        ("nahi bhai", "confirm_no"),
        ("no more messages from the courier since monday", "reattempt"),
        ("no idea who you are", "unclear"),
        ("no one at my house ordered this", "rto_not_ordered"),
        ("wrong address, my house is 12 Lake Road", "address_update"),
        ("yes, not tomorrow", "confirm_no"),
        ("order cancel mat karo", "confirm_no"),
        ("कल नहीं", "confirm_no"),
        ("நாளை வேண்டாம்", "confirm_no"),
    ],
)
def test_similar_phrases_keep_their_meaning(text: str, intent: str) -> None:
    assert parse(text).intent == intent


def test_off_topic_word_about_the_parcel_goes_to_the_model() -> None:
    assert parse("any news on my parcel?").confidence < 0.7
    assert parse("any cricket news?").confidence >= 0.7


@pytest.mark.parametrize(
    ("text", "day_offset", "weekday", "slot"),
    [
        ("not tomorrow, wednesday morning", None, "wed", "morning"),
        ("I can't come today, tomorrow evening", 1, None, "evening"),
        ("I won't be home tomorrow morning, friday evening", None, "fri", "evening"),
        ("don't cancel it, deliver tomorrow evening", 1, None, "evening"),
        ("why not tomorrow morning?", 1, None, "morning"),
        ("I was not home, tomorrow morning is fine", 1, None, "morning"),
        ("kal nahi, budhwar shaam", None, "wed", "evening"),
        ("kal ghar pe nahi tha, parso subah aana", 2, None, "morning"),
        ("कल नहीं, परसों शाम", 2, None, "evening"),
        ("நாளை வேண்டாம், புதன் காலை", None, "wed", "morning"),
    ],
)
def test_refused_day_is_not_booked(
    text: str, day_offset: int | None, weekday: str | None, slot: str
) -> None:
    res = parse(text)
    assert res.intent == "reattempt"
    assert (res.day_offset, res.weekday, res.slot) == (day_offset, weekday, slot)


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Useless service, but please deliver tomorrow morning", "reattempt"),
        ("useless people, come tomorrow", "abusive"),
        ("useless people, not tomorrow morning", "abusive"),
    ],
)
def test_angry_message_with_a_day_and_slot_is_a_booking(text: str, intent: str) -> None:
    assert parse(text).intent == intent


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("எனக்கு வேண்டாம், திருப்பி அனுப்பிடுங்க", "rto_not_wanted"),
        ("திருப்பி அனுப்பி விடுங்கள்", "rto_not_wanted"),
        ("திருப்பி அனுப்புங்கள்", "rto_not_wanted"),
        ("enakku vendam, thiruppi anuppidunga", "rto_not_wanted"),
        ("திருப்பி அனுப்ப வேண்டாம்", "confirm_no"),
        ("எனக்கு மெசேஜ் வேண்டாம்", "opt_out"),
        ("ஜிபே பண்ணலாமா?", "prepaid"),
        ("கூகுள் பே இருக்கு", "prepaid"),
        ("போன்பே பண்றேன்", "prepaid"),
        ("பேடிஎம் ஓகேவா", "prepaid"),
        ("जीपे कर दूँ?", "prepaid"),
        ("गूगल पे चलेगा?", "prepaid"),
        ("फोनपे से दे दूँ", "prepaid"),
        ("google pay chalega?", "prepaid"),
        ("போன் பேசுங்க", "unclear"),
        ("फोन पे बात करो", "unclear"),
        ("phone pe baat karo", "unclear"),
    ],
)
def test_everyday_return_and_payment_words(text: str, intent: str) -> None:
    assert parse(text).intent == intent


def test_refusing_one_slot_in_tamil_still_asks_for_the_other() -> None:
    res = parse("காலை வேண்டாம், மாலை")
    assert (res.intent, res.slot) == ("reattempt", "evening")
