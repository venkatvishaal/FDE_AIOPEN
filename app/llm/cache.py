from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any

from app.clock import now_ist
from app.db.conn import get_conn


def prompt_hash(masked_prompt: str, model: str) -> str:
    """Compute SHA-256 key over masked prompt and model name."""
    raw = f"{model}\n{masked_prompt}".encode()
    return hashlib.sha256(raw).hexdigest()


class MemoryLLMCache:
    """In-memory cache and usage counter for tests, evals, and offline runs."""

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls_today: int = 0
        self._calls_by_model: Counter[str] = Counter()
        self.cache_hits: int = 0
        self.in_tokens: int = 0
        self.out_tokens: int = 0

    def get(self, p_hash: str, model: str) -> dict[str, Any] | None:
        hit = self._store.get((p_hash, model))
        if hit is not None:
            self.cache_hits += 1
        return dict(hit) if hit is not None else None

    def set(self, p_hash: str, model: str, response: dict[str, Any]) -> None:
        self._store[(p_hash, model)] = dict(response)

    def count_today(self, model: str | None = None) -> int:
        """Calls made today, by one model or by all of them."""
        return self.calls_today if model is None else self._calls_by_model[model]

    def record_usage(self, model: str, in_tokens: int, out_tokens: int, *, cached: bool) -> None:
        self.in_tokens += in_tokens
        self.out_tokens += out_tokens
        if not cached:
            self.calls_today += 1
            self._calls_by_model[model] += 1


class PostgresLLMCache:
    """Postgres-backed cache (`llm_cache`) and usage tracker (`llm_usage`)."""

    def get(self, p_hash: str, model: str) -> dict[str, Any] | None:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT response FROM llm_cache WHERE prompt_hash = %s AND model = %s",
                (p_hash, model),
            ).fetchone()
            return dict(row["response"]) if row else None

    def set(self, p_hash: str, model: str, response: dict[str, Any]) -> None:
        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO llm_cache (prompt_hash, model, response, created_at)
                    VALUES (%s, %s, %s::jsonb, %s)
                    ON CONFLICT (prompt_hash, model) DO NOTHING
                    """,
                    (p_hash, model, json.dumps(response, ensure_ascii=False), now_ist()),
                )

    def count_today(self, model: str | None = None) -> int:
        """Calls made today, by one model or by all of them."""
        start_of_day = now_ist().replace(hour=0, minute=0, second=0, microsecond=0)
        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT count(*) AS cnt FROM llm_usage
                WHERE ts >= %s AND cached = false AND model = COALESCE(%s::text, model)
                """,
                (start_of_day, model),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def record_usage(self, model: str, in_tokens: int, out_tokens: int, *, cached: bool) -> None:
        with get_conn() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO llm_usage (ts, model, in_tokens, out_tokens, cached)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (now_ist(), model, in_tokens, out_tokens, cached),
                )
