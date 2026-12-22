from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from typing import Any

from app.agent.parser import pick_language
from app.clock import now_ist
from app.db.conn import get_conn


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


def _upsert_one_with_conn(
    conn: Any,
    event: dict[str, Any],
    *,
    tenant: str,
    phone_salt: str,
) -> tuple[bool, str]:
    ndr_id = str(event["ndr_id"])
    awb = str(event["awb"])
    brand = str(event.get("brand") or "")
    reason_code = str(event.get("reason_code") or "")
    attempt_no = int(event.get("attempt_no") or 1)
    attempted_at = event["attempted_at"]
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

    conn.execute(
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
        ),
    )

    conn.execute(
        """
        INSERT INTO pii_vault (ndr_id, phone, phone_hash, name, line1)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (ndr_id) DO UPDATE SET
            phone = EXCLUDED.phone,
            phone_hash = EXCLUDED.phone_hash,
            name = EXCLUDED.name,
            line1 = EXCLUDED.line1
        """,
        (ndr_id, phone, phone_h, name, line1),
    )

    existing = conn.execute(
        "SELECT id FROM conversation WHERE ndr_id = %s",
        (ndr_id,),
    ).fetchone()
    if existing:
        return False, str(existing["id"])

    conv_id = str(uuid.uuid4())
    token = secrets.token_urlsafe(32)
    conn.execute(
        """
        INSERT INTO conversation (
            id, ndr_id, token, language, state, owner, address_changes, created_at
        ) VALUES (%s, %s, %s, %s, 'new', 'bot', 0, %s)
        """,
        (conv_id, ndr_id, token, language, now_ist()),
    )
    return True, conv_id


def upsert_ndr_event(
    event: dict[str, Any],
    *,
    tenant: str = "default",
    phone_salt: str = "",
) -> tuple[bool, str]:
    """Upsert an NDR event, its PII vault row, and ensure a conversation exists."""
    with get_conn() as conn:
        with conn.transaction():
            return _upsert_one_with_conn(conn, event, tenant=tenant, phone_salt=phone_salt)


def upsert_ndr_batch(
    events: list[dict[str, Any]],
    *,
    tenant: str = "default",
    phone_salt: str = "",
) -> tuple[int, int]:
    """Upsert a page of NDR events in 3 batched statements (1 transaction per page)."""
    ndr_rows: list[tuple[Any, ...]] = []
    pii_rows: list[tuple[Any, ...]] = []
    conv_rows: list[tuple[Any, ...]] = []
    now = now_ist()

    for event in events:
        if not isinstance(event, dict) or "ndr_id" not in event or "awb" not in event:
            continue
        ndr_id = str(event["ndr_id"])
        awb = str(event["awb"])
        brand = str(event.get("brand") or "")
        reason_code = str(event.get("reason_code") or "")
        attempt_no = int(event.get("attempt_no") or 1)
        attempted_at = event["attempted_at"]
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
    return len(ndr_rows), created


def count_ndrs() -> int:
    with get_conn() as conn:
        row = conn.execute("SELECT count(*) AS cnt FROM ndr").fetchone()
        return int(row["cnt"]) if row else 0


def mark_sample_ndrs(limit: int = 30) -> list[dict[str, Any]]:
    """Mark up to `limit` open NDRs as sample (newest second attempts first)."""
    with get_conn() as conn:
        with conn.transaction():
            rows = conn.execute(
                """
                SELECT n.ndr_id, n.awb, n.brand, n.item_name, n.city, n.reason_code,
                       c.language, c.token
                FROM ndr n
                JOIN conversation c ON c.ndr_id = n.ndr_id
                WHERE n.status = 'open'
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


def get_random_sample_token() -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT c.token
            FROM ndr n
            JOIN conversation c ON c.ndr_id = n.ndr_id
            WHERE n.is_sample = true
            ORDER BY random()
            LIMIT 1
            """
        ).fetchone()
        return str(row["token"]) if row else None


def list_sample_previews(limit: int = 6) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT n.ndr_id, n.brand, n.item_name, n.cod_amount, n.reason_code,
                   n.attempt_no, c.language, c.token, c.state
            FROM ndr n
            JOIN conversation c ON c.ndr_id = n.ndr_id
            WHERE n.is_sample = true
            ORDER BY n.attempt_no DESC, n.attempted_at DESC, n.ndr_id ASC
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
                   n.reason_code, n.attempt_no, n.city, n.is_sample, n.preferred_language,
                   EXISTS (
                       SELECT 1 FROM opt_out o
                       JOIN pii_vault p ON p.phone_hash = o.phone_hash
                       WHERE p.ndr_id = c.ndr_id
                   ) AS is_opted_out
            FROM conversation c
            JOIN ndr n ON n.ndr_id = c.ndr_id
            WHERE c.token = %s
            """,
            (token,),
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


def update_conversation_state(
    conversation_id: str,
    state: str,
    *,
    outcome: str | None = None,
    resolved: bool = False,
) -> None:
    with get_conn() as conn:
        with conn.transaction():
            if resolved:
                conn.execute(
                    """
                    UPDATE conversation
                    SET state = %s, outcome = %s, resolved_at = %s
                    WHERE id = %s
                    """,
                    (state, outcome, now_ist(), conversation_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE conversation
                    SET state = %s, outcome = COALESCE(%s, outcome)
                    WHERE id = %s
                    """,
                    (state, outcome, conversation_id),
                )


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
    only_if_state: str | None = None,
) -> None:
    """Persist one agent turn. `only_if_state` skips the save if the writer got there first."""
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                """
                UPDATE conversation
                SET language = %s, state = %s, owner = %s, outcome = %s,
                    address_changes = %s, agent_state = %s::jsonb
                WHERE id = %s AND state = COALESCE(%s::text, state)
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
                ),
            )


def mark_intent_confirmed(intent_id: str, http_status: int) -> None:
    ts = now_ist()
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                """
                UPDATE action_intent
                SET status = 'confirmed', attempts = attempts + 1,
                    last_status = %s, sent_at = %s, confirmed_at = %s
                WHERE intent_id = %s
                """,
                (http_status, ts, ts, intent_id),
            )
