from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.agent.parser import Language, parse
from app.agent.replies import first_message
from app.agent.state import NEEDS_A_PERSON, AgentState, bot_can_go_on, handle_turn
from app.chat.channel import (
    load_messages,
    record_customer_message,
    render_message,
    send_bot_message,
)
from app.clock import IST, now_ist
from app.config import get_settings
from app.db.repo import (
    RING_TIME,
    end_ring,
    get_conversation_by_token,
    get_pii,
    get_random_sample_token,
    list_messages,
    list_sample_previews,
    list_unused_sample_tokens,
    save_agent_turn,
    start_call,
    start_conversation,
)
from app.desk.auth import _client_ip
from app.llm.cache import PostgresLLMCache
from app.llm.client import LLMClient
from app.outbox.queue import ActionConflict, enqueue, past_actions
from app.policy.hijack import city_for_pincode
from app.security import audit
from app.tms.client import get_tms_client

logger = logging.getLogger(__name__)
templates = Jinja2Templates(directory="app/templates")

router = APIRouter()

CHAT_RATE_LIMIT = 20
CHAT_RATE_WINDOW_SEC = 60.0
# One chat may not use up the daily model quota that every chat shares.
MODEL_TURNS_PER_CHAT = 5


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
            if len(self._hits) > 10_000:  # made-up tokens must not fill the memory
                for old in [k for k, hits in self._hits.items() if hits[-1] < cutoff]:
                    del self._hits[old]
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
# The open page polls every 5 s; that must not use up the customer's 20 messages.
chat_poll_limiter = TokenRateLimiter(limit=60)
# "Try a voice call" on the public landing page, per visitor address.
try_call_limiter = TokenRateLimiter(limit=10, window=600.0)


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


class ThreadResponse(BaseModel):
    messages: list[MessageOut]
    ringing: bool = False


class PendingSlot(BaseModel):
    date: str
    slot: str


class MessagesResponse(BaseModel):
    messages: list[MessageOut]
    state: str | None = None  # after this message; None if the agent did not handle it
    pending: PendingSlot | None = None  # the slot waiting for a yes, for the call recording


class CallIn(BaseModel):
    answered: bool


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
    if conv["state"] == "new" and not conv.get("is_opted_out"):
        first_text = first_message(
            conv["language"],
            conv["reason_code"],
            brand=conv["brand"],
            item=conv["item_name"] or "package",
            cod_amount=conv["cod_amount"],
            awb_last4=conv["awb_last4"],
        )
        start_conversation(conv["id"], first_text)
        messages = list_messages(conv["id"])
        conv["state"] = "awaiting_reply"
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


def _llm_client() -> LLMClient:
    return LLMClient(cache=PostgresLLMCache())


def _desk_owns(conv: dict[str, Any], now: datetime, text: str) -> bool:
    """True while a person handles the chat. The bot goes on with a silent customer who returns,
    and with one who waits for a person but now makes a clear request."""
    if conv["owner"] != "desk":
        return False
    lock_until = conv.get("lock_until")
    if lock_until is not None and lock_until > now:
        return True
    if conv["state"] != "desk" or conv.get("outcome") == "no_reply":
        return False
    return conv.get("outcome") != NEEDS_A_PERSON or not bot_can_go_on(text)


def _is_ringing(conv: dict[str, Any], now: datetime) -> bool:
    until = (conv.get("agent_state") or {}).get("ringing_until")
    return bool(until) and not conv["is_opted_out"] and datetime.fromisoformat(until) > now


def _load_agent(conv: dict[str, Any], history: list[dict[str, Any]]) -> AgentState:
    """Rebuild the agent from the stored conversation row and earlier customer messages."""
    saved = conv.get("agent_state") or {}
    state = conv["state"]
    if saved.get("in_flight") and state == "awaiting_confirm":
        state = "resolved"
    elif state == "desk" and conv.get("outcome") == "no_reply" and saved.get("pending_action"):
        state = "awaiting_confirm"
    elif state == "desk" or (state == "awaiting_confirm" and not saved.get("pending_action")):
        state = "awaiting_reply"
    return AgentState(
        language=conv["language"],
        preferred_language=conv.get("preferred_language"),
        reason_code=conv["reason_code"],
        brand=conv["brand"],
        item_name=conv["item_name"] or "parcel",
        cod_amount=conv["cod_amount"],
        awb_last4=conv["awb_last4"],
        city=conv["city"],
        state=state,
        outcome=conv.get("outcome"),
        opted_out=bool(conv.get("is_opted_out")),
        address_changes=conv.get("address_changes") or 0,
        pending_action=saved.get("pending_action"),
        partial_address=saved.get("partial_address"),
        partial_slot=dict(saved.get("partial_slot") or {}),
        slot_offer=saved.get("slot_offer"),
        awaiting_step_up=bool(saved.get("awaiting_step_up")),
        step_up_passed=bool(saved.get("step_up_passed")),
        step_up_asked_again=bool(saved.get("step_up_asked_again")),
        in_flight=bool(saved.get("in_flight")) and conv["state"] == "awaiting_confirm",
        asked_again=bool(saved.get("asked_again")),
        wants_person=bool(saved.get("wants_person")),
        decided_by_llm=int(saved.get("model_turns") or 0),
        customer_turns=[m["text"] for m in history if m["author"] == "customer"],
    )


def _landing(request: Request, notice: str | None = None, status_code: int = 200) -> HTMLResponse:
    try:
        samples = list_sample_previews(limit=6)
    except Exception:
        samples = []
    return templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={
            "samples": samples,
            "judge_password": get_settings().DESK_LOGIN and get_settings().JUDGE_PASSWORD,
            "notice": notice,
        },
        status_code=status_code,
    )


@router.get("/", response_class=HTMLResponse)
def landing_page(request: Request) -> HTMLResponse:
    return _landing(request)


@router.get("/try-chat")
def try_sample_chat() -> RedirectResponse:
    token = get_random_sample_token()
    if not token:
        raise HTTPException(status_code=404, detail="No sample NDRs seeded yet")
    return RedirectResponse(url=f"/c/{token}", status_code=302)


@router.post("/try-call", response_model=None)
def try_voice_call(
    request: Request, language: Annotated[Language | None, Form()] = None
) -> HTMLResponse | RedirectResponse:
    """Ring an unused sample chat in the chosen language and open its page."""
    if not try_call_limiter.allow(_client_ip(request)):
        return _landing(request, "That was a lot of calls. Please try again in 10 minutes.", 429)
    for token in list_unused_sample_tokens(language):
        conv = get_conversation_by_token(token)
        if not conv:
            continue
        _ensure_first_message(conv)
        # Refused if another visitor's call is ringing there already: take the next one.
        if start_call(conv["id"], "visitor", now_ist() + RING_TIME):
            audit.append("desk_call", conv["id"], actor="visitor")
            return RedirectResponse(url=f"/c/{token}", status_code=303)
    if language:
        name = {"en": "English", "hi": "Hindi", "hinglish": "Hinglish", "ta": "Tamil"}[language]
        return _landing(
            request, f"No {name} sample chat is free. Please pick another language.", 503
        )
    return _landing(request, "All sample chats are in use. Please try again in a few minutes.", 503)


def _sample_help(conv: dict[str, Any], ui: dict[str, str]) -> dict[str, str] | None:
    """What a visitor needs to play this customer: the answer to the step-up question, and an
    address to send. Only for sample parcels: a real chat page must never show either."""
    if not conv.get("is_sample"):
        return None
    phone = re.sub(r"\D", "", str(get_pii(conv["ndr_id"]).get("phone") or ""))
    if not phone:
        return None
    asks_address = conv["reason_code"] == "ADDRESS_ISSUE"
    return {
        "note": ui["sample_note"].format(city=conv["city"], phone_last4=phone[-4:]),
        "address": ui["sample_address"].format(pincode=conv["pincode"]) if asks_address else "",
    }


@router.get("/c/{token}", response_class=HTMLResponse)
def chat_page(request: Request, token: str) -> HTMLResponse:
    _enforce_rate_limit(token)
    conv = get_conversation_by_token(token)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    messages = _ensure_first_message(conv)
    ui = load_messages(conv["language"])
    return templates.TemplateResponse(
        request=request,
        name="chat.html",
        context={
            "conv": conv,
            "messages": messages,
            "ui": ui,
            "sample": _sample_help(conv, ui),
            "ringing": _is_ringing(conv, now_ist()),
        },
    )


@router.get("/c/{token}/messages", response_model=ThreadResponse)
def get_messages(token: str) -> ThreadResponse:
    """The whole thread, so an open page shows desk replies and booking confirmations."""
    if not chat_poll_limiter.allow(token):
        raise HTTPException(status_code=429, detail="Too many requests")
    conv = get_conversation_by_token(token)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return ThreadResponse(
        messages=[_serialize_message(m) for m in list_messages(conv["id"])],
        ringing=_is_ringing(conv, now_ist()),
    )


@router.post("/c/{token}/call")
def answer_call(token: str, body: CallIn) -> dict[str, bool]:
    """The customer picks up or declines. What they press then arrives as chat messages."""
    _enforce_rate_limit(token)
    conv = get_conversation_by_token(token)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv["is_opted_out"] or not end_ring(conv["id"]):
        raise HTTPException(status_code=409, detail="The call has ended")
    event = "call_answered" if body.answered else "call_declined"
    audit.append(event, conv["id"], actor="customer")
    return {"ok": True}


@router.post("/c/{token}/messages", response_model=MessagesResponse)
def post_customer_message(token: str, body: MessageIn) -> MessagesResponse:
    _enforce_rate_limit(token)
    conv = get_conversation_by_token(token)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    history = _ensure_first_message(conv)
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Message cannot be empty")

    record_customer_message(conv["id"], text)
    now = now_ist()
    if _desk_owns(conv, now, text) and parse(text).intent != "opt_out":
        return MessagesResponse(messages=[])

    queued: list[dict[str, Any]] = []

    def _enqueue(action: dict[str, Any]) -> None:
        if action["type"] == "address_update":
            action["city"] = city_for_pincode(conv["city"], action["pincode"])
        intent = enqueue(conv["id"], conv, action)
        if intent.get("status") == "confirmed":
            raise ActionConflict("already_actioned")  # in the TMS already: nothing will be sent
        queued.append(action)
        logger.info(
            json.dumps(
                {
                    "event": "action_enqueued",
                    "action_type": action["type"],
                    "conversation_id": conv["id"],
                    "ndr_id": conv["ndr_id"],
                    "intent_id": intent["intent_id"],
                }
            )
        )

    pii = get_pii(conv["ndr_id"])
    agent = _load_agent(conv, history)
    agent.past = past_actions(conv["ndr_id"])
    loaded_state, loaded_model_turns = agent.state, agent.decided_by_llm
    agent.phone_last4 = re.sub(r"\D", "", str(pii.get("phone") or ""))[-4:]
    llm = _llm_client()
    if agent.decided_by_llm >= MODEL_TURNS_PER_CHAT:
        llm.daily_cap = 0  # cached answers still work; anything new goes to the desk
    try:
        replies = handle_turn(
            agent,
            text,
            now,
            llm_client=llm,
            pincode_checker=lambda pincode: get_tms_client().check_pincode(pincode),
            enqueue_fn=_enqueue,
            pii=pii,
        )
    except ActionConflict as exc:
        # The desk or another tab acted first: write nothing and leave the stored state alone.
        logger.info(
            json.dumps(
                {
                    "event": "action_conflict",
                    "reason": exc.reason,
                    "conversation_id": conv["id"],
                    "ndr_id": conv["ndr_id"],
                }
            )
        )
        reply = render_message(agent.language, "already_resolved")
        return MessagesResponse(messages=[_serialize_message(send_bot_message(conv["id"], reply))])

    if (
        queued
        or agent.state not in {"resolved", "opted_out"}
        or agent.state != loaded_state  # a follow-up that ended with nothing to write
        or agent.decided_by_llm != loaded_model_turns  # counts towards the chat's model limit
    ):
        # The writer, not the chat, marks a booking resolved once the TMS confirms it.
        in_flight = bool(queued) and agent.state == "resolved"
        saved = save_agent_turn(
            conv["id"],
            language=agent.language,
            state="awaiting_confirm" if in_flight else agent.state,
            owner="desk" if agent.state == "desk" else "bot",
            outcome=agent.outcome,
            address_changes=agent.address_changes,
            agent_state={
                "pending_action": agent.pending_action,
                "partial_address": agent.partial_address,
                "partial_slot": agent.partial_slot,
                "slot_offer": agent.slot_offer,
                "awaiting_step_up": agent.awaiting_step_up,
                "step_up_passed": agent.step_up_passed,
                "step_up_asked_again": agent.step_up_asked_again,
                "asked_again": agent.asked_again,
                "wants_person": agent.wants_person,
                "in_flight": in_flight,
                "model_turns": agent.decided_by_llm,
            },
            loaded_lock_until=conv.get("lock_until"),
            only_if_state=conv["state"] if agent.state == "resolved" else None,
        )
        if not saved:
            # A STOP or takeover landed during this turn: its reply is out of date. If only
            # the writer was faster, the booking stands and the customer still hears about it.
            fresh = get_conversation_by_token(token)
            if not queued or not fresh or fresh["is_opted_out"]:
                return MessagesResponse(messages=[])

    sent = [send_bot_message(conv["id"], reply) for reply in replies]
    waiting = agent.pending_action if agent.state == "awaiting_confirm" else None
    return MessagesResponse(
        messages=[_serialize_message(m) for m in sent],
        state=agent.state,
        pending=PendingSlot(date=waiting["date"], slot=waiting["slot"])
        if waiting and waiting["type"] == "reattempt"
        else None,
    )
