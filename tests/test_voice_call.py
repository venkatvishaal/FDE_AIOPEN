"""The voice call: who may be rung, and that its keys go through the normal chat agent."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.chat import routes
from app.clock import freeze
from app.desk import routes as desk_routes
from app.policy.promises import assert_no_promise
from scripts.make_voice import MAX_TOTAL_BYTES, TEXTS, VOICE_DIR, clip_texts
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


def test_the_answer_names_the_slot_that_waits_for_a_yes(chat: Chat) -> None:
    def pending(text: str) -> Any:
        with freeze(NOW):
            return chat.client.post("/c/t/messages", json={"text": text}).json()["pending"]

    assert pending("Tomorrow evening") == {"date": "2026-12-22", "slot": "evening"}
    assert pending("No") is None
    assert pending("Pay online") is None  # a yes or no question without a day


def test_a_sunday_is_offered_and_announced_as_monday(chat: Chat) -> None:
    with freeze(datetime(2026, 12, 26, 11, 0, tzinfo=NOW.tzinfo)):  # Saturday
        answer = chat.client.post("/c/t/messages", json={"text": "Tomorrow morning"}).json()
    assert answer["pending"] == {"date": "2026-12-28", "slot": "morning"}


def test_try_a_call_skips_a_ringing_sample_and_has_a_limit(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes.try_call_limiter.reset()
    chat.conv["is_sample"] = True
    free = [False, True] + [False] * 40
    calls: list[tuple[Any, ...]] = []
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(routes, "list_sample_previews", lambda limit=6: [])
    monkeypatch.setattr(routes, "list_unused_sample_tokens", lambda _lang: ["t", "t"])
    monkeypatch.setattr(routes, "start_call", lambda *a: (calls.append(a), free.pop(0))[1])
    monkeypatch.setattr(routes.audit, "append", lambda e, _r, *, actor: events.append((e, actor)))

    def click(address: str) -> Any:
        headers = {"cf-connecting-ip": address}
        return chat.client.post("/try-call", headers=headers, follow_redirects=False)

    first = click("1.1.1.1")
    assert (first.status_code, first.headers["location"]) == (303, "/c/t")
    assert (len(calls), events) == (2, [("desk_call", "visitor")])
    busy = click("1.1.1.1")
    assert busy.status_code == 503 and "All sample chats are in use" in busy.text
    assert [click("1.1.1.1").status_code for _ in range(9)][-2:] == [503, 429]
    assert click("2.2.2.2").status_code == 503  # another visitor has their own limit
    routes.try_call_limiter.reset()


def test_the_visitor_picks_the_language_of_the_call(
    chat: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes.try_call_limiter.reset()
    asked: list[str | None] = []
    monkeypatch.setattr(routes, "list_sample_previews", lambda limit=6: [])
    monkeypatch.setattr(
        routes, "list_unused_sample_tokens", lambda lang: (asked.append(lang), [])[1]
    )
    page = chat.client.get("/").text
    for lang, name in (
        ("en", "English"),
        ("hi", "Hindi"),
        ("hinglish", "Hinglish"),
        ("ta", "Tamil"),
    ):
        assert f'name="language" value="{lang}"' in page
        none_free = chat.client.post("/try-call", data={"language": lang})
        assert none_free.status_code == 503
        assert f"No {name} sample chat is free" in none_free.text
    assert asked == ["en", "hi", "hinglish", "ta"]
    assert chat.client.post("/try-call", data={"language": "fr"}).status_code == 422
    routes.try_call_limiter.reset()


def test_the_clips_say_only_fixed_text() -> None:
    assert sum(len(clip_texts(lang)) for lang in TEXTS) == 69
    for lang in TEXTS:
        clips = clip_texts(lang)
        assert len(set(clips.values())) == 23
        for text in clips.values():
            assert_no_promise(text)
            assert "{" not in text
            assert not any(len(word.strip(",.")) > 1 for word in text.split() if word[0].isdigit())


@pytest.mark.skipif(not VOICE_DIR.exists(), reason="the clips are not recorded yet")
def test_every_clip_is_there_and_the_folder_stays_small() -> None:
    files = {p.relative_to(VOICE_DIR).as_posix(): p.stat().st_size for p in VOICE_DIR.rglob("*.*")}
    assert set(files) == {f"{lang}/{name}.mp3" for lang in TEXTS for name in clip_texts(lang)}
    assert min(files.values()) > 1000 and sum(files.values()) < MAX_TOTAL_BYTES
