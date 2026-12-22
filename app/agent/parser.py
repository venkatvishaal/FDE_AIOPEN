from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel

Language = Literal["en", "hi", "hinglish", "ta"]
Slot = Literal["morning", "afternoon", "evening"]

NORTH_CITIES = {"delhi", "lucknow", "patna", "jaipur"}
TAMIL_CITIES = {"chennai", "coimbatore"}

_DAY_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\b(?:day after tomorrow|parso|parson)\b|परसों", re.IGNORECASE), 2),
    (re.compile(r"\b(?:tomorrow|kal)\b|कल", re.IGNORECASE), 1),
    (re.compile(r"\b(?:today|aaj)\b|आज", re.IGNORECASE), 0),
]

_SLOT_PATTERNS: list[tuple[re.Pattern[str], Slot]] = [
    (re.compile(r"\b(?:morning|subah|subha|mrng)\b|सुबह", re.IGNORECASE), "morning"),
    (re.compile(r"\b(?:afternoon|dopahar|dopehar|aftn)\b|दोपहर", re.IGNORECASE), "afternoon"),
    (re.compile(r"\b(?:evening|shaam|sham|eve)\b|शाम", re.IGNORECASE), "evening"),
]

_CONFIRM_YES_RE = re.compile(
    r"^\s*(?:haan|han|ha|haa|yes|yep|yeah|ok|okay|sahi hai|theek hai|thik hai|"
    r"confirm|confirmed|ji haan|ji|sure|ஆம்|சரி|हाँ|हां|जी हाँ|ठीक है)\b",
    re.IGNORECASE,
)

_CONFIRM_NO_RE = re.compile(
    r"^\s*(?:nahi|nahin|na|no|nope|cancel|galat|wrong|change|badlo|இல்லை|வேண்டாம்|नहीं)\b",
    re.IGNORECASE,
)


class ParsedReattempt(BaseModel):
    date: str
    slot: Slot
    day_offset: int


def pick_language(preferred_language: str | None, city: str | None) -> Language:
    """Pick conversation language from preferred_language, falling back to city."""
    if preferred_language:
        norm = preferred_language.strip().lower()
        if norm in {"en", "hi", "hinglish", "ta"}:
            return norm  # type: ignore[return-value]
    city_norm = (city or "").strip().lower()
    if city_norm in NORTH_CITIES:
        return "hinglish"
    if city_norm in TAMIL_CITIES:
        return "ta"
    return "en"


def resolve_reattempt_date(today_ist: date, day_offset: int) -> date:
    """Resolve an IST day offset (0..3), moving Sunday to Monday."""
    clamped = max(0, min(3, day_offset))
    candidate = today_ist + timedelta(days=clamped)
    if candidate.weekday() == 6:  # Sunday
        candidate += timedelta(days=1)
    return candidate


def parse_reattempt(text: str, today_ist: date) -> ParsedReattempt | None:
    """Parse English/Hinglish (and basic Hindi) day + slot into an IST reattempt proposal."""
    if not text:
        return None
    day_offset: int | None = None
    for pat, offset in _DAY_PATTERNS:
        if pat.search(text):
            day_offset = offset
            break

    slot: Slot | None = None
    for pat, s_val in _SLOT_PATTERNS:
        if pat.search(text):
            slot = s_val
            break

    if day_offset is None or slot is None:
        return None

    target = resolve_reattempt_date(today_ist, day_offset)
    return ParsedReattempt(date=target.isoformat(), slot=slot, day_offset=day_offset)


def is_confirm_yes(text: str) -> bool:
    """Return True if the customer message confirms the pending proposal."""
    if not text or is_confirm_no(text):
        return False
    return bool(_CONFIRM_YES_RE.search(text.strip()))


def is_confirm_no(text: str) -> bool:
    """Return True if the customer message rejects or asks to change the pending proposal."""
    if not text:
        return False
    return bool(_CONFIRM_NO_RE.search(text.strip()))
