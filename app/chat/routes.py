from __future__ import annotations

import json
import logging
import uuid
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
    mark_intent_confirmed,
    save_proposed_reattempt,
    update_conversation_state,
)
from app.tms.client import TMSClient

logger = logging.getLogger(__name__)
templates = Jinja2Templates(directory="app/templates")

router = APIRouter()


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
            action = pending["action"]
            date_str = str(action["date"])
            slot = str(action["slot"])
            idem_key = str(uuid.uuid4())
            try:
                # replaced in phase 02: direct TMS write replaced by signed outbox queue
                status_code, _ = TMSClient().reattempt(
                    conv["awb"],
                    date_str,
                    slot,
                    idempotency_key=idem_key,
                )
            except Exception as exc:
                logger.warning(
                    json.dumps(
                        {
                            "event": "reattempt_write_error",
                            "conversation_id": conv["id"],
                            "ndr_id": conv["ndr_id"],
                            "error": type(exc).__name__,
                        }
                    )
                )
                replies.append(send_bot_message(conv["id"], render_message(lang, "write_error")))
                return MessagesResponse(messages=[_serialize_message(m) for m in replies])

            mark_intent_confirmed(pending["intent_id"], status_code)
            update_conversation_state(
                conv["id"],
                transition("awaiting_confirm", "resolved"),
                outcome="reattempt_scheduled",
                resolved=True,
            )
            booked_text = render_message(
                lang,
                "booked",
                brand=conv["brand"],
                item=conv["item_name"] or "package",
                awb_last4=conv["awb_last4"],
                date=date_str,
                slot=slot_label(lang, slot),
            )
            replies.append(send_bot_message(conv["id"], booked_text))
            logger.info(
                json.dumps(
                    {
                        "event": "reattempt_booked",
                        "conversation_id": conv["id"],
                        "ndr_id": conv["ndr_id"],
                        "intent_id": pending["intent_id"],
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
