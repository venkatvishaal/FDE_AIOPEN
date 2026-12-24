from __future__ import annotations

import json
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.config import get_settings
from app.policy.brands import brand_allows, brand_config, brand_language
from app.policy.promises import assert_no_promise

MESSAGES_DIR = Path(__file__).resolve().parents[1] / "templates" / "messages"


def is_allowed_payment_url(url: str, *, allowed_domains: str | None = None) -> bool:
    """Return True only if URL uses https and its host matches ALLOWED_PAYMENT_DOMAINS."""
    raw = allowed_domains if allowed_domains is not None else get_settings().ALLOWED_PAYMENT_DOMAINS
    domains = {d.strip().lower() for d in raw.split(",") if d.strip()}
    if not domains or not url:
        return False
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == d or host.endswith(f".{d}") for d in domains)


@lru_cache(maxsize=8)
def load_messages(lang: str) -> dict[str, str]:
    key = lang if lang in {"en", "hi", "hinglish", "ta"} else "en"
    return dict(json.loads((MESSAGES_DIR / f"{key}.json").read_text(encoding="utf-8")))


def slot_label(lang: str, slot: str) -> str:
    return load_messages(lang).get(f"slot_{slot}", slot)


def date_label(lang: str, iso_date: str) -> str:
    """A stored date as people say it: 2026-12-25 becomes "Fri 25 Dec"."""
    day = date.fromisoformat(iso_date)
    messages = load_messages(lang)
    weekday = messages["weekdays"].split()[day.weekday()]
    return f"{weekday} {day.day} {messages['months'].split()[day.month - 1]}"


def reason_label(lang: str, reason: str) -> str:
    return load_messages(lang).get(f"reason_{reason}", reason)


def render_safe(lang: str, key: str, **kwargs: Any) -> str:
    """Render a localized reply and enforce the no-promise guard."""
    template = load_messages(lang)[key]
    # "Discount Combo Pack" is the product's own name, not something we promise.
    assert_no_promise(template.format(**kwargs | {"brand": "", "item": ""}))
    return template.format(**kwargs)


def first_message(lang: str, reason_code: str, *, brand: str, **facts: Any) -> str:
    """The opening message for this failure reason, in the brand's tone."""
    lang = brand_language(brand, lang)
    key = f"first_{reason_code.lower()}"
    text = render_safe(
        lang, key if key in load_messages(lang) else "first_message", brand=brand, **facts
    )
    if brand_config(brand).tone == "warm":
        text += " " + load_messages(lang)["tone_warm"]
    return text


_CONFIRMED_KEYS = {
    "reattempt": "booked",
    "address_update": "address_updated",
    "prepaid": "prepaid_requested",
    "rto": "rto_initiated",
}


def confirmed_text(
    lang: str,
    action: dict[str, Any],
    *,
    slot_booked: bool,
    slot_offer: dict[str, Any] | None = None,
    **facts: Any,
) -> str | None:
    """What the customer hears once the TMS has accepted the action. None for an opt-out.

    A fixed address or payment does not bring the parcel back by itself, so it ends with a
    question about the day, unless a slot is booked already. A slot that came with the address is
    read back by name.
    """
    key = _CONFIRMED_KEYS.get(action["type"])
    if key is None:
        return None
    if action["type"] == "reattempt":
        facts["date"] = date_label(lang, str(action["date"]))
        facts["slot"] = slot_label(lang, str(action["slot"]))
    text = render_safe(lang, key, **facts)
    if (
        action["type"] in {"address_update", "prepaid"}
        and not slot_booked
        and brand_allows(facts.get("brand"), "reattempt")
    ):
        if slot_offer:
            offered = {
                "date": date_label(lang, str(slot_offer["date"])),
                "slot": slot_label(lang, str(slot_offer["slot"])),
            }
            return f"{text} {render_safe(lang, 'confirm_reattempt', **facts | offered)}"
        text += " " + load_messages(lang)["ask_slot_next"]
    return text
