"""SQL that must run on a real database: repeat failures and connection reuse.

Set TEST_DATABASE_URL to run it. It never reads DATABASE_URL, which may be the live database.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.agent.scheduler import run_tick
from app.chat import routes as chat
from app.clock import now_ist
from app.config import get_settings
from app.db import repo
from app.db.conn import close_pool, get_conn, get_direct_conn
from app.db.migrate import migrate
from app.desk.routes import api_takeover
from app.llm.client import ModelIntent
from app.outbox.queue import ActionConflict, enqueue
from app.outbox.writer import process_once
from app.tms.fake import FakeTMS

TEST_URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set")

BOOKING = {"type": "reattempt", "date": "2026-12-23", "slot": "morning"}
RETURN = {"type": "rto", "reason": "not_wanted"}


@pytest.fixture(autouse=True)
def _db(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("DATABASE_URL", TEST_URL)
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", TEST_URL)
    monkeypatch.setenv("ACTION_SIGNING_KEY", "test")
    get_settings.cache_clear()
    close_pool()
    migrate()
    yield
    close_pool()
    get_settings.cache_clear()


def _event(ndr_id: str, awb: str, attempt_no: int = 1) -> dict[str, Any]:
    return {
        "ndr_id": ndr_id,
        "awb": awb,
        "brand": "Plum",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "attempt_no": attempt_no,
        "attempted_at": f"2026-12-2{attempt_no}T10:00:00Z",
        "cod_amount": 499,
        "customer": {"name": "Asha", "phone": uuid.uuid4().hex},
        "address": {"line1": "1 Lake Road", "city": "Mumbai", "pincode": "400013"},
        "items": [{"name": "Kurta"}],
    }


def _ids() -> tuple[str, str]:
    return f"N{uuid.uuid4().hex}", f"A{uuid.uuid4().hex}"


def _chat(ndr_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM conversation WHERE ndr_id = %s", (ndr_id,)).fetchone()
    assert row is not None
    return row


def _book(ndr_id: str, awb: str, action: dict[str, Any]) -> str:
    intent = enqueue(str(_chat(ndr_id)["id"]), {"ndr_id": ndr_id, "awb": awb}, action)
    process_once(client=FakeTMS())
    return str(intent["intent_id"])


def test_second_attempt_reopens_the_chat_and_can_be_booked_again() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    first = _book(ndr_id, awb, BOOKING)
    assert _chat(ndr_id)["state"] == "resolved"

    # Polling the same failure again changes nothing.
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    assert _chat(ndr_id)["state"] == "resolved"

    repo.upsert_ndr_batch([_event(ndr_id, awb, attempt_no=2)])
    chat = _chat(ndr_id)
    assert (chat["state"], chat["outcome"], chat["resolved_at"]) == ("new", None, None)
    run_tick()
    assert _chat(ndr_id)["state"] == "awaiting_reply"

    assert _book(ndr_id, awb, BOOKING) != first
    assert _chat(ndr_id)["state"] == "resolved"


@pytest.mark.parametrize(
    ("action", "state"),
    [({"type": "rto", "reason": "not_wanted"}, "resolved"), ({"type": "opt_out"}, "opted_out")],
)
def test_returned_or_opted_out_chat_is_never_reopened(action: dict[str, Any], state: str) -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    _book(ndr_id, awb, action)
    repo.upsert_ndr_batch([_event(ndr_id, awb, attempt_no=2)])
    assert _chat(ndr_id)["state"] == state


def test_new_ndr_for_the_same_awb_replaces_the_old_chat() -> None:
    old, awb = _ids()
    new, _ = _ids()
    other, other_awb = _ids()
    repo.upsert_ndr_batch([_event(old, awb)])
    page = [_event(old, awb), _event(new, awb, attempt_no=2), _event(other, other_awb)]
    assert repo.upsert_ndr_batch(page) == (3, 2)
    assert (_chat(old)["state"], _chat(old)["outcome"]) == ("closed", "superseded")
    assert _chat(new)["state"] == "new"
    assert _chat(other)["state"] == "new"


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize("action", [BOOKING, RETURN])
def test_return_is_final_for_a_later_ndr_of_the_same_parcel(
    action: dict[str, Any], sent: bool
) -> None:
    old, awb = _ids()
    new, _ = _ids()
    repo.upsert_ndr_batch([_event(old, awb)])
    if sent:
        _book(old, awb, RETURN)
    else:
        enqueue(str(_chat(old)["id"]), {"ndr_id": old, "awb": awb}, RETURN)
    repo.upsert_ndr_batch([_event(new, awb, attempt_no=2)])
    with pytest.raises(ActionConflict) as exc:
        _book(new, awb, action)
    assert exc.value.reason == ("return_is_final" if sent else "action_in_progress")


def test_booking_again_under_a_new_ndr_is_allowed() -> None:
    old, awb = _ids()
    new, _ = _ids()
    repo.upsert_ndr_batch([_event(old, awb)])
    first = _book(old, awb, BOOKING)
    repo.upsert_ndr_batch([_event(new, awb, attempt_no=2)])
    assert _book(new, awb, BOOKING) != first
    assert _chat(new)["state"] == "resolved"


def test_connections_are_reused_and_a_dead_one_is_replaced() -> None:
    def pid() -> int:
        with get_conn() as conn:
            row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
        assert row is not None
        return int(row["pid"])

    # The pool may open a second connection while the first is still starting.
    used = {pid() for _ in range(10)}
    assert len(used) <= 2
    with get_direct_conn() as conn:
        conn.execute("SELECT pg_terminate_backend(p) FROM unnest(%s::int[]) AS p", (list(used),))
    assert pid() not in used


@pytest.mark.parametrize("expired", [False, True])
def test_booking_again_after_lost_replies_reuses_the_key(expired: bool) -> None:
    class LostReplies(FakeTMS):
        lost = True

        def _execute_write(self, *args: Any) -> tuple[int, dict[str, Any]]:
            result = super()._execute_write(*args)
            if self.lost:
                raise httpx.ReadTimeout("reply lost after the write was applied")
            return result

    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    conv_id, ndr = str(_chat(ndr_id)["id"]), {"ndr_id": ndr_id, "awb": awb}
    tms = LostReplies()
    first = enqueue(conv_id, ndr, BOOKING)["intent_id"]
    for _ in range(1 if expired else 6):
        process_once(client=tms, clock=lambda: time.time() + 250)
    if expired:
        process_once(client=tms, clock=lambda: time.time() + 3600)
    assert _chat(ndr_id)["outcome"] == "write_failed"

    tms.lost = False
    assert enqueue(conv_id, ndr, BOOKING, by_desk=True)["intent_id"] == first
    process_once(client=tms)
    booked = [e for e in tms.shipments[awb]["timeline"] if e["event"] == "REATTEMPT_SCHEDULED"]
    assert len(booked) == 1
    assert _chat(ndr_id)["state"] == "resolved"


@pytest.mark.parametrize("event", ["stop", "takeover"])
def test_a_slow_turn_cannot_undo_a_stop_or_takeover(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    conv = _chat(ndr_id)
    conv_id = str(conv["id"])

    def say(text: str) -> list[str]:
        reply = chat.post_customer_message(conv["token"], chat.MessageIn(text=text))
        return [m.text for m in reply.messages]

    class SlowModel:
        provider = "gemini"

        def classify(self, *_args: Any, **_kwargs: Any) -> ModelIntent:
            # Lands while the first message is still waiting for the model.
            if event == "stop":
                assert len(say("STOP")) == 1
            else:
                api_takeover(conv_id, "asha")
            return ModelIntent(intent="unclear", language="en", confidence=0.1)

    monkeypatch.setattr(chat, "_llm_client", SlowModel)
    assert say("hmm, what do you mean") == []
    after = _chat(ndr_id)
    if event == "stop":
        assert after["state"] == "opted_out"
        assert repo.list_messages(conv_id)[-1]["text"].startswith("Understood")
    else:
        assert (after["owner"], after["lock_by"]) == ("desk", "asha")
        assert after["lock_until"] > now_ist() + timedelta(minutes=10)
        assert say("tomorrow morning") == []
