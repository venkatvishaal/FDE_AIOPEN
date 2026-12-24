"""Settings per brand: tone, allowed actions and languages.

The pack gives no brand-specific rules, so every brand starts with everything allowed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ALL_ACTIONS = frozenset({"reattempt", "address_update", "prepaid", "rto"})
ALL_LANGUAGES = frozenset({"en", "hi", "hinglish", "ta"})


@dataclass(frozen=True)
class BrandConfig:
    tone: Literal["plain", "warm"] = "plain"
    allowed_actions: frozenset[str] = ALL_ACTIONS
    languages: frozenset[str] = ALL_LANGUAGES
    auto_call: bool = True  # one voice call by itself when the customer ignores the reminder


DEFAULT = BrandConfig()
BRANDS: dict[str, BrandConfig] = {
    "Bewakoof": BrandConfig(tone="warm"),
    "Bombay Shaving Co": DEFAULT,
    "Lenskart Lite": DEFAULT,
    "Mamaearth": BrandConfig(tone="warm"),
    "Plum": BrandConfig(tone="warm"),
    "Snitch": DEFAULT,
    "Sugar Cosmetics": BrandConfig(tone="warm"),
    "The Souled Store": BrandConfig(tone="warm"),
    "Wakefit": DEFAULT,
    "boAt": DEFAULT,
}


def brand_config(brand: str | None) -> BrandConfig:
    return BRANDS.get(brand or "", DEFAULT)


def brand_allows(brand: str | None, action_type: str) -> bool:
    """STOP is a legal duty, so no brand can switch it off."""
    return action_type not in ALL_ACTIONS or action_type in brand_config(brand).allowed_actions


def brand_language(brand: str | None, language: str) -> str:
    """The language itself, or English if the brand does not support it."""
    return language if language in brand_config(brand).languages else "en"
