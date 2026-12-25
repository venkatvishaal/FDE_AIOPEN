from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any

from pydantic import BaseModel

from app.clock import now_ist
from app.db.conn import get_conn

WHATSAPP_UTILITY_INR_PER_MSG = 0.145
# Paid list price of gemini-3.5-flash-lite, USD per 1M tokens, at 93 INR/USD (23 Dec 2026).
# The backup, 3.1, is cheaper (0.25 / 1.50), so this never understates the cost.
PAID_IN_INR_PER_MTOK = 0.30 * 93.0
PAID_OUT_INR_PER_MTOK = 2.50 * 93.0

COST_NOTE = (
    "Sample chats only. Estimate at WhatsApp utility (INR 0.145/msg) and paid Gemini 3.5 "
    "Flash-Lite list prices; pilot runs at INR 0 on free tiers."
)


# Asked for a person and nobody has stepped in yet, even if the bot has booked something since.
WANTS_PERSON_SQL = (
    "(COALESCE((c.agent_state->>'wants_person')::boolean, false) AND c.state <> 'opted_out')"
)


class Metrics(BaseModel):
    contacted: int
    resolved: int
    rescued_pct: float | None  # of the customers contacted
    replied: int  # customers who wrote or pressed a key since the failed attempt
    rescued_of_replied_pct: float | None
    open: int
    rescued: int
    rto: int
    desk_queue: int
    desk_replied: int  # the part of the desk queue where a customer is waiting for a person
    opted_out: int
    reattempt_booked: int
    fixed_no_slot: int
    median_minutes_to_resolve: float | None  # from the failed delivery
    median_minutes_from_reply: float | None  # from the customer's first reply
    llm_calls_today: int
    cost_per_rescue_inr_est: float
    cost_note: str


def compute_metrics_from_rows(
    conversations: list[dict[str, Any]],
    *,
    outbound_messages: int,
    llm_calls_today: int,
    llm_in_tokens: int = 0,
    llm_out_tokens: int = 0,
) -> Metrics:
    """Pure KPI computation. Cost covers sample chats only: `outbound_messages` counts theirs."""
    contacted_cnt = 0
    open_cnt = 0
    rescued_cnt = 0
    sample_rescued = 0
    rto_cnt = 0
    desk_cnt = 0
    opted_out_cnt = 0
    reattempt_cnt = 0
    no_slot_cnt = 0
    replied_cnt = 0
    rescued_replied = 0
    desk_replied = 0
    resolve_minutes: list[float] = []
    reply_minutes: list[float] = []

    for row in conversations:
        n = int(row.get("n", 1))  # load_metrics groups identical rows
        state = str(row.get("state") or "")
        outcome = str(row.get("outcome") or "")
        first_reply_at: datetime | None = row.get("first_reply_at")
        replied = n * (first_reply_at is not None)
        replied_cnt += replied

        # A chat replaced by a newer NDR may never have been sent; its successor is counted.
        if state != "new" and outcome != "superseded":
            contacted_cnt += n

        if row.get("wants_person") and state != "desk":
            desk_cnt += n
            desk_replied += replied
        if state in {"new", "contacted", "awaiting_reply", "awaiting_confirm"}:
            open_cnt += n
        elif state == "desk":
            desk_cnt += n
            desk_replied += replied
        elif state == "opted_out":
            opted_out_cnt += n
        elif state == "resolved":
            if outcome == "rto_initiated":
                rto_cnt += n
            else:
                rescued_cnt += n
                rescued_replied += replied
                sample_rescued += n * bool(row.get("is_sample"))
                # A prepaid switch after the booking changes the outcome, not the booking.
                if outcome == "reattempt_scheduled" or row.get("slot_booked"):
                    reattempt_cnt += n
                elif outcome in {"address_updated", "prepaid_requested"}:
                    no_slot_cnt += n

        resolved_at: datetime | None = row.get("resolved_at")
        attempted_at: datetime | None = row.get("attempted_at")
        if resolved_at is not None and attempted_at is not None:
            mins = max(0.0, (resolved_at - attempted_at).total_seconds() / 60.0)
            resolve_minutes.extend([mins] * n)
        if resolved_at is not None and first_reply_at is not None:
            mins = max(0.0, (resolved_at - first_reply_at).total_seconds() / 60.0)
            reply_minutes.extend([mins] * n)

    med_mins = round(float(median(resolve_minutes)), 1) if resolve_minutes else None
    reply_mins = round(float(median(reply_minutes)), 1) if reply_minutes else None
    msg_cost = outbound_messages * WHATSAPP_UTILITY_INR_PER_MSG
    llm_cost = (llm_in_tokens / 1_000_000.0) * PAID_IN_INR_PER_MTOK + (
        llm_out_tokens / 1_000_000.0
    ) * PAID_OUT_INR_PER_MTOK
    cost_per_rescue = round((msg_cost + llm_cost) / sample_rescued, 2) if sample_rescued else 0.0

    return Metrics(
        contacted=contacted_cnt,
        resolved=rescued_cnt + rto_cnt,
        rescued_pct=round(100 * rescued_cnt / contacted_cnt, 1) if contacted_cnt else None,
        replied=replied_cnt,
        rescued_of_replied_pct=round(100 * rescued_replied / replied_cnt, 1)
        if replied_cnt
        else None,
        open=open_cnt,
        rescued=rescued_cnt,
        rto=rto_cnt,
        desk_queue=desk_cnt,
        desk_replied=desk_replied,
        opted_out=opted_out_cnt,
        reattempt_booked=reattempt_cnt,
        fixed_no_slot=no_slot_cnt,
        median_minutes_to_resolve=med_mins,
        median_minutes_from_reply=reply_mins,
        llm_calls_today=llm_calls_today,
        cost_per_rescue_inr_est=cost_per_rescue,
        cost_note=COST_NOTE,
    )


def load_metrics() -> Metrics:
    """Query Postgres and compute live desk KPIs."""
    start_of_day = now_ist().replace(hour=0, minute=0, second=0, microsecond=0)
    with get_conn() as conn:
        conv_rows = conn.execute(
            f"""
            SELECT c.state, c.outcome, c.resolved_at, n.is_sample,
                   CASE WHEN c.resolved_at IS NOT NULL THEN n.attempted_at END AS attempted_at,
                   s.ndr_id IS NOT NULL AS slot_booked, r.first_reply_at,
                   {WANTS_PERSON_SQL} AS wants_person, count(*) AS n
            FROM conversation c
            JOIN ndr n ON n.ndr_id = c.ndr_id
            LEFT JOIN (
                SELECT DISTINCT ndr_id FROM action_intent
                WHERE status = 'confirmed' AND action->>'type' = 'reattempt'
            ) s ON s.ndr_id = c.ndr_id
            LEFT JOIN (
                SELECT m.conversation_id, min(m.created_at) AS first_reply_at
                FROM message m
                JOIN conversation mc ON mc.id = m.conversation_id
                JOIN ndr mn ON mn.ndr_id = mc.ndr_id
                WHERE m.author = 'customer' AND m.created_at >= mn.attempted_at
                GROUP BY 1
            ) r ON r.conversation_id = c.id
            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
            """
        ).fetchall()
        msg_row = conn.execute(
            """
            SELECT count(*) AS cnt
            FROM message m
            JOIN conversation c ON c.id = m.conversation_id
            JOIN ndr n ON n.ndr_id = c.ndr_id
            WHERE m.direction = 'out' AND n.is_sample
            """
        ).fetchone()
        llm_row = conn.execute(
            """
            SELECT
                count(*) FILTER (WHERE ts >= %s AND cached = false) AS calls_today,
                coalesce(sum(in_tokens), 0) AS in_tok,
                coalesce(sum(out_tokens), 0) AS out_tok
            FROM llm_usage
            """,
            (start_of_day,),
        ).fetchone()

    return compute_metrics_from_rows(
        [dict(r) for r in conv_rows],
        outbound_messages=int(msg_row["cnt"]) if msg_row else 0,
        llm_calls_today=int(llm_row["calls_today"]) if llm_row else 0,
        llm_in_tokens=int(llm_row["in_tok"]) if llm_row else 0,
        llm_out_tokens=int(llm_row["out_tok"]) if llm_row else 0,
    )
