from __future__ import annotations

import json
import os
from datetime import date, datetime
from typing import Any

import httpx
import respx
from fastapi.testclient import TestClient

from app.agent.parser import is_confirm_no, is_confirm_yes, parse_reattempt, pick_language
from app.clock import IST, freeze
from app.config import get_settings
from app.db import repo


def test_pick_language_rules() -> None:
    assert pick_language("ta", "Mumbai") == "ta"
    assert pick_language(None, "Delhi") == "hinglish"
    assert pick_language(None, "Lucknow") == "hinglish"
    assert pick_language(None, "Patna") == "hinglish"
    assert pick_language(None, "Jaipur") == "hinglish"
    assert pick_language(None, "Chennai") == "ta"
    assert pick_language(None, "Coimbatore") == "ta"
    assert pick_language(None, "Mumbai") == "en"
    assert pick_language(None, "Bengaluru") == "en"


def test_parser_english_and_hinglish_and_sunday() -> None:
    monday = date(2026, 12, 21)
    p = parse_reattempt("kal shaam", monday)
    assert p is not None
    assert p.date == "2026-12-22"
    assert p.slot == "evening"

    p2 = parse_reattempt("parso subah", monday)
    assert p2 is not None
    assert p2.date == "2026-12-23"
    assert p2.slot == "morning"

    p3 = parse_reattempt("day after tomorrow afternoon", monday)
    assert p3 is not None
    assert p3.date == "2026-12-23"
    assert p3.slot == "afternoon"

    # Saturday + "kal" skips Sunday -> Monday
    saturday = date(2026, 12, 26)
    p4 = parse_reattempt("tomorrow morning", saturday)
    assert p4 is not None
    assert p4.date == "2026-12-28"
    assert p4.slot == "morning"

    assert is_confirm_yes("Haan sahi hai") is True
    assert is_confirm_yes("yes") is True
    assert is_confirm_yes("nahi") is False
    assert is_confirm_no("Nahi badlo") is True


def test_thin_chat_flow_with_respx(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    os.environ["ENABLE_POLLER"] = "0"

    store: dict[str, Any] = {
        "conv": {
            "id": "conv-1",
            "ndr_id": "NDRTEST0001",
            "token": "t" * 43,
            "language": "hinglish",
            "state": "new",
            "owner": "bot",
            "outcome": None,
            "awb": "DLVTEST100001",
            "awb_last4": "0001",
            "brand": "Wakefit",
            "item_name": "Kurta",
            "cod_amount": 399,
            "payment_mode": "COD",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "attempt_no": 2,
            "city": "Delhi",
            "is_sample": True,
        },
        "messages": [],
        "pending": None,
        "confirmed": [],
    }

    def fake_get_conv(token: str) -> dict[str, Any] | None:
        return dict(store["conv"]) if token == store["conv"]["token"] else None

    def fake_list_msgs(_conv_id: str) -> list[dict[str, Any]]:
        return list(store["messages"])

    def fake_add_msg(
        _conv_id: str,
        direction: str,
        author: str,
        text: str,
        masked_text: str | None = None,
    ) -> dict[str, Any]:
        msg = {
            "id": f"m-{len(store['messages']) + 1}",
            "direction": direction,
            "author": author,
            "text": text,
            "created_at": datetime(2026, 12, 21, 11, 0, tzinfo=IST),
        }
        store["messages"].append(msg)
        return msg

    def fake_update_state(
        _conv_id: str,
        state: str,
        *,
        outcome: str | None = None,
        resolved: bool = False,
    ) -> None:
        store["conv"]["state"] = state
        if outcome is not None:
            store["conv"]["outcome"] = outcome

    def fake_save_proposed(_conv_id: str, ndr_id: str, awb: str, date_str: str, slot: str) -> str:
        store["pending"] = {
            "intent_id": "intent-1",
            "ndr_id": ndr_id,
            "awb": awb,
            "action": {"type": "reattempt", "date": date_str, "slot": slot},
        }
        return "intent-1"

    def fake_get_proposed(_conv_id: str) -> dict[str, Any] | None:
        return store["pending"]

    def fake_mark_confirmed(intent_id: str, http_status: int) -> None:
        store["confirmed"].append((intent_id, http_status))
        store["pending"] = None

    from app.chat import channel as chat_channel
    from app.chat import routes as chat_routes

    monkeypatch.setattr(chat_routes, "get_conversation_by_token", fake_get_conv)
    monkeypatch.setattr(chat_routes, "list_messages", fake_list_msgs)
    monkeypatch.setattr(chat_channel, "add_message", fake_add_msg)
    monkeypatch.setattr(chat_routes, "update_conversation_state", fake_update_state)
    monkeypatch.setattr(chat_routes, "save_proposed_reattempt", fake_save_proposed)
    monkeypatch.setattr(chat_routes, "get_proposed_reattempt", fake_get_proposed)
    monkeypatch.setattr(chat_routes, "mark_intent_confirmed", fake_mark_confirmed)
    monkeypatch.setattr(chat_routes, "list_sample_previews", lambda limit=6: [store["conv"]])

    # Ensure repo module helpers referenced in other tests stay importable
    assert callable(repo.hash_phone)

    from app.main import app

    base = get_settings().TMS_BASE_URL.rstrip("/")
    with (
        freeze(datetime(2026, 12, 21, 11, 0, tzinfo=IST)),
        respx.mock(assert_all_called=True) as mock,
        TestClient(app) as client,
    ):
        route = mock.post(f"{base}/v1/shipments/DLVTEST100001/reattempt").mock(
            return_value=httpx.Response(
                200,
                json={
                    "awb": "DLVTEST100001",
                    "status": "REATTEMPT_SCHEDULED",
                    "next_attempt": {"date": "2026-12-22", "slot": "evening"},
                },
            )
        )

        # Landing page includes Sample label and phase 06 comment
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "Sample" in r_home.text
        assert "phase 06" in r_home.text

        # Open chat -> verification card + first message
        r_open = client.get(f"/c/{store['conv']['token']}")
        assert r_open.status_code == 200
        assert "Wakefit" in r_open.text
        assert "Kurta" in r_open.text
        assert "399" in r_open.text
        assert "0001" in r_open.text

        # Turn 1: "kal shaam" -> confirm prompt, no TMS write yet
        r1 = client.post(f"/c/{store['conv']['token']}/messages", json={"text": "kal shaam"})
        assert r1.status_code == 200
        assert "2026-12-22" in r1.json()["messages"][0]["text"]
        assert store["conv"]["state"] == "awaiting_confirm"
        assert route.call_count == 0

        # Turn 2: "haan" -> single TMS POST with Idempotency-Key
        r2 = client.post(f"/c/{store['conv']['token']}/messages", json={"text": "haan"})
        assert r2.status_code == 200
        assert store["conv"]["state"] == "resolved"
        assert route.call_count == 1
        sent = route.calls[0].request
        assert "idempotency-key" in {k.lower() for k in sent.headers}
        assert json.loads(sent.content) == {
            "date": "2026-12-22",
            "slot": "evening",
            "note": "Customer confirmed via NDR chat",
        }
        assert store["confirmed"] == [("intent-1", 200)]
