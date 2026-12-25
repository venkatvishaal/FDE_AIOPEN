"""Copies of the evaluation hooks' chats in the database, so the desk can read and answer them.

The agent still runs from memory. A copy can never be sent: its NDR is not 'open', so the reminder
loop skips it, and its actions are stored finished and unsigned, so the outbox writer skips them.
The caller's TMS key and the customer's name, phone and address record are not stored.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

import psycopg
from psycopg_pool import PoolTimeout

from app.agent.state import AgentState
from app.clock import now_ist
from app.db.conn import get_conn
from app.db.repo import TEST_TENANT
from app.policy.signing import canonical_json

logger = logging.getLogger(__name__)

Message = tuple[str, str, datetime]  # author, text, time


def _safely[T](event: str, chat_id: str, work: Callable[[], T]) -> T | None:
    """A database problem costs the desk its copy, never the customer their reply."""
    try:
        return work()
    except (psycopg.Error, PoolTimeout, RuntimeError) as exc:
        logger.warning(
            canonical_json(
                {"event": event, "conversation_id": chat_id, "error": type(exc).__name__}
            )
        )
        return None


def save(
    chat_id: str,
    ndr: dict[str, Any],
    agent: AgentState,
    messages: list[Message],
    intents: list[dict[str, Any]],
) -> bool:
    """Store the chat as it is now, with its new messages. False if it could not be stored."""
    return bool(
        _safely(
            "test_chat_not_saved", chat_id, lambda: _save(chat_id, ndr, agent, messages, intents)
        )
    )


def _save(
    chat_id: str,
    ndr: dict[str, Any],
    agent: AgentState,
    messages: list[Message],
    intents: list[dict[str, Any]],
) -> bool:
    now = now_ist()
    # One NDR row per chat: ids from another TMS key may equal ids of our own shipments.
    ndr_id = f"TEST-{chat_id}"
    finished = agent.state in {"resolved", "opted_out"}
    with get_conn() as conn, conn.transaction():
        conn.execute(
            """
            INSERT INTO ndr (
                ndr_id, awb, tenant, brand, reason_code, attempt_no, attempted_at, payment_mode,
                cod_amount, city, pincode, preferred_language, item_name, status, raw
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'test', '{}'::jsonb)
            ON CONFLICT (ndr_id) DO NOTHING
            """,
            (
                ndr_id,
                str(ndr["awb"]),
                TEST_TENANT,
                agent.brand,
                agent.reason_code,
                int(ndr.get("attempt_no") or 1),
                str(ndr.get("attempted_at") or now.isoformat()),
                str(ndr.get("payment_mode") or "COD"),
                agent.cod_amount,
                agent.city,
                str((ndr.get("address") or {}).get("pincode") or ""),
                agent.preferred_language,
                agent.item_name,
            ),
        )
        # A takeover made during this turn keeps the chat with the desk.
        conn.execute(
            """
            INSERT INTO conversation AS c (
                id, ndr_id, token, language, state, owner, outcome, address_changes,
                created_at, resolved_at, agent_state
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (id) DO UPDATE SET
                language = EXCLUDED.language, state = EXCLUDED.state, outcome = EXCLUDED.outcome,
                address_changes = EXCLUDED.address_changes, agent_state = EXCLUDED.agent_state,
                owner = CASE WHEN c.lock_until > now() THEN c.owner ELSE EXCLUDED.owner END,
                resolved_at = CASE WHEN EXCLUDED.resolved_at IS NOT NULL
                                   THEN COALESCE(c.resolved_at, EXCLUDED.resolved_at) END
            """,
            (
                chat_id,
                ndr_id,
                secrets.token_urlsafe(32),
                agent.language,
                "opted_out" if agent.opted_out else agent.state,
                "desk" if agent.state == "desk" else "bot",
                agent.outcome,
                agent.address_changes,
                now,
                now if finished else None,
                canonical_json({"wants_person": agent.wants_person}),
            ),
        )
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO message (id, conversation_id, direction, author, text, created_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                [
                    (
                        str(uuid.uuid4()),
                        chat_id,
                        "in" if who == "customer" else "out",
                        who,
                        text,
                        at,
                    )
                    for who, text, at in messages
                ],
            )
            # The AWB is marked too: conflict checks on our own shipments go by AWB.
            cur.executemany(
                """
                INSERT INTO action_intent (
                    intent_id, conversation_id, ndr_id, awb, action, payload_hash, exp, sig,
                    status, attempts, last_status, last_error, created_at, sent_at, confirmed_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, 0, '', %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (intent_id) DO UPDATE SET
                    conversation_id = EXCLUDED.conversation_id, ndr_id = EXCLUDED.ndr_id,
                    status = EXCLUDED.status, attempts = EXCLUDED.attempts,
                    last_status = EXCLUDED.last_status, last_error = EXCLUDED.last_error,
                    created_at = EXCLUDED.created_at,  -- the same key can be asked for again
                    sent_at = EXCLUDED.sent_at, confirmed_at = EXCLUDED.confirmed_at
                WHERE action_intent.sig = ''
                """,
                [
                    (
                        i["intent_id"],
                        chat_id,
                        ndr_id,
                        f"TEST:{i['awb']}",
                        canonical_json(i["action"]),
                        i["payload_hash"],
                        i["status"]
                        if i["status"] in {"confirmed", "superseded", "rejected"}
                        else "failed",
                        i["attempts"],
                        i["last_status"],
                        i["last_error"],
                        i["created_at"],
                        i.get("finished_at", now),
                        i.get("finished_at", now)
                        if i["status"] in {"confirmed", "superseded"}
                        else None,
                    )
                    for i in intents
                ],
            )
    return True


def desk_side(chat_id: str, seen: int) -> tuple[dict[str, Any], list[str]] | None:
    """Who holds the chat, and the desk's replies after the first `seen`. None if not stored."""

    def read() -> tuple[dict[str, Any], list[str]] | None:
        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT owner, lock_until, state, outcome,
                       ARRAY(SELECT m.text FROM message m
                             WHERE m.conversation_id = c.id AND m.author = 'desk'
                             ORDER BY m.created_at, m.id OFFSET %s) AS replies
                FROM conversation c WHERE c.id = %s
                """,
                (seen, chat_id),
            ).fetchone()
        return (dict(row), list(row["replies"])) if row else None

    return _safely("test_chat_not_read", chat_id, read)
