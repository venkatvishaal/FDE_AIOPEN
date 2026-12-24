from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.clock import IST
from app.desk.metrics import compute_metrics_from_rows
from app.llm.client import _call_gemini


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


def test_model_tokens_are_priced_at_the_paid_list_price() -> None:
    rows = [{"state": "resolved", "outcome": "reattempt_scheduled", "is_sample": True}]
    m = compute_metrics_from_rows(
        rows,
        outbound_messages=0,
        llm_calls_today=0,
        llm_in_tokens=1_000_000,
        llm_out_tokens=1_000_000,
    )
    # (USD 0.30 in + USD 2.50 out) * 93 INR
    assert m.cost_per_rescue_inr_est == 260.4


def test_thinking_tokens_count_as_output(monkeypatch: pytest.MonkeyPatch) -> None:
    usage = SimpleNamespace(
        prompt_token_count=100, candidates_token_count=20, thoughts_token_count=30
    )
    reply = SimpleNamespace(text="{}", usage_metadata=usage)
    models = SimpleNamespace(generate_content=lambda **_: reply)
    monkeypatch.setattr("google.genai.Client", lambda **_: SimpleNamespace(models=models))
    assert _call_gemini("m", "k", "s", "p") == ("{}", 100, 50)


def test_a_fix_without_a_slot_is_not_a_booked_reattempt() -> None:
    rows = [
        {"state": "resolved", "outcome": "address_updated"},
        {"state": "resolved", "outcome": "prepaid_requested", "slot_booked": False},
        {"state": "resolved", "outcome": "prepaid_requested", "slot_booked": True},
        {"state": "resolved", "outcome": "reattempt_scheduled", "slot_booked": True},
        {"state": "resolved", "outcome": "rto_initiated"},
    ]
    m = compute_metrics_from_rows(rows, outbound_messages=0, llm_calls_today=0)
    assert (m.rescued, m.fixed_no_slot, m.reattempt_booked) == (4, 2, 2)


def test_seeded_customers_who_cannot_reply_do_not_hide_the_rescues() -> None:
    failed = datetime(2026, 12, 22, 10, 0, tzinfo=IST)
    reply = failed + timedelta(hours=50)
    booked = {"state": "resolved", "outcome": "reattempt_scheduled", "attempted_at": failed}
    rows = [
        {"state": "desk", "outcome": "no_reply", "n": 1980},
        {"state": "desk", "outcome": "needs a person", "first_reply_at": reply},
        {**booked, "resolved_at": reply + timedelta(minutes=2), "first_reply_at": reply},
        {**booked, "resolved_at": reply + timedelta(minutes=4), "first_reply_at": reply},
        {**booked, "resolved_at": reply},  # booked by the desk, the customer never wrote
    ]
    m = compute_metrics_from_rows(rows, outbound_messages=0, llm_calls_today=0)
    assert (m.replied, m.rescued_of_replied_pct, m.rescued_pct) == (3, 66.7, 0.2)
    assert (m.desk_queue, m.desk_replied) == (1981, 1)
    assert (m.median_minutes_from_reply, m.median_minutes_to_resolve) == (3.0, 3002.0)
