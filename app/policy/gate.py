from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from app.agent.dates import SundayConflict, day_instead_of_sunday, resolve
from app.policy.brands import brand_allows
from app.policy.hijack import check_address_change
from app.policy.promises import find_promise

# IST hour each slot ends. shortcut: assumed hours, the brief gives none; replace with Dellivery's.
SLOT_END_HOUR = {"morning": 12, "afternoon": 16, "evening": 20}
PINCODE_6_RE = re.compile(r"^\d{6}$")


@dataclass(frozen=True)
class Allow:
    action: dict[str, Any]
    kind: Literal["allow"] = "allow"


@dataclass(frozen=True)
class Ask:
    question_key: str
    params: dict[str, Any] | None = None
    kind: Literal["ask"] = "ask"


@dataclass(frozen=True)
class Refuse:
    reason_key: str
    params: dict[str, Any] | None = None
    kind: Literal["refuse"] = "refuse"


@dataclass(frozen=True)
class Handoff:
    reason: str
    kind: Literal["handoff"] = "handoff"


GateDecision = Allow | Ask | Refuse | Handoff


PENDING_STATUSES = {"approved", "queued", "sent"}


def find_conflict(
    action_type: str, others: Iterable[Mapping[str, Any]], *, by_desk: bool
) -> str | None:
    """Say why an action clashes with the shipment's other live intents, or None.

    `others` are its approved, queued, sent or confirmed intents with a different payload, plus
    the slots replaced since this delivery attempt. The customer's rules are the table in
    docs/API.md section 5.
    """
    if action_type == "opt_out":
        return None
    others = [o for o in others if o["action"]["type"] != "opt_out"]
    if any(o["status"] in PENDING_STATUSES for o in others):
        return "action_in_progress"
    confirmed = {o["action"]["type"] for o in others if o["status"] == "confirmed"}
    if "rto" in confirmed:
        return "return_is_final"
    if by_desk or not confirmed:
        return None
    slots = sum(o["action"]["type"] == "reattempt" for o in others)
    refused = {
        "rto": True,
        "address_update": bool(confirmed & {"reattempt", "address_update"}),
        "reattempt": slots > 1,  # the booked one and the one it replaced
    }
    return "already_actioned" if refused.get(action_type) else None


def _book(target: date, slot: str, now: datetime) -> GateDecision:
    if target == now.date() and now.hour >= SLOT_END_HOUR[slot]:
        return Ask("ask_slot_passed")
    return Allow({"type": "reattempt", "date": target.isoformat(), "slot": slot})


def decide(
    conversation: Mapping[str, Any],
    proposal: Mapping[str, Any],
    now: datetime,
    *,
    pincode_result: Mapping[str, Any] | None = None,
    outbound_text: str | None = None,
) -> GateDecision:
    """Pure policy gate implementing every PRD acceptance criterion.

    Zero I/O: pincode serviceability is passed in via `pincode_result`.
    """
    if outbound_text is not None and find_promise(outbound_text) is not None:
        return Refuse("promise_blocked")

    state = str(conversation.get("state") or "")
    if state == "opted_out" or conversation.get("opted_out"):
        return Refuse("already_opted_out")

    action_type = str(proposal.get("type") or "")

    if action_type == "opt_out":
        return Allow({"type": "opt_out"})

    if not brand_allows(conversation.get("brand"), action_type):
        return Handoff("not_allowed_for_brand")

    if action_type in {"close_politely", "redirect", "no_promise"}:
        return Allow({"type": action_type})

    if action_type == "handoff":
        return Handoff(str(proposal.get("reason") or "needs_person"))

    if action_type == "prepaid":
        return Allow({"type": "prepaid"})

    if action_type == "rto":
        reason = str(proposal.get("reason") or "not_wanted")
        if reason not in {"not_ordered", "not_wanted"}:
            return Refuse("invalid_rto_reason")
        return Allow({"type": "rto", "reason": reason})

    if action_type == "reattempt":
        slot = proposal.get("slot")
        has_slot = slot in SLOT_END_HOUR
        raw_date = proposal.get("date")
        day_offset = proposal.get("day_offset")
        weekday = proposal.get("weekday")

        if raw_date:
            try:
                target = date.fromisoformat(str(raw_date))
            except ValueError:
                return Ask("ask_day")
            today = now.date()
            delta = (target - today).days
            if delta < 0 or delta > 3:
                return Ask("ask_day_window")
            if not has_slot:
                return Ask("ask_slot")
            if target.weekday() == 6:
                offer = day_instead_of_sunday(target, today)
                return Ask("sunday_offer", {"next_date": offer.isoformat(), "slot": slot})
            return _book(target, slot, now)

        if day_offset is None and weekday is None:
            return Ask("ask_day" if has_slot else "ask_slot")

        try:
            resolved = resolve(day_offset=day_offset, weekday=weekday, now=now)
        except ValueError:
            return Ask("ask_day_window")

        if not has_slot:
            return Ask("ask_slot")
        if isinstance(resolved, SundayConflict):
            return Ask(
                "sunday_offer",
                {"next_date": resolved.next_allowed.isoformat(), "slot": slot},
            )
        return _book(resolved, slot, now)

    if action_type == "address_update":
        line1 = (proposal.get("line1") or "").strip()
        landmark = (proposal.get("landmark") or "").strip() or None
        pincode = str(proposal.get("pincode") or "").strip()

        if not line1:
            return Ask("ask_address")
        if not pincode or not PINCODE_6_RE.match(pincode):
            return Ask("ask_pincode", {"pincode": pincode})
        if pincode_result is None:
            return Ask("pincode_check_required")
        if pincode_result.get("error"):
            return Handoff("pincode_check_error")
        if not (pincode_result.get("valid") and pincode_result.get("serviceable")):
            return Ask("ask_pincode", {"pincode": pincode})

        hijack_res = check_address_change(
            conversation,
            pincode,
            step_up_answer=proposal.get("step_up_answer"),
        )
        if hijack_res.decision == "handoff":
            return Handoff(hijack_res.reason)
        if hijack_res.decision == "step_up":
            return Ask("step_up_verify", {"pincode": pincode})

        return Allow(
            {
                "type": "address_update",
                "line1": line1,
                "landmark": landmark,
                "pincode": pincode,
            }
        )

    return Handoff("unknown_action")
