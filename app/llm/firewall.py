from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.agent.address import parse_address

# Optional +91 prefix and separators around a 10-digit Indian phone number.
_PHONE_RE = re.compile(r"(?:\+?91[\s-]*)?(?<!\d)(?:\d[\s-]?){9}\d(?!\d)")
# 6-digit pincode (or longer standalone digit sequence).
_PINCODE_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
# Guard check: block outgoing call if ANY 10-digit or 6-digit run survives masking.
_SURVIVING_10_RE = re.compile(r"(?<!\d)(?:\d[\s-]?){10}(?!\d)")
_SURVIVING_6_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")


class FirewallBlocked(ValueError):
    """Raised when PII survives masking and an outgoing model call must be blocked."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Firewall blocked model payload: {reason}")


@dataclass(frozen=True)
class MaskedResult:
    masked_text: str
    replacements: dict[str, str]


def _next_token(prefix: str, counts: dict[str, int]) -> str:
    n = counts.get(prefix, 0) + 1
    counts[prefix] = n
    return f"<{prefix}_{n}>"


def mask_text(
    text: str,
    pii: Mapping[str, Any] | None = None,
) -> MaskedResult:
    """Mask phone, pincode, customer name, and address spans before any model call."""
    out = text or ""
    replacements: dict[str, str] = {}
    counts: dict[str, int] = {}

    # 1. Known raw address line1 from pii_vault
    if pii and pii.get("line1"):
        raw_line1 = str(pii["line1"]).strip()
        if len(raw_line1) >= 4 and raw_line1.lower() in out.lower():
            tok = _next_token("ADDR", counts)
            out = re.sub(re.escape(raw_line1), tok, out, flags=re.IGNORECASE)
            replacements[tok] = "addr"

    # 2. Address span detected by local address parser (if full address, not pincode-only)
    parsed_addr = parse_address(out)
    if parsed_addr and not parsed_addr.is_pincode_only and parsed_addr.raw_span:
        span = parsed_addr.raw_span.strip()
        if span and span in out:
            tok = _next_token("ADDR", counts)
            out = out.replace(span, tok)
            replacements[tok] = "addr"

    # 3. Known phone number from pii_vault (digits-only match)
    if pii and pii.get("phone"):
        phone_digits = re.sub(r"\D", "", str(pii["phone"]))
        if len(phone_digits) >= 10:
            last10 = phone_digits[-10:]
            spaced_pat = r"(?:\+?91[\s-]*)?" + r"[\s-]*".join(re.escape(ch) for ch in last10)
            if re.search(spaced_pat, out):
                tok = _next_token("PHONE", counts)
                out = re.sub(spaced_pat, tok, out)
                replacements[tok] = "phone"
            # The step-up answer is the last 4 digits on their own.
            last4_pat = rf"(?<!\d){last10[-4:]}(?!\d)"
            if re.search(last4_pat, out):
                tok = _next_token("PHONE", counts)
                out = re.sub(last4_pat, tok, out)
                replacements[tok] = "phone"

    # 4. Known customer name from pii_vault (full name, then parts >= 3 chars)
    if pii and pii.get("name"):
        full_name = str(pii["name"]).strip()
        if len(full_name) >= 3 and re.search(re.escape(full_name), out, flags=re.IGNORECASE):
            tok = _next_token("NAME", counts)
            out = re.sub(re.escape(full_name), tok, out, flags=re.IGNORECASE)
            replacements[tok] = "name"
        for part in re.split(r"\s+", full_name):
            if len(part) >= 3:
                pat = re.compile(rf"\b{re.escape(part)}\b", re.IGNORECASE)
                if pat.search(out):
                    tok = _next_token("NAME", counts)
                    out = pat.sub(tok, out)
                    replacements[tok] = "name"

    # 5. Any phone pattern (10 digits, optional +91)
    def _sub_phone(_m: re.Match[str]) -> str:
        tok = _next_token("PHONE", counts)
        replacements[tok] = "phone"
        return tok

    out = _PHONE_RE.sub(_sub_phone, out)

    # 6. Any 6-digit pincode pattern
    def _sub_pin(_m: re.Match[str]) -> str:
        tok = _next_token("PINCODE", counts)
        replacements[tok] = "pincode"
        return tok

    out = _PINCODE_RE.sub(_sub_pin, out)

    # 7. Hard egress check: block if any 10-digit or 6-digit run survived
    assert_safe_for_llm(out)
    return MaskedResult(masked_text=out, replacements=replacements)


def assert_safe_for_llm(masked_text: str) -> None:
    """Raise FirewallBlocked if any 10-digit or 6-digit numeric run remains."""
    if _SURVIVING_10_RE.search(masked_text):
        raise FirewallBlocked("surviving_10_digit_number")
    if _SURVIVING_6_RE.search(masked_text):
        raise FirewallBlocked("surviving_6_digit_number")


def prepare_payload(
    reason_code: str,
    customer_turns: list[str],
    *,
    pii: Mapping[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Mask the last 4 customer turns and build the safe prompt text for the model."""
    last_four = customer_turns[-4:]
    masked_turns = [mask_text(t, pii=pii).masked_text for t in last_four]
    lines = [f"Reason code: {reason_code}"]
    for i, turn in enumerate(masked_turns, start=1):
        lines.append(f"Customer turn {i}: {turn}")
    prompt_body = "\n".join(lines)
    assert_safe_for_llm(prompt_body)
    return prompt_body, masked_turns
