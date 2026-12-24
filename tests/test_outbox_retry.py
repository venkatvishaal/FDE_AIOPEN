from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx
import pytest
import respx

from app.clock import IST, freeze
from app.outbox.queue import build_signed_intent
from app.outbox.writer import (
    MAX_ATTEMPTS,
    RETRY_BACKOFF_SECONDS,
    _already_applied,
    process_once,
)
from app.tms.bucket import TokenBucket
from app.tms.client import TMSClient
from app.tms.fake import FakeTMS

TEST_KEY = "test-signing-key-0123456789abcdef"


class InMemoryOutboxStore:
    def __init__(self) -> None:
        self.intents: dict[str, dict[str, Any]] = {}
        self.next_due: dict[str, float] = {}
        self.conv_states: dict[str, str] = {}
        self.audit_events: list[tuple[str, str]] = []

    def add(self, intent: dict[str, Any]) -> None:
        iid = intent["intent_id"]
        self.intents[iid] = dict(intent)
        self.conv_states[intent["conversation_id"]] = "awaiting_confirm"

    def fetch_due(self, now_ts: float, limit: int = 20) -> list[dict[str, Any]]:
        rows = [
            dict(item)
            for iid, item in self.intents.items()
            if item["status"] in {"approved", "queued"} and self.next_due.get(iid, 0.0) <= now_ts
        ]
        return rows[:limit]

    def mark_rejected(self, intent: dict[str, Any], reason: str) -> None:
        row = self.intents[intent["intent_id"]]
        row["status"] = "rejected"
        row["last_error"] = reason
        self.audit_events.append(("intent_rejected", intent["intent_id"]))

    def mark_retry(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        last_status: int | None,
        last_error: str,
        next_due_ts: float,
    ) -> None:
        iid = intent["intent_id"]
        row = self.intents[iid]
        row["status"] = "queued"
        row["attempts"] = attempts
        row["last_status"] = last_status
        row["last_error"] = last_error
        self.next_due[iid] = next_due_ts

    def mark_failed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        last_status: int | None,
        last_error: str,
    ) -> None:
        iid = intent["intent_id"]
        row = self.intents[iid]
        row["status"] = "failed"
        row["attempts"] = attempts
        row["last_status"] = last_status
        row["last_error"] = last_error
        self.conv_states[intent["conversation_id"]] = "desk"
        self.audit_events.append(("intent_failed", iid))

    def mark_confirmed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        http_status: int,
    ) -> None:
        iid = intent["intent_id"]
        row = self.intents[iid]
        row["status"] = "confirmed"
        row["attempts"] = attempts
        row["last_status"] = http_status
        row["last_error"] = None
        self.conv_states[intent["conversation_id"]] = "resolved"
        self.audit_events.append(("intent_confirmed", iid))


def test_fake_tms_idempotency() -> None:
    fake = FakeTMS()
    fake.seed_shipment("DLV1")
    s1, b1 = fake.reattempt("DLV1", "2026-12-23", "morning", idempotency_key="same-key")
    s2, b2 = fake.reattempt("DLV1", "2026-12-23", "morning", idempotency_key="same-key")
    assert s1 == s2 == 200
    assert b1 == b2
    timeline = fake.get_shipment("DLV1")["timeline"]
    bookings = [e for e in timeline if e["event"] == "REATTEMPT_SCHEDULED"]
    assert len(bookings) == 1


def test_tms_client_read_retries_and_429_and_write_no_retry() -> None:
    now = [1000.0]
    sleeps: list[float] = []
    bucket = TokenBucket(
        rate_per_min=28,
        clock=lambda: now[0],
        sync_sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)),
    )
    client = TMSClient(
        base_url="https://tms.test",
        api_key="dummy",
        bucket=bucket,
        sleep_fn=lambda s: sleeps.append(s),
        jitter_fn=lambda: 0.0,
    )

    with respx.mock(assert_all_called=True) as mock:
        # Read retries 500 twice then succeeds
        get_route = mock.get("https://tms.test/v1/shipments/DLV1").mock(
            side_effect=[
                httpx.Response(500),
                httpx.Response(500),
                httpx.Response(200, json={"awb": "DLV1", "status": "NDR"}),
            ]
        )
        assert client.get_shipment("DLV1")["awb"] == "DLV1"
        assert get_route.call_count == 3

        # Write does NOT retry on 500 inside TMSClient
        post_route = mock.post("https://tms.test/v1/shipments/DLV1/reattempt").mock(
            return_value=httpx.Response(500)
        )
        with pytest.raises(httpx.HTTPStatusError):
            client.reattempt("DLV1", "2026-12-23", "morning", idempotency_key="k1")
        assert post_route.call_count == 1

        # 429 shrinks bucket to 20/min
        pin_route = mock.get("https://tms.test/v1/pincodes/400013").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "12"})
        )
        with pytest.raises(httpx.HTTPStatusError):
            client.check_pincode("400013")
        assert pin_route.call_count == 1
        assert bucket.current_rate_per_min() == 20.0


def test_t3_outbox_retry_500_then_timeout_then_200() -> None:
    now_dt = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    sim_now = [now_dt.timestamp()]

    with freeze(now_dt):
        fake = FakeTMS()
        fake.seed_shipment("DLVTEST3")
        fake.script_write_outcomes([500, "timeout", 200])

        store = InMemoryOutboxStore()
        intent = build_signed_intent(
            "conv-t3",
            {"ndr_id": "NDRT3", "awb": "DLVTEST3"},
            {"type": "reattempt", "date": "2026-12-23", "slot": "morning"},
            key=TEST_KEY,
        )
        store.add(intent)

        # Attempt 1: 500 -> queued for retry after 15 s
        r1 = process_once(store=store, client=fake, clock=lambda: sim_now[0], signing_key=TEST_KEY)
        assert r1["retried"] == 1
        assert store.intents[intent["intent_id"]]["attempts"] == 1

        # Too early: nothing sent
        r_early = process_once(
            store=store, client=fake, clock=lambda: sim_now[0], signing_key=TEST_KEY
        )
        assert r_early == {"confirmed": 0, "retried": 0, "failed": 0, "rejected": 0}

        # Attempt 2: timeout -> queued for retry after 30 s
        sim_now[0] += RETRY_BACKOFF_SECONDS[0]
        r2 = process_once(store=store, client=fake, clock=lambda: sim_now[0], signing_key=TEST_KEY)
        assert r2["retried"] == 1
        assert store.intents[intent["intent_id"]]["attempts"] == 2
        assert not any("GET /v1/shipments/DLVTEST3" in x for x in fake.read_log)

        # Attempt 3: after timeout, MUST read GET /v1/shipments/DLVTEST3 first, then 200!
        sim_now[0] += RETRY_BACKOFF_SECONDS[1]
        r3 = process_once(store=store, client=fake, clock=lambda: sim_now[0], signing_key=TEST_KEY)
        assert r3["confirmed"] == 1
        assert any("GET /v1/shipments/DLVTEST3" in x for x in fake.read_log)

        row = store.intents[intent["intent_id"]]
        assert row["status"] == "confirmed"
        assert row["attempts"] == 3
        assert store.conv_states["conv-t3"] == "resolved"

        # All 3 POSTs used the exact same Idempotency-Key
        assert len(fake.write_log) == 3
        assert {w["idempotency_key"] for w in fake.write_log} == {intent["intent_id"]}

        # Exactly one booking in timeline
        timeline = fake.get_shipment("DLVTEST3")["timeline"]
        bookings = [e for e in timeline if e["event"] == "REATTEMPT_SCHEDULED"]
        assert len(bookings) == 1


def test_outbox_exhaustion_moves_to_desk_and_rejects_unsigned() -> None:
    now_dt = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    sim_now = [now_dt.timestamp()]

    with freeze(now_dt):
        fake = FakeTMS()
        fake.seed_shipment("DLVFAIL")
        fake.script_write_outcomes([500] * MAX_ATTEMPTS)

        store = InMemoryOutboxStore()
        intent = build_signed_intent(
            "conv-fail",
            {"ndr_id": "NDRFAIL", "awb": "DLVFAIL"},
            {"type": "reattempt", "date": "2026-12-23", "slot": "morning"},
            key=TEST_KEY,
        )
        store.add(intent)

        for i in range(MAX_ATTEMPTS):
            process_once(store=store, client=fake, clock=lambda: sim_now[0], signing_key=TEST_KEY)
            if i < MAX_ATTEMPTS - 1:
                sim_now[0] += RETRY_BACKOFF_SECONDS[i]

        assert store.intents[intent["intent_id"]]["status"] == "failed"
        assert store.intents[intent["intent_id"]]["attempts"] == MAX_ATTEMPTS
        assert store.conv_states["conv-fail"] == "desk"

        # Unsigned intent MUST be rejected without calling TMS
        unsigned = build_signed_intent(
            "conv-bad",
            {"ndr_id": "NDRBAD", "awb": "DLVBAD"},
            {"type": "reattempt", "date": "2026-12-23", "slot": "morning"},
            key=TEST_KEY,
        )
        unsigned["sig"] = "forged"
        store.add(unsigned)
        writes_before = len(fake.write_log)
        res = process_once(store=store, client=fake, clock=lambda: sim_now[0], signing_key=TEST_KEY)
        assert res["rejected"] == 1
        assert store.intents[unsigned["intent_id"]]["status"] == "rejected"
        assert len(fake.write_log) == writes_before


@pytest.mark.parametrize("error", [httpx.ConnectError("dns"), ValueError("bad json")])
def test_one_broken_send_does_not_stop_the_queue(error: Exception) -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    store = InMemoryOutboxStore()
    action = {"type": "reattempt", "date": "2026-12-22", "slot": "morning"}

    class Flaky(FakeTMS):
        def reattempt(self, awb: str, *args: Any, **kwargs: Any) -> Any:
            if awb == "AWB1":
                raise error
            return super().reattempt(awb, *args, **kwargs)

    with freeze(now):
        intents = [
            build_signed_intent(
                f"c{i}", {"ndr_id": f"N{i}", "awb": f"AWB{i}"}, action, key=TEST_KEY
            )
            for i in (1, 2)
        ]
        for intent in intents:
            store.add(intent)
        stats = process_once(store=store, client=Flaky(), signing_key=TEST_KEY)
    assert (stats["retried"], stats["confirmed"]) == (1, 1)
    assert store.intents[intents[0]["intent_id"]]["attempts"] == 1


def test_lost_reply_is_confirmed_from_the_shipment_without_a_second_write() -> None:
    class LostReplyTMS(FakeTMS):
        """The write lands, but the answer never arrives."""

        def reattempt(self, *args: Any, **kwargs: Any) -> Any:
            super().reattempt(*args, **kwargs)
            raise httpx.ReadTimeout("lost", request=httpx.Request("POST", "https://fake.tms"))

    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    store, tms = InMemoryOutboxStore(), LostReplyTMS()
    with freeze(now):
        store.add(
            build_signed_intent(
                "conv-1",
                {"ndr_id": "NDR1", "awb": "DLV1"},
                {"type": "reattempt", "date": "2026-12-23", "slot": "morning"},
                key=TEST_KEY,
            )
        )
        ts = now.timestamp()
        process_once(store=store, client=tms, signing_key=TEST_KEY, clock=lambda: ts)
        stats = process_once(store=store, client=tms, signing_key=TEST_KEY, clock=lambda: ts + 60)
    assert stats["confirmed"] == 1
    assert len(tms.write_log) == 1
    assert store.conv_states["conv-1"] == "resolved"


@pytest.mark.parametrize(
    ("action", "shipment", "applied"),
    [
        (
            {"type": "reattempt", "date": "2026-12-23", "slot": "morning"},
            {
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": "2026-12-23", "slot": "evening"},
            },
            False,
        ),
        ({"type": "reattempt", "date": "2026-12-23", "slot": "morning"}, {"status": "NDR"}, False),
        (
            {"type": "address_update", "line1": "1 A St", "landmark": None, "pincode": "400013"},
            {"address": {"line1": "1 A St", "landmark": "", "pincode": "400013"}},
            True,
        ),
        ({"type": "prepaid"}, {"payment_mode": "COD"}, False),
        ({"type": "prepaid"}, {"payment_mode": "PREPAID"}, True),
        ({"type": "prepaid"}, {"payment_mode": "PREPAID_PENDING"}, True),
        ({"type": "rto", "reason": "not_wanted"}, {"status": "RTO_INITIATED"}, True),
        ({"type": "opt_out"}, {"opted_out": False}, False),
        ({"type": "opt_out"}, {"opted_out": True}, True),
    ],
)
def test_shipment_must_match_the_action(
    action: dict[str, Any], shipment: dict[str, Any], applied: bool
) -> None:
    assert _already_applied(shipment, action) is applied


def test_lost_reply_to_a_prepaid_switch_ends_confirmed_with_one_write() -> None:
    class LostReplyTMS(FakeTMS):
        def switch_prepaid(self, *args: Any, **kwargs: Any) -> Any:
            super().switch_prepaid(*args, **kwargs)
            raise httpx.ReadTimeout("lost", request=httpx.Request("POST", "https://fake.tms"))

    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    store, tms = InMemoryOutboxStore(), LostReplyTMS()
    with freeze(now):
        ndr = {"ndr_id": "NDR1", "awb": "DLV1"}
        store.add(build_signed_intent("conv-1", ndr, {"type": "prepaid"}, key=TEST_KEY))
        ts = now.timestamp()
        process_once(store=store, client=tms, signing_key=TEST_KEY, clock=lambda: ts)
        stats = process_once(store=store, client=tms, signing_key=TEST_KEY, clock=lambda: ts + 60)
    assert (stats["confirmed"], len(tms.write_log)) == (1, 1)
