"""Why an action was taken, told only from stored messages and intents. Pure: no I/O."""

from __future__ import annotations

import re
from datetime import date, datetime
from functools import lru_cache
from string import Formatter
from typing import Any

from pydantic import BaseModel

from app.agent.address import parse_address, text_after_pincode
from app.agent.dates import SundayConflict, calendar_date, resolve
from app.agent.parser import ParseResult, parse
from app.agent.replies import date_label, load_messages, reason_label, slot_label
from app.clock import IST

NOT_FOUND = "Not found in the chat"
BY_DESK = "Nothing: the desk did this, not the chat"
STOP_NEEDS_NO_YES = "Nothing: a stop takes effect at once"

TITLES = {
    "reattempt": "Delivery slot",
    "address_update": "New address",
    "prepaid": "Online payment",
    "rto": "Return",
    "opt_out": "Stop messages",
}
STATUS_LABELS = {
    "approved": "Waiting to be sent",
    "queued": "Trying again",
    "sent": "Sent",
    "confirmed": "Confirmed",
    "superseded": "No longer current",
    "failed": "Failed",
}
# The bot messages that offer an action and wait for a yes.
_OFFERS = {
    "reattempt": ("confirm_reattempt", "sunday_offer"),
    "address_update": ("confirm_address",),
    "prepaid": ("confirm_prepaid",),
    "rto": ("confirm_rto",),
}
_LANGUAGES = ("en", "hi", "hinglish", "ta")

Message = dict[str, Any]


class Receipt(BaseModel):
    intent_id: str
    type: str
    title: str
    status: str
    status_label: str
    at: str
    asked: list[str]
    read_as: str
    read_back: str
    confirmed_by: str
    sent: str
    replaced_by: str | None = None
    date: str | None = None
    slot: str | None = None


def _when(at: datetime) -> str:
    return at.astimezone(IST).strftime("%d %b %H:%M")


def _short(day: date) -> str:
    return f"{day.day} {day:%b}"


def describe(action: dict[str, Any]) -> str:
    """The action in plain words: "Sat 26 Dec, morning"."""
    kind = action["type"]
    if kind == "reattempt":
        return f"{date_label('en', str(action['date']))}, {action['slot']}"
    if kind == "address_update":
        parts = (action.get("line1"), action.get("landmark"), action.get("pincode"))
        return ", ".join(str(p) for p in parts if p)
    if kind == "rto":
        return f"Return, {reason_label('en', str(action.get('reason')))}"
    return "Pay online instead of cash" if kind == "prepaid" else TITLES.get(kind, str(kind))


@lru_cache(maxsize=256)
def _pattern(lang: str, key: str, values: tuple[tuple[str, str], ...]) -> re.Pattern[str]:
    """A message template as a pattern, with `values` filled in and any other field left open."""
    known = dict(values)
    return re.compile(
        "".join(
            re.escape(words)
            + ("" if name is None else re.escape(known[name]) if name in known else ".*?")
            for words, name, _, _ in Formatter().parse(load_messages(lang)[key])
        ),
        re.DOTALL,
    )


def _is(text: str, key: str) -> bool:
    return any(_pattern(lang, key, ()).search(text) for lang in _LANGUAGES)


def _offers(text: str, action: dict[str, Any]) -> bool:
    """True if this bot message asks for a yes to exactly this action."""
    for lang in _LANGUAGES:
        values: dict[str, str] = {}
        if action["type"] == "reattempt":
            day = date_label(lang, str(action["date"]))
            slot = slot_label(lang, str(action["slot"]))
            values = {"date": day, "next_date": day, "slot": slot}
        elif action["type"] == "address_update":
            values = {k: str(action.get(k) or "-") for k in ("line1", "landmark", "pincode")}
        elif action["type"] == "rto":
            values = {"reason_label": reason_label(lang, str(action["reason"]))}
        for key in _OFFERS.get(action["type"], ()):
            if _pattern(lang, key, tuple(values.items())).search(text):
                return True
    return False


def _named_day(read: ParseResult, today: date) -> date | None:
    """The day a message names, seen from the day it was sent. A Sunday counts as its offer."""
    if read.calendar:
        return calendar_date(*read.calendar, today)
    try:
        day = resolve(day_offset=read.day_offset, weekday=read.weekday, now=today)
    except ValueError:
        return None
    return day.next_allowed if isinstance(day, SundayConflict) else day


def _parts_given(message: Message, action: dict[str, Any]) -> set[str]:
    """Which parts of the action this customer message names, read by the agent's own rules."""
    text = str(message["text"])
    given: set[str] = set()
    if action["type"] == "address_update":
        address = parse_address(text)
        if address:
            given = {k for k in ("line1", "pincode") if getattr(address, k) == action.get(k)}
    elif action["type"] == "reattempt":
        read = parse(text)
        if read.intent == "address_update":  # "... 411001, tomorrow evening"
            read = parse(text_after_pincode(text))
        if read.slot == action["slot"]:
            given.add("slot")
        today = message["created_at"].astimezone(IST).date()
        if (named := _named_day(read, today)) and named.isoformat() == action["date"]:
            given.add("date")
    return given


def _asked(messages: list[Message], offer: int, action: dict[str, Any]) -> list[Message]:
    """The customer's messages behind the offer at index `offer`, oldest first."""
    # The same offer may be repeated after a question or a reminder: go back to the first one.
    first = offer
    for i in range(offer - 1, -1, -1):
        if messages[i]["author"] != "bot" or _is(messages[i]["text"], "reminder"):
            continue
        if not _offers(messages[i]["text"], action):
            break
        first = i

    found: list[Message] = []
    missing = {"address_update": {"line1", "pincode"}, "reattempt": {"date", "slot"}}.get(
        action["type"], set()
    )
    earlier = [i for i in range(first - 1, -1, -1) if messages[i]["author"] == "customer"]
    for n, i in enumerate(earlier):
        given = _parts_given(messages[i], action) & missing
        # The bot was answering this message, so it counts even if only the model could read it.
        # A yes to the address or the digits of the safety question led here but asked nothing.
        led = (
            n == 0
            and parse(messages[i]["text"]).intent != "confirm_yes"
            and not (i > 0 and _is(messages[i - 1]["text"], "step_up_verify"))
        )
        if given or led:
            found.insert(0, messages[i])
            missing = missing - given
        if not missing:
            break
    return found


def _date_sum(asked: list[Message], action: dict[str, Any]) -> str:
    """ "24 Dec + 2 days = Sat 26 Dec, morning", counted from the day it was named."""
    result = describe(action)
    if action["type"] != "reattempt" or not asked:
        return result
    source = next((m for m in asked if "date" in _parts_given(m, action)), asked[-1])
    said = source["created_at"].astimezone(IST).date()
    days = (date.fromisoformat(str(action["date"])) - said).days
    if days < 0:
        return result
    step = "same day" if days == 0 else f"+ {days} day{'s' if days > 1 else ''}"
    return f"{_short(said)}{',' if days == 0 else ''} {step} = {result}"


def _replacement(conv: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any] | None:
    """The action that took this one's place. A new attempt or a demo reset ends a booking too."""
    if intent["status"] != "superseded":
        return None
    newer = [
        i
        for i in conv["intents"]
        if i["action"]["type"] == intent["action"]["type"]
        and i["status"] in {"confirmed", "superseded"}
        and i["created_at"] > intent["created_at"]
    ]
    if not newer:
        return None
    nxt = min(newer, key=lambda i: i["created_at"])
    fresh_starts = [conv.get("attempted_at"), *(m["created_at"] for m in conv["messages"][:1])]
    if any(t and intent["created_at"] < t <= nxt["created_at"] for t in fresh_starts):
        return None
    return dict(nxt)


def _sent(intent: dict[str, Any]) -> str:
    tries = int(intent["attempts"] or 0)
    parts = [f"Key {str(intent['intent_id'])[:8]}"]
    if intent.get("sent_at"):
        parts += [f"{tries} {'try' if tries == 1 else 'tries'}", f"sent {_when(intent['sent_at'])}"]
    else:
        parts.append("not sent")
    if intent.get("confirmed_at"):
        parts.append(f"confirmed {_when(intent['confirmed_at'])}")
    elif intent.get("last_error"):
        parts.append(f"error {intent['last_error']}")
    return ", ".join(parts)


def build_receipt(conv: dict[str, Any], intent: dict[str, Any]) -> Receipt:
    """Explain one action. `conv` holds the chat's `messages` (oldest first) and `intents`."""
    action = intent["action"]
    kind = str(action["type"])
    said = [m for m in conv["messages"] if m["created_at"] <= intent["created_at"]]
    yes = max((i for i, m in enumerate(said) if m["author"] == "customer"), default=None)
    asked: list[Message] = []
    read_back = confirmed_by = NOT_FOUND

    if intent.get("created_by"):
        read_back, confirmed_by = BY_DESK, f"Desk: {intent['created_by']}"
    elif kind == "opt_out":
        # The bot's goodbye right after it proves it was this message, however it was worded.
        after = conv["messages"][yes + 1 : yes + 2] if yes is not None else []
        if yes is not None and any(
            m["author"] == "bot" and _is(m["text"], "opt_out_confirmed") for m in after
        ):
            asked, confirmed_by = [said[yes]], said[yes]["text"]
        read_back = STOP_NEEDS_NO_YES
    elif yes is not None:
        offers = (
            i
            for i in range(yes - 1, -1, -1)
            if said[i]["author"] == "bot" and _offers(said[i]["text"], action)
        )
        offer = next(offers, None)
        if offer is not None:
            read_back, confirmed_by = said[offer]["text"], said[yes]["text"]
            asked = _asked(said, offer, action)

    replacement = _replacement(conv, intent)
    unknown = BY_DESK if intent.get("created_by") else NOT_FOUND
    return Receipt(
        intent_id=str(intent["intent_id"]),
        type=kind,
        title=f"Delivery slot: {describe(action)}"
        if kind == "reattempt"
        else TITLES.get(kind, kind),
        status=intent["status"],
        status_label="Replaced" if replacement else STATUS_LABELS.get(intent["status"], "Not sent"),
        at=_when(intent["created_at"]),
        asked=[m["text"] for m in asked] or [unknown],
        read_as=_date_sum(asked, action),
        read_back=read_back,
        confirmed_by=confirmed_by,
        sent=_sent(intent),
        replaced_by=f"{describe(replacement['action'])} (key {str(replacement['intent_id'])[:8]})"
        if replacement
        else None,
        date=action.get("date"),
        slot=action.get("slot"),
    )
