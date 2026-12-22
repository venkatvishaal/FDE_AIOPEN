from __future__ import annotations

import re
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


def verify_step_up(answer: str, conversation: Mapping[str, Any]) -> bool:
    """Match customer step-up answer against item name or COD amount (case-insensitive)."""
    cleaned = (answer or "").strip().lower()
    if not cleaned:
        return False

    item_name = str(conversation.get("item_name") or "").strip().lower()
    if item_name and item_name in cleaned:
        return True

    cod_amount = conversation.get("cod_amount")
    if cod_amount is not None:
        digits = re.sub(r"\D", "", cleaned)
        cod_str = str(int(cod_amount))
        if cod_str and cod_str == digits:
            return True
        if cod_str and re.search(rf"(?<!\d){re.escape(cod_str)}(?!\d)", cleaned):
            return True

    return False


def check_address_change(
    conversation: Mapping[str, Any],
    new_pincode: str,
    *,
    step_up_answer: str | None = None,
) -> HijackCheckResult:
    """Guard against address-redirect fraud (docs/SECURITY.md S6).

    - Maximum 1 address change per NDR.
    - Same-region pincode is allowed.
    - Cross-region pincode requires step-up (item name or COD amount).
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
