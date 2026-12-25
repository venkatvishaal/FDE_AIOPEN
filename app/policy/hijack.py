from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

# Derived directly from data/ndr_events.jsonl (all 10 cities have a single 2-digit prefix).
CITY_PINCODE_PREFIX: dict[str, str] = {
    "bengaluru": "56",
    "chennai": "60",
    "coimbatore": "64",
    "delhi": "11",
    "hyderabad": "50",
    "jaipur": "30",
    "lucknow": "22",
    "mumbai": "40",
    "patna": "80",
    "pune": "41",
}


@dataclass(frozen=True)
class HijackCheckResult:
    decision: Literal["allow", "step_up", "handoff"]
    reason: str


def is_same_region(city: str | None, pincode: str) -> bool:
    """Return True if pincode's first 2 digits match the city's known region prefix."""
    city_key = (city or "").strip().lower()
    expected = CITY_PINCODE_PREFIX.get(city_key)
    if expected is None:
        return True
    return str(pincode).strip()[:2] == expected


def city_for_pincode(city: str, pincode: str) -> str:
    """City to send with an address update; blank when the region is unknown."""
    if is_same_region(city, pincode):
        return city
    return next((c.title() for c, p in CITY_PINCODE_PREFIX.items() if pincode.startswith(p)), "")


def verify_step_up(answer: str, conversation: Mapping[str, Any]) -> bool:
    """Match the last 4 digits of the registered phone, a fact only sample chat pages show."""
    last4 = str(conversation.get("phone_last4") or "")
    digits = "".join(str(int(ch)) for ch in answer or "" if ch.isdecimal())
    return len(last4) == 4 and digits == last4


def check_address_change(
    conversation: Mapping[str, Any],
    new_pincode: str,
    *,
    step_up_answer: str | None = None,
) -> HijackCheckResult:
    """Guard against address-redirect fraud (docs/SECURITY.md S6).

    - Maximum 1 address change per NDR.
    - Same-region pincode is allowed.
    - Cross-region pincode requires step-up (last 4 digits of the registered phone).
    - Failed step-up or second change hands off to desk.
    """
    changes = int(conversation.get("address_changes") or 0)
    if changes >= 1:
        return HijackCheckResult("handoff", "second_address_change")

    city = conversation.get("city")
    if is_same_region(str(city) if city else None, new_pincode):
        return HijackCheckResult("allow", "same_region")

    if step_up_answer is None:
        if conversation.get("step_up_passed"):
            return HijackCheckResult("allow", "step_up_verified")
        return HijackCheckResult("step_up", "cross_region_step_up")

    if verify_step_up(step_up_answer, conversation):
        return HijackCheckResult("allow", "step_up_verified")
    return HijackCheckResult("handoff", "step_up_failed")
