from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from app.config import get_settings


def _require_pooled_url() -> str:
    url = get_settings().DATABASE_URL
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    return url


def _require_direct_url() -> str:
    settings = get_settings()
    url = settings.DATABASE_URL_UNPOOLED or settings.DATABASE_URL
    if not url:
        raise RuntimeError("DATABASE_URL_UNPOOLED (or DATABASE_URL) is not configured")
    return url


@contextmanager
def get_conn() -> Iterator[psycopg.Connection[dict[str, Any]]]:
    """Open a pooled Neon Postgres connection for application queries.

    Disables server-side prepared statements (prepare_threshold=None) because
    Neon's pooled endpoint runs PgBouncer in transaction mode.
    """
    with psycopg.connect(
        _require_pooled_url(),
        row_factory=dict_row,
        prepare_threshold=None,
        connect_timeout=10,
    ) as conn:
        yield conn


@contextmanager
def get_direct_conn() -> Iterator[psycopg.Connection[dict[str, Any]]]:
    """Open a direct (unpooled) Neon Postgres connection for migrations and DDL."""
    with psycopg.connect(
        _require_direct_url(),
        row_factory=dict_row,
        connect_timeout=10,
    ) as conn:
        yield conn


def check_db() -> bool:
    """Return True if the pooled Neon Postgres endpoint answers SELECT 1."""
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row["ok"] == 1)
    except Exception:
        return False
