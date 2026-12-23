from __future__ import annotations

import json
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.config import get_settings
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
    text = template.format(**kwargs)
    assert_no_promise(text)
    return text
