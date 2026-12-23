from __future__ import annotations

import re
from typing import Literal

Language = Literal["en", "hi", "hinglish", "ta"]

NORTH_CITIES = {"delhi", "lucknow", "patna", "jaipur"}
TAMIL_CITIES = {"chennai", "coimbatore"}

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")

_HINGLISH_MARKERS_RE = re.compile(
    r"\b(?:haan|han|nahi|nahin|kal|parso|parson|bhaiya|hai|hain|theek|thik|"
    r"chahiye|subah|dopahar|shaam|sham|galat|paas|ke|mein|aaj|bhej|karo|"
    r"kya|wapas|le|jao|hoon|kar|sakta|toh|lunga|ghar|band|tha|pagal|bekaar|"
    r"dimaag|mat|khao|rakh|batao|kaun|jeeta|maine|kiya|apna|pata|naam|"
    r"bhejna|pehle|phir|baar|kyun|accha|ek|ab|abhi|mera)\b",
    re.IGNORECASE,
)


# Tamil typed in English letters. Checked before Hinglish and answered in Tamil.
_TANGLISH_RE = re.compile(
    r"\b(?:naa?lai?kk?u|naa?lai|naa?laa?nn?(?:ai|i)kk?u|inn(?:ai|i)kk?u|indru|"
    r"kaa?laila|kaa?laiyila?|kaalai|ma(?:dh|th|d)iy(?:am|aa?nam)|"
    r"saa?ya(?:ng|n[dt]h?)(?:aa?|i)[lr]am|maalai(?:la|yila?)?|malaila|"
    r"vaanga|vaango|venum|vend?aa?m|enakku|ennoda|anupp?unga|pann(?:unga|ala|alai|avillai)|"
    r"kudunga|niru(?:th?|thth)u(?:nga|ngal)?|veetu?la|irukken|iruppen|mudiyaa?(?:dhu|thu)|"
    r"aamaa?m?|seringa|saringa|eppo|evlo|yaaru)\b",
    re.IGNORECASE,
)

_ENGLISH_RE = re.compile(
    r"\b(?:the|is|are|my|i|you|please|tomorrow|today|day|after|morning|afternoon|evening|"
    r"want|need|deliver|delivery|come|order|ordered|address|not|don't|can|will|this|it|yes)\b",
    re.IGNORECASE,
)

_ENGLISH_DAY_RE = re.compile(
    r"\b(?:tomorrow|tmrw|today|morning|mrng|afternoon|evening)\b", re.IGNORECASE
)


def customer_language(text: str, current: str) -> str:
    """Follow the language the customer writes in; short or unclear text keeps the current one."""
    if _TAMIL_RE.search(text) or _TANGLISH_RE.search(text):
        return "ta"
    if _DEVANAGARI_RE.search(text):
        return "hi"
    if _HINGLISH_MARKERS_RE.search(text):
        return "hinglish"
    if _ENGLISH_DAY_RE.search(text) or len(_ENGLISH_RE.findall(text)) >= 2:
        return "en"
    return current


def city_language_prior(city: str | None) -> Language:
    """Default language prior from customer city."""
    city_norm = (city or "").strip().lower()
    if city_norm in NORTH_CITIES:
        return "hinglish"
    if city_norm in TAMIL_CITIES:
        return "ta"
    return "en"


def detect_language(
    text: str | None = None,
    *,
    preferred_language: str | None = None,
    city: str | None = None,
) -> Language:
    """Pick language from preferred_language, then script, then Hinglish markers, else city."""
    if preferred_language:
        norm = preferred_language.strip().lower()
        if norm in {"en", "hi", "hinglish", "ta"}:
            return norm  # type: ignore[return-value]

    if text:
        if _TAMIL_RE.search(text) or _TANGLISH_RE.search(text):
            return "ta"
        if _DEVANAGARI_RE.search(text):
            return "hi"
        if _HINGLISH_MARKERS_RE.search(text):
            return "hinglish"

    return city_language_prior(city)
