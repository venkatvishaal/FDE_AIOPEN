from __future__ import annotations

import json
import logging
import threading
import time
from collections import defaultdict, deque
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.agent.parser import is_confirm_no, is_confirm_yes, parse_reattempt
from app.agent.state import transition
from app.chat.channel import (
    record_customer_message,
    render_message,
    send_bot_message,
    slot_label,
)
from app.clock import IST, now_ist
from app.db.repo import (
    get_conversation_by_token,
    get_proposed_reattempt,
    get_random_sample_token,
    list_messages,
    list_sample_previews,
    save_proposed_reattempt,
    update_conversation_state,
)
from app.outbox.queue import enqueue

logger = logging.getLogger(__name__)
templates = Jinja2Templates(directory="app/templates")

router = APIRouter()

CHAT_RATE_LIMIT = 20
CHAT_RATE_WINDOW_SEC = 60.0


class TokenRateLimiter:
    """Sliding-window rate limit: 20 requests/min per chat token (SECURITY.md S12)."""

    def __init__(self, limit: int = CHAT_RATE_LIMIT, window: float = CHAT_RATE_WINDOW_SEC) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, token: str, now_ts: float | None = None) -> bool:
        ts = time.monotonic() if now_ts is None else now_ts
        cutoff = ts - self.window
        with self._lock:
            q = self._hits[token]
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(ts)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


chat_rate_limiter = TokenRateLimiter()


def _enforce_rate_limit(token: str) -> None:
    if not chat_rate_limiter.allow(token):
        raise HTTPException(status_code=429, detail="Too many requests")


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class MessageOut(BaseModel):
    id: str
    direction: Literal["in", "out"]
    author: Literal["customer", "bot", "desk"]
    text: str
    created_at: str


class MessagesResponse(BaseModel):
    messages: list[MessageOut]


def _serialize_message(msg: dict[str, Any]) -> MessageOut:
    dt = msg["created_at"]
    created_iso = dt.astimezone(IST).isoformat() if hasattr(dt, "astimezone") else str(dt)
    return MessageOut(
        id=str(msg["id"]),
        direction=msg["direction"],
        author=msg["author"],
        text=msg["text"],
        created_at=created_iso,
    )


def _ensure_first_message(conv: dict[str, Any]) -> list[dict[str, Any]]:
    messages = list_messages(conv["id"])
    if conv["state"] == "new" and not messages:
        first_text = render_message(
            conv["language"],
            "first_message",
            brand=conv["brand"],
            item=conv["item_name"] or "package",
            cod_amount=conv["cod_amount"],
            awb_last4=conv["awb_last4"],
        )
        msg = send_bot_message(conv["id"], first_text)
        messages.append(msg)
        next_state = transition("new", "contacted")
        next_state = transition(next_state, "awaiting_reply")
        update_conversation_state(conv["id"], next_state)
        conv["state"] = next_state
        logger.info(
            json.dumps(
                {
                    "event": "chat_started",
                    "conversation_id": conv["id"],
                    "ndr_id": conv["ndr_id"],
                }
            )
        )
    return messages


@router.get("/", response_class=HTMLResponse)
def landing_page(request: Request) -> HTMLResponse:
    try:
        samples = list_sample_previews(limit=6)
    except Exception:
        samples = []
    return templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={"samples": samples},
    )


@router.get("/try-chat")
def try_sample_chat() -> RedirectResponse:
    token = get_random_sample_token()
    if not token:
        raise HTTPException(status_code=404, detail="No sample NDRs seeded yet")
    return RedirectResponse(url=f"/c/{token}", status_code=302)


@router.get("/c/{token}", response_class=HTMLResponse)
def chat_page(request: Request, token: str) -> HTMLResponse:
    _enforce_rate_limit(token)
    conv = get_conversation_by_token(token)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    messages = _ensure_first_message(conv)
    return templates.TemplateResponse(
        request=request,
        name="chat.html",
        context={
            "conv": conv,
            "messages": messages,
        },
    )


@router.post("/c/{token}/messages", response_model=MessagesResponse)
def post_customer_message(token: str, body: MessageIn) -> MessagesResponse:
    _enforce_rate_limit(token)
    conv = get_conversation_by_token(token)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    _ensure_first_message(conv)
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Message cannot be empty")

    record_customer_message(conv["id"], text)
    lang = conv["language"]
    state = conv["state"]
    replies: list[dict[str, Any]] = []

    if state == "resolved":
        reply_text = render_message(
            lang,
            "already_resolved",
            outcome=conv.get("outcome") or "reattempt_scheduled",
        )
        replies.append(send_bot_message(conv["id"], reply_text))
        return MessagesResponse(messages=[_serialize_message(m) for m in replies])

    if state == "awaiting_confirm":
        pending = get_proposed_reattempt(conv["id"])
        if pending and is_confirm_yes(text):
            action = dict(pending["action"])
            date_str = str(action["date"])
            slot = str(action["slot"])
            intent = enqueue(conv["id"], conv, action)
            update_conversation_state(
                conv["id"],
                transition("awaiting_confirm", "awaiting_confirm"),
                outcome="booking_queued",
            )
            booking_text = (
                f"Booking now for {date_str} ({slot_label(lang, slot)}). "
                "Refresh shortly to confirm it is booked."
            )
            replies.append(send_bot_message(conv["id"], booking_text))
            logger.info(
                json.dumps(
                    {
                        "event": "reattempt_enqueued",
                        "conversation_id": conv["id"],
                        "ndr_id": conv["ndr_id"],
                        "intent_id": intent["intent_id"],
                    }
                )
            )
            return MessagesResponse(messages=[_serialize_message(m) for m in replies])

        if is_confirm_no(text):
            update_conversation_state(conv["id"], transition("awaiting_confirm", "awaiting_reply"))
            replies.append(send_bot_message(conv["id"], render_message(lang, "cancelled")))
            return MessagesResponse(messages=[_serialize_message(m) for m in replies])

        reparsed = parse_reattempt(text, now_ist().date())
        if reparsed:
            save_proposed_reattempt(
                conv["id"], conv["ndr_id"], conv["awb"], reparsed.date, reparsed.slot
            )
            prompt = render_message(
                lang,
                "confirm_prompt",
                brand=conv["brand"],
                item=conv["item_name"] or "package",
                awb_last4=conv["awb_last4"],
                date=reparsed.date,
                slot=slot_label(lang, reparsed.slot),
            )
            replies.append(send_bot_message(conv["id"], prompt))
            return MessagesResponse(messages=[_serialize_message(m) for m in replies])

        if pending:
            action = pending["action"]
            prompt = render_message(
                lang,
                "confirm_prompt",
                brand=conv["brand"],
                item=conv["item_name"] or "package",
                awb_last4=conv["awb_last4"],
                date=str(action["date"]),
                slot=slot_label(lang, str(action["slot"])),
            )
            replies.append(send_bot_message(conv["id"], prompt))
            return MessagesResponse(messages=[_serialize_message(m) for m in replies])

    parsed = parse_reattempt(text, now_ist().date())
    if parsed:
        save_proposed_reattempt(conv["id"], conv["ndr_id"], conv["awb"], parsed.date, parsed.slot)
        update_conversation_state(conv["id"], transition(state, "awaiting_confirm"))
        prompt = render_message(
            lang,
            "confirm_prompt",
            brand=conv["brand"],
            item=conv["item_name"] or "package",
            awb_last4=conv["awb_last4"],
            date=parsed.date,
            slot=slot_label(lang, parsed.slot),
        )
        replies.append(send_bot_message(conv["id"], prompt))
    else:
        replies.append(send_bot_message(conv["id"], render_message(lang, "clarify")))

    return MessagesResponse(messages=[_serialize_message(m) for m in replies])
