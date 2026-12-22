from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from app.security.audit import GENESIS_HASH, compute_row_hash, verify_chain

TEST_KEY = "test-audit-chain-key-0123456789"


def _build_chain(n: int = 3) -> list[dict]:
    rows = []
    prev = GENESIS_HASH
    for i in range(1, n + 1):
        ts_iso = f"2026-12-22T12:00:0{i}+05:30"
        data_hash = hashlib.sha256(f"data-{i}".encode()).hexdigest()
        rh = compute_row_hash(
            prev,
            ts_iso=ts_iso,
            actor="system",
            event=f"evt_{i}",
            ref=f"ref_{i}",
            data_hash=data_hash,
            key=TEST_KEY,
        )
        rows.append(
            {
                "seq": i,
                "ts": ts_iso,
                "actor": "system",
                "event": f"evt_{i}",
                "ref": f"ref_{i}",
                "data_hash": data_hash,
                "prev_hash": prev,
                "row_hash": rh,
            }
        )
        prev = rh
    return rows


def test_audit_chain_verifies_and_detects_tamper() -> None:
    rows = _build_chain(4)
    assert verify_chain(rows, key=TEST_KEY) == {"ok": True, "rows": 4, "first_break": None}

    # Edit row 2's event -> verify reports first_break=2
    rows[1]["event"] = "tampered_event"
    res = verify_chain(rows, key=TEST_KEY)
    assert res == {"ok": False, "rows": 4, "first_break": 2}


def test_audit_chain_verifies_when_postgres_returns_utc() -> None:
    rows = _build_chain(3)
    for row in rows:
        row["ts"] = datetime.fromisoformat(row["ts"]).astimezone(UTC)
    assert verify_chain(rows, key=TEST_KEY)["ok"] is True
