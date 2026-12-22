from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.db.repo import add_message

MESSAGES_DIR = Path(__file__).resolve().parents[1] / "templates" / "messages"


@lru_cache(maxsize=8)
def load_messages(lang: str) -> dict[str, str]:
    """Load keyed message templates for en, hi, hinglish, or ta."""
    key = lang if lang in {"en", "hi", "hinglish", "ta"} else "en"
    path = MESSAGES_DIR / f"{key}.json"
    return dict(json.loads(path.read_text(encoding="utf-8")))


def render_message(lang: str, key: str, **kwargs: Any) -> str:
    """Format a localized message template by key."""
    templates = load_messages(lang)
    return templates[key].format(**kwargs)


def slot_label(lang: str, slot: str) -> str:
    templates = load_messages(lang)
    return templates.get(f"slot_{slot}", slot)


def send_bot_message(conversation_id: str, text: str) -> dict[str, Any]:
    """Store an outbound bot message on the simulated chat channel."""
    return add_message(conversation_id, "out", "bot", text, masked_text=text)


def record_customer_message(conversation_id: str, text: str) -> dict[str, Any]:
    """Store an inbound customer message on the simulated chat channel."""
    return add_message(conversation_id, "in", "customer", text, masked_text=text)
