from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent.replies import load_messages
from app.clock import IST, freeze
from app.desk import routes as desk_routes
from app.desk.auth import auth_limiter
from app.desk.metrics import compute_metrics_from_rows
from app.desk.receipt import build_receipt
from app.outbox.queue import ActionConflict
from app.tms.fake import FakeTMS


def _setup_desk_env(monkeypatch: Any) -> dict[str, Any]:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("DESK_USER", "desk")
    monkeypatch.setenv("DESK_PASSWORD", "desk-pass-123456")

    from app.config import get_settings

    get_settings.cache_clear()
    auth_limiter.reset_all()

    state: dict[str, Any] = {
        "conv": {
            "id": "conv-d1",
            "ndr_id": "NDRD1",
            "awb": "DLVD1001",
            "awb_last4": "1001",
            "brand": "Plum",
            "item_name": "Kurta",
            "cod_amount": 749,
            "payment_mode": "COD",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "attempt_no": 2,
            "city": "Pune",
            "pincode": "411001",
            "language": "en",
            "state": "awaiting_reply",
            "owner": "bot",
            "outcome": None,
            "lock_by": None,
            "lock_until": None,
            "address_changes": 0,
            "is_sample": True,
            "messages": [],
            "intents": [],
        },
        "enqueued": [],
        "audits": [],
    }

    monkeypatch.setattr(
        desk_routes,
        "get_conversation_detail_db",
        lambda cid: dict(state["conv"]) if cid == "conv-d1" else None,
    )

    def fake_set_lock(
        cid: str, user: str, owner: str, lock_by: str | None, lock_until: Any
    ) -> bool:
        state["conv"]["owner"] = owner
        state["conv"]["lock_by"] = lock_by
        state["conv"]["lock_until"] = lock_until
        return True

    monkeypatch.setattr(desk_routes, "_set_lock_db", fake_set_lock)
    monkeypatch.setattr(
        desk_routes,
        "enqueue",
        lambda cid, ndr, act, *, created_by: (
            state["enqueued"].append((cid, act)),
            {"intent_id": "intent-desk-1", "status": "approved"},
        )[1],
    )
    monkeypatch.setattr(
        desk_routes.audit,
        "append",
        lambda evt, ref, data=None, actor="system": state["audits"].append((evt, actor)),
    )
    return state


def test_wrong_passwords_lock_out_only_that_visitor(monkeypatch: Any) -> None:
    _setup_desk_env(monkeypatch)
    from app.main import app

    monkeypatch.setattr(desk_routes, "list_conversations_db", lambda **_kw: [])

    def status(password: str, ip: str) -> int:
        return client.get(
            "/desk/api/conversations", auth=("desk", password), headers={"CF-Connecting-IP": ip}
        ).status_code

    with TestClient(app) as client:
        assert [status("wrong", "203.0.113.1") for _ in range(10)] == [401] * 10
        assert status("desk-pass-123456", "203.0.113.1") == 429
        assert status("desk-pass-123456", "203.0.113.2") == 200


def test_desk_auth_lock_sunday_and_promise_guards(monkeypatch: Any) -> None:
    now = datetime(2026, 12, 26, 11, 0, tzinfo=IST)  # Saturday
    state = _setup_desk_env(monkeypatch)
    from app.main import app

    with freeze(now), TestClient(app) as client:
        # Unauthenticated -> 401
        assert client.get("/desk/api/conversations").status_code == 401

        # Take over succeeds
        r_lock = client.post(
            "/desk/api/conversations/conv-d1/takeover", auth=("desk", "desk-pass-123456")
        )
        assert r_lock.status_code == 200
        assert state["conv"]["owner"] == "desk"

        # Another user holding the lock -> 409
        state["conv"]["lock_by"] = "other-agent"
        state["conv"]["lock_until"] = now + timedelta(minutes=10)
        r_conflict = client.post(
            "/desk/api/conversations/conv-d1/takeover", auth=("desk", "desk-pass-123456")
        )
        assert r_conflict.status_code == 409

        # Restore lock to `desk`
        state["conv"]["lock_by"] = "desk"
        state["conv"]["lock_until"] = now + timedelta(minutes=15)

        # Desk CANNOT send a promise phrase -> 400
        r_prom = client.post(
            "/desk/api/conversations/conv-d1/messages",
            json={"text": "We will give you 10% off discount!"},
            auth=("desk", "desk-pass-123456"),
        )
        assert r_prom.status_code == 400

        # Desk CANNOT book a Sunday (Saturday + 1 day = Sunday 2026-12-27) -> 400
        r_sun = client.post(
            "/desk/api/conversations/conv-d1/actions",
            json={"action": {"type": "reattempt", "date": "2026-12-27", "slot": "morning"}},
            auth=("desk", "desk-pass-123456"),
        )
        assert r_sun.status_code == 400
        assert "Sunday" in r_sun.json()["detail"]
        assert state["enqueued"] == []

        # Valid desk action (Monday 2026-12-28) -> enqueued via outbox
        r_ok = client.post(
            "/desk/api/conversations/conv-d1/actions",
            json={"action": {"type": "reattempt", "date": "2026-12-28", "slot": "morning"}},
            auth=("desk", "desk-pass-123456"),
        )
        assert r_ok.status_code == 200
        assert len(state["enqueued"]) == 1
        assert state["enqueued"][0][1]["date"] == "2026-12-28"


def test_cutoff_strip_states() -> None:
    now = datetime(2026, 12, 22, 8, 15, tzinfo=IST)  # 45 min before 09:00 IST
    risk = desk_routes.compute_cutoff_strip("awaiting_reply", 1, None, now=now)
    assert risk["tone"] == "risk"
    assert risk["label"] == "At risk"
    assert risk["time_label"] == "0 h 45 m"

    rescued = desk_routes.compute_cutoff_strip("resolved", 1, "reattempt_scheduled", now=now)
    assert rescued["tone"] == "rescued"
    assert rescued["width_pct"] == 100.0
    assert rescued["label"] == "Rescued"
    assert rescued["time_label"] == "Booked"

    # No day is booked yet after these two.
    for outcome in ("address_updated", "prepaid_requested"):
        fixed = desk_routes.compute_cutoff_strip("resolved", 1, outcome, now=now)
        assert (fixed["label"], fixed["time_label"]) == ("Rescued", "Updated")

    closed = desk_routes.compute_cutoff_strip("closed", 2, "close_politely", now=now)
    assert (closed["tone"], closed["label"], closed["time_label"]) == ("muted", "Closed", "Ended")

    stopped = desk_routes.compute_cutoff_strip("opted_out", 1, "opted_out", now=now)
    assert stopped["tone"] == "muted"
    assert stopped["label"] == "Opted out"


def test_a_malformed_chat_id_is_not_found() -> None:
    assert desk_routes.get_conversation_detail_db("x") is None


def test_desk_can_update_address_after_handoff(monkeypatch: Any) -> None:
    state = _setup_desk_env(monkeypatch)
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    # A second, cross-region change: exactly what the bot hands to the desk.
    state["conv"].update(
        state="desk",
        address_changes=1,
        lock_by="desk",
        lock_until=now + timedelta(minutes=10),
    )
    monkeypatch.setattr(desk_routes, "get_tms_client", FakeTMS)
    from app.main import app

    def send(pincode: str) -> Any:
        action = {"type": "address_update", "line1": "Flat 9, MG Road", "pincode": pincode}
        return client.post(
            "/desk/api/conversations/conv-d1/actions",
            json={"action": action},
            auth=("desk", "desk-pass-123456"),
        )

    with freeze(now), TestClient(app) as client:
        assert send("4110").status_code == 400
        assert state["enqueued"] == []
        assert send("110001").status_code == 200
        ((_, action),) = state["enqueued"]
        assert (action["pincode"], action["city"]) == ("110001", "Delhi")

        class Down:
            def check_pincode(self, _pincode: str) -> None:
                raise RuntimeError("down")

        monkeypatch.setattr(desk_routes, "get_tms_client", Down)
        assert send("110001").status_code == 503
        assert len(state["enqueued"]) == 1


def test_conflicting_desk_action_is_refused_with_a_reason(monkeypatch: Any) -> None:
    state = _setup_desk_env(monkeypatch)
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    state["conv"].update(lock_by="desk", lock_until=now + timedelta(minutes=10))

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise ActionConflict("return_is_final")

    monkeypatch.setattr(desk_routes, "enqueue", refuse)
    from app.main import app

    with freeze(now), TestClient(app) as client:
        r = client.post(
            "/desk/api/conversations/conv-d1/actions",
            json={"action": {"type": "prepaid"}},
            auth=("desk", "desk-pass-123456"),
        )
    assert r.status_code == 409
    assert "already being returned" in r.json()["detail"]


def test_two_agents_cannot_hold_the_same_chat(monkeypatch: Any) -> None:
    monkeypatch.setenv("DESK_USERS", '{"asha": "asha-pass", "ravi": "ravi-pass", "empty": ""}')
    state = _setup_desk_env(monkeypatch)
    from app.main import app

    def takeover(user: str, password: str) -> int:
        url = "/desk/api/conversations/conv-d1/takeover"
        return client.post(url, auth=(user, password)).status_code

    with TestClient(app) as client:
        assert takeover("asha", "asha-pass") == 200
        assert takeover("ravi", "ravi-pass") == 409
        assert takeover("desk", "desk-pass-123456") == 409
        assert takeover("asha", "ravi-pass") == 401
        assert takeover("empty", "") == 401
        assert takeover("nobody", "") == 401
    assert state["conv"]["lock_by"] == "asha"
    assert state["audits"] == [("desk_takeover", "asha")]


def test_desk_pages_searches_and_shows_every_tile(monkeypatch: Any) -> None:
    state = _setup_desk_env(monkeypatch)
    monkeypatch.setenv("JUDGE_PASSWORD", "judge-pass-1")
    from app.config import get_settings
    from app.main import app

    get_settings.cache_clear()
    calls: list[dict[str, Any]] = []
    row = state["conv"]
    row["cutoff"] = {"tone": "risk", "width_pct": 50, "label": "At risk", "time_label": "1 h 0 m"}
    monkeypatch.setattr(
        desk_routes, "list_conversations_db", lambda **kw: calls.append(kw) or [row] * kw["limit"]
    )
    monkeypatch.setattr(
        desk_routes,
        "load_metrics",
        lambda: compute_metrics_from_rows([], outbound_messages=0, llm_calls_today=0),
    )
    with TestClient(app) as client:
        assert "judge-pass-1" in client.get("/").text
        page = client.get(
            "/desk?status=desk&page=2&q=%201001%20&brand=Plum&reason=",
            auth=("judge", "judge-pass-1"),
        )
    assert page.status_code == 200
    assert calls == [{"status": "desk", "limit": 51, "offset": 50, "q": "1001", "brand": "Plum"}]
    assert page.text.count("conv-row-head") == 50
    assert "status=desk&amp;q=1001&amp;brand=Plum&amp;page=1" in page.text
    assert "status=desk&amp;q=1001&amp;brand=Plum&amp;page=3" in page.text
    for label in ("Contacted", "Rescued %", "Re-attempts", "Returned", "Median to resolve"):
        assert label in page.text


def test_judge_login_is_off_without_a_password(monkeypatch: Any) -> None:
    _setup_desk_env(monkeypatch)
    monkeypatch.setenv("JUDGE_PASSWORD", "")
    from app.config import get_settings
    from app.main import app

    get_settings.cache_clear()
    with TestClient(app) as client:
        assert "Desk login for judges" not in client.get("/").text
        assert client.get("/desk", auth=("judge", "")).status_code == 401


def test_a_lapsed_lock_offers_takeover_again(monkeypatch: Any) -> None:
    state = _setup_desk_env(monkeypatch)
    from app.main import app

    now = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
    state["conv"].update(owner="desk", lock_by="desk", cutoff={"tone": "risk", "width_pct": 50})
    url = "/desk/partials/conversation/conv-d1"
    with freeze(now), TestClient(app) as client:
        for minutes, shown, hidden in (
            (5, "Release to bot", ">Take over<"),
            (-1, ">Take over<", "Release to bot"),
        ):
            state["conv"]["lock_until"] = now + timedelta(minutes=minutes)
            page = client.get(url, auth=("desk", "desk-pass-123456")).text
            assert shown in page
            assert hidden not in page
            # Replies and write actions are offered only to whoever holds the lock.
            assert ("<fieldset disabled>" in page) is (minutes < 0)
        state["conv"].update(lock_by="someone else", lock_until=now + timedelta(minutes=5))
        assert "<fieldset disabled>" in client.get(url, auth=("desk", "desk-pass-123456")).text


def test_timeline_merges_messages_actions_and_desk_events_in_order() -> None:
    t0 = datetime(2026, 12, 23, 10, 0, tzinfo=IST)

    def at(minutes: int) -> datetime:
        return t0 + timedelta(minutes=minutes)

    conv = {
        "attempted_at": t0,
        "attempt_no": 2,
        "reason_code": "ADDRESS_ISSUE",
        "messages": [
            {"created_at": at(1), "author": "bot", "text": "Hi"},
            {"created_at": at(9), "author": "desk", "text": "Hello"},
        ],
    }
    base = {
        "intent_id": "i",
        "attempts": 1,
        "last_error": None,
        "sent_at": None,
        "confirmed_at": None,
    }
    intents = [
        {
            **base,
            "action": {"type": "rto", "reason": "not_ordered"},
            "status": "failed",
            "created_at": at(5),
        }
        | {"sent_at": at(6), "last_error": "http_500"},
        {**base, "action": {"type": "prepaid"}, "status": "confirmed", "created_at": at(2)}
        | {"confirmed_at": at(3)},
    ]
    events = [{"ts": at(8), "actor": "asha", "event": "desk_takeover"}]
    intents[0]["created_by"] = "ravi"
    rows = desk_routes.build_timeline(conv, intents, events)
    assert [t["detail"] for t in rows if t["what"].startswith("Action approved")] == [
        "Asked by: not found in the chat. Pay online instead of cash",
        "Desk: ravi. Return, not ordered by you",
    ]
    assert [t["what"] for t in rows] == [
        "Delivery attempt 2 failed",
        "Bot message",
        "Action approved: prepaid",
        "TMS confirmed: prepaid",
        "Action approved: rto",
        "Action failed: rto",
        "Desk took over",
        "Desk message",
    ]


def test_a_test_chat_cannot_be_acted_on_with_our_key(monkeypatch: Any) -> None:
    state = _setup_desk_env(monkeypatch)
    cutoff = desk_routes.compute_cutoff_strip("desk", 1)
    state["conv"] |= {"is_test": True, "is_sample": False, "cutoff": cutoff}
    from app.main import app

    url = "/desk/api/conversations/conv-d1"
    auth = ("desk", "desk-pass-123456")
    with TestClient(app) as client:
        assert client.post(f"{url}/takeover", auth=auth).status_code == 200
        response = client.post(f"{url}/actions", auth=auth, json={"action": {"type": "prepaid"}})
        page = client.get("/desk/partials/conversation/conv-d1", auth=auth).text
    assert response.status_code == 409
    assert state["enqueued"] == []
    assert "Test chat" in page and "Mark RTO" not in page


@pytest.mark.parametrize(("login", "status"), [("1", 401), ("0", 200)])
def test_the_desk_login_can_be_switched_off(monkeypatch: Any, login: str, status: int) -> None:
    state = _setup_desk_env(monkeypatch)
    monkeypatch.setenv("DESK_LOGIN", login)
    monkeypatch.setenv("JUDGE_PASSWORD", "judge-pass-1")
    from app.config import get_settings
    from app.main import app

    get_settings.cache_clear()
    with TestClient(app) as client:
        url = "/desk/api/conversations/conv-d1"
        assert client.get(url).status_code == status
        assert client.post(f"{url}/takeover").status_code == status
        assert ("judge-pass-1" in client.get("/").text) is (login == "1")
    assert state["conv"]["lock_by"] == ("guest" if login == "0" else None)


SLOT = {"type": "reattempt", "date": "2026-12-26", "slot": "morning"}


def test_the_tms_check_compares_and_leaks_nothing(monkeypatch: Any) -> None:
    state = _setup_desk_env(monkeypatch)
    state["conv"]["intents"] = [
        {"action": SLOT, "status": "confirmed"},
        {"action": {"type": "prepaid"}, "status": "failed"},
    ]
    tms = FakeTMS()
    monkeypatch.setattr(desk_routes, "get_tms_client", lambda: tms)
    from app.main import app

    def check() -> Any:
        url = "/desk/api/conversations/conv-d1/tms"
        return client.get(url, auth=("desk", "desk-pass-123456"))

    now = datetime(2026, 12, 24, 11, 0, tzinfo=IST)
    with freeze(now), TestClient(app) as client:
        assert client.get("/desk/api/conversations/conv-d1/tms").status_code == 401
        assert tms.read_log == []
        assert check().json() == {
            "status": "NDR",
            "next_attempt": None,
            "payment_mode": "COD",
            "matches": False,
            "checked_at": now.isoformat(),
        }
        tms.reattempt("DLVD1001", "2026-12-26", "morning", idempotency_key="k1")
        found = check()
        assert found.json()["matches"] is True
        assert found.json()["next_attempt"] == {"date": "2026-12-26", "slot": "morning"}
        assert "101 Main Rd" not in found.text and "400013" not in found.text
        tms.reattempt("DLVD1001", "2026-12-26", "evening", idempotency_key="k2")
        assert check().json()["matches"] is False

        class Down:
            def get_shipment(self, _awb: str) -> None:
                raise httpx.ReadTimeout("down")

        monkeypatch.setattr(desk_routes, "get_tms_client", Down)
        assert check().status_code == 503
        state["conv"]["is_test"] = True
        assert check().status_code == 409


@pytest.mark.parametrize(
    ("later", "matches"),
    [({"type": "prepaid"}, True), ({"type": "rto", "reason": "not_wanted"}, True)],
)
def test_a_later_action_does_not_make_the_slot_look_wrong(
    later: dict[str, Any], matches: bool
) -> None:
    shipment = {
        "status": "RTO_INITIATED" if later["type"] == "rto" else "REATTEMPT_SCHEDULED",
        "payment_mode": "PREPAID_PENDING",
        "next_attempt": None
        if later["type"] == "rto"
        else {"date": "2026-12-26", "slot": "morning"},
    }
    assert desk_routes._tms_shows(shipment, [SLOT, later]) is matches


def test_the_receipt_panel_escapes_and_needs_the_lock_to_fix(monkeypatch: Any) -> None:
    state = _setup_desk_env(monkeypatch)
    now = datetime(2026, 12, 24, 11, 0, tzinfo=IST)
    evil = "<script>alert(1)</script>"
    messages = [
        {"author": "customer", "text": f"Saturday morning {evil}", "created_at": now},
        {
            "author": "bot",
            "text": load_messages("en")["confirm_reattempt"].format(
                brand="Plum", item="Kurta", awb_last4="1001", date="Sat 26 Dec", slot="morning"
            ),
            "created_at": now + timedelta(seconds=1),
        },
        {"author": "customer", "text": f"yes {evil}", "created_at": now + timedelta(seconds=2)},
    ]
    intent = {
        "intent_id": "abcdef12-0000",
        "action": SLOT,
        "status": "confirmed",
        "attempts": 1,
        "last_error": None,
        "created_at": now + timedelta(seconds=3),
        "sent_at": now + timedelta(seconds=4),
        "confirmed_at": now + timedelta(seconds=4),
        "created_by": None,
    }
    conv = state["conv"]
    conv |= {"messages": messages, "intents": [intent]}
    conv["cutoff"] = desk_routes.compute_cutoff_strip("resolved", 1, "reattempt_scheduled")
    conv["receipts"] = [build_receipt(conv, intent)]
    from app.main import app

    url = "/desk/partials/conversation/conv-d1"
    with freeze(now), TestClient(app) as client:
        page = client.get(url, auth=("desk", "desk-pass-123456")).text
        assert "24 Dec + 2 days = Sat 26 Dec, morning" in page
        assert evil not in page and page.count("&lt;script&gt;") == 4  # thread and receipt
        assert "Take over this chat to fix it." in page
        conv.update(lock_by="desk", lock_until=now + timedelta(minutes=5))
        page = client.get(url, auth=("desk", "desk-pass-123456")).text
        assert "deskFix('2026-12-26', 'morning')" in page
        assert "Take over this chat to fix it." not in page
