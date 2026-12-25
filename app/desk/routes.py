from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.clock import IST, now_ist
from app.db.conn import get_conn
from app.db.repo import RING_TIME, TEST_TENANT, add_message, list_messages, start_call
from app.desk.auth import require_desk_auth
from app.desk.locks import compute_lock_update, holds_lock
from app.desk.metrics import WANTS_PERSON_SQL, Metrics, load_metrics
from app.desk.receipt import NOT_FOUND, build_receipt, describe
from app.outbox.queue import ActionConflict, enqueue
from app.outbox.writer import _already_applied
from app.policy.brands import BRANDS
from app.policy.gate import Allow, Ask, Handoff, Refuse, decide
from app.policy.hijack import city_for_pincode
from app.policy.promises import PromiseViolation, assert_no_promise
from app.security import audit
from app.tms.client import get_tms_client

templates = Jinja2Templates(directory="app/templates")
router = APIRouter()

PAGE_SIZE = 50

DeskUser = Annotated[str, Depends(require_desk_auth)]


class DeskMessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class DeskActionIn(BaseModel):
    action: dict[str, Any]


class NextAttempt(BaseModel):
    date: str
    slot: str


class TmsCheck(BaseModel):
    status: str
    next_attempt: NextAttempt | None
    payment_mode: str
    matches: bool
    checked_at: str


def compute_cutoff_strip(
    state: str,
    attempt_no: int,
    outcome: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute cutoff bar width (next 09:00 IST, capped at 24 h), colour token, and label."""
    ts = (now if now is not None else now_ist()).astimezone(IST)
    target = ts.replace(hour=9, minute=0, second=0, microsecond=0)
    if ts >= target:
        target += timedelta(days=1)
    mins_left = max(0, int((target - ts).total_seconds() // 60))
    width_pct = round(min(mins_left, 1440) / 1440.0 * 100.0, 1)
    hrs, rem = divmod(mins_left, 60)
    time_label = f"{hrs} h {rem} m"

    if state == "resolved" and outcome != "rto_initiated":
        done = "Booked" if outcome == "reattempt_scheduled" else "Updated"
        return {"width_pct": 100.0, "tone": "rescued", "label": "Rescued", "time_label": done}
    if state == "desk" or outcome in {"rto_initiated", "write_failed"}:
        lbl = "RTO" if outcome == "rto_initiated" else "Desk needed"
        return {"width_pct": width_pct, "tone": "returned", "label": lbl, "time_label": time_label}
    if state == "opted_out":
        return {"width_pct": 0.0, "tone": "muted", "label": "Opted out", "time_label": "Stopped"}
    if state == "closed":
        return {"width_pct": 0.0, "tone": "muted", "label": "Closed", "time_label": "Ended"}
    if state == "awaiting_reply" or attempt_no >= 2 or mins_left < 60:
        return {
            "width_pct": width_pct,
            "tone": "risk",
            "label": "At risk",
            "time_label": time_label,
        }
    return {"width_pct": width_pct, "tone": "desk", "label": "Open", "time_label": time_label}


def _status_clause(status: str) -> str:
    if status == "desk":
        return f"(c.state = 'desk' OR {WANTS_PERSON_SQL})"
    if status == "resolved":
        return "c.state IN ('resolved', 'opted_out', 'closed')"
    return "c.state IN ('new', 'contacted', 'awaiting_reply', 'awaiting_confirm')"


def list_conversations_db(
    status: str = "open",
    limit: int = 50,
    offset: int = 0,
    q: str = "",
    brand: str = "",
    reason: str = "",
    language: str = "",
) -> list[dict[str, Any]]:
    """One page of chats. A search looks in every status; the filters always apply."""
    where = _status_clause(status)
    params: list[Any] = []
    if q:
        where = "(strpos(n.awb, %s) > 0 OR n.ndr_id = %s)"
        params = [q.upper(), q.upper()]
    for column, value in (
        ("n.brand", brand),
        ("n.reason_code", reason),
        ("c.language", language),
    ):
        if value:
            where += f" AND {column} = %s"
            params.append(value)
    now = now_ist()
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT c.id, c.ndr_id, c.language, c.state, c.owner, c.outcome,
                   c.lock_by, c.lock_until, {WANTS_PERSON_SQL} AS wants_person,
                   n.awb, n.brand, n.reason_code, n.attempt_no, n.attempted_at, n.is_sample,
                   n.tenant = %s AS is_test,
                   (SELECT m.text FROM message m WHERE m.conversation_id = c.id
                    ORDER BY m.created_at DESC LIMIT 1) AS last_text,
                   (SELECT m.created_at FROM message m WHERE m.conversation_id = c.id
                    ORDER BY m.created_at DESC LIMIT 1) AS last_message_at
            FROM conversation c
            JOIN ndr n ON n.ndr_id = c.ndr_id
            WHERE {where}
            ORDER BY n.attempt_no DESC, n.attempted_at DESC, n.ndr_id
            LIMIT %s OFFSET %s
            """,
            (TEST_TENANT, *params, min(max(limit, 1), 200), max(offset, 0)),
        ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["id"] = str(item["id"])
        attempted = item.get("attempted_at")
        mins_since = max(0, int((now - attempted).total_seconds() // 60)) if attempted else 0
        last_dt = item.get("last_message_at") or attempted or now
        item["minutes_since_attempt"] = mins_since
        item["last_message_at"] = last_dt.astimezone(IST).isoformat()
        item["cutoff"] = compute_cutoff_strip(
            str(item["state"]), int(item["attempt_no"]), item.get("outcome"), now=now
        )
        out.append(item)
    return out


_DESK_EVENTS = {
    "desk_takeover": "Desk took over",
    "desk_release": "Desk released the chat",
    "desk_call": "Voice call started",
    "call_answered": "Voice call answered",
    "call_declined": "Voice call declined",
}


def build_timeline(
    conv: dict[str, Any], intents: list[dict[str, Any]], desk_events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Everything that happened to the shipment, oldest first."""
    rows: list[tuple[datetime | None, str, str]] = [
        (conv["attempted_at"], f"Delivery attempt {conv['attempt_no']} failed", conv["reason_code"])
    ]
    for m in conv["messages"]:
        rows.append((m["created_at"], f"{str(m['author']).capitalize()} message", m["text"]))
    for i in intents:
        kind = str(i["action"]["type"]).replace("_", " ")
        by = build_receipt({**conv, "intents": intents}, i).confirmed_by
        if not i.get("created_by"):
            by = "Asked by: not found in the chat" if by == NOT_FOUND else "Customer"
        rows.append((i["created_at"], f"Action approved: {kind}", f"{by}. {describe(i['action'])}"))
        if i["confirmed_at"]:
            rows.append((i["confirmed_at"], f"TMS confirmed: {kind}", ""))
        elif i["status"] in {"failed", "rejected"}:
            when = i.get("sent_at") or i["created_at"]
            rows.append((when, f"Action {i['status']}: {kind}", i["last_error"] or ""))
    for e in desk_events:
        if e["event"] in _DESK_EVENTS:
            rows.append((e["ts"], _DESK_EVENTS[e["event"]], e["actor"]))
    return [
        {"at": at.astimezone(IST).strftime("%d %b %H:%M"), "what": what, "detail": detail}
        for at, what, detail in sorted((r for r in rows if r[0]), key=lambda r: r[0])
    ]


def get_conversation_detail_db(conv_id: str) -> dict[str, Any] | None:
    try:
        uuid.UUID(conv_id)
    except ValueError:
        return None  # no chat has such an id, and Postgres would raise on it
    with get_conn() as conn:
        row = conn.execute(
            f"""
            SELECT c.id, c.ndr_id, c.token, c.language, c.state, c.owner, c.outcome,
                   c.lock_by, c.lock_until, c.address_changes, c.created_at, c.resolved_at,
                   n.awb, n.brand, n.item_name, n.cod_amount, n.payment_mode,
                   n.reason_code, n.attempt_no, n.attempted_at, n.city, n.pincode, n.is_sample,
                   n.status = 'open' OR n.is_sample AS can_call,
                   n.tenant = %s AS is_test, {WANTS_PERSON_SQL} AS wants_person,
                   EXISTS (
                       SELECT 1 FROM opt_out o
                       JOIN pii_vault p ON p.phone_hash = o.phone_hash
                       WHERE p.ndr_id = c.ndr_id
                   ) AS is_opted_out
            FROM conversation c
            JOIN ndr n ON n.ndr_id = c.ndr_id
            WHERE c.id = %s
            """,
            (TEST_TENANT, conv_id),
        ).fetchone()
        if not row:
            return None
        intents = conn.execute(
            """
            SELECT intent_id, action, status, attempts, last_status, last_error,
                   created_at, sent_at, confirmed_at, created_by
            FROM action_intent
            WHERE conversation_id = %s
            ORDER BY created_at DESC
            """,
            (conv_id,),
        ).fetchall()
        # shortcut: no index on audit_log.ref; add one once the log passes about 100,000 rows.
        desk_events = conn.execute(
            "SELECT ts, actor, event FROM audit_log WHERE ref = %s ORDER BY seq", (conv_id,)
        ).fetchall()

    detail = dict(row)
    detail["id"] = str(detail["id"])
    detail["awb_last4"] = str(detail["awb"])[-4:]
    detail["messages"] = list_messages(detail["id"])
    detail["intents"] = [
        {
            "intent_id": str(i["intent_id"]),
            "action": dict(i["action"]),
            "status": i["status"],
            "attempts": i["attempts"],
            "last_status": i["last_status"],
            "last_error": i["last_error"],
            "created_at": i["created_at"].astimezone(IST).isoformat() if i["created_at"] else None,
            "confirmed_at": i["confirmed_at"].astimezone(IST).isoformat()
            if i["confirmed_at"]
            else None,
            "created_by": i["created_by"],
        }
        for i in intents
    ]
    history = {**detail, "intents": intents}
    detail["receipts"] = [build_receipt(history, i) for i in intents]
    detail["timeline"] = build_timeline(detail, [dict(i) for i in intents], desk_events)
    detail["cutoff"] = compute_cutoff_strip(
        str(detail["state"]), int(detail["attempt_no"]), detail.get("outcome")
    )
    return detail


def _set_lock_db(
    conv_id: str, user: str, owner: str, lock_by: str | None, lock_until: datetime | None
) -> bool:
    """Set or clear the lock. False if another agent took it since the page was read."""
    with get_conn() as conn:
        with conn.transaction():
            updated = conn.execute(
                """
                UPDATE conversation
                SET owner = %s, lock_by = %s, lock_until = %s,
                    agent_state = agent_state - 'wants_person'  -- a person has stepped in
                WHERE id = %s
                  AND (lock_by IS NULL OR lock_by = %s OR lock_until IS NULL OR lock_until <= %s)
                """,
                (owner, lock_by, lock_until, conv_id, user, now_ist()),
            )
    return updated.rowcount == 1


_CONFLICT_TEXT = {
    "action_in_progress": "Another action on this shipment is still being sent. Try again shortly.",
    "return_is_final": "This shipment is already being returned, so nothing else can be booked.",
}


def _format_refusal(decision: Ask | Refuse | Handoff) -> str:
    if isinstance(decision, Ask):
        if decision.question_key == "sunday_offer":
            nxt = (decision.params or {}).get("next_date", "Monday")
            return f"Sunday deliveries are not available. Offer {nxt} instead."
        if decision.question_key == "ask_pincode":
            return "Pincode must be a valid 6-digit serviceable pincode."
        if decision.question_key == "ask_address":
            return "Enter the house number and street."
        if decision.question_key == "ask_day_window":
            return "Re-attempt date must be between today and 3 days ahead (IST)."
        if decision.question_key == "ask_slot_passed":
            return "That slot has already ended today (IST). Pick a later slot or day."
        return f"More details needed: {decision.question_key}"
    if isinstance(decision, Refuse):
        return f"Blocked by policy gate: {decision.reason_key}"
    return f"Requires desk review: {decision.reason}"


FILTER_OPTIONS = {
    "brand": {name: name for name in sorted(BRANDS, key=str.lower)},
    "reason": {
        "CUSTOMER_NOT_REACHABLE": "Not reachable",
        "ADDRESS_ISSUE": "Address issue",
        "FUTURE_DELIVERY_REQUESTED": "Later date asked",
        "CUSTOMER_REFUSED": "Refused",
        "COD_NOT_READY": "Cash not ready",
    },
    "language": {"en": "English", "hi": "Hindi", "hinglish": "Hinglish", "ta": "Tamil"},
}


@router.get("/desk", response_class=HTMLResponse)
def desk_page(
    request: Request,
    user: DeskUser,
    status: Literal["open", "desk", "resolved"] = Query(default="open"),
    page: int = Query(default=1, ge=1, le=1000),
    q: str = Query(default="", max_length=40),
    brand: str = Query(default="", max_length=60),
    reason: str = Query(default="", max_length=60),
    language: str = Query(default="", max_length=10),
) -> HTMLResponse:
    q = q.strip()
    filters = {"brand": brand, "reason": reason, "language": language}
    filters = {name: value for name, value in filters.items() if value}
    has_next = False
    try:
        convs = list_conversations_db(
            status=status, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE, q=q, **filters
        )
        has_next = len(convs) > PAGE_SIZE
        convs = convs[:PAGE_SIZE]
        metrics = load_metrics()
        error = None
    except Exception:
        convs = []
        metrics = None
        error = "Could not load conversations. Trying again every 30 seconds."

    # The 30 s refresh swaps only the list and the numbers, so it skips the open chat.
    refresh = "hx-request" in request.headers
    selected = get_conversation_detail_db(convs[0]["id"]) if convs and not refresh else None
    has_sample = any(c.get("is_sample") for c in convs)
    return templates.TemplateResponse(
        request=request,
        name="desk.html",
        context={
            "user": user,
            "now": now_ist(),
            "status": status,
            "page": page,
            "q": q,
            "filters": filters,
            "here": {"status": status, **({"q": q} if q else {}), **filters},
            "filter_options": FILTER_OPTIONS,
            "has_next": has_next,
            "conversations": convs,
            "selected": selected,
            "metrics": metrics,
            "has_sample": has_sample,
            "error": error,
        },
    )


@router.get("/desk/partials/conversation/{conv_id}", response_class=HTMLResponse)
def desk_conversation_partial(
    request: Request,
    conv_id: str,
    user: DeskUser,
) -> HTMLResponse:
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return templates.TemplateResponse(
        request=request,
        name="desk_conversation.html",
        context={"conv": conv, "user": user, "now": now_ist(), "error": None, "notice": None},
    )


@router.get("/desk/api/conversations")
def api_list_conversations(
    _user: DeskUser,
    status: str = Query(default="open"),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    rows = list_conversations_db(status=status, limit=limit)
    return [
        {
            "id": r["id"],
            "ndr_id": r["ndr_id"],
            "brand": r["brand"],
            "reason_code": r["reason_code"],
            "attempt_no": r["attempt_no"],
            "language": r["language"],
            "state": r["state"],
            "owner": r["owner"],
            "minutes_since_attempt": r["minutes_since_attempt"],
            "last_message_at": r["last_message_at"],
        }
        for r in rows
    ]


@router.get("/desk/api/conversations/{conv_id}")
def api_get_conversation(conv_id: str, _user: DeskUser) -> dict[str, Any]:
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.pop("token", None)
    return conv


def _tms_shows(shipment: dict[str, Any], actions: list[dict[str, Any]]) -> bool:
    """True if the shipment shows every confirmed action of the chat."""
    returned = any(a["type"] == "rto" for a in actions)
    booked = shipment.get("next_attempt") or {}
    for action in actions:
        if action["type"] == "reattempt":
            # Later writes change `status`, and a return cancels the booking.
            if not returned and (booked.get("date"), booked.get("slot")) != (
                action["date"],
                action["slot"],
            ):
                return False
        elif not _already_applied(shipment, action):
            return False
    return True


@router.get("/desk/api/conversations/{conv_id}/tms")
def api_tms_check(conv_id: str, _user: DeskUser) -> TmsCheck:
    """What the TMS shows for this shipment now. No address or phone leaves here."""
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.get("is_test"):
        raise HTTPException(
            status_code=409, detail="Test chat: its TMS key is not ours, so we cannot look it up."
        )
    try:
        shipment = get_tms_client().get_shipment(conv["awb"])
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=503, detail="The TMS is not answering. Try again in a minute."
        ) from exc
    confirmed = [i["action"] for i in conv["intents"] if i["status"] == "confirmed"]
    return TmsCheck(
        status=str(shipment.get("status") or ""),
        next_attempt=shipment.get("next_attempt"),
        payment_mode=str(shipment.get("payment_mode") or ""),
        matches=_tms_shows(shipment, confirmed),
        checked_at=now_ist().isoformat(),
    )


@router.post("/desk/api/conversations/{conv_id}/takeover")
def api_takeover(conv_id: str, user: DeskUser) -> dict[str, Any]:
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        upd = compute_lock_update(conv, user, now=now_ist())
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail="Someone else is handling this chat.") from exc

    if not _set_lock_db(conv_id, user, upd["owner"], upd["lock_by"], upd["lock_until"]):
        raise HTTPException(status_code=409, detail="Someone else is handling this chat.")
    audit.append("desk_takeover", conv_id, {"user": user}, actor=user)
    return {
        "ok": True,
        "owner": "desk",
        "lock_by": user,
        "lock_until": upd["lock_until"].astimezone(IST).isoformat(),
    }


@router.post("/desk/api/conversations/{conv_id}/release")
def api_release(conv_id: str, user: DeskUser) -> dict[str, Any]:
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.get("lock_by") and conv["lock_by"] != user:
        raise HTTPException(status_code=409, detail="Someone else is handling this chat.")

    if not _set_lock_db(conv_id, user, "bot", None, None):
        raise HTTPException(status_code=409, detail="Someone else is handling this chat.")
    audit.append("desk_release", conv_id, {"user": user}, actor=user)
    return {"ok": True, "owner": "bot"}


@router.post("/desk/api/conversations/{conv_id}/call")
def api_call(conv_id: str, user: DeskUser) -> dict[str, bool]:
    """Ring a customer who has not replied. The bot runs the call, so this ends a takeover."""
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.get("is_opted_out") or conv["state"] == "opted_out":
        raise HTTPException(status_code=409, detail="Customer opted out. No more calls.")
    if conv.get("is_test"):
        raise HTTPException(status_code=409, detail="Test chat: it has no page to ring.")
    if not start_call(conv_id, user, now_ist() + RING_TIME):
        raise HTTPException(
            status_code=409,
            detail="Cannot call now: only a customer who has not replied, whose chat nobody else "
            "is handling and whose phone is not already ringing.",
        )
    audit.append("desk_call", conv_id, {"user": user}, actor=user)
    return {"ok": True}


@router.post("/desk/api/conversations/{conv_id}/messages")
def api_desk_message(conv_id: str, body: DeskMessageIn, user: DeskUser) -> dict[str, Any]:
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not holds_lock(conv.get("lock_by"), conv.get("lock_until"), user):
        raise HTTPException(status_code=409, detail="Take over this conversation first.")
    if conv.get("is_opted_out") or conv["state"] == "opted_out":
        raise HTTPException(status_code=409, detail="Customer opted out. No more messages.")

    try:
        assert_no_promise(body.text)
    except PromiseViolation as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Blocked: promise phrase not allowed ({exc.term}).",
        ) from exc

    msg = add_message(conv_id, "out", "desk", body.text.strip())
    audit.append("desk_message", conv_id, {"message_id": msg["id"]}, actor=user)
    return {
        "id": msg["id"],
        "direction": msg["direction"],
        "author": msg["author"],
        "text": msg["text"],
        "created_at": msg["created_at"].astimezone(IST).isoformat(),
    }


@router.post("/desk/api/conversations/{conv_id}/actions")
def api_desk_action(conv_id: str, body: DeskActionIn, user: DeskUser) -> dict[str, Any]:
    conv = get_conversation_detail_db(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not holds_lock(conv.get("lock_by"), conv.get("lock_until"), user):
        raise HTTPException(status_code=409, detail="Take over this conversation first.")

    if conv.get("is_test"):
        # The outbox sends with our own TMS key, and this shipment belongs to the caller's.
        raise HTTPException(
            status_code=409, detail="Test chat: reply here, but its TMS key is not ours to use."
        )

    pincode_result = None
    if body.action.get("type") == "address_update":
        # The desk agent is the identity check, so step-up and the one-change limit are waived.
        conv = {**conv, "address_changes": 0, "step_up_passed": True}
        pincode = str(body.action.get("pincode") or "").strip()
        if re.fullmatch(r"[0-9]{6}", pincode):
            try:
                pincode_result = get_tms_client().check_pincode(pincode)
            except Exception as exc:
                raise HTTPException(
                    status_code=503, detail="Could not check the pincode. Try again."
                ) from exc
        else:
            pincode_result = {"valid": False, "serviceable": False}

    decision = decide(conv, body.action, now_ist(), pincode_result=pincode_result)
    if not isinstance(decision, Allow):
        raise HTTPException(status_code=400, detail=_format_refusal(decision))

    action = decision.action
    if action["type"] == "address_update":
        action = {**action, "city": city_for_pincode(conv["city"], action["pincode"])}
    try:
        intent = enqueue(conv_id, conv, action, created_by=user)
    except ActionConflict as exc:
        raise HTTPException(status_code=409, detail=_CONFLICT_TEXT[exc.reason]) from exc
    audit.append(
        "desk_action_enqueued",
        conv_id,
        {"intent_id": intent["intent_id"], "action_type": decision.action.get("type")},
        actor=user,
    )
    return {"ok": True, "intent_id": intent["intent_id"], "status": intent["status"]}


@router.get("/desk/api/metrics", response_model=Metrics)
def api_metrics(_user: DeskUser) -> Metrics:
    return load_metrics()
