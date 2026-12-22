from __future__ import annotations

import re

DENY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("refund", re.compile(r"\brefunds?\b", re.IGNORECASE)),
    ("discount", re.compile(r"\bdiscounts?\b", re.IGNORECASE)),
    ("free_delivery", re.compile(r"\bfree\s+deliver(?:y|ies)\b", re.IGNORECASE)),
    ("cashback", re.compile(r"\bcash\s*back\b", re.IGNORECASE)),
    ("percent_off", re.compile(r"\d+\s*%\s*off\b", re.IGNORECASE)),
    ("chhoot", re.compile(r"\bchh?[ou]{1,2}t\b", re.IGNORECASE)),
    ("muft", re.compile(r"\bmuft\b", re.IGNORECASE)),
    ("hi_refund", re.compile(r"रिफंड")),
    ("hi_chhoot", re.compile(r"छूट")),
    ("hi_muft", re.compile(r"मुफ्त|मुफ़्त")),
    ("ta_discount", re.compile(r"தள்ளுபடி")),
    ("ta_free", re.compile(r"இலவசம்|இலவச")),
    ("ta_refund", re.compile(r"பணம்\s*திரும்ப")),
)


class PromiseViolation(ValueError):
    """Raised when an outbound message contains a forbidden promise phrase."""

    def __init__(self, term: str) -> None:
        self.term = term
        super().__init__(f"Forbidden promise phrase detected: {term}")


def find_promise(text: str) -> str | None:
    """Return the matched forbidden promise rule name, or None if clean."""
    if not text:
        return None
    for name, pattern in DENY_PATTERNS:
        if pattern.search(text):
            return name
    return None


def assert_no_promise(text: str) -> None:
    """Raise PromiseViolation if text contains any forbidden promise phrase."""
    hit = find_promise(text)
    if hit is not None:
        raise PromiseViolation(hit)
