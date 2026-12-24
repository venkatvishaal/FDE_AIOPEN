from __future__ import annotations

from typing import Any


class MemoryOutboxStore:
    """Signed outbox kept in memory, for replay runs and the evaluation hooks."""

    def __init__(self) -> None:
        self.intents: dict[str, dict[str, Any]] = {}
        self.next_due: dict[str, float] = {}
        self.rejected: int = 0
        self.failed: int = 0

    def add(self, intent: dict[str, Any]) -> None:
        self.intents[intent["intent_id"]] = dict(intent)

    def fetch_due(self, now_ts: float, limit: int = 500) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for iid, r in self.intents.items()
            if r["status"] in {"approved", "queued"} and self.next_due.get(iid, 0.0) <= now_ts
        ]
        return rows[:limit]

    def mark_rejected(self, intent: dict[str, Any], reason: str) -> None:
        self.intents[intent["intent_id"]]["status"] = "rejected"
        self.intents[intent["intent_id"]]["last_error"] = reason
        self.rejected += 1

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
        row = self.intents[iid]
        row["status"] = "queued"
        row["attempts"] = attempts
        row["last_status"] = last_status
        row["last_error"] = last_error
        self.next_due[iid] = next_due_ts

    def mark_failed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        last_status: int | None,
        last_error: str,
    ) -> None:
        row = self.intents[intent["intent_id"]]
        row["status"] = "failed"
        row["attempts"] = attempts
        row["last_status"] = last_status
        row["last_error"] = last_error
        self.failed += 1

    def mark_confirmed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        http_status: int,
    ) -> None:
        row = self.intents[intent["intent_id"]]
        row["status"] = "confirmed"
        row["attempts"] = attempts
        row["last_status"] = http_status
        row["last_error"] = None
        for other in self.intents.values():
            if (
                other is not row
                and other["ndr_id"] == row["ndr_id"]
                and other["status"] == "confirmed"
                and other["action"]["type"] == row["action"]["type"]
            ):
                other["status"] = "superseded"
