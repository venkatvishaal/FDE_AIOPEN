"""Two hooks for the brief's test customers: start a chat for a shipment, send it a message.

They run the same agent, policy gate, signed outbox and writer as the customer chat, but against the
TMS key in the request. No action enters the main outbox, whose background writer would send it with
our own key. The desk gets a copy of each chat (app/chat/eval_store.py) and can take it over.
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.agent.parser import parse, pick_language
from app.agent.replies import confirmed_text, first_message, render_safe
from app.agent.state import AgentState, handle_turn
from app.chat import eval_store, routes
from app.clock import now_ist
from app.config import get_settings
from app.outbox.memory import MemoryOutboxStore
from app.outbox.queue import ActionConflict, build_signed_intent
from app.outbox.writer import process_once
from app.policy.gate import find_conflict
from app.policy.hijack import city_for_pincode
from app.policy.signing import compute_payload_hash
from app.tms.bucket import WindowBucket
from app.tms.client import TMSClient
from app.tms.paths import SANDBOX_PHONE

# shortcut: the agent's memory lives in one process and the oldest chats go first; load it from the
# stored copy if the app gets a second instance or test runs must survive a restart.
MAX_KEPT = 500
WRITE_DEADLINE_SEC = 60.0


def _require_enabled() -> None:
    if not get_settings().ENABLE_EVAL_HOOKS:
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/api/eval", dependencies=[Depends(_require_enabled)])


class StartIn(BaseModel):
    awb: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    tms_api_key: str = Field(pattern=r"^[\x21-\x7e]{1,200}$")


class HookMessage(BaseModel):
    text: str


class HookReply(BaseModel):
    messages: list[HookMessage]


class StartOut(HookReply):
    conversation_id: str


@dataclass
class _Tenant:
    client: Any
    opted_out_phones: set[str] = field(default_factory=set)


@dataclass
class _Parcel:
    """One shipment of one tenant. Its lock covers every chat about it."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    outbox: MemoryOutboxStore = field(default_factory=MemoryOutboxStore)
    chat_id: str | None = None


@dataclass
class _Chat:
    tenant: _Tenant
    parcel: _Parcel
    ndr: dict[str, Any]
    agent: AgentState
    opening: str
    desk_seen: int = 0  # desk replies already passed on


_guard = threading.Lock()
_parcels: dict[tuple[str, str], _Parcel] = {}
_chats: dict[str, _Chat] = {}


@lru_cache(maxsize=MAX_KEPT)
def _tenant(api_key: str) -> _Tenant:
    bucket = WindowBucket(rate_per_min=float(get_settings().TMS_RATE_PER_MIN))
    return _Tenant(TMSClient(api_key=api_key, timeout=8.0, bucket=bucket))


def _keep(store: dict[Any, Any], key: Any, value: Any) -> Any:
    with _guard:
        kept = store.setdefault(key, value)
        while len(store) > MAX_KEPT:
            del store[next(iter(store))]
        return kept


def _read(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """A TMS read that also waits out a 429: the client's bucket holds the next call back."""
    for _ in range(2):
        try:
            return call()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 429:
                raise
    return call()


def _find_ndr(client: Any, awb: str) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        rows = _read(lambda: client.list_ndrs(status="open", awb=awb)).get("data") or []
        rows = [r for r in rows if r.get("awb") == awb]
        if not rows:
            raise HTTPException(status_code=404, detail="No open NDR for this AWB")
        return max(rows, key=lambda r: int(r.get("attempt_no") or 1)), _read(
            lambda: client.get_shipment(awb)
        )
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in {401, 403}:
            raise HTTPException(status_code=401, detail="The TMS refused this key") from exc
        if code == 404:
            raise HTTPException(status_code=404, detail="No open NDR for this AWB") from exc
        raise HTTPException(status_code=502, detail="The TMS is not answering") from exc
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail="The TMS is not answering") from exc


def _facts(agent: AgentState) -> dict[str, Any]:
    return {"brand": agent.brand, "item": agent.item_name, "awb_last4": agent.awb_last4}


def _new_agent(ndr: dict[str, Any]) -> AgentState:
    customer = ndr.get("customer") or {}
    city = str((ndr.get("address") or {}).get("city") or "")
    items = ndr.get("items") or [{}]
    return AgentState(
        language=pick_language(customer.get("preferred_language"), city),
        preferred_language=customer.get("preferred_language"),
        reason_code=str(ndr.get("reason_code") or ""),
        brand=str(ndr.get("brand") or ""),
        item_name=str(items[0].get("name") or "parcel"),
        cod_amount=int(ndr.get("cod_amount") or 0),
        awb_last4=str(ndr["awb"])[-4:],
        phone_last4=_phone(ndr)[-4:],
        city=city,
        # Every parcel the sandbox creates has this number, so its last digits identify nobody.
        step_up_passed=_phone(ndr).endswith(SANDBOX_PHONE),
    )


def _phone(ndr: dict[str, Any]) -> str:
    phone = str((ndr.get("customer") or {}).get("phone") or "")
    return "".join(c for c in phone if c.isdigit())


def _stopped(chat: _Chat) -> bool:
    """STOP covers every parcel of a phone, except the sandbox's shared number."""
    phone = _phone(chat.ndr)
    shared = phone.endswith(SANDBOX_PHONE)
    return chat.agent.opted_out or (phone in chat.tenant.opted_out_phones and not shared)


@router.post("/conversations", response_model=StartOut)
def start_conversation(body: StartIn) -> StartOut:
    tenant = _tenant(body.tms_api_key)
    parcel: _Parcel = _keep(_parcels, (body.tms_api_key, body.awb), _Parcel())
    with parcel.lock:
        # A repeated start (a retry by the caller) is the same chat until the customer writes.
        chat = _chats.get(parcel.chat_id or "")
        if chat is None or chat.agent.customer_turns:
            ndr, shipment = _find_ndr(tenant.client, body.awb)
            agent = _new_agent(ndr)
            agent.opted_out = bool(shipment.get("opted_out"))
            opening = first_message(
                agent.language, agent.reason_code, cod_amount=agent.cod_amount, **_facts(agent)
            )
            chat = _Chat(tenant, parcel, ndr, agent, opening)
            parcel.chat_id = str(uuid.uuid4())
            _keep(_chats, parcel.chat_id, chat)
            greeting = [] if _stopped(chat) else [("bot", opening, now_ist())]
            eval_store.save(parcel.chat_id, ndr, agent, greeting, [])
        return StartOut(
            conversation_id=str(parcel.chat_id),
            messages=[] if _stopped(chat) else [HookMessage(text=chat.opening)],
        )


def _past(chat: _Chat, chat_id: str) -> list[dict[str, Any]]:
    """What the TMS already has for this parcel, oldest first, with the slots since replaced."""
    past: list[dict[str, Any]] = []
    for i in sorted(chat.parcel.outbox.intents.values(), key=lambda i: i["created_at"]):
        slot = i["action"]["type"] == "reattempt"
        if i["action"]["type"] == "opt_out" or i["status"] not in {"confirmed", "superseded"}:
            continue
        if slot and i["conversation_id"] != chat_id:
            # The one slot change belongs to the chat that booked it: here it counts as used.
            past.append({**i, "status": "superseded"})
        if slot or i["status"] == "confirmed":
            past.append(i)
    return past


def _queue(chat: _Chat, chat_id: str, action: dict[str, Any]) -> str:
    """Sign the action and put it in this parcel's outbox. Returns its intent id."""
    if action["type"] == "address_update":
        action["city"] = city_for_pincode(chat.agent.city, action["pincode"])
    intents = chat.parcel.outbox.intents
    payload_hash = compute_payload_hash(action)
    # The same action always gets the same Idempotency-Key, even after a restart.
    name = f"{chat.ndr['ndr_id']}:{chat.ndr.get('attempt_no')}:{payload_hash}"
    intent_id = str(uuid.uuid5(uuid.NAMESPACE_URL, name))
    others = [
        i
        for i in _past(chat, chat_id)
        if i["intent_id"] != intent_id or i["status"] == "superseded"
    ]
    conflict = find_conflict(str(action["type"]), others, by_desk=False)
    if conflict:
        raise ActionConflict(conflict)
    if intent_id not in intents or intents[intent_id]["status"] != "confirmed":
        intent = build_signed_intent(chat_id, chat.ndr, action, intent_id=intent_id)
        chat.parcel.outbox.next_due.pop(intent_id, None)
        chat.parcel.outbox.add(intent)
    return intent_id


def _send(chat: _Chat, intent_id: str) -> bool:
    """Run the real writer until the action is confirmed or given up. True if confirmed."""
    outbox = chat.parcel.outbox
    deadline = time.monotonic() + WRITE_DEADLINE_SEC
    clock = now_ist()
    while outbox.intents[intent_id]["status"] in {"approved", "queued"}:
        if time.monotonic() > deadline:
            outbox.intents[intent_id]["status"] = "failed"
            break
        # Skip the writer's long waits; the token bucket still spaces the calls.
        clock += timedelta(minutes=4)
        process_once(store=outbox, client=chat.tenant.client, clock=clock.timestamp)
    outbox.intents[intent_id]["finished_at"] = now_ist()
    return bool(outbox.intents[intent_id]["status"] == "confirmed")


@router.post("/conversations/{conversation_id}/messages", response_model=HookReply)
def send_message(conversation_id: str, body: routes.MessageIn) -> HookReply:
    chat = _chats.get(conversation_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not routes.chat_rate_limiter.allow(conversation_id):
        raise HTTPException(status_code=429, detail="Too many requests")
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Message cannot be empty")
    with chat.parcel.lock:
        received = now_ist()
        stopped = _stopped(chat)
        side = None if stopped else eval_store.desk_side(conversation_id, chat.desk_seen)
        held, from_desk = _desk_holds(chat, side, received, text), side[1] if side else []
        chat.desk_seen += len(from_desk)
        replies = _turn(chat, conversation_id, text, held)
        # The desk's own replies are stored already.
        said = [("customer", text, received), *(("bot", t, now_ist()) for t in replies)]
        mine = [
            i
            for i in chat.parcel.outbox.intents.values()
            if i["conversation_id"] == conversation_id
        ]
        eval_store.save(conversation_id, chat.ndr, chat.agent, said, mine)
    return HookReply(messages=[HookMessage(text=t) for t in [*from_desk, *replies]])


def _desk_holds(
    chat: _Chat, side: tuple[dict[str, Any], list[str]] | None, now: datetime, text: str
) -> bool:
    """The customer chat's rule. Without a stored copy, a hand-off is all we know of."""
    agent = chat.agent
    stored = side[0] if side else {"owner": "desk", "state": agent.state, "outcome": agent.outcome}
    held = routes._desk_owns(stored, now, text)
    if (until := stored.get("lock_until")) and until > now:
        agent.wants_person = False  # a person stepped in
    if not held and agent.state == "desk":
        agent.state = "awaiting_reply"  # the desk released the chat, or the customer moved on
    return held


def _turn(chat: _Chat, chat_id: str, text: str, desk_holds: bool) -> list[str]:
    client, phone = chat.tenant.client, _phone(chat.ndr)
    if _stopped(chat):
        return []
    if desk_holds and parse(text).intent != "opt_out":
        chat.agent.customer_turns.append(text)
        return []  # a person has the chat now, as in the customer chat

    agent = copy.deepcopy(chat.agent)
    agent.past = [{"action": i["action"], "status": i["status"]} for i in _past(chat, chat_id)]
    queued: list[str] = []
    llm = routes._llm_client()
    if agent.decided_by_llm >= routes.MODEL_TURNS_PER_CHAT:
        llm.daily_cap = 0
    customer = chat.ndr.get("customer") or {}
    try:
        replies = handle_turn(
            agent,
            text,
            now_ist(),
            llm_client=llm,
            pincode_checker=lambda pin: _read(lambda: client.check_pincode(pin)),
            enqueue_fn=lambda action: queued.append(_queue(chat, chat_id, action)),
            pii={
                "name": customer.get("name"),
                "phone": customer.get("phone"),
                "line1": (chat.ndr.get("address") or {}).get("line1"),
            },
        )
    except ActionConflict:
        chat.agent.customer_turns.append(text)
        return [render_safe(agent.language, "already_resolved", **_facts(agent))]

    chat.agent = agent
    if not queued:
        return replies
    agent.in_flight = False
    if agent.opted_out:
        if phone:
            chat.tenant.opted_out_phones.add(phone)
        _send(chat, queued[0])
        return replies
    if not _send(chat, queued[0]):
        agent.state, agent.outcome = "desk", "write_failed"
        return [render_safe(agent.language, "handoff_desk", **_facts(agent))]
    action = chat.parcel.outbox.intents[queued[0]]["action"]
    booked = any(
        i["status"] == "confirmed" and i["action"]["type"] == "reattempt"
        for i in _past(chat, chat_id)
    )
    text = confirmed_text(
        agent.language, action, slot_booked=booked, slot_offer=agent.slot_offer, **_facts(agent)
    )
    return [text or replies[0]]
