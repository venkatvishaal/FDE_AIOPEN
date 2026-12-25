"""SQL that must run on a real database: repeat failures and connection reuse.

Set TEST_DATABASE_URL to run it. It never reads DATABASE_URL, which may be the live database.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

import httpx
import psycopg
import pytest
from fastapi import HTTPException

from app.agent.replies import load_messages
from app.agent.scheduler import PostgresSchedulerStore, run_tick
from app.agent.state import AgentState
from app.chat import eval_store
from app.chat import routes as chat
from app.clock import IST, freeze, now_ist
from app.config import get_settings
from app.db import repo
from app.db.conn import close_pool, get_conn, get_direct_conn
from app.db.migrate import SQL_DIR, migrate
from app.desk.metrics import load_metrics
from app.desk.routes import (
    DeskActionIn,
    _set_lock_db,
    api_desk_action,
    api_takeover,
    get_conversation_detail_db,
    list_conversations_db,
)
from app.llm.cache import PostgresLLMCache
from app.llm.client import LLMClient, ModelIntent
from app.outbox.queue import ActionConflict, build_signed_intent, enqueue, past_actions
from app.outbox.writer import PostgresOutboxStore, process_once
from app.security import audit
from app.tms import poller
from app.tms.fake import FakeTMS
from app.tools.copy_db import copy_all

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

        def get_shipment(self, awb: str) -> dict[str, Any]:
            if self.lost:
                raise httpx.ReadTimeout("reads are down too")
            return super().get_shipment(awb)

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
    assert enqueue(conv_id, ndr, BOOKING, created_by="asha")["intent_id"] == first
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


def _samples(count: int) -> list[tuple[str, str]]:
    """Make `count` fresh NDRs the only samples."""
    ids = [_ids() for _ in range(count)]
    repo.upsert_ndr_batch([_event(ndr_id, awb) for ndr_id, awb in ids])
    with get_conn() as conn:
        conn.execute("UPDATE ndr SET is_sample = ndr_id = ANY(%s)", ([i[0] for i in ids],))
    return ids


def _write_in(ndr_id: str) -> None:
    conv = _chat(ndr_id)
    repo.start_conversation(str(conv["id"]), "hi")
    repo.add_message(str(conv["id"]), "in", "customer", "hello")


def test_try_chat_offers_unused_samples_first() -> None:
    (used, _), (fresh, _) = _samples(2)
    _write_in(used)
    assert {repo.get_random_sample_token() for _ in range(15)} == {_chat(fresh)["token"]}
    assert [s["ndr_id"] for s in repo.list_sample_previews()] == [fresh, used]
    _write_in(fresh)
    assert repo.get_random_sample_token() is not None


def test_try_chat_starts_with_a_chat_that_asks_for_a_day() -> None:
    (address, _), (day, _) = _samples(2)
    with get_conn() as conn:
        conn.execute("UPDATE ndr SET reason_code = 'ADDRESS_ISSUE' WHERE ndr_id = %s", (address,))
        conn.execute(
            "UPDATE ndr SET reason_code = 'FUTURE_DELIVERY_REQUESTED' WHERE ndr_id = %s", (day,)
        )
    assert {repo.get_random_sample_token() for _ in range(15)} == {_chat(day)["token"]}


def test_reset_reopens_used_samples_but_not_stops_returns_or_actions_being_sent() -> None:
    (booked, awb), (stopped, awb2), (returned, awb3), (sending, awb4) = _samples(4)
    (real, _) = _ids()
    repo.upsert_ndr_batch([_event(real, real)])
    for ndr_id in (booked, stopped, returned, sending, real):
        _write_in(ndr_id)
    _book(booked, awb, BOOKING)
    _book(stopped, awb2, {"type": "opt_out"})
    _book(returned, awb3, RETURN)
    enqueue(str(_chat(sending)["id"]), {"ndr_id": sending, "awb": awb4}, BOOKING)
    token = _chat(booked)["token"]

    assert repo.reset_sample_chats() == 1
    chat_row = _chat(booked)
    assert (chat_row["state"], chat_row["outcome"], chat_row["token"]) == ("new", None, token)
    assert repo.list_messages(str(chat_row["id"])) == []
    assert _chat(stopped)["state"] == "opted_out"
    assert _chat(returned)["outcome"] == "rto_initiated"
    for ndr_id in (stopped, returned, sending, real):
        assert repo.list_messages(str(_chat(ndr_id)["id"])) != []
    # The same slot can be booked again.
    _book(booked, awb, BOOKING)
    assert _chat(booked)["state"] == "resolved"


def test_desk_list_searches_every_status_and_pages_without_overlap() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb.upper())])
    _book(ndr_id, awb.upper(), RETURN)
    assert [r["ndr_id"] for r in list_conversations_db(q=awb[-12:])] == [ndr_id]
    assert list_conversations_db(q="%") == []

    repo.upsert_ndr_batch([_event(*_ids()) for _ in range(3)])
    first = list_conversations_db(limit=2)
    second = list_conversations_db(limit=2, offset=2)
    assert not {r["id"] for r in first} & {r["id"] for r in second}


def test_metrics_count_grouped_rows() -> None:
    before = load_metrics()
    ids = [_ids() for _ in range(3)]
    repo.upsert_ndr_batch([_event(*i) for i in ids])
    _book(*ids[0], RETURN)
    after = load_metrics()
    assert (after.open - before.open, after.rto - before.rto) == (2, 1)


def test_every_table_has_row_level_security() -> None:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT relname FROM pg_class
            WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' AND NOT relrowsecurity
            """
        ).fetchall()
    assert rows == []


def test_copy_keeps_the_audit_chain_and_refuses_a_used_database() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    _book(ndr_id, awb, {"type": "opt_out"})
    params = psycopg.conninfo.conninfo_to_dict(TEST_URL)
    name = f"copy_{uuid.uuid4().hex}"
    new_url = psycopg.conninfo.make_conninfo(**{**params, "dbname": name})
    with psycopg.connect(TEST_URL, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    try:
        os.environ["DATABASE_URL"] = os.environ["DATABASE_URL_UNPOOLED"] = new_url
        get_settings.cache_clear()
        close_pool()
        migrate()
        counts = copy_all(TEST_URL, new_url)
        assert counts["ndr"] > 0 and counts["opt_out"] > 0
        assert _chat(ndr_id)["state"] == "opted_out"
        assert audit.verify_db()["ok"]
        audit.append("after_copy", "x")
        assert audit.verify_db()["ok"]
        with pytest.raises(SystemExit):
            copy_all(TEST_URL, new_url)
    finally:
        close_pool()
        with psycopg.connect(TEST_URL, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def test_unchanged_pages_are_not_saved_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(poller, "_saved_pages", {})
    monkeypatch.setattr(poller, "_last_poll", None)
    saves: list[int] = []
    monkeypatch.setattr(
        poller, "upsert_ndr_batch", lambda items, **_kw: saves.append(len(items)) or (len(items), 0)
    )
    tms = FakeTMS()
    tms.create_sandbox_ndr("ADDRESS_ISSUE", "en", "Asha")
    for _ in range(2):
        assert poller.run_once(client=tms, page_delay_sec=0)["seen"] == 1
    assert saves == [1]
    tms.create_sandbox_ndr("ADDRESS_ISSUE", "en", "Ravi")
    poller.run_once(client=tms, page_delay_sec=0)
    assert saves == [1, 2]


def _status(ndr_id: str) -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT status FROM ndr WHERE ndr_id = %s", (ndr_id,)).fetchone()
    assert row is not None
    return str(row["status"])


def test_ndr_closes_after_two_missed_polls_and_reopens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(poller, "_saved_pages", {})
    monkeypatch.setattr(poller, "_last_poll", None)
    gone, stays, hooked = (_event(*_ids()) for _ in range(3))

    class Tms:
        items: list[dict[str, Any]] = []

        def list_ndrs(self, **_kw: Any) -> dict[str, Any]:
            return {"data": self.items, "next_page": None}

    def poll(*items: dict[str, Any]) -> None:
        Tms.items = list(items)
        poller.run_once(client=Tms(), page_delay_sec=0)  # type: ignore[arg-type]

    poll(gone, stays)
    run_tick()
    poll(stays)
    assert _status(gone["ndr_id"]) == "open"
    repo.upsert_ndr_batch([hooked])  # a webhook saved it after that poll read the list
    poll(stays)
    assert [_status(e["ndr_id"]) for e in (gone, stays, hooked)] == ["closed", "open", "open"]

    # No reminder and no hand-off for a parcel the courier has closed.
    run_tick(now=now_ist() + timedelta(hours=5))
    assert _chat(gone["ndr_id"])["state"] == "awaiting_reply"
    assert _chat(stays["ndr_id"])["state"] == "desk"

    poll()
    poll()
    assert _status(stays["ndr_id"]) == "open"  # an empty list closes nothing
    poll(gone, stays)
    assert _status(gone["ndr_id"]) == "open"


def test_lapsed_takeover_returns_to_follow_ups_and_only_one_agent_gets_the_lock() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    run_tick()
    conv_id = str(_chat(ndr_id)["id"])
    # Both agents read the chat as free; the database lets one of them through.
    until = now_ist() + timedelta(minutes=15)
    assert _set_lock_db(conv_id, "asha", "desk", "asha", until)
    assert not _set_lock_db(conv_id, "ravi", "desk", "ravi", until)
    later = now_ist() + timedelta(hours=5)
    run_tick(now=later)
    assert _chat(ndr_id)["state"] == "awaiting_reply"  # asha still holds it

    assert _set_lock_db(conv_id, "asha", "desk", "asha", now_ist() - timedelta(minutes=1))
    run_tick(now=later)
    assert (_chat(ndr_id)["state"], _chat(ndr_id)["outcome"]) == ("desk", "no_reply")
    assert _set_lock_db(conv_id, "ravi", "desk", "ravi", until)


def test_a_bad_event_does_not_block_its_page() -> None:
    bad, good, odd = (_event(*_ids()) for _ in range(3))
    del bad["attempted_at"]
    odd["attempted_at"] = "yesterday"
    assert repo.upsert_ndr_batch([bad, odd, good]) == (1, 1)


def test_an_evaluation_chat_is_on_the_desk_but_out_of_reach_of_our_workers() -> None:
    chat_id, awb = str(uuid.uuid4()), _ids()[1].upper()
    ndr = {"ndr_id": "N-THEIRS", "awb": awb, "attempt_no": 1, "address": {"pincode": "400013"}}
    agent = AgentState(language="en", reason_code="ADDRESS_ISSUE", brand="Plum", city="Mumbai")
    now = now_ist()
    assert eval_store.save(chat_id, ndr, agent, [("bot", "Hello", now)], [])
    agent.state, agent.outcome = "desk", "change_requested"
    intent = build_signed_intent(chat_id, ndr, RETURN) | {"status": "confirmed", "attempts": 1}
    later = now + timedelta(seconds=1)
    assert eval_store.save(chat_id, ndr, agent, [("customer", "Hi", later)], [intent])
    assert eval_store.save(chat_id, ndr, agent, [], [intent])  # the same action again

    (row,) = list_conversations_db(status="desk", q=awb)
    assert (row["id"], row["is_test"], row["last_text"]) == (chat_id, True, "Hi")
    detail = get_conversation_detail_db(chat_id)
    assert detail and [m["text"] for m in detail["messages"]] == ["Hello", "Hi"]
    assert "TMS confirmed: rto" in [t["what"] for t in detail["timeline"]]

    # A takeover survives the next save, and desk replies are read once each.
    assert _set_lock_db(chat_id, "asha", "desk", "asha", now + timedelta(minutes=15))
    agent.state = "awaiting_reply"
    assert eval_store.save(chat_id, ndr, agent, [], [])
    repo.add_message(chat_id, "out", "desk", "On it")
    side = eval_store.desk_side(chat_id, 0)
    assert side and side[0]["owner"] == "desk" and side[1] == ["On it"]
    assert eval_store.desk_side(chat_id, 1)[1] == []  # type: ignore[index]

    # Nothing of ours picks it up: no reminder, no write, no public chat page, and a return under
    # the tester's key does not block our own shipment with the same AWB.
    later = now + timedelta(days=2)
    with get_conn() as conn:
        conn.execute("UPDATE conversation SET lock_until = NULL WHERE id = %s", (chat_id,))
    scheduler = PostgresSchedulerStore()
    assert chat_id not in [c["id"] for c in scheduler.list_awaiting_reply() + scheduler.list_new()]
    due = PostgresOutboxStore().fetch_due(later.timestamp(), limit=1000)
    assert chat_id not in [i["conversation_id"] for i in due]
    assert repo.get_conversation_by_token(detail["token"]) is None
    ours = _ids()[0]
    repo.upsert_ndr_batch([_event(ours, awb)])
    assert (
        enqueue(str(_chat(ours)["id"]), {"ndr_id": ours, "awb": awb}, BOOKING)["status"]
        == "approved"
    )


def test_only_a_silent_customer_can_be_rung() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    conv_id = str(_chat(ndr_id)["id"])
    until = now_ist() + timedelta(minutes=2)
    assert not repo.start_call(conv_id, "asha", until)  # not contacted yet
    assert repo.start_conversation(conv_id, "Hello")

    assert _set_lock_db(conv_id, "ravi", "desk", "ravi", until)
    assert not repo.start_call(conv_id, "asha", until)
    assert repo.start_call(conv_id, "ravi", until)
    row = _chat(ndr_id)
    assert (row["owner"], row["lock_by"], row["lock_until"]) == ("bot", None, None)
    assert not repo.start_call(conv_id, "ravi", until)  # already ringing
    assert repo.end_ring(conv_id)
    assert not repo.end_ring(conv_id)

    repo.add_message(conv_id, "in", "customer", "Hi")
    assert not repo.start_call(conv_id, "asha", until)  # the customer is waiting for us
    repo.add_message(conv_id, "out", "bot", "Which day?")
    with get_conn() as conn:
        conn.execute(
            "UPDATE conversation SET state = 'desk', owner = 'desk', outcome = 'no_reply', "
            "agent_state = '{\"model_turns\": 1}' WHERE id = %s",
            (conv_id,),
        )
    assert repo.start_call(conv_id, "asha", now_ist() - timedelta(seconds=1))
    assert not repo.end_ring(conv_id)  # nobody picked up in time
    assert repo.start_call(conv_id, "asha", until)
    assert _chat(ndr_id)["agent_state"]["model_turns"] == 1
    with get_conn() as conn:
        conn.execute("UPDATE conversation SET outcome = 'x' WHERE id = %s", (conv_id,))
    assert repo.end_ring(conv_id)
    assert not repo.start_call(conv_id, "asha", until)  # a chat that needs a person


def test_the_daily_model_count_is_per_model() -> None:
    cache = PostgresLLMCache()
    model = uuid.uuid4().hex
    total = cache.count_today()
    cache.record_usage(model, 1, 1, cached=False)
    cache.record_usage(model, 1, 1, cached=True)
    assert (cache.count_today(model), cache.count_today()) == (1, total + 1)


EVENING = {**BOOKING, "slot": "evening"}


def _statuses(ndr_id: str) -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT status FROM action_intent WHERE ndr_id = %s ORDER BY created_at", (ndr_id,)
        ).fetchall()
    return [r["status"] for r in rows]


def test_the_customer_changes_a_slot_once_per_delivery_attempt() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    repo.start_conversation(str(_chat(ndr_id)["id"]), "Hello")
    _book(ndr_id, awb, BOOKING)
    _book(ndr_id, awb, EVENING)
    assert _statuses(ndr_id) == ["superseded", "confirmed"]
    with pytest.raises(ActionConflict, match="already_actioned"):  # A, B, A
        _book(ndr_id, awb, BOOKING)
    assert [p["status"] for p in past_actions(ndr_id)] == ["superseded", "confirmed"]
    assert _book(ndr_id, awb, {"type": "prepaid"})
    assert _statuses(ndr_id) == ["superseded", "confirmed", "confirmed"]

    # The parcel fails again: the old slots no longer count.
    again = _event(ndr_id, awb, attempt_no=2) | {"attempted_at": now_ist().isoformat()}
    repo.upsert_ndr_batch([again])
    assert past_actions(ndr_id) == []
    _book(ndr_id, awb, BOOKING)
    _book(ndr_id, awb, EVENING)


def test_a_demo_reset_gives_the_slot_change_back() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    with get_conn() as conn:
        conn.execute("UPDATE ndr SET is_sample = true WHERE ndr_id = %s", (ndr_id,))
    run_tick()
    _book(ndr_id, awb, BOOKING)
    _book(ndr_id, awb, EVENING)
    repo.reset_sample_chats()
    run_tick()
    assert past_actions(ndr_id) == []
    _book(ndr_id, awb, BOOKING)
    _book(ndr_id, awb, EVENING)


def test_the_confirmation_asks_for_a_day_only_without_a_slot() -> None:
    texts = []
    for first in ([], [BOOKING]):
        ndr_id, awb = _ids()
        repo.upsert_ndr_batch([_event(ndr_id, awb)])
        for action in [*first, {"type": "prepaid"}]:
            _book(ndr_id, awb, action)
        texts.append(repo.list_messages(str(_chat(ndr_id)["id"]))[-1]["text"])
    question = load_messages(str(_chat(ndr_id)["language"]))["ask_slot_next"]
    assert [question in t for t in texts] == [True, False]


@pytest.mark.parametrize("ndr_status", ["open", "closed"])
def test_a_quiet_follow_up_returns_to_resolved(ndr_status: str) -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    before = load_metrics()
    _book(ndr_id, awb, {"type": "prepaid"})
    with get_conn() as conn:
        conn.execute("UPDATE ndr SET status = %s WHERE ndr_id = %s", (ndr_status, ndr_id))
        conn.execute(
            "UPDATE conversation SET state = 'awaiting_reply', outcome = 'redirect', "
            "agent_state = '{}' WHERE ndr_id = %s",
            (ndr_id,),
        )
    run_tick(now=now_ist() + timedelta(minutes=70), reminder_after_min=60, handoff_after_min=120)
    assert (_chat(ndr_id)["state"], _chat(ndr_id)["reminded_at"]) == ("awaiting_reply", None)
    run_tick(now=now_ist() + timedelta(minutes=125), reminder_after_min=60, handoff_after_min=120)
    assert (_chat(ndr_id)["state"], _chat(ndr_id)["outcome"]) == ("resolved", "prepaid_requested")
    assert load_metrics().fixed_no_slot == before.fixed_no_slot + 1

    _book(ndr_id, awb, BOOKING)
    _book(ndr_id, awb, EVENING)
    after = load_metrics()
    assert after.fixed_no_slot == before.fixed_no_slot
    assert after.reattempt_booked == before.reattempt_booked + 1


def test_chat_books_a_slot_after_prepaid_then_changes_it_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    token, tms = _chat(ndr_id)["token"], FakeTMS()
    monkeypatch.setattr(chat, "_llm_client", lambda: LLMClient(provider="off"))

    def say(text: str) -> str:
        reply = chat.post_customer_message(token, chat.MessageIn(text=text))
        process_once(client=tms)
        return reply.messages[-1].text

    say("I will pay online")
    say("yes")
    assert (_chat(ndr_id)["state"], tms.shipments[awb]["next_attempt"]) == ("resolved", None)
    for slot in ("morning", "evening"):
        say(f"day after tomorrow {slot}")  # a Sunday gets the Monday offer
        assert _chat(ndr_id)["state"] == "awaiting_confirm"
        say("yes")
        assert _chat(ndr_id)["state"] == "resolved"
        assert tms.shipments[awb]["next_attempt"]["slot"] == slot
    assert "support desk" in say("day after tomorrow morning")
    assert (_chat(ndr_id)["state"], _chat(ndr_id)["outcome"]) == ("desk", "change_requested")
    assert _statuses(ndr_id) == ["confirmed", "superseded", "confirmed"]
    assert len(tms.write_log) == 3


def test_a_slot_given_with_the_address_is_read_back_and_booked_on_its_own_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Sure:
        def check_pincode(self, pincode: str) -> dict[str, Any]:
            return {"pincode": pincode, "valid": True, "serviceable": True}

    monkeypatch.setattr(chat, "get_tms_client", Sure)
    monkeypatch.setattr(chat, "_llm_client", lambda: None)
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb) | {"reason_code": "ADDRESS_ISSUE"}])
    token = _chat(ndr_id)["token"]
    address = "Address wrong. Flat 5, Lake Road, near City Mall, 400034 and come tomorrow evening"
    monday = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    with freeze(monday):
        for text, statuses in ((address, []), ("yes", ["confirmed"])):
            chat.post_customer_message(token, chat.MessageIn(text=text))
            process_once(client=FakeTMS())
            assert _statuses(ndr_id) == statuses
        offers = [m["text"] for m in repo.list_messages(str(_chat(ndr_id)["id"]))]
        assert any("Tue 22 Dec (evening)" in t for t in offers)
        chat.post_customer_message(token, chat.MessageIn(text="yes"))
        process_once(client=FakeTMS())
    assert [p["action"]["type"] for p in past_actions(ndr_id)] == ["address_update", "reattempt"]


def test_a_sample_closed_in_the_tms_can_still_be_rung() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    conv_id = str(_chat(ndr_id)["id"])
    repo.start_conversation(conv_id, "Hello")
    until = now_ist() + timedelta(minutes=2)
    for is_sample in (False, True):
        with get_conn() as conn:
            conn.execute(
                "UPDATE ndr SET status = 'closed', is_sample = %s WHERE ndr_id = %s",
                (is_sample, ndr_id),
            )
        detail = get_conversation_detail_db(conv_id)
        assert detail is not None and detail["can_call"] is is_sample
        assert repo.start_call(conv_id, "asha", until) is is_sample


def test_the_first_reply_after_the_failure_is_the_one_that_counts() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    before = load_metrics()
    conv_id = str(_chat(ndr_id)["id"])
    repo.start_conversation(conv_id, "Hello")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO message (id, conversation_id, direction, author, text, created_at) "
            "VALUES (gen_random_uuid(), %s, 'in', 'customer', 'old', '2026-01-01')",
            (conv_id,),
        )
    assert load_metrics().replied == before.replied
    repo.add_message(conv_id, "in", "customer", "Hi")
    assert load_metrics().replied == before.replied + 1


def test_a_complaint_stays_with_the_desk_after_the_bot_books_until_someone_steps_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat, "_llm_client", lambda: LLMClient(provider="off"))
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    conv = _chat(ndr_id)
    conv_id = str(conv["id"])

    def say(text: str) -> int:
        return len(chat.post_customer_message(conv["token"], chat.MessageIn(text=text)).messages)

    def flagged() -> bool:
        rows = list_conversations_db(status="desk", q="", limit=200)
        return any(r["id"] == conv_id and r["wants_person"] for r in rows)

    before = load_metrics()
    assert say("I want to complain to your manager") == 1
    assert say("hello?") == 0
    assert say(f"{_open_days()[0]:%A} morning") == 1
    assert say("yes") == 1
    process_once(client=FakeTMS())
    assert _chat(ndr_id)["state"] == "resolved"
    assert flagged()
    after = load_metrics()
    assert after.rescued == before.rescued + 1
    assert after.desk_replied == before.desk_replied + 1

    api_takeover(conv_id, "asha")
    assert not flagged()
    assert load_metrics().desk_replied == before.desk_replied


def _open_days() -> list[datetime]:
    """Tomorrow to 3 days ahead, without the Sunday."""
    days = [now_ist() + timedelta(days=n) for n in (1, 2, 3)]
    return [d for d in days if d.weekday() != 6]


def test_the_desk_corrects_a_wrong_slot_from_its_receipt() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    conv = _chat(ndr_id)
    conv_id, tms = str(conv["id"]), FakeTMS()
    wrong, right = _open_days()[:2]

    ask = f"{wrong:%A} morning"
    for text in (ask, "yes"):
        chat.post_customer_message(conv["token"], chat.MessageIn(text=text))
    process_once(client=tms)
    detail = get_conversation_detail_db(conv_id)
    assert detail
    (receipt,) = detail["receipts"]
    assert (receipt.asked, receipt.confirmed_by) == ([ask], "yes")
    said_before = len(detail["messages"])

    def fix(day: datetime) -> None:
        action = {"type": "reattempt", "date": f"{day:%Y-%m-%d}", "slot": "evening"}
        api_desk_action(conv_id, DeskActionIn(action=action), "guest")

    with pytest.raises(HTTPException) as no_lock:
        fix(right)
    assert no_lock.value.status_code == 409
    api_takeover(conv_id, "guest")
    sunday = now_ist() + timedelta(days=(6 - now_ist().weekday()) % 7)
    with pytest.raises(HTTPException) as refused:
        fix(sunday)
    assert refused.value.status_code == 400
    fix(right)
    process_once(client=tms)

    assert tms.get_shipment(awb)["next_attempt"] == {
        "date": f"{right:%Y-%m-%d}",
        "slot": "evening",
    }
    detail = get_conversation_detail_db(conv_id)
    assert detail
    assert [i["status"] for i in detail["intents"]] == ["confirmed", "superseded"]
    new, old = detail["receipts"]
    assert new.confirmed_by == "Desk: guest"
    assert (old.status_label, old.confirmed_by) == ("Replaced", "yes")
    (told,) = detail["messages"][said_before:]
    assert told["text"].startswith("Correction from our desk")
    assert f"{wrong:%a} {wrong.day} {wrong:%b} (morning)" in told["text"]
    assert f"{right:%a} {right.day} {right:%b} (evening)" in told["text"]
    approved = [t["detail"] for t in detail["timeline"] if t["what"].startswith("Action approved")]
    assert [a.split(".")[0] for a in approved] == ["Customer", "Desk: guest"]

    # A return is final, also for the desk.
    api_desk_action(conv_id, DeskActionIn(action=RETURN), "guest")
    process_once(client=tms)
    with pytest.raises(HTTPException) as final:
        fix(wrong)
    assert final.value.status_code == 409


def test_a_revived_action_belongs_to_whoever_asked_last() -> None:
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    conv_id, ndr = str(_chat(ndr_id)["id"]), {"ndr_id": ndr_id, "awb": awb}
    tms = FakeTMS()
    tms.script_write_outcomes([500] * 6)
    enqueue(conv_id, ndr, BOOKING, created_by="asha")
    for _ in range(6):
        process_once(client=tms, clock=lambda: time.time() + 250)

    def queued_by() -> str | None:
        detail = get_conversation_detail_db(conv_id)
        assert detail
        (intent,) = detail["intents"]
        return intent["created_by"]

    assert queued_by() == "asha"
    enqueue(conv_id, ndr, BOOKING)
    assert queued_by() is None


def test_migration_007_can_run_twice() -> None:
    sql = (SQL_DIR / "007_receipts_and_calls.sql").read_text(encoding="utf-8")
    with get_conn() as conn:
        conn.execute(sql)
        rows = conn.execute(
            """
            SELECT column_name, is_nullable FROM information_schema.columns
            WHERE column_name IN ('created_by', 'auto_called_at')
            ORDER BY column_name
            """
        ).fetchall()
    assert [(r["column_name"], r["is_nullable"]) for r in rows] == [
        ("auto_called_at", "YES"),
        ("created_by", "YES"),
    ]


def _silent_chat(reminded_ago: timedelta = timedelta(hours=1), *, sample: bool = False) -> str:
    """A chat the desk got because nobody replied. Returns the NDR id."""
    ndr_id, awb = _ids()
    repo.upsert_ndr_batch([_event(ndr_id, awb)])
    repo.start_conversation(str(_chat(ndr_id)["id"]), "Hello")
    with get_conn() as conn:
        conn.execute("UPDATE ndr SET is_sample = %s WHERE ndr_id = %s", (sample, ndr_id))
        conn.execute(
            "UPDATE conversation SET state = 'desk', owner = 'desk', outcome = 'no_reply', "
            "reminded_at = %s WHERE ndr_id = %s",
            (NOON - reminded_ago, ndr_id),
        )
    return ndr_id


NOON = datetime(2026, 12, 23, 12, 0, tzinfo=IST)


def _is_called(ndr_id: str, now: datetime = NOON) -> bool:
    """Runs ticks until no call is left, so chats of other tests cannot fill the 50 of one tick."""
    before = _chat(ndr_id)["auto_called_at"]
    with freeze(now):
        while run_tick()["called"]:
            pass
    return bool(_chat(ndr_id)["auto_called_at"] != before)


def test_a_silent_customer_is_called_once_and_stays_with_the_desk() -> None:
    ndr_id = _silent_chat()
    assert not _is_called(ndr_id, NOON.replace(hour=8, minute=59))
    assert not _is_called(ndr_id, NOON.replace(hour=21))
    assert _is_called(ndr_id)
    row = _chat(ndr_id)
    assert (row["state"], row["outcome"], row["auto_called_at"]) == ("desk", "no_reply", NOON)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT event, actor FROM audit_log WHERE ref = %s", (str(row["id"]),)
        ).fetchall()
    assert [(r["event"], r["actor"]) for r in rows] == [("desk_call", "auto")]
    assert not _is_called(ndr_id, NOON + timedelta(hours=1))  # unanswered: no second call
    with freeze(NOON + timedelta(hours=1)):  # the desk still can
        assert repo.start_call(str(row["id"]), "asha", NOON + timedelta(hours=2))
    assert _chat(ndr_id)["auto_called_at"] == NOON


def test_two_ticks_at_the_same_time_ring_once() -> None:
    conv_id = str(_chat(_silent_chat())["id"])
    until = now_ist() + timedelta(minutes=2)
    with ThreadPoolExecutor(8) as pool:
        rung = pool.map(lambda _: repo.start_call(conv_id, "auto", until, automatic=True), range(8))
    assert sorted(rung) == [False] * 7 + [True]


@pytest.mark.parametrize(
    "blocked", ["old", "stop", "takeover", "booked", "sending", "customer_wrote", "closed"]
)
def test_no_automatic_call_for(blocked: str) -> None:
    ndr_id = _silent_chat(timedelta(hours=24 if blocked == "old" else 1))
    row = _chat(ndr_id)
    conv_id = str(row["id"])
    if blocked == "stop":
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO opt_out (phone_hash, created_at) "
                "SELECT phone_hash, now() FROM pii_vault WHERE ndr_id = %s",
                (ndr_id,),
            )
        assert not repo.start_call(conv_id, "asha", now_ist() + timedelta(minutes=2))
    elif blocked == "takeover":
        assert _set_lock_db(conv_id, "asha", "desk", "asha", NOON + timedelta(minutes=5))
    elif blocked in {"booked", "sending"}:
        with get_conn() as conn:
            awb = conn.execute("SELECT awb FROM ndr WHERE ndr_id = %s", (ndr_id,)).fetchone()
        assert awb is not None
        enqueue(conv_id, {"ndr_id": ndr_id, "awb": awb["awb"]}, BOOKING)
        if blocked == "booked":
            process_once(client=FakeTMS())
            with get_conn() as conn:
                conn.execute(
                    "UPDATE conversation SET state = 'desk', outcome = 'no_reply' WHERE id = %s",
                    (conv_id,),
                )
    elif blocked == "customer_wrote":
        repo.add_message(conv_id, "in", "customer", "Hi")
    elif blocked == "closed":
        with get_conn() as conn:
            conn.execute("UPDATE ndr SET status = 'closed' WHERE ndr_id = %s", (ndr_id,))
    assert not _is_called(ndr_id)


def test_a_new_attempt_or_a_demo_reset_allows_a_new_call() -> None:
    again = _silent_chat()
    assert _is_called(again)
    with get_conn() as conn:
        awb = conn.execute("SELECT awb FROM ndr WHERE ndr_id = %s", (again,)).fetchone()
        conn.execute(
            "UPDATE conversation SET state = 'resolved', outcome = 'booked' WHERE ndr_id = %s",
            (again,),
        )
    assert awb is not None
    repo.upsert_ndr_batch([_event(again, awb["awb"], attempt_no=2)])
    assert (_chat(again)["state"], _chat(again)["auto_called_at"]) == ("new", None)
    sample = _silent_chat(sample=True)
    assert _is_called(sample)
    repo.reset_sample_chats()
    assert (_chat(sample)["state"], _chat(sample)["auto_called_at"]) == ("new", None)


def test_a_visitor_can_call_a_silent_sample_and_its_automatic_call_is_kept() -> None:
    ndr_id = _silent_chat(sample=True)
    row = _chat(ndr_id)
    assert row["token"] in repo.list_unused_sample_tokens()
    other = "ta" if row["language"] != "ta" else "hi"
    assert row["token"] in repo.list_unused_sample_tokens(row["language"])
    assert row["token"] not in repo.list_unused_sample_tokens(other)
    assert repo.start_call(str(row["id"]), "visitor", now_ist() + timedelta(minutes=2))
    assert _chat(ndr_id)["auto_called_at"] is None
    repo.add_message(str(row["id"]), "in", "customer", "Hi")
    assert row["token"] not in repo.list_unused_sample_tokens()
