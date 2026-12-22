from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from app.config import get_settings
from app.db.repo import upsert_ndr_batch
from app.tms.client import get_tms_client

logger = logging.getLogger(__name__)
router = APIRouter()


class WebhookResponse(BaseModel):
    accepted: bool
    awb: str | None = None


def _sync_single_awb(awb: str) -> None:
    """Re-read the shipment's NDR event directly from TMS. Never trusts webhook body fields."""
    settings = get_settings()
    try:
        client = get_tms_client()
        payload = client.list_ndrs(status="open", page=1, per_page=50, awb=awb)
        items = payload.get("data") or payload.get("items") or []
        if isinstance(items, list) and items:
            upsert_ndr_batch(items, tenant="default", phone_salt=settings.PII_HASH_SALT)
            logger.info(json.dumps({"event": "webhook_synced", "awb": awb, "count": len(items)}))
    except Exception as exc:
        logger.warning(
            json.dumps({"event": "webhook_sync_error", "awb": awb, "error": type(exc).__name__})
        )


@router.post("/webhooks/tms/{hook_token}", status_code=202, response_model=WebhookResponse)
async def tms_webhook(
    hook_token: str,
    request: Request,
    background_tasks: BackgroundTasks,
) -> WebhookResponse:
    expected = get_settings().WEBHOOK_PATH_TOKEN
    if not expected or not hmac.compare_digest(hook_token, expected):
        raise HTTPException(status_code=404, detail="Not found")

    awb: str | None = None
    try:
        body: Any = await request.json()
        if isinstance(body, dict) and isinstance(body.get("awb"), str):
            candidate = body["awb"].strip()
            if candidate and len(candidate) <= 64:
                awb = candidate
    except Exception:
        awb = None

    if awb:
        background_tasks.add_task(_sync_single_awb, awb)

    logger.info(json.dumps({"event": "webhook_received", "awb": awb}))
    return WebhookResponse(accepted=True, awb=awb)
