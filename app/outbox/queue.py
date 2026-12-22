from __future__ import annotations

import uuid
from typing import Any

from psycopg import errors as pg_errors

from app.clock import now_ist
from app.db.conn import get_conn
from app.policy.signing import canonical_json, compute_payload_hash, sign_intent

INTENT_TTL_SECONDS = 1800  # +30 min per docs/API.md section 5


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


def enqueue(
    conversation_id: str,
    ndr: dict[str, Any],
    action: dict[str, Any],
    *,
    key: str | None = None,
) -> dict[str, Any]:
    """Insert a signed `approved` intent into action_intent.

    If a live intent ('approved', 'queued', 'sent', 'confirmed') already exists for the
    same (ndr_id, payload_hash), return that existing intent without creating a duplicate.
    """
    intent = build_signed_intent(conversation_id, ndr, action, key=key)

    with get_conn() as conn:
        with conn.transaction():
            # Serialize per conversation: 'approved' rows are outside uq_action_intent_active,
            # so a double-tapped "yes" could otherwise insert two intents.
            conn.execute(
                "SELECT 1 FROM conversation WHERE id = %s FOR UPDATE", (str(conversation_id),)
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
            existing = conn.execute(
                """
                SELECT intent_id, conversation_id, ndr_id, awb, action, payload_hash,
                       exp, sig, status, attempts, last_status, last_error, created_at,
                       sent_at, confirmed_at
                FROM action_intent
                WHERE ndr_id = %s AND payload_hash = %s
                  AND status IN ('approved', 'queued', 'sent', 'confirmed')
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (intent["ndr_id"], intent["payload_hash"]),
            ).fetchone()
            if existing:
                row = dict(existing)
                row["intent_id"] = str(row["intent_id"])
                row["conversation_id"] = str(row["conversation_id"])
                row["action"] = dict(row["action"])
                return row

            try:
                conn.execute(
                    """
                    INSERT INTO action_intent (
                        intent_id, conversation_id, ndr_id, awb, action,
                        payload_hash, exp, sig, status, attempts, created_at
                    ) VALUES (
                        %s, %s, %s, %s, %s::jsonb,
                        %s, %s, %s, 'approved', 0, %s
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
