from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.agent.address import parse_address

# Up to 3 separators of any kind between digits: "98765.43210", "560 038", "(987) 654-3210".
# ":" ends a run, because the prompt itself writes "Customer turn 1: ...".
_SEP = r"(?:[^\w<>:]|_){0,3}"
# 6+ digits is a pincode, a phone number or part of one.
_DIGIT_RUN_RE = re.compile(rf"\+?\d(?:{_SEP}\d){{5,}}")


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


def _ascii_digits(text: str) -> str:
    """Hindi and Tamil digits become 0-9, so one set of patterns covers every script."""
    return re.sub(r"\d", lambda m: str(int(m[0])), text)


def mask_text(
    text: str,
    pii: Mapping[str, Any] | None = None,
) -> MaskedResult:
    """Mask phone, pincode, customer name, and address spans before any model call."""
    out = _ascii_digits(text or "")
    replacements: dict[str, str] = {}
    counts: dict[str, int] = {}

    # 1. Known raw address line1 from pii_vault
    if pii and pii.get("line1"):
        raw_line1 = _ascii_digits(str(pii["line1"])).strip()
        # Match word by word: customers drop the commas in "108, Civil Lines".
        line1_pat = r"\W+".join(map(re.escape, re.findall(r"\w+", raw_line1)))
        if len(raw_line1) >= 4 and line1_pat and re.search(line1_pat, out, re.IGNORECASE):
            tok = _next_token("ADDR", counts)
            out = re.sub(line1_pat, tok, out, flags=re.IGNORECASE)
            replacements[tok] = "addr"

    # 2. Address span detected by local address parser (if full address, not pincode-only)
    parsed_addr = parse_address(out)
    if parsed_addr and not parsed_addr.is_pincode_only and parsed_addr.raw_span:
        span = parsed_addr.raw_span.strip()
        if span and span in out:
            tok = _next_token("ADDR", counts)
            out = out.replace(span, tok)
            replacements[tok] = "addr"

    # 3. Any long digit run (phone, pincode), then the registered phone's last 4 on their own,
    # which are the step-up answer.
    def _sub_digits(m: re.Match[str]) -> str:
        kind = "phone" if len(re.findall(r"\d", m[0])) >= 10 else "pincode"
        tok = _next_token(kind.upper(), counts)
        replacements[tok] = kind
        return tok

    out = _DIGIT_RUN_RE.sub(_sub_digits, out)
    phone_digits = re.sub(r"\D", "", str((pii or {}).get("phone") or ""))
    if len(phone_digits) >= 10:
        last4_pat = rf"(?<!\d){_SEP.join(phone_digits[-4:])}(?!\d)"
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

    # 5. Hard egress check: block if any long digit run survived
    assert_safe_for_llm(out)
    return MaskedResult(masked_text=out, replacements=replacements)


def assert_safe_for_llm(masked_text: str) -> None:
    """Raise FirewallBlocked if any run of 6 or more digits remains."""
    if _DIGIT_RUN_RE.search(masked_text):
        raise FirewallBlocked("surviving_digit_run")


def prepare_payload(
    reason_code: str,
    customer_turns: list[str],
    *,
    pii: Mapping[str, Any] | None = None,
    asked: str | None = None,
) -> tuple[str, list[str]]:
    """Mask the last 4 customer turns and build the safe prompt text for the model.

    `asked` is our own fixed wording of the question that waits for a yes.
    """
    last_four = customer_turns[-4:]
    masked_turns = [mask_text(t, pii=pii).masked_text for t in last_four]
    lines = [f"Reason code: {reason_code}"]
    if asked:
        lines.append(f"The customer was just asked to say yes to: {asked}")
    for i, turn in enumerate(masked_turns, start=1):
        lines.append(f"Customer turn {i}: {turn}")
    prompt_body = "\n".join(lines)
    assert_safe_for_llm(prompt_body)
    return prompt_body, masked_turns
