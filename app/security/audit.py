from __future__ import annotations

import hashlib
import hmac
from collections.abc import Sequence
from typing import Any

from app.clock import IST, now_ist
from app.config import get_settings
from app.db.conn import get_conn
from app.policy.signing import canonical_json

GENESIS_HASH = "0" * 64


def _resolve_key(key: str | None) -> bytes:
    raw = key if key is not None else get_settings().AUDIT_CHAIN_KEY
    if not raw:
        raw = "dev-audit-key-unset"
    return raw.encode("utf-8")


def compute_row_hash(
    prev_hash: str,
    *,
    ts_iso: str,
    actor: str,
    event: str,
    ref: str,
    data_hash: str,
    key: str | None = None,
) -> str:
    """HMAC-SHA256(AUDIT_CHAIN_KEY, prev_hash + canonical row) per docs/SECURITY.md S10."""
    canonical_row = canonical_json(
        {
            "ts": ts_iso,
            "actor": actor,
            "event": event,
            "ref": ref,
            "data_hash": data_hash,
        }
    )
    msg = f"{prev_hash}{canonical_row}".encode()
    return hmac.new(_resolve_key(key), msg, hashlib.sha256).hexdigest()


def verify_chain(rows: Sequence[dict[str, Any]], *, key: str | None = None) -> dict[str, Any]:
    """Recompute the HMAC chain across rows ordered by seq ascending."""
    prev_hash = GENESIS_HASH
    for idx, row in enumerate(rows):
        seq = int(row.get("seq", idx + 1))
        if row.get("prev_hash") != prev_hash:
            return {"ok": False, "rows": len(rows), "first_break": seq}
        ts = row["ts"]
        # Rows are hashed in IST; Postgres returns them in the session time zone.
        ts_iso = ts.astimezone(IST).isoformat() if hasattr(ts, "astimezone") else str(ts)
        expected = compute_row_hash(
            prev_hash,
            ts_iso=ts_iso,
            actor=str(row["actor"]),
            event=str(row["event"]),
            ref=str(row["ref"]),
            data_hash=str(row["data_hash"]),
            key=key,
        )
        if not hmac.compare_digest(str(row.get("row_hash") or ""), expected):
            return {"ok": False, "rows": len(rows), "first_break": seq}
        prev_hash = expected
    return {"ok": True, "rows": len(rows), "first_break": None}


def append(
    event: str,
    ref: str,
    data: dict[str, Any] | None = None,
    *,
    actor: str = "system",
    key: str | None = None,
) -> dict[str, Any]:
    """Append a hash-chained audit row to audit_log."""
    ts = now_ist()
    ts_iso = ts.isoformat()
    data_hash = hashlib.sha256(canonical_json(data or {}).encode("utf-8")).hexdigest()

    with get_conn() as conn:
        with conn.transaction():
            # One appender at a time, or two rows chain to the same parent.
            conn.execute("SELECT pg_advisory_xact_lock(7001)")
            last = conn.execute(
                "SELECT row_hash FROM audit_log ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last["row_hash"]) if last else GENESIS_HASH
            row_hash = compute_row_hash(
                prev_hash,
                ts_iso=ts_iso,
                actor=actor,
                event=event,
                ref=ref,
                data_hash=data_hash,
                key=key,
            )
            inserted = conn.execute(
                """
                INSERT INTO audit_log (ts, actor, event, ref, data_hash, prev_hash, row_hash)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING seq
                """,
                (ts_iso, actor, event, ref, data_hash, prev_hash, row_hash),
            ).fetchone()
    return {
        "seq": int(inserted["seq"]) if inserted else 0,
        "ts": ts_iso,
        "actor": actor,
        "event": event,
        "ref": ref,
        "data_hash": data_hash,
        "prev_hash": prev_hash,
        "row_hash": row_hash,
    }


def verify_db(*, key: str | None = None) -> dict[str, Any]:
    """Load all audit_log rows ordered by seq and verify the HMAC chain."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT seq, ts, actor, event, ref, data_hash, prev_hash, row_hash
            FROM audit_log
            ORDER BY seq ASC
            """
        ).fetchall()
    return verify_chain([dict(r) for r in rows], key=key)
