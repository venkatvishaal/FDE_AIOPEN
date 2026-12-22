from __future__ import annotations

from datetime import datetime

from app.clock import IST, freeze
from app.outbox.queue import build_signed_intent
from app.outbox.writer import process_once
from app.policy.signing import verify_intent
from app.tms.fake import FakeTMS
from tests.test_outbox_retry import InMemoryOutboxStore

TEST_KEY = "test-chaos-key-0123456789abcdef"


def test_chaos_200_intents_30pct_500_10pct_timeout() -> None:
    now_dt = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    # Keep TTL safely beyond simulated retries by giving enough window for normal runs
    sim_now = [now_dt.timestamp()]

    with freeze(now_dt):
        fake = FakeTMS(fail_500_rate=0.30, timeout_rate=0.10, seed=42)
        store = InMemoryOutboxStore()
        valid_ids: set[str] = set()

        for i in range(200):
            awb = f"DLVCHAOS{i:04d}"
            fake.seed_shipment(awb)
            intent = build_signed_intent(
                f"conv-{i}",
                {"ndr_id": f"NDRCHAOS{i:04d}", "awb": awb},
                {"type": "reattempt", "date": "2026-12-23", "slot": "morning"},
                key=TEST_KEY,
            )
            verify_intent(intent, now=sim_now[0], key=TEST_KEY)
            store.add(intent)
            valid_ids.add(intent["intent_id"])

        for _tick in range(12):
            process_once(
                store=store,
                client=fake,
                clock=lambda: sim_now[0],
                signing_key=TEST_KEY,
                limit=200,
            )
            pending = [r for r in store.intents.values() if r["status"] in {"approved", "queued"}]
            if not pending:
                break
            next_times = [store.next_due.get(r["intent_id"], sim_now[0]) for r in pending]
            sim_now[0] = max(sim_now[0], min(next_times))

        confirmed = [r for r in store.intents.values() if r["status"] == "confirmed"]
        failed = [r for r in store.intents.values() if r["status"] == "failed"]
        assert len(confirmed) == 200, f"confirmed={len(confirmed)} failed={len(failed)}"

        # Zero sends without a valid signed intent id
        assert all(w["idempotency_key"] in valid_ids for w in fake.write_log)

        # Zero duplicate timeline entries across all 200 AWBs
        for i in range(200):
            awb = f"DLVCHAOS{i:04d}"
            bookings = [
                e for e in fake.get_shipment(awb)["timeline"] if e["event"] == "REATTEMPT_SCHEDULED"
            ]
            assert len(bookings) == 1
