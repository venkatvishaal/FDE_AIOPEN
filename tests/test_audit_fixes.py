"""Fixes from the audit of 25 Dec 2026: wrong slot, complaints in addresses, repeated returns."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from app.agent.address import parse_address
from app.agent.parser import parse, repeats_return
from app.agent.state import AgentState, bot_can_go_on, handle_turn
from app.clock import IST, freeze
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient
from app.outbox.memory import MemoryOutboxStore
from app.outbox.queue import build_signed_intent
from app.outbox.writer import MAX_ATTEMPTS, process_once
from app.tms.fake import FakeTMS

NOW = datetime(2026, 12, 21, 11, 0, tzinfo=IST)  # Monday
KEY = "test-audit-key-0123456789abcdef"


def _chat(reason: str = "CUSTOMER_NOT_REACHABLE") -> AgentState:
    return AgentState(language="en", reason_code=reason, city="Mumbai")


def _model(slot: str | None) -> LLMClient:
    said = {"intent": "reattempt", "day_offset": 1, "slot": slot, "language": "en"}
    raw = json.dumps({**said, "confidence": 0.95})
    return LLMClient(
        provider="gemini", cache=MemoryLLMCache(), transport_fn=lambda _s, _p: (raw, 1, 1)
    )


@pytest.mark.parametrize(
    ("text", "slot"),
    [
        ("நாளை மாலை கொண்டு வாங்க, காலையில் வீட்டில் இருக்க மாட்டேன்", "evening"),
        ("कल शाम को भेज दीजिए, सुबह मैं बाहर रहूँगा", "evening"),
        ("naalai maalai vaanga, kaalaila irukka maaten", "evening"),
        ("busy in the morning, come tomorrow afternoon", "afternoon"),
        # Two real choices stay open, so the agent asks.
        ("tomorrow morning or evening", None),
        ("कल सुबह भेजो, नहीं तो शाम को", None),
        ("I'm not busy tomorrow morning, evening is also ok", None),
    ],
)
def test_a_time_the_customer_is_away_is_not_the_slot(text: str, slot: str | None) -> None:
    assert parse(text).slot == slot


def test_the_model_cannot_pick_a_part_of_the_day_the_customer_did_not_name() -> None:
    conv = _chat()
    handle_turn(conv, "tomorrow morning or evening", NOW, llm_client=_model("afternoon"))
    assert conv.pending_action is None
    assert conv.partial_slot == {"date": "2026-12-22"}

    conv = _chat()
    handle_turn(conv, "tomorrow morning or evening", NOW, llm_client=_model("evening"))
    assert conv.pending_action and conv.pending_action["slot"] == "evening"


@pytest.mark.parametrize(
    ("text", "line1", "landmark"),
    [
        (
            "wrong house number. its 14B Lake View Road, opposite City Hospital, 400050",
            "14B Lake View Road",
            "City Hospital",
        ),
        (
            "makaan number galat hai, 45 Gandhi Nagar, hanuman mandir ke paas, pin 400012",
            "45 Gandhi Nagar",
            "hanuman mandir",
        ),
        (
            "मेरा पता गलत है, सही पता है मकान 5, नेहरू नगर, मंदिर के पास, 400016",
            "मकान 5, नेहरू नगर",
            "मंदिर",
        ),
        (
            "you have the old address, I moved to 22 Park Street, behind Big Bazaar 400050",
            "22 Park Street",
            "behind Big Bazaar",
        ),
        (
            "the rider went to the wrong building. its 14/2, 3rd Cross, JP Nagar, 560078",
            "14/2, 3rd Cross, JP Nagar",
            None,
        ),
        ("12 Hill Road near Bandra church, 400050", "12 Hill Road", "Bandra church"),
        (
            "purana address hai, ab hum B-204 Sai Residency, Link Road, Metro ke paas rehte hain "
            "400064",
            "B-204 Sai Residency, Link Road",
            "Metro",
        ),
        (
            "The rider called from the wrong gate. We are at Tower C, Flat 1104, Green Heights, "
            "Linking Road, near Shoppers Stop, 400050",
            "Tower C, Flat 1104, Green Heights, Linking Road",
            "Shoppers Stop",
        ),
        ("हम मकान 5, नेहरू नगर में रहते हैं, 400016", "मकान 5, नेहरू नगर", None),
        ("we live at 9 Rose Villa, MG Road, 400050", "9 Rose Villa, MG Road", None),
        # Nothing says these words are a complaint, so every one of them stays.
        ("Sai Krupa. 14, MG Road, 400050", "Sai Krupa. 14, MG Road", None),
        ("Old Post Office Lane 5, Fort, 400001", "Old Post Office Lane 5, Fort", None),
        ("Flat 3, Wrong Turn Cafe Building, MG Road, 400050", None, None),
    ],
)
def test_only_the_complaint_is_cut_from_an_address(
    text: str, line1: str | None, landmark: str | None
) -> None:
    got = parse_address(text)
    assert got is not None
    assert got.line1 == (line1 or "Flat 3, Wrong Turn Cafe Building, MG Road")
    assert got.landmark == landmark


@pytest.mark.parametrize("reply", ["yes thats the one", "yes that's the one"])
def test_that_is_the_one_confirms_an_address(reply: str) -> None:
    conv, sent = _chat("ADDRESS_ISSUE"), []
    for text in ("Flat 9, Rose Villa, MG Road, near Metro, 400050", reply):
        handle_turn(conv, text, NOW, enqueue_fn=sent.append)
    assert [a["type"] for a in sent] == ["address_update"]


@pytest.mark.parametrize(
    ("text", "goes_on"),
    [
        ("tomorrow evening", True),
        ("kal subah bhej do", True),
        ("switch it to upi", True),
        ("hello? anyone there?", False),
        ("nobody came yesterday evening", False),
        ("yes", False),
        ("I want to complain to your manager", False),
    ],
)
def test_the_bot_goes_on_only_with_a_clear_request(text: str, goes_on: bool) -> None:
    assert bot_can_go_on(text) is goes_on


def _asked_to_return(reply: str) -> list[dict[str, Any]]:
    conv, sent = _chat("CUSTOMER_REFUSED"), []
    for text in ("I never ordered this", reply):
        handle_turn(conv, text, NOW, enqueue_fn=sent.append)
    return sent


@pytest.mark.parametrize(
    "reply",
    [
        "I already told you I didn't order anything. Send it back",
        "return it please",
        "maine order nahi kiya, wapas le jao",
    ],
)
def test_asking_for_the_return_again_confirms_it(reply: str) -> None:
    assert _asked_to_return(reply) == [{"type": "rto", "reason": "not_ordered"}]


@pytest.mark.parametrize(
    "reply",
    [
        "don't send it back",
        "send it back to my old address",
        "should I return it?",
        "I didn't order it, but wait, ask my brother first",
        "send it back only if there is no fee",
        "cancel it",
    ],
)
def test_anything_less_clear_does_not_return_the_parcel(reply: str) -> None:
    assert not repeats_return(reply)
    assert _asked_to_return(reply) == []


@pytest.mark.parametrize("failed_before", [0, MAX_ATTEMPTS - 1])
def test_a_saved_write_with_a_lost_reply_is_confirmed_and_not_sent_again(
    failed_before: int,
) -> None:
    """Also when the lost reply was the last try, which leaves no later try to find out."""
    clock = [NOW.timestamp()]
    with freeze(NOW):
        tms, store = FakeTMS(lost_reply_rate=1.0), MemoryOutboxStore()
        tms.seed_shipment("DLV1")
        tms.script_write_outcomes([500] * failed_before)
        store.add(
            build_signed_intent(
                "conv-1",
                {"ndr_id": "NDR1", "awb": "DLV1"},
                {"type": "reattempt", "date": "2026-12-23", "slot": "morning"},
                key=KEY,
            )
        )
        for _ in range(failed_before + 2):
            process_once(store=store, client=tms, clock=lambda: clock[0], signing_key=KEY)
            clock[0] += 300
    assert [i["status"] for i in store.intents.values()] == ["confirmed"]
    assert tms.faults["lost_reply"] == 1
    assert len(tms.write_log) == failed_before + 1
    events = [e["event"] for e in tms.get_shipment("DLV1")["timeline"]]
    assert events.count("REATTEMPT_SCHEDULED") == 1
