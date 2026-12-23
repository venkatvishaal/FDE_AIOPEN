from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

from app.config import get_settings
from app.db.repo import upsert_ndr_batch
from app.tms.client import TMSClient

logger = logging.getLogger(__name__)

# 2,000 NDRs / 50 per page = 40 pages. 2.5s spacing keeps polling <= 24 req/min (< 28 cap).
PAGE_INTERVAL_SECONDS = 2.5

# Hash of each page as last saved. Saving 2,000 unchanged rows every cycle would use most of the
# free database traffic (5 GB a month).
_saved_pages: dict[int, str] = {}


def _extract_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("items", "data", "ndrs"):
        val = payload.get(key)
        if isinstance(val, list):
            return val
    return []


def run_once(
    *,
    client: TMSClient | None = None,
    page_delay_sec: float = PAGE_INTERVAL_SECONDS,
    max_pages: int | None = None,
) -> dict[str, int]:
    """Fetch open NDR pages until next_page is null and upsert into Postgres."""
    import time

    settings = get_settings()
    tms = client or TMSClient()
    tenant = "default"
    page: int | None = 1
    pages_fetched = 0
    seen = 0
    created = 0

    while page is not None:
        if max_pages is not None and pages_fetched >= max_pages:
            break
        if pages_fetched > 0 and page_delay_sec > 0:
            time.sleep(page_delay_sec)

        payload = tms.list_ndrs(status="open", page=page, per_page=50)
        items = _extract_items(payload)
        pages_fetched += 1

        digest = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
        if _saved_pages.get(page) == digest:
            seen += len(items)
        else:
            batch_seen, batch_created = upsert_ndr_batch(
                items,
                tenant=tenant,
                phone_salt=settings.PII_HASH_SALT,
            )
            _saved_pages[page] = digest
            seen += batch_seen
            created += batch_created

        next_page = payload.get("next_page")
        page = int(next_page) if next_page is not None else None

    stats = {"pages": pages_fetched, "seen": seen, "created_conversations": created}
    logger.info(json.dumps({"event": "poll_complete", **stats}))
    return stats


async def poll_loop(interval_seconds: int = 60) -> None:
    """Background loop running run_once() every interval_seconds after completion."""
    lock = asyncio.Lock()
    while True:
        try:
            async with lock:
                await asyncio.to_thread(run_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(json.dumps({"event": "poll_error", "error": type(exc).__name__}))
        await asyncio.sleep(interval_seconds)
