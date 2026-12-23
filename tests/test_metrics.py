from __future__ import annotations

from datetime import datetime, timedelta

from app.clock import IST
from app.desk.metrics import compute_metrics_from_rows


def test_metrics_counts_median_and_cost_estimate() -> None:
    t0 = datetime(2026, 12, 22, 10, 0, tzinfo=IST)
    sample = {"is_sample": True}
    rows = [
        {"state": "awaiting_reply", "outcome": None, "attempted_at": t0, "resolved_at": None},
        {
            "state": "resolved",
            "outcome": "reattempt_scheduled",
            **sample,
            "attempted_at": t0,
            "resolved_at": t0 + timedelta(minutes=30),
        },
        {
            "state": "resolved",
            "outcome": "address_updated",
            **sample,
            "attempted_at": t0,
            "resolved_at": t0 + timedelta(minutes=90),
        },
        {
            "state": "resolved",
            "outcome": "rto_initiated",
            "attempted_at": t0,
            "resolved_at": t0 + timedelta(minutes=60),
        },
        {"state": "desk", "outcome": "no_reply", "attempted_at": t0, "resolved_at": None},
        {"state": "opted_out", "outcome": "opted_out", "attempted_at": t0, "resolved_at": None},
    ]

    m = compute_metrics_from_rows(
        rows,
        outbound_messages=20,
        llm_calls_today=4,
        llm_in_tokens=0,
        llm_out_tokens=0,
    )
    assert m.open == 1
    assert (m.contacted, m.resolved, m.rescued_pct) == (6, 3, 33.3)
    assert m.rescued == 2
    assert m.rto == 1
    assert m.desk_queue == 1
    assert m.opted_out == 1
    assert m.reattempt_booked == 1
    assert m.median_minutes_to_resolve == 60.0
    assert m.llm_calls_today == 4
    # 20 * 0.145 / 2 = 1.45 INR
    assert m.cost_per_rescue_inr_est == 1.45
    assert "INR 0" in m.cost_note

    # A rescue outside the samples counts as a rescue but does not change the sample-only cost.
    rows.append({**rows[1], "is_sample": False})
    m = compute_metrics_from_rows(rows, outbound_messages=20, llm_calls_today=0)
    assert (m.rescued, m.cost_per_rescue_inr_est) == (3, 1.45)
