from __future__ import annotations

from datetime import datetime

from app.agent.state import AgentState, handle_turn
from app.clock import IST, freeze
from app.tms.fake import FakeTMS


def test_t2_bad_pincode_retry_then_confirm() -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    tms = FakeTMS()
    tms.seed_shipment("DLVT2", city="Pune", pincode="411001")
    enqueued: list[dict] = []

    def enqueue(act: dict) -> None:
        enqueued.append(act)
        tms.update_address(
            "DLVT2",
            act["line1"],
            act.get("landmark"),
            "Pune",
            act["pincode"],
            idempotency_key="intent-t2",
        )

    conv = AgentState(
        language="hinglish",
        reason_code="ADDRESS_ISSUE",
        brand="Wakefit",
        item_name="Kurta",
        cod_amount=499,
        awb_last4="LVT2",
        city="Pune",
    )

    with freeze(now):
        # Turn 1: invalid 5-digit pincode 41102 -> asks again, no TMS write
        r1 = handle_turn(
            conv,
            "Address galat hai. Flat 302, Shanti Apartments, Sector 21, "
            "SBI ATM ke paas, pincode 41102",
            now,
            pincode_checker=tms.check_pincode,
            enqueue_fn=enqueue,
        )
        assert "41102" in r1[0]
        assert conv.state == "awaiting_reply"
        assert enqueued == []

        # Turn 2: corrected 6-digit pincode 411021 -> confirms
        r2 = handle_turn(
            conv,
            "Sorry, 411021 hai",
            now,
            pincode_checker=tms.check_pincode,
            enqueue_fn=enqueue,
        )
        assert conv.state == "awaiting_confirm"
        assert "411021" in r2[0]
        assert enqueued == []

        # Turn 3: confirm -> single address_update with exact fields
        handle_turn(
            conv,
            "Haan sahi hai",
            now,
            pincode_checker=tms.check_pincode,
            enqueue_fn=enqueue,
        )
        assert conv.state == "resolved"
        assert enqueued == [
            {
                "type": "address_update",
                "line1": "Flat 302, Shanti Apartments, Sector 21",
                "landmark": "SBI ATM",
                "pincode": "411021",
            }
        ]
