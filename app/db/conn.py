from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import get_settings

Pool = ConnectionPool[psycopg.Connection[dict[str, Any]]]

_pool: Pool | None = None
_pool_lock = threading.Lock()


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


def _new_pool(url: str) -> Pool:
    """Open connections kept for reuse: a new one costs several round trips to Neon.

    Disables server-side prepared statements (prepare_threshold=None) because
    Neon's pooled endpoint runs PgBouncer in transaction mode.
    """
    return ConnectionPool(
        url,
        min_size=1,
        max_size=10,
        timeout=10,
        open=True,
        check=ConnectionPool.check_connection,
        kwargs={
            "row_factory": dict_row,
            "prepare_threshold": None,
            "connect_timeout": 10,
            "autocommit": True,
        },
    )


@contextmanager
def get_conn() -> Iterator[psycopg.Connection[dict[str, Any]]]:
    """Borrow a connection for application queries.

    Autocommit saves a BEGIN and COMMIT round trip per read, so wrap writes that belong
    together in `conn.transaction()`.
    """
    global _pool
    with _pool_lock:  # the background loops all start at once
        if _pool is None:
            _pool = _new_pool(_require_pooled_url())
        pool = _pool
    with pool.connection() as conn:
        yield conn


def close_pool() -> None:
    """Close the shared connections at shutdown."""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.close()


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
