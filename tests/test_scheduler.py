from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.agent import scheduler
from app.agent.scheduler import CALLS_PER_TICK, run_tick
from app.clock import IST
from app.desk.metrics import compute_metrics_from_rows
from app.policy import brands
from app.policy.promises import PromiseViolation


class FakeSchedulerStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent_reminders: list[tuple[str, str]] = []
        self.handed_off: list[str] = []
        self.first: list[tuple[str, str]] = []
        self.called: list[str] = []

    def list_new(self, limit: int = 50) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["state"] == "new"][:limit]

    def send_first(self, conv: dict[str, Any], text: str) -> bool:
        conv["state"] = "awaiting_reply"
        self.first.append((conv["id"], text))
        return True

    def list_awaiting_reply(self, limit: int = 200) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["state"] == "awaiting_reply"][:limit]

    def send_reminder(self, conv: dict[str, Any], text: str, ts: datetime) -> None:
        if conv.get("reminded_at") is not None:
            return
        conv["reminded_at"] = ts
        self.sent_reminders.append((conv["id"], text))

    def handoff_to_desk(self, conv: dict[str, Any]) -> None:
        conv["state"] = "desk"
        conv["outcome"] = "no_reply"
        self.handed_off.append(conv["id"])

    def list_to_call(self, reminded_after: datetime) -> list[dict[str, Any]]:
        silent = [r for r in self.rows if (r["state"], r.get("outcome")) == ("desk", "no_reply")]
        return [
            r
            for r in silent
            if not r.get("auto_called_at")
            and r["reminded_at"]
            and r["reminded_at"] > reminded_after
        ]

    def ring(self, conv: dict[str, Any], ts: datetime) -> bool:
        conv["auto_called_at"] = ts
        self.called.append(conv["id"])
        return True

    def settle(self, conv: dict[str, Any], outcome: str) -> None:
        conv.update(state="resolved", outcome=outcome)


def test_scheduler_one_reminder_then_desk_skips_opt_out() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    rows = [
        {
            "id": "c-active",
            "ndr_id": "NDR1",
            "awb": "DLV10001",
            "awb_last4": "0001",
            "brand": "Wakefit",
            "item_name": "Kurta",
            "cod_amount": 399,
            "language": "en",
            "state": "awaiting_reply",
            "reminded_at": None,
            "is_opted_out": False,
            "created_at": t0,
            "last_message_at": t0,
        },
        {
            "id": "c-stopped",
            "ndr_id": "NDR2",
            "awb": "DLV10002",
            "awb_last4": "0002",
            "brand": "Wakefit",
            "item_name": "Shirt",
            "cod_amount": 499,
            "language": "en",
            "state": "awaiting_reply",
            "reminded_at": None,
            "is_opted_out": True,
            "created_at": t0,
            "last_message_at": t0,
        },
    ]
    store = FakeSchedulerStore(rows)

    # At +30 min: nothing happens
    s1 = run_tick(
        store=store,
        now=t0 + timedelta(minutes=30),
        reminder_after_min=60,
        handoff_after_min=120,
    )
    assert s1["reminded"] == 0
    assert s1["handed_off"] == 0
    assert s1["skipped_opt_out"] == 1

    # At +65 min: exactly one reminder to c-active, none to c-stopped
    s2 = run_tick(
        store=store,
        now=t0 + timedelta(minutes=65),
        reminder_after_min=60,
        handoff_after_min=120,
    )
    assert s2["reminded"] == 1
    assert [x[0] for x in store.sent_reminders] == ["c-active"]

    # At +80 min: NO second reminder!
    s3 = run_tick(
        store=store,
        now=t0 + timedelta(minutes=80),
        reminder_after_min=60,
        handoff_after_min=120,
    )
    assert s3["reminded"] == 0
    assert len(store.sent_reminders) == 1

    # At +125 min: handed off to desk, still nothing sent to c-stopped
    s4 = run_tick(
        store=store,
        now=t0 + timedelta(minutes=125),
        reminder_after_min=60,
        handoff_after_min=120,
    )
    assert (s4["handed_off"], s4["called"]) == (1, 1)  # one call at the hand-off, to the same chat
    assert store.called == ["c-active"]
    assert store.handed_off == ["c-active"]
    assert rows[0]["state"] == "desk"
    assert rows[1]["reminded_at"] is None


def test_scheduler_contacts_new_customer_once() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    row = {
        "id": "c-new",
        "ndr_id": "NDR3",
        "awb": "DLV10003",
        "brand": "Plum",
        "item_name": "Serum",
        "cod_amount": 599,
        "language": "en",
        "state": "new",
        "created_at": t0,
    }
    store = FakeSchedulerStore([row])
    assert run_tick(store=store, now=t0)["contacted"] == 1
    assert run_tick(store=store, now=t0)["contacted"] == 0
    ((_, text),) = store.first
    assert all(fact in text for fact in ("Plum", "Serum", "599", "0003"))


def test_product_name_with_a_promise_word_is_still_contacted() -> None:
    row = {"id": "c-disc", "awb": "DLV10004", "brand": "Plum", "item_name": "Discount Combo Pack"}
    store = FakeSchedulerStore([{**row, "language": "en", "state": "new"}])
    assert run_tick(store=store)["contacted"] == 1


def test_one_bad_row_does_not_stop_the_others(monkeypatch: Any) -> None:
    def render(_lang: str, _key: str, **facts: Any) -> str:
        if facts["brand"] == "Bad":
            raise PromiseViolation("refund")
        return "hello"

    monkeypatch.setattr(scheduler, "first_message", render)
    rows = [
        {"id": brand, "awb": "DLV1", "brand": brand, "language": "en", "state": "new"}
        for brand in ("Bad", "Good")
    ]
    store = FakeSchedulerStore(rows)
    assert run_tick(store=store)["contacted"] == 1
    assert [x[0] for x in store.first] == ["Good"]


def test_a_quiet_follow_up_keeps_the_result_and_gets_no_reminder() -> None:
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    row = {"id": "c1", "awb": "DLV1", "brand": "Plum", "language": "en", "outcome": "no_promise"}
    row |= {"state": "awaiting_reply", "last_message_at": t0, "confirmed_action": "address_update"}
    store = FakeSchedulerStore([row])
    run_tick(store=store, now=t0 + timedelta(minutes=70), reminder_after_min=60)
    assert (store.sent_reminders, row["state"]) == ([], "awaiting_reply")
    stats = run_tick(store=store, now=t0 + timedelta(minutes=125), handoff_after_min=120)
    assert (stats["settled"], stats["handed_off"], store.sent_reminders) == (1, 0, [])
    assert (row["state"], row["outcome"]) == ("resolved", "address_updated")
    m = compute_metrics_from_rows([row], outbound_messages=0, llm_calls_today=0)
    assert (m.resolved, m.fixed_no_slot) == (1, 1)


def _silent(chat_id: str, reminded_at: datetime, brand: str = "Plum") -> dict[str, Any]:
    row = {"id": chat_id, "brand": brand, "state": "desk", "outcome": "no_reply"}
    return row | {"reminded_at": reminded_at}


def test_a_chat_handed_over_at_night_is_called_once_in_the_morning() -> None:
    evening = datetime(2026, 12, 21, 20, 30, tzinfo=IST)
    store = FakeSchedulerStore([_silent("c1", evening)])
    for hours, called in ((0.45, 1), (0.5, 0), (3, 0), (12.45, 0), (12.5, 1), (12.6, 0)):
        store.rows[0]["auto_called_at"] = None if hours < 12.6 else evening
        assert run_tick(store=store, now=evening + timedelta(hours=hours))["called"] == called, (
            hours
        )


def test_the_old_backlog_and_a_brand_with_calls_off_are_not_called(monkeypatch: Any) -> None:
    now = datetime(2026, 12, 25, 11, 0, tzinfo=IST)
    monkeypatch.setitem(brands.BRANDS, "Quiet", brands.BrandConfig(auto_call=False))
    # More silent chats of the quiet brand than one tick may ring must not hold up the others.
    quiet = [_silent(f"q{i}", now - timedelta(hours=2), "Quiet") for i in range(CALLS_PER_TICK)]
    old = _silent("old", now - timedelta(hours=24))
    store = FakeSchedulerStore([*quiet, old, _silent("new", now - timedelta(hours=1))])
    assert run_tick(store=store, now=now)["called"] == 1
    assert store.called == ["new"]


def test_one_tick_rings_at_most_fifty_customers() -> None:
    now = datetime(2026, 12, 25, 11, 0, tzinfo=IST)
    store = FakeSchedulerStore([_silent(f"c{i}", now - timedelta(hours=1)) for i in range(60)])
    assert [run_tick(store=store, now=now)["called"] for _ in range(3)] == [50, 10, 0]
