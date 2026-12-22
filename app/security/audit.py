from __future__ import annotations

import hashlib
from typing import Any

from app.clock import now_ist
from app.db.conn import get_conn
from app.policy.signing import canonical_json


def append(
    event: str,
    ref: str,
    data: dict[str, Any] | None = None,
    *,
    actor: str = "system",
) -> None:
    """Insert an audit row (stub for phase 02; HMAC prev-hash chaining added in phase 05)."""
    payload_str = canonical_json(data or {})
    data_hash = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
    prev_hash = "phase-02-stub"
    row_hash = hashlib.sha256(f"{prev_hash}:{event}:{ref}:{data_hash}".encode()).hexdigest()
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO audit_log (ts, actor, event, ref, data_hash, prev_hash, row_hash)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (now_ist(), actor, event, ref, data_hash, prev_hash, row_hash),
            )
