from __future__ import annotations

import uuid
from typing import Any

from psycopg import errors as pg_errors

from app.clock import now_ist
from app.db.conn import get_conn
from app.policy.gate import find_conflict
from app.policy.signing import canonical_json, compute_payload_hash, sign_intent

INTENT_TTL_SECONDS = 1800  # +30 min per docs/API.md section 5

# Slots replaced in this round. A repeat failure or a demo reset also marks bookings superseded:
# those are older than the failed attempt or than the chat's first message.
_REPLACED_SLOT_SQL = """
    status = 'superseded' AND action->>'type' = 'reattempt'
    AND created_at >= GREATEST(
        (SELECT n.attempted_at FROM ndr n WHERE n.ndr_id = action_intent.ndr_id),
        (SELECT min(m.created_at) FROM message m
         WHERE m.conversation_id = action_intent.conversation_id)
    )
"""


class ActionConflict(Exception):
    """Another action on the same shipment rules this one out."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def build_signed_intent(
    conversation_id: str,
    ndr: dict[str, Any],
    action: dict[str, Any],
    *,
    intent_id: str | None = None,
    key: str | None = None,
) -> dict[str, Any]:
    """Construct and HMAC-sign an action intent ready for the outbox."""
    now = now_ist()
    iid = intent_id or str(uuid.uuid4())
    payload_hash = compute_payload_hash(action)
    exp = int(now.timestamp()) + INTENT_TTL_SECONDS
    intent: dict[str, Any] = {
        "intent_id": iid,
        "conversation_id": str(conversation_id),
        "ndr_id": str(ndr["ndr_id"]),
        "awb": str(ndr["awb"]),
        "action": dict(action),
        "payload_hash": payload_hash,
        "exp": exp,
        "status": "approved",
        "attempts": 0,
        "last_status": None,
        "last_error": None,
        "created_at": now,
    }
    intent["sig"] = sign_intent(intent, key=key)
    return intent


def past_actions(ndr_id: str) -> list[dict[str, Any]]:
    """What was already done for this NDR, oldest first, as `find_conflict` reads it."""
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT action, status FROM action_intent
            WHERE ndr_id = %s AND action->>'type' <> 'opt_out'
              AND (status = 'confirmed' OR ({_REPLACED_SLOT_SQL}))
            ORDER BY confirmed_at
            """,
            (ndr_id,),
        ).fetchall()
    return [{"action": dict(r["action"]), "status": r["status"]} for r in rows]


def enqueue(
    conversation_id: str,
    ndr: dict[str, Any],
    action: dict[str, Any],
    *,
    created_by: str | None = None,
    key: str | None = None,
) -> dict[str, Any]:
    """Insert a signed `approved` intent into action_intent.

    If a live intent ('approved', 'queued', 'sent', 'confirmed') already exists for the
    same (ndr_id, payload_hash), return that existing intent without creating a duplicate.
    `created_by` is the desk user, or None when the customer asked. It is stored, not signed.
    Raises ActionConflict if a different live intent on the shipment rules this one out.
    """
    intent = build_signed_intent(conversation_id, ndr, action, key=key)

    with get_conn() as conn:
        with conn.transaction():
            # Serialize per parcel: 'approved' rows are outside uq_action_intent_active,
            # so a double-tapped "yes" could otherwise insert two intents.
            conn.execute(
                """
                SELECT 1 FROM conversation c JOIN ndr n ON n.ndr_id = c.ndr_id
                WHERE n.awb = %s ORDER BY c.id FOR UPDATE OF c
                """,
                (intent["awb"],),
            )
            if action.get("type") == "opt_out":
                conn.execute(
                    """
                    INSERT INTO opt_out (phone_hash)
                    SELECT phone_hash FROM pii_vault WHERE ndr_id = %s AND phone <> ''
                    ON CONFLICT DO NOTHING
                    """,
                    (intent["ndr_id"],),
                )
            # Reject any superseded proposed rows for this conversation.
            conn.execute(
                """
                UPDATE action_intent
                SET status = 'rejected'
                WHERE conversation_id = %s AND status = 'proposed'
                """,
                (str(conversation_id),),
            )
            # A parcel can have an older NDR: its returns and unsent actions still count.
            live = conn.execute(
                f"""
                SELECT intent_id, conversation_id, ndr_id, awb, action, payload_hash,
                       exp, sig, status, attempts, last_status, last_error, created_at,
                       sent_at, confirmed_at
                FROM action_intent
                WHERE awb = %s
                  AND ((status IN ('approved', 'queued', 'sent', 'confirmed')
                        AND (ndr_id = %s OR status <> 'confirmed' OR action->>'type' = 'rto'))
                       OR (ndr_id = %s AND {_REPLACED_SLOT_SQL}))
                ORDER BY created_at ASC
                """,
                (intent["awb"], intent["ndr_id"], intent["ndr_id"]),
            ).fetchall()
            key_fields = (intent["ndr_id"], intent["payload_hash"])
            same = [
                r
                for r in live
                if (r["ndr_id"], r["payload_hash"]) == key_fields and r["status"] != "superseded"
            ]
            others = [r for r in live if r not in same]
            conflict = find_conflict(str(action["type"]), others, by_desk=created_by is not None)
            if conflict:
                raise ActionConflict(conflict)
            if same:
                row = dict(same[0])
                row["intent_id"] = str(row["intent_id"])
                row["conversation_id"] = str(row["conversation_id"])
                row["action"] = dict(row["action"])
                return row

            # An attempt that failed may still have reached the TMS (lost reply), so the same
            # action goes out again under its first Idempotency-Key, never a new one.
            prior = conn.execute(
                """
                SELECT intent_id FROM action_intent
                WHERE ndr_id = %s AND payload_hash = %s
                  AND status IN ('failed', 'rejected') AND sent_at IS NOT NULL
                ORDER BY created_at DESC LIMIT 1
                """,
                key_fields,
            ).fetchone()
            if prior:
                intent = build_signed_intent(
                    conversation_id, ndr, action, intent_id=str(prior["intent_id"]), key=key
                )
                # sent_at stays: it records that this key has been used.
                conn.execute(
                    """
                    UPDATE action_intent
                    SET conversation_id = %s, awb = %s, action = %s::jsonb, exp = %s, sig = %s,
                        status = 'approved', attempts = 0, last_status = NULL,
                        last_error = NULL, created_at = %s, created_by = %s
                    WHERE intent_id = %s
                    """,
                    (
                        intent["conversation_id"],
                        intent["awb"],
                        canonical_json(intent["action"]),
                        intent["exp"],
                        intent["sig"],
                        intent["created_at"],
                        created_by,
                        intent["intent_id"],
                    ),
                )
                return intent

            try:
                conn.execute(
                    """
                    INSERT INTO action_intent (
                        intent_id, conversation_id, ndr_id, awb, action,
                        payload_hash, exp, sig, status, attempts, created_at,
                        created_by
                    ) VALUES (
                        %s, %s, %s, %s, %s::jsonb,
                        %s, %s, %s, 'approved', 0, %s, %s
                    )
                    """,
                    (
                        intent["intent_id"],
                        intent["conversation_id"],
                        intent["ndr_id"],
                        intent["awb"],
                        canonical_json(intent["action"]),
                        intent["payload_hash"],
                        intent["exp"],
                        intent["sig"],
                        intent["created_at"],
                        created_by,
                    ),
                )
            except pg_errors.UniqueViolation:
                # Race on uq_action_intent_active: return the winning row.
                winner = conn.execute(
                    """
                    SELECT intent_id, conversation_id, ndr_id, awb, action, payload_hash,
                           exp, sig, status, attempts, last_status, last_error, created_at,
                           sent_at, confirmed_at
                    FROM action_intent
                    WHERE ndr_id = %s AND payload_hash = %s
                      AND status IN ('queued', 'sent', 'confirmed')
                    LIMIT 1
                    """,
                    (intent["ndr_id"], intent["payload_hash"]),
                ).fetchone()
                if winner:
                    row = dict(winner)
                    row["intent_id"] = str(row["intent_id"])
                    row["conversation_id"] = str(row["conversation_id"])
                    row["action"] = dict(row["action"])
                    return row
                raise

    return intent
