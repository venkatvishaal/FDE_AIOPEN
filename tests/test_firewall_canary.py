from __future__ import annotations

import json
import re

import pytest

from app.db.repo import _raw_without_pii
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient
from app.llm.firewall import FirewallBlocked, assert_safe_for_llm, mask_text, prepare_payload


def test_firewall_canary_50_messages() -> None:
    canary_phone = "9876543210"
    canary_pin = "560038"
    canary_name = "Kavya Sharma"
    canary_addr = "Flat 302, Shanti Apartments, Sector 21"
    recorded_payloads: list[str] = []

    def fake_transport(system_prompt: str, masked_prompt: str) -> tuple[str, int, int]:
        recorded_payloads.append(system_prompt + "\n" + masked_prompt)
        return (
            json.dumps(
                {
                    "intent": "unclear",
                    "day_offset": None,
                    "weekday": None,
                    "slot": None,
                    "language": "en",
                    "confidence": 0.4,
                }
            ),
            120,
            25,
        )

    cache = MemoryLLMCache()
    client = LLMClient(
        provider="gemini",
        model="gemini-3.1-flash-lite",
        daily_cap=100,
        cache=cache,
        transport_fn=fake_transport,
    )
    pii = {"phone": canary_phone, "name": canary_name, "line1": canary_addr}

    for i in range(50):
        msg = (
            f"Note {i}: call {canary_name} at +91 {canary_phone} "
            f"or {canary_addr}, pincode {canary_pin}"
        )
        # Distinct reason tag ensures every message reaches transport (not cache-coalesced).
        res = client.classify(f"ADDRESS_ISSUE_{i}", [msg], pii=pii)
        assert res is not None

    assert len(recorded_payloads) == 50
    for payload in recorded_payloads:
        assert canary_phone not in payload
        assert canary_pin not in payload
        assert canary_name not in payload
        assert "Kavya" not in payload
        assert "Sharma" not in payload
        assert "Shanti Apartments" not in payload


def test_daily_call_cap_stops_4th_call() -> None:
    calls = [0]

    def fake_transport(_sys: str, _prompt: str) -> tuple[str, int, int]:
        calls[0] += 1
        return (
            json.dumps(
                {
                    "intent": "reattempt",
                    "day_offset": 1,
                    "weekday": None,
                    "slot": "morning",
                    "language": "en",
                    "confidence": 0.9,
                }
            ),
            100,
            20,
        )

    cache = MemoryLLMCache()
    client = LLMClient(
        provider="gemini",
        model="gemini-3.1-flash-lite",
        daily_cap=3,
        cache=cache,
        transport_fn=fake_transport,
    )
    for i in range(4):
        res = client.classify("CUSTOMER_NOT_REACHABLE", [f"ambiguous message {i}"])
        if i < 3:
            assert res is not None
        else:
            assert res is None
    assert calls[0] == 3


def test_step_up_answer_is_masked() -> None:
    assert "1521" not in mask_text("it is 1521", {"phone": "9167021521"}).masked_text


@pytest.mark.parametrize(
    "text",
    [
        "98765.43210",
        "(987) 654-3210",
        "98765 / 43210",
        "9 8 7 6 5 4 3 2 1 0",
        "98765_43210",
        "+91-98765\u201343210",
        "९८७६५४३२१०",
        "98765432",
        "560 038",
        "560.038",
        "५६००३८",
        "last four 3-2-1-0",
        "last four ३२१०",
    ],
)
def test_oddly_written_numbers_are_masked(text: str) -> None:
    masked = mask_text(f"paise {text} dena", {"phone": "9876543210"}).masked_text
    digits = [c for c in re.sub(r"<[A-Z]+_\d+>", "", masked) if c.isdigit()]
    assert digits == []
    with pytest.raises(FirewallBlocked):
        assert_safe_for_llm("98765.43210")


@pytest.mark.parametrize("text", ["COD 499 at 10-12 baje", "pincode 56003", "2 din baad, 5 pm"])
def test_short_numbers_still_reach_the_model(text: str) -> None:
    prompt, _ = prepare_payload("ADDRESS_ISSUE", [text, text])
    assert prompt.count(text) == 2


def test_stored_event_has_no_customer_details() -> None:
    event = {
        "ndr_id": "N1",
        "courier_remark": "no answer",
        "customer": {"name": "Kavya Sharma", "phone": "9876543210"},
        "address": {"line1": "108, Civil Lines", "city": "Mumbai"},
    }
    assert json.loads(_raw_without_pii(event)) == {"ndr_id": "N1", "courier_remark": "no answer"}


@pytest.mark.parametrize("text", ["108 Civil Lines", "108,civil   lines", "१०८ Civil-Lines"])
def test_registered_address_is_masked_however_it_is_punctuated(text: str) -> None:
    masked = mask_text(f"come to {text} please", {"line1": "108, Civil Lines"}).masked_text
    assert masked == "come to <ADDR_1> please"
