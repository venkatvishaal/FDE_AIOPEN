"""The voice call: who may be rung, and that its keys go through the normal chat agent."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.chat import routes
from app.clock import freeze
from app.desk import routes as desk_routes
from tests.test_chat_agent import NOW, Chat
from tests.test_desk import _setup_desk_env

AUTH = ("desk", "desk-pass-123456")
CALL = "/desk/api/conversations/conv-d1/call"


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> Chat:
    return Chat(monkeypatch)


def _ringing(chat: Chat, now: datetime = NOW) -> bool:
    with freeze(now):
        return bool(chat.client.get("/c/t/messages").json()["ringing"])


def test_the_page_rings_until_the_time_is_up_and_never_after_stop(chat: Chat) -> None:
    assert not _ringing(chat)
    chat.conv["agent_state"] = {"ringing_until": (NOW + timedelta(minutes=2)).isoformat()}
    assert _ringing(chat)
    assert not _ringing(chat, NOW + timedelta(minutes=2))
    chat.conv["is_opted_out"] = True
    assert not _ringing(chat)


def test_answering_is_recorded_once_and_too_late_is_refused(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    ringing = [True]
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(routes, "end_ring", lambda _id: bool(ringing and ringing.pop()))
    monkeypatch.setattr(routes.audit, "append", lambda e, _r, *, actor: events.append((e, actor)))
    assert chat.client.post("/c/t/call", json={"answered": False}).status_code == 200
    assert chat.client.post("/c/t/call", json={"answered": True}).status_code == 409
    assert events == [("call_declined", "customer")]


def test_a_key_press_books_only_after_yes_and_clears_the_ring(chat: Chat) -> None:
    chat.conv["agent_state"] = {"ringing_until": (NOW + timedelta(minutes=2)).isoformat()}

    def press(text: str) -> str:
        with freeze(NOW):
            return str(chat.client.post("/c/t/messages", json={"text": text}).json()["state"])

    assert press("Tomorrow evening") == "awaiting_confirm"
    assert chat.writes == [] and not _ringing(chat)
    assert press("Yes") == "resolved"
    assert chat.writes == [{"type": "reattempt", "date": "2026-12-22", "slot": "evening"}]
    assert chat.prompts == []  # the rules read every key, so a call costs no model quota


def test_the_desk_can_start_a_call_and_it_is_in_the_audit_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _setup_desk_env(monkeypatch)
    from app.main import app

    started: list[tuple[Any, ...]] = []
    allowed = [True, False]
    monkeypatch.setattr(
        desk_routes, "start_call", lambda *args: (started.append(args), allowed.pop(0))[1]
    )
    with freeze(NOW), TestClient(app) as client:
        assert client.post(CALL).status_code == 401
        assert client.post(CALL, auth=AUTH).json() == {"ok": True}
        assert client.post(CALL, auth=AUTH).status_code == 409
        for blocked in ({"is_opted_out": True}, {"is_test": True}):
            state["conv"].update(blocked)
            assert client.post(CALL, auth=AUTH).status_code == 409
    assert started == [("conv-d1", "desk", NOW + timedelta(minutes=2))] * 2
    assert state["audits"] == [("desk_call", "desk")]
