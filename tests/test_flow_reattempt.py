from __future__ import annotations

from datetime import datetime

from app.agent.state import AgentState, handle_turn
from app.clock import IST, freeze
from app.tms.fake import FakeTMS


def test_t1_normal_reattempt_flow() -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)  # Monday
    tms = FakeTMS()
    tms.seed_shipment("DLVT1")
    enqueued: list[dict] = []

    def enqueue(act: dict) -> None:
        enqueued.append(act)
        tms.reattempt("DLVT1", act["date"], act["slot"], idempotency_key="intent-t1")

    conv = AgentState(
        language="hinglish",
        reason_code="CUSTOMER_NOT_REACHABLE",
        brand="Wakefit",
        item_name="Kurta",
        cod_amount=399,
        awb_last4="LVT1",
        city="Delhi",
    )

    with freeze(now):
        r1 = handle_turn(
            conv,
            "Haan chahiye. parso subah mein aa jao bhaiya",
            now,
            enqueue_fn=enqueue,
        )
        assert conv.state == "awaiting_confirm"
        assert "Wed 23 Dec" in r1[0]
        assert "subah" in r1[0]
        assert enqueued == []

        r2 = handle_turn(conv, "Haan sahi hai", now, enqueue_fn=enqueue)
        assert conv.state == "resolved"
        assert len(r2) == 1
        assert enqueued == [{"type": "reattempt", "date": "2026-12-23", "slot": "morning"}]

    bookings = [
        e for e in tms.get_shipment("DLVT1")["timeline"] if e["event"] == "REATTEMPT_SCHEDULED"
    ]
    assert len(bookings) == 1
