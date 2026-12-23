from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg
from fastapi.testclient import TestClient

from app.agent.state import AgentState, handle_turn
from app.clock import IST
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient
from app.main import app, get_tms_status, set_tms_status


def test_db_loss_returns_503_plain_text(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    from app.chat import routes as chat_routes

    def boom(_token: str) -> None:
        raise psycopg.OperationalError("connection lost")

    monkeypatch.setattr(chat_routes, "get_conversation_by_token", boom)
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.get("/c/some-token")
        assert r.status_code == 503
        assert "Database temporarily unavailable" in r.text


def test_health_reports_tms_degraded(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    import app.main as main_mod

    monkeypatch.setattr(main_mod, "check_db", lambda: True)
    monkeypatch.setattr(main_mod.PostgresLLMCache, "count_today", lambda _self: 7)
    set_tms_status("degraded")
    try:
        assert get_tms_status() == "degraded"
        with TestClient(app) as client:
            r = client.get("/health")
            assert r.status_code == 200
            data = r.json()
            assert data["tms"] == "degraded"
            assert data["ok"] is False
            assert data["llm_calls_today"] == 7
    finally:
        set_tms_status("ok")


def test_failing_model_asks_once_more_then_hands_to_desk() -> None:
    calls = [0]

    def bad_json(_sys: str, _prompt: str) -> tuple[str, int, int]:
        calls[0] += 1
        return "not valid json {{{", 50, 10

    llm = LLMClient(
        provider="gemini",
        model="gemini-3.1-flash-lite",
        daily_cap=10,
        cache=MemoryLLMCache(),
        transport_fn=bad_json,
    )
    conv = AgentState(
        language="en",
        reason_code="CUSTOMER_NOT_REACHABLE",
        brand="Wakefit",
        item_name="Kurta",
        awb_last4="1234",
    )
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    replies = handle_turn(conv, "zzzxxyy totally ambiguous utterance", now, llm_client=llm)

    # Each message retries the model once. The first failure asks again, the second hands over.
    assert calls[0] == 2
    assert conv.state == "awaiting_reply"
    assert len(replies) == 1

    replies = handle_turn(conv, "qqwwee still ambiguous", now, llm_client=llm)
    assert calls[0] == 4
    assert conv.state == "desk"
    assert conv.outcome == "needs a person"
    assert len(replies) == 1
