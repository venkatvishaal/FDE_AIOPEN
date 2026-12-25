from __future__ import annotations

import hashlib
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any

from app.agent.parser import pick_language
from app.clock import now_ist
from app.db.conn import get_conn

logger = logging.getLogger(__name__)

# Copies of evaluation-hook chats, which belong to the caller's TMS key and not to ours.
TEST_TENANT = "eval"


def hash_phone(phone: str, salt: str) -> str:
    """Hash a customer phone number using SHA-256 with the configured salt."""
    return hashlib.sha256(f"{salt}:{phone}".encode()).hexdigest()


def canonical_json(obj: Any) -> str:
    """Return canonical JSON per docs/API.md section 5."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _raw_without_pii(event: dict[str, Any]) -> str:
    """The event for `ndr.raw`; customer details belong only in pii_vault."""
    kept = {k: v for k, v in event.items() if k not in {"customer", "address"}}
    return json.dumps(kept, ensure_ascii=False)


def upsert_ndr_batch(
    events: list[dict[str, Any]],
    *,
    tenant: str = "default",
    phone_salt: str = "",
) -> tuple[int, int]:
    """Upsert a page of NDR events in batched statements (1 transaction per page).

    A parcel that fails again is chased again: a higher attempt_no reopens its resolved chat,
    and a new ndr_id for the same AWB closes the older chat.
    """
    ndr_rows: list[tuple[Any, ...]] = []
    pii_rows: list[tuple[Any, ...]] = []
    conv_rows: list[tuple[Any, ...]] = []
    now = now_ist()

    for event in events:
        if not isinstance(event, dict) or "ndr_id" not in event or "awb" not in event:
            continue
        try:
            ndr_id = str(event["ndr_id"])
            awb = str(event["awb"])
            brand = str(event.get("brand") or "")
            reason_code = str(event.get("reason_code") or "")
            attempt_no = int(event.get("attempt_no") or 1)
            attempted_at = datetime.fromisoformat(str(event["attempted_at"]))
            payment_mode = str(event.get("payment_mode") or "COD")
            cod_amount = int(event.get("cod_amount") or 0)

            address = event.get("address") or {}
            city = str(address.get("city") or "")
            pincode = str(address.get("pincode") or "")
            line1 = str(address.get("line1") or "")

            customer = event.get("customer") or {}
            name = str(customer.get("name") or "")
            phone = str(customer.get("phone") or "")
            preferred_language = customer.get("preferred_language")
            phone_h = hash_phone(phone, phone_salt)

            items = event.get("items") or []
            item_name = str(items[0].get("name") or "") if items else ""
            status = str(event.get("status") or "open")
            language = pick_language(preferred_language, city)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            # One bad event must not block the rest of the page, or the pages after it.
            logger.warning(
                json.dumps(
                    {
                        "event": "ndr_skipped",
                        "ndr_id": str(event["ndr_id"]),
                        "error": type(exc).__name__,
                    }
                )
            )
            continue

        ndr_rows.append(
            (
                ndr_id,
                awb,
                tenant,
                brand,
                reason_code,
                attempt_no,
                attempted_at,
                payment_mode,
                cod_amount,
                city,
                pincode,
                preferred_language,
                item_name,
                status,
                _raw_without_pii(event),
            )
        )
        pii_rows.append((ndr_id, phone, phone_h, name, line1))
        conv_rows.append((str(uuid.uuid4()), ndr_id, secrets.token_urlsafe(32), language, now))

    if not ndr_rows:
        return 0, 0

    with get_conn() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                # Runs before the upsert, which overwrites the attempt_no compared here.
                # Superseding the old booking lets the same day be booked again.
                cur.execute(
                    """
                    WITH reopened AS (
                        UPDATE conversation c
                        SET state = 'new', owner = 'bot', outcome = NULL, resolved_at = NULL,
                            reminded_at = NULL, auto_called_at = NULL, agent_state = NULL
                        FROM ndr n, unnest(%s::text[], %s::int[]) AS e (ndr_id, attempt_no)
                        WHERE n.ndr_id = c.ndr_id AND e.ndr_id = n.ndr_id
                          AND e.attempt_no > n.attempt_no
                          AND c.state = 'resolved' AND c.outcome IS DISTINCT FROM 'rto_initiated'
                        RETURNING c.ndr_id
                    )
                    UPDATE action_intent SET status = 'superseded'
                    WHERE ndr_id IN (SELECT ndr_id FROM reopened) AND status = 'confirmed'
                    """,
                    ([row[0] for row in ndr_rows], [row[5] for row in ndr_rows]),
                )
                cur.executemany(
                    """
                    INSERT INTO ndr (
                        ndr_id, awb, tenant, brand, reason_code, attempt_no, attempted_at,
                        payment_mode, cod_amount, city, pincode, preferred_language,
                        item_name, status, raw, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s::jsonb, now()
                    )
                    ON CONFLICT (ndr_id) DO UPDATE SET
                        brand = EXCLUDED.brand,
                        reason_code = EXCLUDED.reason_code,
                        attempt_no = EXCLUDED.attempt_no,
                        attempted_at = EXCLUDED.attempted_at,
                        payment_mode = EXCLUDED.payment_mode,
                        cod_amount = EXCLUDED.cod_amount,
                        city = EXCLUDED.city,
                        pincode = EXCLUDED.pincode,
                        preferred_language = EXCLUDED.preferred_language,
                        item_name = EXCLUDED.item_name,
                        status = EXCLUDED.status,
                        raw = EXCLUDED.raw,
                        updated_at = now()
                    """,
                    ndr_rows,
                )
                cur.executemany(
                    """
                    INSERT INTO pii_vault (ndr_id, phone, phone_hash, name, line1)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (ndr_id) DO UPDATE SET
                        phone = EXCLUDED.phone,
                        phone_hash = EXCLUDED.phone_hash,
                        name = EXCLUDED.name,
                        line1 = EXCLUDED.line1
                    """,
                    pii_rows,
                )
                cur.executemany(
                    """
                    INSERT INTO conversation (
                        id, ndr_id, token, language, state, owner, address_changes, created_at
                    ) VALUES (%s, %s, %s, %s, 'new', 'bot', 0, %s)
                    ON CONFLICT (ndr_id) DO NOTHING
                    """,
                    conv_rows,
                )
                created = max(0, cur.rowcount) if cur.rowcount != -1 else 0
                cur.execute(
                    """
                    UPDATE conversation c
                    SET state = 'closed', outcome = 'superseded'
                    FROM ndr old
                    JOIN ndr newer ON newer.tenant = old.tenant AND newer.awb = old.awb
                                  AND newer.attempted_at > old.attempted_at
                    WHERE old.ndr_id = c.ndr_id AND old.tenant = %s AND old.awb = ANY(%s)
                      AND c.owner = 'bot'
                      AND c.state IN ('new', 'contacted', 'awaiting_reply', 'awaiting_confirm')
                      AND COALESCE((c.agent_state->>'in_flight')::boolean, false) = false
                    """,
                    (tenant, [row[1] for row in ndr_rows]),
                )
    return len(ndr_rows), created


def close_missing_ndrs(tenant: str, open_ids: list[str], before: datetime) -> int:
    """Close stored NDRs the TMS no longer lists as open. One saved since `before` is left alone."""
    with get_conn() as conn:
        updated = conn.execute(
            """
            UPDATE ndr SET status = 'closed', updated_at = now()
            WHERE tenant = %s AND status = 'open' AND updated_at < %s AND ndr_id <> ALL(%s)
            """,
            (tenant, before, open_ids),
        )
    return updated.rowcount


RING_TIME = timedelta(minutes=2)

# A chat nobody has written in yet and the bot can still answer.
_UNUSED_SQL = """
    (c.state IN ('new', 'awaiting_reply') OR (c.state = 'desk' AND c.outcome = 'no_reply'))
    AND (c.lock_until IS NULL OR c.lock_until < now())
    AND NOT EXISTS (
        SELECT 1 FROM message m WHERE m.conversation_id = c.id AND m.author = 'customer'
    )
    AND NOT EXISTS (
        SELECT 1 FROM opt_out o JOIN pii_vault p ON p.phone_hash = o.phone_hash
        WHERE p.ndr_id = c.ndr_id
    )
"""


def mark_sample_ndrs(limit: int = 30) -> list[dict[str, Any]]:
    """Mark up to `limit` unused open NDRs as sample (newest second attempts first)."""
    with get_conn() as conn:
        with conn.transaction():
            rows = conn.execute(
                f"""
                SELECT n.ndr_id, n.awb, n.brand, n.item_name, n.city, n.reason_code,
                       c.language, c.token
                FROM ndr n
                JOIN conversation c ON c.ndr_id = n.ndr_id
                WHERE n.status = 'open' AND {_UNUSED_SQL}
                ORDER BY n.attempt_no DESC, n.attempted_at DESC, n.ndr_id ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
            if rows:
                ids = [r["ndr_id"] for r in rows]
                conn.execute(
                    "UPDATE ndr SET is_sample = true WHERE ndr_id = ANY(%s)",
                    (ids,),
                )
            return list(rows)


def reset_sample_chats() -> int:
    """Make used sample chats new again. Returns how many were reset.

    Opted-out and returned parcels stay shut, and an action still being sent is left alone.
    """
    with get_conn() as conn:
        with conn.transaction():
            ids = [
                r["id"]
                for r in conn.execute(
                    """
                    SELECT c.id FROM conversation c
                    JOIN ndr n ON n.ndr_id = c.ndr_id
                    WHERE n.is_sample AND c.state <> 'opted_out'
                      AND c.outcome IS DISTINCT FROM 'superseded'
                      AND EXISTS (SELECT 1 FROM message m WHERE m.conversation_id = c.id)
                      AND NOT EXISTS (
                          SELECT 1 FROM opt_out o JOIN pii_vault p ON p.phone_hash = o.phone_hash
                          WHERE p.ndr_id = c.ndr_id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM action_intent a WHERE a.awb = n.awb
                            AND (a.status IN ('approved', 'queued', 'sent')
                                 OR (a.status = 'confirmed' AND a.action->>'type' = 'rto'))
                      )
                    FOR UPDATE OF c
                    """
                ).fetchall()
            ]
            conn.execute("DELETE FROM message WHERE conversation_id = ANY(%s)", (ids,))
            conn.execute(
                """
                UPDATE action_intent SET status = 'superseded'
                WHERE conversation_id = ANY(%s) AND status = 'confirmed'
                """,
                (ids,),
            )
            conn.execute(
                """
                UPDATE conversation
                SET state = 'new', owner = 'bot', outcome = NULL, resolved_at = NULL,
                    reminded_at = NULL, auto_called_at = NULL, agent_state = NULL,
                    lock_by = NULL, lock_until = NULL, address_changes = 0
                WHERE id = ANY(%s)
                """,
                (ids,),
            )
    return len(ids)


def get_random_sample_token() -> str | None:
    """An unused sample chat, or any sample once all are used. First those that ask for a day,
    because the quick replies answer that question."""
    with get_conn() as conn:
        row = conn.execute(
            f"""
            SELECT c.token
            FROM ndr n
            JOIN conversation c ON c.ndr_id = n.ndr_id
            WHERE n.is_sample = true
            ORDER BY ({_UNUSED_SQL}) DESC,
                     n.reason_code IN ('CUSTOMER_NOT_REACHABLE', 'FUTURE_DELIVERY_REQUESTED') DESC,
                     random()
            LIMIT 1
            """
        ).fetchone()
        return str(row["token"]) if row else None


def list_unused_sample_tokens(language: str | None = None) -> list[str]:
    """Every sample chat that can still be called, in random order, or those in one language."""
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT c.token
            FROM ndr n
            JOIN conversation c ON c.ndr_id = n.ndr_id
            WHERE n.is_sample = true AND {_UNUSED_SQL}
              AND c.language = COALESCE(%s::text, c.language)
            ORDER BY random()
            """,
            (language,),
        ).fetchall()
        return [str(row["token"]) for row in rows]


def list_sample_previews(limit: int = 6) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT n.ndr_id, n.brand, n.item_name, n.cod_amount, n.reason_code,
                   n.attempt_no, c.language, c.token, c.state
            FROM ndr n
            JOIN conversation c ON c.ndr_id = n.ndr_id
            WHERE n.is_sample = true
            ORDER BY ({_UNUSED_SQL}) DESC, n.attempt_no DESC, n.attempted_at DESC, n.ndr_id ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return list(rows)


def get_conversation_by_token(token: str) -> dict[str, Any] | None:
    """Return conversation and non-PII verification card facts by chat token."""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT c.id, c.ndr_id, c.token, c.language, c.state, c.owner, c.outcome,
                   c.lock_until, c.address_changes, c.agent_state,
                   n.awb, n.brand, n.item_name, n.cod_amount, n.payment_mode,
                   n.reason_code, n.attempt_no, n.city, n.pincode, n.is_sample,
                   n.preferred_language,
                   EXISTS (
                       SELECT 1 FROM opt_out o
                       JOIN pii_vault p ON p.phone_hash = o.phone_hash
                       WHERE p.ndr_id = c.ndr_id
                   ) AS is_opted_out
            FROM conversation c
            JOIN ndr n ON n.ndr_id = c.ndr_id
            WHERE c.token = %s AND n.tenant <> %s
            """,
            (token, TEST_TENANT),
        ).fetchone()
        if not row:
            return None
        out = dict(row)
        out["id"] = str(out["id"])
        out["awb_last4"] = str(out["awb"])[-4:]
        return out


def list_messages(conversation_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, direction, author, text, created_at
            FROM message
            WHERE conversation_id = %s
            ORDER BY created_at ASC, id ASC
            """,
            (conversation_id,),
        ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "direction": r["direction"],
                "author": r["author"],
                "text": r["text"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]


def add_message(
    conversation_id: str,
    direction: str,
    author: str,
    text: str,
) -> dict[str, Any]:
    msg_id = str(uuid.uuid4())
    ts = now_ist()
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO message (
                    id, conversation_id, direction, author, text, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (msg_id, conversation_id, direction, author, text, ts),
            )
    return {
        "id": msg_id,
        "direction": direction,
        "author": author,
        "text": text,
        "created_at": ts,
    }


def start_conversation(conversation_id: str, first_text: str) -> bool:
    """Send the first message once. False if the chat page or scheduler already did."""
    ts = now_ist()
    with get_conn() as conn:
        with conn.transaction():
            updated = conn.execute(
                "UPDATE conversation SET state = 'awaiting_reply' WHERE id = %s AND state = 'new'",
                (conversation_id,),
            )
            if updated.rowcount != 1:
                return False
            conn.execute(
                """
                INSERT INTO message (
                    id, conversation_id, direction, author, text, created_at
                )
                VALUES (%s, %s, 'out', 'bot', %s, %s)
                """,
                (str(uuid.uuid4()), conversation_id, first_text, ts),
            )
    return True


def get_pii(ndr_id: str) -> dict[str, Any]:
    """Return raw PII, used only to mask it out of model payloads."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT name, phone, line1 FROM pii_vault WHERE ndr_id = %s",
            (ndr_id,),
        ).fetchone()
        return dict(row) if row else {}


def save_agent_turn(
    conversation_id: str,
    *,
    language: str,
    state: str,
    owner: str,
    outcome: str | None,
    address_changes: int,
    agent_state: dict[str, Any],
    loaded_lock_until: datetime | None,
    only_if_state: str | None = None,
) -> bool:
    """Persist one agent turn. False if it was out of date and nothing was saved.

    A STOP or desk takeover since the turn began wins, unless this turn is itself a STOP.
    `only_if_state` also skips the save if the writer got there first.
    """
    with get_conn() as conn:
        with conn.transaction():
            updated = conn.execute(
                """
                UPDATE conversation
                SET language = %s, state = %s, owner = %s, outcome = %s,
                    address_changes = %s, agent_state = %s::jsonb
                WHERE id = %s AND state = COALESCE(%s::text, state)
                  AND (%s::text = 'opted_out'
                       OR (state <> 'opted_out'
                           AND lock_until IS NOT DISTINCT FROM %s::timestamptz))
                """,
                (
                    language,
                    state,
                    owner,
                    outcome,
                    address_changes,
                    canonical_json(agent_state),
                    conversation_id,
                    only_if_state,
                    state,
                    loaded_lock_until,
                ),
            )
    return updated.rowcount == 1


def start_call(
    conversation_id: str, user: str, until: datetime, *, automatic: bool = False
) -> bool:
    """Ring a customer who has not replied and give the chat back to the bot. False if not allowed.

    An automatic call rings a chat once, only from the desk queue and only with nothing booked.

    `agent_state.ringing_until` is the ring; saving any later agent turn drops it.
    """
    now = now_ist()
    with get_conn() as conn:
        with conn.transaction():
            updated = conn.execute(
                """
                UPDATE conversation c
                SET owner = 'bot', lock_by = NULL, lock_until = NULL,
                    agent_state = COALESCE(c.agent_state, '{}'::jsonb)
                                  || jsonb_build_object('ringing_until', %s::text),
                    auto_called_at = CASE WHEN %s THEN %s ELSE c.auto_called_at END
                WHERE c.id = %s
                  AND (c.state IN ('awaiting_reply', 'awaiting_confirm')
                       OR (c.state = 'desk' AND c.outcome = 'no_reply'))
                  AND COALESCE((c.agent_state->>'in_flight')::boolean, false) = false
                  AND COALESCE((c.agent_state->>'ringing_until')::timestamptz <= %s, true)
                  AND (c.lock_by IS NULL OR c.lock_by = %s OR c.lock_until IS NULL
                       OR c.lock_until <= %s)
                  -- A sample booked before a demo reset stays closed in the TMS.
                  AND EXISTS (SELECT 1 FROM ndr n WHERE n.ndr_id = c.ndr_id
                              AND (n.status = 'open' OR n.is_sample))
                  AND (SELECT m.author FROM message m WHERE m.conversation_id = c.id
                       ORDER BY m.created_at DESC LIMIT 1) IS DISTINCT FROM 'customer'
                  AND NOT EXISTS (
                      SELECT 1 FROM opt_out o JOIN pii_vault p ON p.phone_hash = o.phone_hash
                      WHERE p.ndr_id = c.ndr_id
                  )
                  AND (NOT %s OR (
                      c.state = 'desk' AND c.auto_called_at IS NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM action_intent a WHERE a.ndr_id = c.ndr_id
                            AND a.status IN ('approved', 'queued', 'sent', 'confirmed')
                      )
                  ))
                """,
                (
                    until.isoformat(),
                    automatic,
                    now,
                    conversation_id,
                    now,
                    user,
                    now,
                    automatic,
                ),
            )
    return updated.rowcount == 1


def end_ring(conversation_id: str) -> bool:
    """The customer picked up or declined. False if nothing was ringing any more."""
    with get_conn() as conn:
        with conn.transaction():
            updated = conn.execute(
                """
                UPDATE conversation SET agent_state = agent_state - 'ringing_until'
                WHERE id = %s AND (agent_state->>'ringing_until')::timestamptz > %s
                """,
                (conversation_id, now_ist()),
            )
    return updated.rowcount == 1
