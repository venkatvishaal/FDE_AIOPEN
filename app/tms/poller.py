from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any

from app.clock import now_ist
from app.config import get_settings
from app.db.repo import close_missing_ndrs, upsert_ndr_batch
from app.tms.client import TMSClient, get_tms_client
from app.tms.fake import FakeTMS

logger = logging.getLogger(__name__)

# 2,000 NDRs / 50 per page = 40 pages. 2.5s spacing keeps polling <= 24 req/min (< 28 cap).
PAGE_INTERVAL_SECONDS = 2.5

# Hash of each page as last saved. Saving 2,000 unchanged rows every cycle would use most of the
# free database traffic (5 GB a month).
_saved_pages: dict[int, str] = {}

# Start time and ids of the last full poll. An NDR closes only after two full polls miss it, because
# one can slip between pages while the list moves.
_last_poll: tuple[datetime, set[str]] | None = None


def _extract_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("items", "data", "ndrs"):
        val = payload.get(key)
        if isinstance(val, list):
            return val
    return []


def run_once(
    *,
    client: TMSClient | FakeTMS | None = None,
    page_delay_sec: float = PAGE_INTERVAL_SECONDS,
    max_pages: int | None = None,
) -> dict[str, int]:
    """Fetch open NDR pages until next_page is null and upsert into Postgres."""
    global _last_poll
    import time

    settings = get_settings()
    tms = client or get_tms_client()
    tenant = "default"
    page: int | None = 1
    pages_fetched = 0
    seen = 0
    created = 0
    closed = 0
    started = now_ist()
    open_ids: set[str] = set()

    while page is not None:
        if max_pages is not None and pages_fetched >= max_pages:
            break
        if pages_fetched > 0 and page_delay_sec > 0:
            time.sleep(page_delay_sec)

        payload = tms.list_ndrs(status="open", page=page, per_page=50)
        items = _extract_items(payload)
        pages_fetched += 1
        open_ids.update(str(i["ndr_id"]) for i in items if isinstance(i, dict) and "ndr_id" in i)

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

    # An empty list is more likely a TMS fault than 2,000 deliveries, so it closes nothing.
    if page is None and open_ids:
        if _last_poll is not None:
            closed = close_missing_ndrs(tenant, list(open_ids | _last_poll[1]), _last_poll[0])
        _last_poll = (started, open_ids)
        for old_page in [p for p in _saved_pages if p > pages_fetched]:
            del _saved_pages[old_page]

    stats = {
        "pages": pages_fetched,
        "seen": seen,
        "created_conversations": created,
        "closed": closed,
    }
    logger.info(json.dumps({"event": "poll_complete", **stats}))
    return stats
