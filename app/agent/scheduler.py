from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any

from app.agent.replies import first_message, render_safe
from app.agent.state import OUTCOME_OF_ACTION
from app.clock import IST, now_ist
from app.config import get_settings
from app.db.conn import get_conn
from app.db.repo import RING_TIME, add_message, start_call, start_conversation
from app.policy.brands import brand_config
from app.security import audit

logger = logging.getLogger(__name__)

CALL_HOURS = range(9, 21)  # IST
# Older silent chats were never told a call would come, and there are about 2,000 of them.
CALL_WITHIN = timedelta(hours=24)
CALLS_PER_TICK = 50

# A chat the desk is not holding right now: a takeover lapses when its lock runs out.
_BOT_TURN_SQL = "(owner = 'bot' OR lock_until < now())"

# A booking the customer already confirmed belongs to the outbox writer, not to follow-ups.
_WAITING_SQL = f"""
    state IN ('awaiting_reply', 'awaiting_confirm')
    AND COALESCE((agent_state->>'in_flight')::boolean, false) = false
    AND {_BOT_TURN_SQL}
"""


class PostgresSchedulerStore:
    """Postgres-backed store for reminder, desk hand-off and call ticks."""

    def list_new(self, limit: int = 50) -> list[dict[str, Any]]:
        with get_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT c.id, c.ndr_id, c.language, n.brand, n.item_name, n.cod_amount, n.awb,
                       n.reason_code
                FROM conversation c
                JOIN ndr n ON n.ndr_id = c.ndr_id
                WHERE c.state = 'new' AND {_BOT_TURN_SQL} AND n.status = 'open'
                  AND NOT EXISTS (
                      SELECT 1 FROM opt_out o
                      JOIN pii_vault p ON p.phone_hash = o.phone_hash
                      WHERE p.ndr_id = c.ndr_id
                  )
                ORDER BY n.attempt_no DESC, n.attempted_at DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [{**r, "id": str(r["id"])} for r in rows]

    def send_first(self, conv: dict[str, Any], text: str) -> bool:
        return start_conversation(conv["id"], text)

    # shortcut: loads every waiting chat per tick, filter by due time in SQL past 5,000 open.
    def list_awaiting_reply(self, limit: int = 5000) -> list[dict[str, Any]]:
        with get_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT c.id, c.ndr_id, c.language, c.state, c.reminded_at, c.created_at,
                       n.brand, n.item_name, n.cod_amount, n.awb,
                       p.phone_hash, done.action_type AS confirmed_action,
                       EXISTS (
                           SELECT 1 FROM opt_out o WHERE o.phone_hash = p.phone_hash
                       ) AS is_opted_out,
                       (
                           -- The reminder must not restart the hand-off clock.
                           SELECT MAX(m.created_at) FROM message m
                           WHERE m.conversation_id = c.id
                             AND (c.reminded_at IS NULL OR m.author <> 'bot'
                                  OR m.created_at < c.reminded_at)
                       ) AS last_message_at
                FROM conversation c
                JOIN ndr n ON n.ndr_id = c.ndr_id
                LEFT JOIN pii_vault p ON p.ndr_id = c.ndr_id
                LEFT JOIN LATERAL (
                    SELECT a.action->>'type' AS action_type FROM action_intent a
                    WHERE a.ndr_id = c.ndr_id AND a.status = 'confirmed'
                      AND a.action->>'type' <> 'opt_out'
                    ORDER BY a.confirmed_at DESC LIMIT 1
                ) done ON true
                -- The TMS may close an NDR once it is booked; its chat still has to settle.
                WHERE {_WAITING_SQL} AND (n.status = 'open'
                      OR (n.status = 'closed' AND done.action_type IS NOT NULL))
                ORDER BY c.created_at ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["id"] = str(item["id"])
            item["awb_last4"] = str(item["awb"])[-4:]
            out.append(item)
        return out

    def send_reminder(self, conv: dict[str, Any], text: str, ts: datetime) -> None:
        with get_conn() as conn:
            with conn.transaction():
                # Guard inside DB so a second reminder can never be sent.
                updated = conn.execute(
                    f"""
                    UPDATE conversation
                    SET reminded_at = %s
                    WHERE id = %s AND {_WAITING_SQL} AND reminded_at IS NULL
                    """,
                    (ts, conv["id"]),
                )
                if updated.rowcount != 1:
                    return
        add_message(conv["id"], "out", "bot", text)

    def handoff_to_desk(self, conv: dict[str, Any]) -> None:
        """Tells the customer nothing: one reminder is the limit."""
        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    f"""
                    UPDATE conversation
                    SET state = 'desk', owner = 'desk', outcome = 'no_reply'
                    WHERE id = %s AND {_WAITING_SQL}
                    """,
                    (conv["id"],),
                )

    def settle(self, conv: dict[str, Any], outcome: str) -> None:
        """A follow-up went quiet: the result the customer already has stands."""
        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    f"""
                    UPDATE conversation
                    SET state = 'resolved', owner = 'bot', outcome = %s
                    WHERE id = %s AND {_WAITING_SQL}
                    """,
                    (outcome, conv["id"]),
                )

    def list_to_call(self, reminded_after: datetime) -> list[dict[str, Any]]:
        """Silent chats that have not had their automatic call. `start_call` has the last word."""
        with get_conn() as conn:
            rows = conn.execute(
                """
                SELECT c.id, c.ndr_id, n.brand
                FROM conversation c
                JOIN ndr n ON n.ndr_id = c.ndr_id
                WHERE c.state = 'desk' AND c.outcome = 'no_reply'
                  AND c.auto_called_at IS NULL AND c.reminded_at > %s
                ORDER BY c.reminded_at, c.id
                """,
                (reminded_after,),
            ).fetchall()
        return [{**r, "id": str(r["id"])} for r in rows]

    def ring(self, conv: dict[str, Any], ts: datetime) -> bool:
        if not start_call(conv["id"], "auto", ts + RING_TIME, automatic=True):
            return False
        audit.append("desk_call", conv["id"], actor="auto")
        return True


def _facts(conv: dict[str, Any]) -> dict[str, Any]:
    return {
        "brand": conv.get("brand") or "",
        "item": conv.get("item_name") or "parcel",
        "cod_amount": conv.get("cod_amount") or 0,
        "awb_last4": conv.get("awb_last4") or str(conv.get("awb") or "")[-4:],
    }


def _text(conv: dict[str, Any], key: str) -> str | None:
    """The message, or None if this row cannot be rendered: the other customers still get theirs."""
    lang = str(conv.get("language") or "en")
    try:
        if key == "first_message":
            return first_message(lang, str(conv.get("reason_code") or ""), **_facts(conv))
        return render_safe(lang, key, **_facts(conv))
    except ValueError as exc:
        logger.warning(
            json.dumps(
                {
                    "event": "scheduler_row_skipped",
                    "conversation_id": conv["id"],
                    "error": type(exc).__name__,
                }
            )
        )
        return None


def run_tick(
    *,
    store: Any | None = None,
    now: datetime | None = None,
    reminder_after_min: int | None = None,
    handoff_after_min: int | None = None,
) -> dict[str, int]:
    """Contact new customers, remind once, move silent chats to the desk and ring them once."""
    settings = get_settings()
    active_store = store if store is not None else PostgresSchedulerStore()
    ts = now if now is not None else now_ist()
    rem_min = reminder_after_min if reminder_after_min is not None else settings.REMINDER_AFTER_MIN
    hand_min = handoff_after_min if handoff_after_min is not None else settings.HANDOFF_AFTER_MIN

    stats = {
        "contacted": 0,
        "reminded": 0,
        "handed_off": 0,
        "skipped_opt_out": 0,
        "settled": 0,
        "called": 0,
    }

    for conv in active_store.list_new():
        text = _text(conv, "first_message")
        if text and active_store.send_first(conv, text):
            stats["contacted"] += 1

    rows = active_store.list_awaiting_reply()

    for conv in rows:
        if conv.get("is_opted_out") or conv.get("state") == "opted_out":
            stats["skipped_opt_out"] += 1
            continue

        anchor = conv.get("last_message_at") or conv.get("created_at")
        if anchor is None:
            continue
        elapsed_min = (ts - anchor).total_seconds() / 60.0

        if conv.get("confirmed_action"):
            if elapsed_min >= hand_min:
                active_store.settle(conv, OUTCOME_OF_ACTION[conv["confirmed_action"]])
                stats["settled"] += 1
            continue

        if elapsed_min >= hand_min:
            active_store.handoff_to_desk(conv)
            stats["handed_off"] += 1
            logger.info(
                json.dumps(
                    {
                        "event": "scheduler_handoff",
                        "conversation_id": conv["id"],
                        "ndr_id": conv.get("ndr_id"),
                    }
                )
            )
            continue

        if elapsed_min >= rem_min and conv.get("reminded_at") is None:
            text = _text(conv, "reminder")
            if not text:
                continue
            active_store.send_reminder(conv, text, ts)
            stats["reminded"] += 1
            logger.info(
                json.dumps(
                    {
                        "event": "scheduler_reminder",
                        "conversation_id": conv["id"],
                        "ndr_id": conv.get("ndr_id"),
                    }
                )
            )

    if ts.astimezone(IST).hour in CALL_HOURS:
        for conv in active_store.list_to_call(ts - CALL_WITHIN):
            if stats["called"] == CALLS_PER_TICK:
                break
            if brand_config(conv["brand"]).auto_call and active_store.ring(conv, ts):
                stats["called"] += 1
                logger.info(
                    json.dumps(
                        {
                            "event": "scheduler_call",
                            "conversation_id": conv["id"],
                            "ndr_id": conv.get("ndr_id"),
                        }
                    )
                )

    return stats


async def scheduler_loop(interval_seconds: float = 60.0) -> None:
    """Background loop running reminder/hand-off ticks every 60 seconds."""
    store = PostgresSchedulerStore()
    while True:
        try:
            await asyncio.to_thread(run_tick, store=store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(json.dumps({"event": "scheduler_error", "error": type(exc).__name__}))
        await asyncio.sleep(interval_seconds)
