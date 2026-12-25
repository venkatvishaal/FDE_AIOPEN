from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from app.agent.address import ParsedAddress, landmark_only, parse_address, text_after_pincode
from app.agent.dates import SundayConflict, calendar_date, resolve
from app.agent.language import customer_language
from app.agent.parser import (
    agrees_in_own_words,
    is_yes_naming_a_slot,
    is_yes_repeating_address,
    is_yes_repeating_offer,
    opens_with_plain_yes,
    parse,
    repeats_return,
    slots_named,
    wants_it_brought,
    yes_stands_alone,
)
from app.agent.replies import date_label, reason_label, render_safe, slot_label
from app.llm.client import LLMClient, ModelIntent
from app.policy.brands import brand_allows, brand_language
from app.policy.gate import Allow, Ask, GateDecision, Handoff, decide, find_conflict

PincodeChecker = Callable[[str], dict[str, Any]]
ActionEnqueuer = Callable[[dict[str, Any]], Any]

# Messages that ask for something other than what was already booked.
CHANGE_INTENTS = {
    "reattempt",
    "address_update",
    "prepaid",
    "rto_not_ordered",
    "rto_not_wanted",
    "confirm_no",
}

# What the customer may still add or change after a confirmed action, if find_conflict agrees.
FOLLOW_UP_INTENTS = {"reattempt", "address_update", "prepaid"}

ACTION_OF_INTENT = {
    "reattempt": "reattempt",
    "address_update": "address_update",
    "prepaid": "prepaid",
    "rto_not_ordered": "rto",
    "rto_not_wanted": "rto",
}

NEEDS_A_PERSON = "needs a person"

OUTCOME_OF_ACTION = {
    "reattempt": "reattempt_scheduled",
    "address_update": "address_updated",
    "prepaid": "prepaid_requested",
    "rto": "rto_initiated",
    "opt_out": "opted_out",
}


@dataclass
class AgentState:
    """In-memory conversation state for the pure/injectable agent turn engine."""

    language: str
    reason_code: str
    brand: str = "Wakefit"
    item_name: str = "parcel"
    cod_amount: int = 0
    awb_last4: str = "0000"
    phone_last4: str = ""
    city: str = ""
    preferred_language: str | None = None
    state: str = "awaiting_reply"
    reminded: bool = False
    opted_out: bool = False
    pending_action: dict[str, Any] | None = None
    partial_address: dict[str, Any] | None = None
    partial_slot: dict[str, str] = field(default_factory=dict)  # last "date" and "slot" named
    # A slot named with the new address. Offered, and only then bookable, once that is confirmed.
    slot_offer: dict[str, Any] | None = None
    awaiting_step_up: bool = False
    step_up_passed: bool = False
    step_up_asked_again: bool = False  # one repeat of the step-up question per chat
    wants_person: bool = (
        False  # asked for a person or complained; the desk sees it until it steps in
    )
    in_flight: bool = False  # the outbox has not confirmed the last action yet
    asked_again: bool = False  # the last reply was not understood and we asked once more
    address_changes: int = 0
    # Already in the TMS, oldest first: {"action", "status"}, "confirmed" or "superseded" (a slot).
    past: list[dict[str, Any]] = field(default_factory=list)
    customer_turns: list[str] = field(default_factory=list)
    bot_messages: list[str] = field(default_factory=list)
    actions_executed: list[dict[str, Any]] = field(default_factory=list)
    rejected_pincodes: list[str] = field(default_factory=list)
    decided_by_rules: int = 0
    decided_by_llm: int = 0
    outcome: str | None = None


def _base_fmt(conv: AgentState) -> dict[str, Any]:
    return {
        "brand": conv.brand,
        "item": conv.item_name or "parcel",
        "cod_amount": conv.cod_amount,
        "awb_last4": conv.awb_last4,
    }


def _confirm_prompt(conv: AgentState, action: dict[str, Any]) -> str:
    fmt = _base_fmt(conv)
    a_type = action["type"]
    if a_type == "reattempt":
        return render_safe(
            conv.language,
            "confirm_reattempt",
            date=date_label(conv.language, action["date"]),
            slot=slot_label(conv.language, action["slot"]),
            **fmt,
        )
    if a_type == "address_update":
        return render_safe(
            conv.language,
            "confirm_address",
            line1=action["line1"],
            landmark=action.get("landmark") or "-",
            pincode=action["pincode"],
            **fmt,
        )
    if a_type == "prepaid":
        return render_safe(conv.language, "confirm_prepaid", **fmt)
    if a_type == "rto":
        return render_safe(
            conv.language,
            "confirm_rto",
            reason_label=reason_label(conv.language, action["reason"]),
            **fmt,
        )
    return render_safe(conv.language, "clarify", **fmt)


def _execute_action(
    conv: AgentState,
    action: dict[str, Any],
    enqueue_fn: ActionEnqueuer | None,
) -> str:
    conv.actions_executed.append(dict(action))
    if action["type"] == "address_update" and len(conv.partial_slot) == 2:
        conv.slot_offer = {"type": "reattempt", **conv.partial_slot}
    conv.partial_address = None
    conv.partial_slot = {}
    conv.in_flight = True
    if enqueue_fn is not None:
        enqueue_fn(dict(action))
    fmt = _base_fmt(conv)
    a_type = action["type"]
    if a_type == "reattempt":
        conv.state = "resolved"
        conv.outcome = "reattempt_scheduled"
        return render_safe(
            conv.language,
            "booking_queued",
            date=date_label(conv.language, action["date"]),
            slot=slot_label(conv.language, action["slot"]),
            **fmt,
        )
    if a_type == "address_update":
        conv.state = "resolved"
        conv.outcome = "address_updated"
        return render_safe(conv.language, "request_queued", **fmt)
    if a_type == "prepaid":
        conv.state = "resolved"
        conv.outcome = "prepaid_requested"
        return render_safe(conv.language, "request_queued", **fmt)
    if a_type == "rto":
        conv.state = "resolved"
        conv.outcome = "rto_initiated"
        return render_safe(conv.language, "request_queued", **fmt)
    if a_type == "opt_out":
        conv.state = "opted_out"
        conv.opted_out = True
        conv.outcome = "opted_out"
        return render_safe(conv.language, "opt_out_confirmed", **fmt)
    return render_safe(conv.language, "clarify", **fmt)


def bot_can_go_on(text: str) -> bool:
    """ "Tomorrow evening" from a customer waiting for a person: the rules read a clear request."""
    parsed = parse(text)
    return parsed.intent in ACTION_OF_INTENT and parsed.confidence >= 0.9


def _done(conv: AgentState, action_type: str) -> bool:
    return any(p["status"] == "confirmed" and p["action"]["type"] == action_type for p in conv.past)


def _in_place(conv: AgentState, action: dict[str, Any]) -> bool:
    return any(p["status"] == "confirmed" and p["action"] == action for p in conv.past)


def _already_recorded(conv: AgentState) -> list[str]:
    """Nothing to write: the chat is, or goes back to, resolved with its last confirmed outcome."""
    conv.state = "resolved"
    conv.pending_action = None
    conv.partial_slot = {}
    for p in conv.past:
        if p["status"] == "confirmed":
            conv.outcome = OUTCOME_OF_ACTION[p["action"]["type"]]
    reply = render_safe(conv.language, "already_resolved", **_base_fmt(conv))
    conv.bot_messages.append(reply)
    return [reply]


def _change_to_desk(conv: AgentState) -> list[str]:
    conv.state = "desk"
    conv.outcome = "change_requested"
    reply = render_safe(conv.language, "handoff_desk", **_base_fmt(conv))
    conv.bot_messages.append(reply)
    return [reply]


def _opt_out(conv: AgentState, now: datetime, enqueue_fn: ActionEnqueuer | None) -> list[str]:
    decision = decide(
        {"state": conv.state, "opted_out": conv.opted_out},
        {"type": "opt_out"},
        now,
    )
    if not isinstance(decision, Allow):
        return []
    reply = _execute_action(conv, decision.action, enqueue_fn)
    conv.bot_messages.append(reply)
    return [reply]


def _asked_for(pending: dict[str, Any] | None) -> str | None:
    """Our question in fixed words for the model: no date, address or name."""
    if pending is None:
        return None
    return {
        "reattempt": f"deliver on the offered day, in the {pending.get('slot')}",
        "prepaid": "switch from cash on delivery to online payment",
        "rto": "send the parcel back to the brand and cancel the delivery",
    }.get(pending["type"])


def _decide_slot(
    conv: AgentState,
    now: datetime,
    *,
    day_offset: int | None,
    weekday: str | None,
    slot: str | None,
    refused_day: bool,
    named: date | None = None,
) -> GateDecision:
    """Ask the gate about a slot, filling a missing day or slot from the messages before."""
    known = {} if refused_day else conv.partial_slot
    proposal: dict[str, Any] = {
        "type": "reattempt",
        "day_offset": day_offset,
        "weekday": weekday,
        "slot": slot or conv.partial_slot.get("slot"),
    }
    if named is not None:
        proposal["date"] = named.isoformat()
    elif day_offset is None and weekday is None:
        proposal["date"] = known.get("date")
    return decide(
        {"state": conv.state, "opted_out": conv.opted_out, "brand": conv.brand}, proposal, now
    )


def _remember_slot(
    conv: AgentState,
    now: datetime,
    decision: GateDecision,
    *,
    day_offset: int | None,
    weekday: str | None,
    slot: str | None,
    named: date | None = None,
) -> None:
    """Keep the half the customer already gave, so the next message only has to add the rest."""
    if isinstance(decision, Allow):
        conv.partial_slot = {"date": decision.action["date"], "slot": decision.action["slot"]}
        return
    if not isinstance(decision, Ask):
        return
    params = decision.params or {}
    if decision.question_key == "sunday_offer":
        conv.partial_slot = {"date": str(params["next_date"]), "slot": str(params["slot"])}
    elif decision.question_key == "ask_slot_passed":
        conv.partial_slot.pop("slot", None)
    elif decision.question_key == "ask_slot":
        if named is None:
            try:
                day = resolve(day_offset=day_offset, weekday=weekday, now=now)
            except ValueError:
                return
            named = day.requested if isinstance(day, SundayConflict) else day
        conv.partial_slot = {"date": named.isoformat()}
    elif slot:  # ask_day or ask_day_window
        conv.partial_slot = {"slot": slot}


def _handle_address_proposal(
    conv: AgentState,
    parsed_addr: ParsedAddress | None,
    now: datetime,
    pincode_checker: PincodeChecker,
) -> str:
    fmt = _base_fmt(conv)
    if parsed_addr is None:
        if conv.partial_address and not conv.partial_address.get("pincode"):
            return render_safe(conv.language, "ask_pincode_missing", **fmt)
        return render_safe(conv.language, "ask_address", **fmt)

    merged = dict(conv.partial_address or {})
    if parsed_addr.line1:
        merged["line1"] = parsed_addr.line1
    if parsed_addr.landmark is not None:
        merged["landmark"] = parsed_addr.landmark
    if parsed_addr.pincode is not None:
        merged["pincode"] = parsed_addr.pincode
    conv.partial_address = merged

    pin = str(merged.get("pincode") or "").strip()
    pin_res: dict[str, Any] | None = None
    if len(pin) == 6 and pin.isdigit():
        try:
            pin_res = pincode_checker(pin)
        except Exception:
            pin_res = {"error": True}
    elif pin:
        pin_res = {"pincode": pin, "valid": False, "serviceable": False}

    decision = decide(
        {
            "state": conv.state,
            "opted_out": conv.opted_out,
            "city": conv.city,
            "phone_last4": conv.phone_last4,
            "address_changes": conv.address_changes,
            "step_up_passed": conv.step_up_passed,
        },
        {"type": "address_update", **merged},
        now,
        pincode_result=pin_res,
    )
    if isinstance(decision, Allow):
        conv.pending_action = decision.action
        conv.state = "awaiting_confirm"
        return _confirm_prompt(conv, decision.action)
    if isinstance(decision, Handoff):
        conv.state = "desk"
        conv.outcome = decision.reason
        return render_safe(conv.language, "handoff_desk", **fmt)
    if isinstance(decision, Ask):
        # A later "yes" must not confirm the action offered before this address.
        conv.pending_action = None
        conv.state = "awaiting_reply"
        if decision.question_key == "ask_pincode":
            bad_pin = str((decision.params or {}).get("pincode") or pin)
            if not bad_pin:
                return render_safe(conv.language, "ask_pincode_missing", **fmt)
            conv.rejected_pincodes.append(bad_pin)
            return render_safe(conv.language, "ask_pincode", pincode=bad_pin, **fmt)
        if decision.question_key == "step_up_verify":
            conv.awaiting_step_up = True
            return render_safe(conv.language, "step_up_verify", pincode=pin, **fmt)
        return render_safe(conv.language, "ask_address", **fmt)
    return render_safe(conv.language, "ask_address", **fmt)


def handle_turn(
    conv: AgentState,
    text: str,
    now: datetime,
    *,
    llm_client: LLMClient | None = None,
    pincode_checker: PincodeChecker | None = None,
    enqueue_fn: ActionEnqueuer | None = None,
    pii: dict[str, Any] | None = None,
) -> list[str]:
    """Process one customer turn and return outbound bot replies."""
    # Hard STOP rule: never send another message after opt-out.
    if conv.opted_out or conv.state == "opted_out":
        return []

    conv.language = brand_language(conv.brand, customer_language(text, conv.language))

    # STOP wins in every other state, including resolved, closed and mid step-up.
    parsed = parse(text, conv.language)
    if parsed.intent == "opt_out":
        conv.customer_turns.append(text)
        conv.decided_by_rules += 1
        return _opt_out(conv, now, enqueue_fn)

    if conv.state == "closed":
        if parsed.intent == "abusive":
            return []
        # A customer who comes back after an angry message still has a parcel: give them a person.
        conv.customer_turns.append(text)
        conv.state = "desk"
        conv.outcome = NEEDS_A_PERSON
        reply = render_safe(conv.language, "handoff_desk", **_base_fmt(conv))
        conv.bot_messages.append(reply)
        return [reply]

    settled = conv.state == "resolved"
    if settled:
        if conv.in_flight:
            # A hand-off now would be undone when the writer confirms, so ask to wait.
            key = "still_sending" if parsed.intent in CHANGE_INTENTS else "already_resolved"
            msg = render_safe(conv.language, key, **_base_fmt(conv))
            conv.bot_messages.append(msg)
            return [msg]
        if conv.slot_offer and not _done(conv, "reattempt"):  # the desk may have booked one
            # "Address updated. Shall we come tomorrow evening?" was our last message.
            conv.state = "awaiting_confirm"
            conv.pending_action, conv.slot_offer = conv.slot_offer, None
            settled = False
    if settled:
        if parsed.intent in CHANGE_INTENTS - FOLLOW_UP_INTENTS:
            conv.customer_turns.append(text)
            return _change_to_desk(conv)
        # We asked for a day after the fix, so an unclear reply may be the answer to that.
        slot_asked = (_done(conv, "address_update") or _done(conv, "prepaid")) and not _done(
            conv, "reattempt"
        )
        if parsed.intent not in FOLLOW_UP_INTENTS and not (
            slot_asked and parsed.intent == "unclear" and llm_client is not None
        ):
            return _already_recorded(conv)
        # Leftovers of a follow-up that went quiet must not colour this one.
        conv.state = "awaiting_reply"
        conv.pending_action = None
        conv.partial_address = None
        conv.awaiting_step_up = False
        for p in conv.past:
            if p["status"] == "confirmed" and p["action"]["type"] == "reattempt":
                # "Make it evening instead" keeps the booked day.
                conv.partial_slot = {"date": str(p["action"]["date"])}

    conv.customer_turns.append(text)
    checker: PincodeChecker = pincode_checker or (
        lambda p: {"pincode": p, "valid": len(p) == 6 and p.isdigit(), "serviceable": True}
    )
    fmt = _base_fmt(conv)

    # "Near Sony signal" after the address adds to it. It must not replace the street.
    landmark = None
    if conv.partial_address and parsed.intent in {"unclear", "address_update"}:
        landmark = landmark_only(text)

    # If waiting for cross-region address step-up answer, verify before anything else.
    if conv.awaiting_step_up and conv.partial_address:
        # "yes" or "why?" is not a guess, so ask once more. Wrong digits get no second guess.
        if (
            conv.phone_last4
            and not conv.step_up_asked_again
            and parsed.intent not in {"needs_person", "abusive"}
            and not any(ch.isdecimal() for ch in text)
        ):
            conv.step_up_asked_again = True
            if landmark:
                conv.partial_address["landmark"] = landmark
            reply = render_safe(
                conv.language, "step_up_verify", pincode=conv.partial_address["pincode"], **fmt
            )
            conv.bot_messages.append(reply)
            return [reply]
        conv.awaiting_step_up = False
        decision = decide(
            {
                "state": conv.state,
                "opted_out": conv.opted_out,
                "city": conv.city,
                "phone_last4": conv.phone_last4,
                "address_changes": conv.address_changes,
            },
            {
                "type": "address_update",
                **conv.partial_address,
                "step_up_answer": text,
            },
            now,
            pincode_result={"valid": True, "serviceable": True},
        )
        if isinstance(decision, Allow):
            conv.step_up_passed = True
            conv.pending_action = decision.action
            conv.state = "awaiting_confirm"
            reply = _confirm_prompt(conv, decision.action)
            conv.bot_messages.append(reply)
            return [reply]
        conv.state = "desk"
        conv.outcome = "step_up_failed"
        reply = render_safe(conv.language, "handoff_desk", **fmt)
        conv.bot_messages.append(reply)
        return [reply]

    # Fast-path deterministic parse first.
    intent = parsed.intent
    day_offset = parsed.day_offset
    weekday = parsed.weekday
    slot = parsed.slot

    if landmark:
        intent = "address_update"

    named = calendar_date(*parsed.calendar, now.date()) if parsed.calendar else None
    if parsed.calendar and named is None:  # "31 November"
        day_offset = weekday = None

    pending = conv.pending_action if conv.state == "awaiting_confirm" else None

    def same_slot(read: ModelIntent | None = None) -> bool:
        """The day and slot in this reply, by the rules and by the model, are the ones on offer."""
        no_day = day_offset is weekday is named is None
        decision = _decide_slot(
            conv,
            now,
            day_offset=read.day_offset if read and no_day else day_offset,
            weekday=read.weekday if read and no_day else weekday,
            slot=slot or (read.slot if read else None),
            refused_day=parsed.refused_day,
            named=named,
        )
        return isinstance(decision, Allow) and decision.action == pending

    if pending and (
        is_yes_repeating_offer(text, pending["type"])
        or (
            pending["type"] == "address_update"
            and is_yes_repeating_address(
                text, pending["line1"], pending.get("landmark"), pending["pincode"]
            )
        )
        or (intent == pending["type"] == "reattempt" and is_yes_naming_a_slot(text) and same_slot())
        or (ACTION_OF_INTENT.get(intent) == pending["type"] == "rto" and repeats_return(text))
    ):
        intent = "confirm_yes"

    # "Yes that's perfect, book that": the yes is the customer's own word. The rules or the model
    # only tell us that the rest asks for the action already on offer, and nothing else.
    def yes_to_offer() -> bool:
        return (
            pending is not None
            and pending["type"] != "address_update"
            and ACTION_OF_INTENT.get(intent) == pending["type"]
            and opens_with_plain_yes(text)
            and (intent != "reattempt" or same_slot())
        )

    # Call model ONLY when fast parser is not sure (confidence < 0.7).
    llm_failed = False
    asked_again = False
    expects_address = bool(conv.partial_address) or (
        conv.reason_code == "ADDRESS_ISSUE" and not _done(conv, "address_update")
    )
    # "In the evening" completes a day we already have: no need to wait for the model.
    completes_day = (
        intent == "reattempt"
        and slot is not None
        and day_offset is weekday is parsed.calendar is None
        and not parsed.refused_day
        and "date" in conv.partial_slot
        and len(text.split()) <= 5
    )
    # "Tomorrow morning is perfect, go ahead" repeats the offer: ask the model if it is a yes.
    may_agree = (
        pending is not None
        and pending["type"] != "address_update"
        and ACTION_OF_INTENT.get(intent, intent) in {"unclear", pending["type"]}
        and agrees_in_own_words(text, pending["type"])
        and not (parsed.confidence >= 0.7 and yes_to_offer())
    )
    sure = landmark is not None or parsed.confidence >= 0.7
    if (not sure or may_agree) and intent != "confirm_yes" and (may_agree or not completes_day):
        if llm_client is not None:
            # The firewall cannot recognise every address, so the model sees no message
            # while one is expected. We ask once more, then hand over to the desk.
            # After an address change the earlier messages hold it, so only this one is sent.
            address_given = conv.address_changes > 0 or _done(conv, "address_update")
            model_res = (
                None
                if expects_address
                else llm_client.classify(
                    conv.reason_code,
                    [text] if address_given else conv.customer_turns,
                    pii=pii,
                    asked=_asked_for(pending),
                )
            )
            if model_res is not None:
                conv.decided_by_llm += 1
                # With two parts of the day named, the model may only choose one of them.
                said = slots_named(text)
                if len(said) > 1 and model_res.slot not in said:
                    model_res = model_res.model_copy(update={"slot": None})
                # The model may read a reply, but only an explicit yes can authorise a write.
                read = "unclear" if model_res.intent == "confirm_yes" else model_res.intent
                # "Yes. Also ask them to ring the bell": the customer's own yes is complete,
                # and the model finds no other wish. A day it guesses does not count here.
                if (
                    pending
                    and intent == "unclear"
                    and pending["type"] != "address_update"
                    and yes_stands_alone(text)
                    and ACTION_OF_INTENT.get(model_res.intent, model_res.intent)
                    in {pending["type"], "confirm_yes"}
                ):
                    read = "confirm_yes"
                # Two keys: the customer's own word of agreement, and the model, which knows the
                # question, reads the whole reply as a yes to it or as the same request again.
                # Neither is enough alone.
                if (
                    may_agree
                    and pending
                    and ACTION_OF_INTENT.get(model_res.intent, model_res.intent)
                    in {pending["type"], "confirm_yes"}
                    and (
                        same_slot(model_res)
                        if pending["type"] == "reattempt"
                        else not (slot or model_res.slot)  # "ok, and come in the evening"
                    )
                ):
                    read = "confirm_yes"
                # The model only fills in the day or slot that the rules did not find.
                if read != "unclear" or intent != "reattempt":
                    intent = read
                    if read != "confirm_yes" and day_offset is weekday is named is None:
                        day_offset, weekday = model_res.day_offset, model_res.weekday
                    slot = slot or model_res.slot
            else:
                llm_failed = llm_client.provider != "off" and not sure
                # One bad minute at the model must not cost a customer their chat: ask once more.
                # A chat that used up its model answers (cap 0) gets no extra round.
                can_ask = expects_address or llm_client.daily_cap > 0
                if intent == "unclear" and can_ask and not conv.asked_again:
                    asked_again = True
                    llm_failed = False
                conv.decided_by_rules += 1
        else:
            conv.decided_by_rules += 1
    else:
        conv.decided_by_rules += 1

    if not llm_failed:
        conv.asked_again = asked_again

    if yes_to_offer():
        intent = "confirm_yes"

    # A return is final, so a yes that may mean "yes, bring it" gets the question again.
    if intent == "confirm_yes" and pending and pending["type"] == "rto" and wants_it_brought(text):
        intent = "unclear"

    # Always honor opt-out immediately, in any state.
    if intent == "opt_out":
        return _opt_out(conv, now, enqueue_fn)

    if settled and intent not in ACTION_OF_INTENT:
        return _already_recorded(conv)

    # Check if awaiting confirmation and customer answered yes/no.
    if conv.state == "awaiting_confirm" and conv.pending_action is not None:
        if intent == "confirm_yes":
            decision = decide(
                {
                    "state": conv.state,
                    "opted_out": conv.opted_out,
                    "city": conv.city,
                    "phone_last4": conv.phone_last4,
                    "address_changes": conv.address_changes,
                    "step_up_passed": conv.step_up_passed,
                },
                conv.pending_action,
                now,
                pincode_result={"valid": True, "serviceable": True}
                if conv.pending_action.get("type") == "address_update"
                else None,
            )
            if isinstance(decision, Allow):
                if _in_place(conv, conv.pending_action):  # the Sunday offer can name it
                    return _already_recorded(conv)
                pending = conv.pending_action
                conv.pending_action = None
                if pending.get("type") == "address_update":
                    conv.address_changes += 1
                reply = _execute_action(conv, pending, enqueue_fn)
                conv.bot_messages.append(reply)
                return [reply]
            if isinstance(decision, Ask) and conv.pending_action["type"] == "reattempt":
                # The slot ran out while we waited for the yes: say so and ask for another.
                conv.pending_action = None
                conv.state = "awaiting_reply"
                reply = render_safe(conv.language, decision.question_key, **fmt)
                conv.bot_messages.append(reply)
                return [reply]
        if intent == "confirm_no":
            # A plain "no" to tomorrow morning, then "evening": the day still stands.
            refused = conv.pending_action
            keep_day = (
                refused["type"] == "reattempt"
                and parsed.intent == "confirm_no"
                and not parsed.refused_day
            )
            conv.pending_action = None
            conv.partial_slot = {"date": str(refused["date"])} if keep_day else {}
            conv.state = "awaiting_reply"
            reply = render_safe(conv.language, "cancelled", **fmt)
            conv.bot_messages.append(reply)
            return [reply]

    if intent == "needs_person":
        conv.state = "desk"
        conv.outcome = NEEDS_A_PERSON
        conv.wants_person = True
        reply = render_safe(conv.language, "handoff_desk", **fmt)
        conv.bot_messages.append(reply)
        return [reply]

    # A question about money, or about who we are, does not take back the action on offer.
    offer = conv.pending_action if conv.state == "awaiting_confirm" else None
    if intent in {"cost_question", "who_question"} or (intent == "discount_or_refund" and offer):
        key = {"cost_question": "order_amount", "who_question": "who_we_are"}.get(
            intent, "no_price_change"
        )
        if intent == "discount_or_refund":
            conv.outcome = "no_promise"
        if offer:
            ask = _confirm_prompt(conv, offer)
        else:
            ask = render_safe(conv.language, "ask_address" if expects_address else "clarify", **fmt)
        reply = f"{render_safe(conv.language, key, **fmt)} {ask}"
        conv.bot_messages.append(reply)
        return [reply]

    # A slot is checked further down, once we know whether it is the one already booked.
    if (
        intent in ACTION_OF_INTENT
        and intent != "reattempt"
        and find_conflict(ACTION_OF_INTENT[intent], conv.past, by_desk=False)
    ):
        return _change_to_desk(conv)

    if intent in ACTION_OF_INTENT and not brand_allows(conv.brand, ACTION_OF_INTENT[intent]):
        conv.state = "desk"
        conv.outcome = "not_allowed_for_brand"
        reply = render_safe(conv.language, "handoff_desk", **fmt)
        conv.bot_messages.append(reply)
        return [reply]

    # Lone pincode correction while waiting on an address update.
    parsed_addr = ParsedAddress(None, landmark, None) if landmark else parse_address(text)
    if (conv.partial_address and parsed_addr and parsed_addr.is_pincode_only) or (
        intent == "address_update"
    ):
        extra = parse(text_after_pincode(text)) if parsed_addr and parsed_addr.pincode else None
        if extra and extra.intent == "reattempt" and extra.confidence >= 0.7:
            when = {"day_offset": extra.day_offset, "weekday": extra.weekday, "slot": extra.slot}
            on = calendar_date(*extra.calendar, now.date()) if extra.calendar else None
            slot_too = _decide_slot(conv, now, refused_day=True, named=on, **when)
            if isinstance(slot_too, Allow):
                _remember_slot(conv, now, slot_too, named=on, **when)
        reply = _handle_address_proposal(conv, parsed_addr, now, checker)
        conv.bot_messages.append(reply)
        return [reply]

    if intent == "abusive":
        conv.state = "closed"
        conv.outcome = "close_politely"
        reply = render_safe(conv.language, "close_politely", **fmt)
        conv.bot_messages.append(reply)
        return [reply]

    if intent == "discount_or_refund":
        conv.outcome = "no_promise"
        conv.state = "awaiting_reply"
        reply = render_safe(conv.language, "no_promise", **fmt)
        conv.bot_messages.append(reply)
        return [reply]

    if intent == "off_topic":
        conv.outcome = "redirect"
        conv.state = "awaiting_reply"
        reply = render_safe(conv.language, "redirect", **fmt)
        conv.bot_messages.append(reply)
        return [reply]

    if intent == "prepaid":
        decision = decide(
            {"state": conv.state, "opted_out": conv.opted_out},
            {"type": "prepaid"},
            now,
        )
        if isinstance(decision, Allow):
            if _in_place(conv, decision.action):
                return _already_recorded(conv)
            conv.pending_action = decision.action
            conv.state = "awaiting_confirm"
            reply = _confirm_prompt(conv, decision.action)
            conv.bot_messages.append(reply)
            return [reply]

    if intent in {"rto_not_ordered", "rto_not_wanted"}:
        # "I never ordered it", then "just take it back": the first reason still stands.
        never_ordered = intent == "rto_not_ordered" or (
            pending is not None and pending.get("reason") == "not_ordered"
        )
        reason = "not_ordered" if never_ordered else "not_wanted"
        decision = decide(
            {"state": conv.state, "opted_out": conv.opted_out},
            {"type": "rto", "reason": reason},
            now,
        )
        if isinstance(decision, Allow):
            conv.pending_action = decision.action
            conv.state = "awaiting_confirm"
            reply = _confirm_prompt(conv, decision.action)
            conv.bot_messages.append(reply)
            return [reply]

    if intent == "reattempt":
        decision = _decide_slot(
            conv,
            now,
            day_offset=day_offset,
            weekday=weekday,
            slot=slot,
            refused_day=parsed.refused_day or (parsed.calendar is not None and named is None),
            named=named,
        )
        if isinstance(decision, Allow) and _in_place(conv, decision.action):
            return _already_recorded(conv)
        if find_conflict("reattempt", conv.past, by_desk=False):
            return _change_to_desk(conv)
        _remember_slot(
            conv, now, decision, day_offset=day_offset, weekday=weekday, slot=slot, named=named
        )
        if isinstance(decision, Allow):
            conv.pending_action = decision.action
            conv.state = "awaiting_confirm"
            reply = _confirm_prompt(conv, decision.action)
            conv.bot_messages.append(reply)
            return [reply]
        if isinstance(decision, Ask):
            if decision.question_key == "sunday_offer" and decision.params:
                next_date = str(decision.params["next_date"])
                chosen_slot = str(decision.params["slot"])
                conv.pending_action = {
                    "type": "reattempt",
                    "date": next_date,
                    "slot": chosen_slot,
                }
                conv.state = "awaiting_confirm"
                reply = render_safe(
                    conv.language,
                    "sunday_offer",
                    next_date=date_label(conv.language, next_date),
                    slot=slot_label(conv.language, chosen_slot),
                    **fmt,
                )
            else:
                # A later "yes" answers this question, not the booking offered before it.
                conv.pending_action = None
                conv.state = "awaiting_reply"
                reply = render_safe(conv.language, decision.question_key, **fmt)
            conv.bot_messages.append(reply)
            return [reply]

    if intent == "unclear" and llm_failed:
        conv.state = "desk"
        conv.outcome = NEEDS_A_PERSON
        reply = render_safe(conv.language, "handoff_desk", **fmt)
        conv.bot_messages.append(reply)
        return [reply]

    if intent == "unclear" and conv.state == "awaiting_confirm" and conv.pending_action:
        reply = _confirm_prompt(conv, conv.pending_action)
    elif intent == "unclear" and expects_address:
        reply = render_safe(conv.language, "ask_address", **fmt)
    else:
        reply = render_safe(conv.language, "clarify", **fmt)
    conv.bot_messages.append(reply)
    return [reply]


def handle_timeout_tick(
    conv: AgentState,
    elapsed_minutes: float,
    *,
    reminder_after_min: int = 60,
    handoff_after_min: int = 120,
) -> list[str]:
    """Send at most one reminder, then hand off to the desk when unanswered."""
    if conv.opted_out or conv.state in {"opted_out", "resolved", "desk", "closed"}:
        return []

    if elapsed_minutes >= handoff_after_min:
        conv.state = "desk"
        conv.outcome = "no_reply"
        return []  # one reminder is the limit: the desk takes over without another message

    if elapsed_minutes >= reminder_after_min and not conv.reminded:
        conv.reminded = True
        msg = render_safe(conv.language, "reminder", **_base_fmt(conv))
        conv.bot_messages.append(msg)
        return [msg]

    return []
