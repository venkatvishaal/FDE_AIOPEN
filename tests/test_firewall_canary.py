from __future__ import annotations

import json

from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient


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
    from app.llm.firewall import mask_text

    assert "1521" not in mask_text("it is 1521", {"phone": "9167021521"}).masked_text
