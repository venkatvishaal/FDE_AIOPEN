from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx

from app.agent.replies import confirmed_text, date_label, render_safe, slot_label
from app.agent.state import OUTCOME_OF_ACTION
from app.chat.channel import send_bot_message
from app.clock import now_ist
from app.db.conn import get_conn
from app.policy.signing import IntentRejected, verify_intent
from app.security import audit
from app.tms.client import get_tms_client

logger = logging.getLogger(__name__)

# 6 attempts total: 15 s, 30 s, 60 s, 2 min, 3 min, 4 min.
RETRY_BACKOFF_SECONDS: tuple[int, ...] = (15, 30, 60, 120, 180, 240)
MAX_ATTEMPTS = len(RETRY_BACKOFF_SECONDS)


def _notify(intent: dict[str, Any], text_for: Callable[[str, dict[str, Any]], str | None]) -> None:
    """Tell the customer how the action ended. Never after a STOP."""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT c.language, n.brand, n.item_name, n.awb,
                   c.agent_state->'slot_offer' AS slot_offer,
                   EXISTS (
                       SELECT 1 FROM opt_out o
                       JOIN pii_vault p ON p.phone_hash = o.phone_hash
                       WHERE p.ndr_id = c.ndr_id
                   ) AS is_opted_out,
                   EXISTS (
                       SELECT 1 FROM action_intent a
                       WHERE a.ndr_id = c.ndr_id AND a.status = 'confirmed'
                         AND a.action->>'type' = 'reattempt'
                   ) AS slot_booked
            FROM conversation c
            JOIN ndr n ON n.ndr_id = c.ndr_id
            WHERE c.id = %s
            """,
            (intent["conversation_id"],),
        ).fetchone()
    if not row or row["is_opted_out"] or intent["action"].get("type") == "opt_out":
        return
    facts = {
        "brand": row["brand"],
        "item": row["item_name"] or "package",
        "awb_last4": str(row["awb"])[-4:],
        "slot_booked": row["slot_booked"],
        "slot_offer": row["slot_offer"],
    }
    text = text_for(str(row["language"]), facts)
    if text:
        send_bot_message(intent["conversation_id"], text)


def _desk_follows_up(lang: str, facts: dict[str, Any]) -> str:
    return render_safe(lang, "handoff_desk", **facts)


def _corrected_text(
    lang: str, old: dict[str, Any], new: dict[str, Any], facts: dict[str, Any]
) -> str:
    return render_safe(
        lang,
        "booking_corrected",
        old_date=date_label(lang, str(old["date"])),
        old_slot=slot_label(lang, str(old["slot"])),
        date=date_label(lang, str(new["date"])),
        slot=slot_label(lang, str(new["slot"])),
        **facts,
    )


class PostgresOutboxStore:
    """Database persistence layer for the outbox writer."""

    def fetch_due(self, now_ts: float, limit: int = 20) -> list[dict[str, Any]]:
        # Filter by due time before LIMIT, so waiting retries never hide newer intents.
        with get_conn() as conn:
            rows = conn.execute(
                """
                SELECT intent_id, conversation_id, ndr_id, awb, action, payload_hash,
                       exp, sig, status, attempts, last_status, last_error, created_at, sent_at,
                       created_by
                FROM action_intent
                WHERE status IN ('approved', 'queued')
                  AND (sent_at IS NULL OR attempts = 0
                       OR extract(epoch FROM sent_at)
                          + (%s::int[])[LEAST(attempts, %s)] <= %s)
                ORDER BY created_at ASC
                LIMIT %s
                """,
                (list(RETRY_BACKOFF_SECONDS), MAX_ATTEMPTS, now_ts, limit),
            ).fetchall()
        return [
            {
                **r,
                "intent_id": str(r["intent_id"]),
                "conversation_id": str(r["conversation_id"]),
                "action": dict(r["action"]),
            }
            for r in rows
        ]

    def mark_rejected(self, intent: dict[str, Any], reason: str) -> None:
        iid = intent["intent_id"]
        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    UPDATE action_intent
                    SET status = 'rejected', last_error = %s
                    WHERE intent_id = %s
                    """,
                    (reason, iid),
                )
                conn.execute(
                    """
                    UPDATE conversation
                    SET state = 'desk', owner = 'desk', outcome = 'write_failed'
                    WHERE id = %s
                    """,
                    (intent["conversation_id"],),
                )
        audit.append("intent_rejected", iid, {"reason": reason})
        _notify(intent, _desk_follows_up)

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
        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    UPDATE action_intent
                    SET status = 'queued', attempts = %s, last_status = %s,
                        last_error = %s, sent_at = %s
                    WHERE intent_id = %s
                    """,
                    (attempts, last_status, last_error, now_ist(), iid),
                )

    def mark_failed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        last_status: int | None,
        last_error: str,
    ) -> None:
        iid = intent["intent_id"]
        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    UPDATE action_intent
                    SET status = 'failed', attempts = %s, last_status = %s,
                        last_error = %s, sent_at = %s
                    WHERE intent_id = %s
                    """,
                    (attempts, last_status, last_error, now_ist(), iid),
                )
                conn.execute(
                    """
                    UPDATE conversation
                    SET state = 'desk', owner = 'desk', outcome = 'write_failed'
                    WHERE id = %s
                    """,
                    (intent["conversation_id"],),
                )
        audit.append("intent_failed", iid, {"attempts": attempts, "error": last_error})
        _notify(intent, _desk_follows_up)

    def mark_confirmed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        http_status: int,
    ) -> None:
        iid = intent["intent_id"]
        action = intent["action"]
        action_type = str(action.get("type") or "")
        outcome = OUTCOME_OF_ACTION.get(action_type, "resolved")
        ts = now_ist()

        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    UPDATE action_intent
                    SET status = 'confirmed', attempts = %s, last_status = %s,
                        last_error = NULL, sent_at = %s, confirmed_at = %s
                    WHERE intent_id = %s
                    """,
                    (attempts, http_status, ts, ts, iid),
                )
                # A correction replaces the earlier one, which may then be booked again.
                replaced = conn.execute(
                    """
                    UPDATE action_intent
                    SET status = 'superseded'
                    WHERE ndr_id = %s AND intent_id <> %s
                      AND status = 'confirmed' AND action->>'type' = %s
                    RETURNING action
                    """,
                    (intent["ndr_id"], iid, action_type),
                ).fetchone()
                conn.execute(
                    """
                    UPDATE conversation
                    SET state = CASE WHEN %s OR state = 'opted_out'
                                     THEN 'opted_out' ELSE 'resolved' END,
                        outcome = CASE WHEN state = 'opted_out' THEN outcome ELSE %s END,
                        resolved_at = %s
                    WHERE id = %s
                    """,
                    (action_type == "opt_out", outcome, ts, intent["conversation_id"]),
                )
        audit.append(
            "intent_confirmed",
            iid,
            {"action_type": action_type, "attempts": attempts, "status": http_status},
        )
        if replaced and intent.get("created_by") and action_type == "reattempt":
            old = replaced["action"]
            _notify(intent, lambda lang, facts: _corrected_text(lang, old, action, facts))
        else:
            _notify(intent, lambda lang, facts: confirmed_text(lang, action, **facts))


def _dispatch_write(client: Any, intent: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    action = intent["action"]
    action_type = str(action["type"])
    awb = str(intent["awb"])
    idem_key = str(intent["intent_id"])

    if action_type == "reattempt":
        return client.reattempt(
            awb,
            str(action["date"]),
            str(action["slot"]),
            idempotency_key=idem_key,
        )
    if action_type == "address_update":
        return client.update_address(
            awb,
            str(action["line1"]),
            action.get("landmark"),
            str(action.get("city") or ""),
            str(action["pincode"]),
            idempotency_key=idem_key,
        )
    if action_type == "prepaid":
        return client.switch_prepaid(awb, idempotency_key=idem_key)
    if action_type == "rto":
        return client.rto(awb, str(action["reason"]), idempotency_key=idem_key)
    if action_type == "opt_out":
        return client.opt_out(awb, idempotency_key=idem_key)
    raise IntentRejected(f"unsupported_action:{action_type}")


def _already_applied(shipment: dict[str, Any], action: dict[str, Any]) -> bool:
    """True if the shipment already shows this action, so a lost reply needs no second send."""
    kind = action["type"]
    status = str(shipment.get("status") or "")
    if kind == "reattempt":
        booked = shipment.get("next_attempt") or {}
        return status == "REATTEMPT_SCHEDULED" and (booked.get("date"), booked.get("slot")) == (
            action["date"],
            action["slot"],
        )
    if kind == "address_update":
        address = shipment.get("address") or {}
        return all(
            (address.get(k) or None) == (action.get(k) or None)
            for k in ("line1", "landmark", "pincode")
        )
    if kind == "prepaid":
        return str(shipment.get("payment_mode") or "").upper() in {"PREPAID", "PREPAID_PENDING"}
    if kind == "rto":
        return status.startswith("RTO")
    return kind == "opt_out" and shipment.get("opted_out") is True


def _landed(client: Any, intent: dict[str, Any]) -> bool:
    """After a timeout the write may be in the TMS: ask the shipment."""
    try:
        return _already_applied(client.get_shipment(str(intent["awb"])), intent["action"])
    except Exception as exc:
        logger.warning(
            json.dumps(
                {
                    "event": "shipment_check_failed",
                    "intent_id": intent["intent_id"],
                    "error": type(exc).__name__,
                }
            )
        )
        return False


def process_once(
    *,
    store: Any | None = None,
    client: Any | None = None,
    clock: Callable[[], float] | None = None,
    signing_key: str | None = None,
    limit: int = 20,
) -> dict[str, int]:
    """Process all currently due intents once. Never sends unsigned/invalid intents."""
    active_store = store if store is not None else PostgresOutboxStore()
    active_client = client if client is not None else get_tms_client()
    now_ts = float(clock()) if clock is not None else now_ist().timestamp()

    stats = {"confirmed": 0, "retried": 0, "failed": 0, "rejected": 0}
    due = active_store.fetch_due(now_ts, limit=limit)

    for intent in due:
        iid = intent["intent_id"]
        try:
            verify_intent(intent, now=now_ts, key=signing_key)
        except IntentRejected as exc:
            active_store.mark_rejected(intent, exc.reason)
            stats["rejected"] += 1
            logger.warning(json.dumps({"event": "intent_rejected", "intent_id": iid}))
            continue

        prev_error = str(intent.get("last_error") or "")
        if prev_error.startswith("timeout:") and _landed(active_client, intent):
            active_store.mark_confirmed(intent, attempts=int(intent["attempts"]), http_status=200)
            stats["confirmed"] += 1
            continue

        next_attempt = int(intent.get("attempts") or 0) + 1
        try:
            status_code, _ = _dispatch_write(active_client, intent)
        except IntentRejected as exc:
            active_store.mark_rejected(intent, exc.reason)
            stats["rejected"] += 1
            continue
        except (httpx.RequestError, ValueError) as exc:
            # Outcome unknown (timeout, network, unreadable reply): the same key is safe to resend.
            kind = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
            err_tag = f"{kind}:{type(exc).__name__}"
            if next_attempt >= MAX_ATTEMPTS and _landed(active_client, intent):
                # No try is left to find out later that the last one was saved.
                active_store.mark_confirmed(intent, attempts=next_attempt, http_status=200)
                stats["confirmed"] += 1
            elif next_attempt >= MAX_ATTEMPTS:
                active_store.mark_failed(
                    intent, attempts=next_attempt, last_status=None, last_error=err_tag
                )
                stats["failed"] += 1
            else:
                backoff = RETRY_BACKOFF_SECONDS[next_attempt - 1]
                active_store.mark_retry(
                    intent,
                    attempts=next_attempt,
                    last_status=None,
                    last_error=err_tag,
                    next_due_ts=now_ts + backoff,
                )
                stats["retried"] += 1
            continue
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            err_tag = f"http_{code}"
            if (500 <= code < 600 or code == 429) and next_attempt < MAX_ATTEMPTS:
                backoff = RETRY_BACKOFF_SECONDS[next_attempt - 1]
                active_store.mark_retry(
                    intent,
                    attempts=next_attempt,
                    last_status=code,
                    last_error=err_tag,
                    next_due_ts=now_ts + backoff,
                )
                stats["retried"] += 1
            else:
                active_store.mark_failed(
                    intent, attempts=next_attempt, last_status=code, last_error=err_tag
                )
                stats["failed"] += 1
            continue

        active_store.mark_confirmed(intent, attempts=next_attempt, http_status=status_code)
        stats["confirmed"] += 1
        logger.info(
            json.dumps(
                {
                    "event": "intent_confirmed",
                    "intent_id": iid,
                    "attempts": next_attempt,
                }
            )
        )

    return stats


async def writer_loop(interval_seconds: float = 2.0) -> None:
    """Background loop draining approved and due retry intents."""
    store = PostgresOutboxStore()
    while True:
        try:
            await asyncio.to_thread(process_once, store=store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(json.dumps({"event": "writer_error", "error": type(exc).__name__}))
        await asyncio.sleep(interval_seconds)
