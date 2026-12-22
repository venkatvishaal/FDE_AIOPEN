from __future__ import annotations

from typing import Literal

State = Literal[
    "new",
    "contacted",
    "awaiting_reply",
    "awaiting_confirm",
    "resolved",
    "desk",
    "opted_out",
    "closed",
]

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "new": {"contacted", "opted_out", "closed"},
    "contacted": {"awaiting_reply", "awaiting_confirm", "resolved", "desk", "opted_out", "closed"},
    "awaiting_reply": {
        "awaiting_reply",
        "awaiting_confirm",
        "resolved",
        "desk",
        "opted_out",
        "closed",
    },
    "awaiting_confirm": {
        "awaiting_reply",
        "awaiting_confirm",
        "resolved",
        "desk",
        "opted_out",
        "closed",
    },
    "resolved": set(),
    "desk": {"awaiting_reply", "resolved", "opted_out", "closed"},
    "opted_out": set(),
    "closed": set(),
}


def can_transition(current: str, target: str) -> bool:
    """Return True if a conversation can move from current state to target state."""
    return target in ALLOWED_TRANSITIONS.get(current, set())


def transition(current: str, target: str) -> str:
    """Validate and return the next conversation state."""
    if not can_transition(current, target):
        raise ValueError(f"Invalid conversation state transition: {current} -> {target}")
    return target
