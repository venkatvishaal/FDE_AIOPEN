from __future__ import annotations

import re
from dataclasses import dataclass

# Strip leading phrases ("Address wrong.", "my new address is") before the street address.
_PREFIX_RE = re.compile(
    r"^(?:(?:"
    r"(?:(?:the|my)\s+)?address\s+(?:is\s+)?(?:wrong|incorrect|galat)(?:\s+hai)?\b"
    r"|(?:wrong|incorrect|galat)\s+(?:address|pata)(?:\s+hai)?\b"
    r"|(?:(?:the|my|mera)\s+)?(?:new|correct|full|naya|sahi)\s+(?:address|pata)(?:\s+(?:is|hai))?\b"
    r"|(?:(?:the|my)\s+)?address\s+is\b(?!\s+(?:correct|right|same|fine|ok|sahi)\b)(?=.*\d)"
    r"|address\s*[:\-]"
    r"|house no is missing\b"
    r"|ghar ka number missing tha\b"
    r"|pata galat(?:\s+hai)?\b"
    r"|पता गलत है|नया पता|घर का नंबर नहीं था"
    r"|முகவரி தவறு|புதிய முகவரி"
    r")[\s.,:;!।\-]*(?:it is\s+)?)+",
    re.IGNORECASE,
)

# Pincode tail: ", pincode 560038", ", pin 411021", ", पिनकोड 110016", ", பின்கோடு 600020", ", 40002"
_PINCODE_TAIL_RE = re.compile(
    r",?\s*(?:pincode|pin\s*code|pin|पिनकोड|पिन\s*कोड|பின்கோடு)\s*[:\-]?\s*(\d{4,6})\s*[।.]?\s*$",
    re.IGNORECASE,
)
_BARE_PINCODE_TAIL_RE = re.compile(r",\s*(\d{4,6})\s*[।.]?\s*$")

# Landmark extraction (near X, landmark X, X ke paas, X के पास, X அருகில்)
_LANDMARK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r",\s*(?:near|landmark|opp(?:osite)?)\s+([^,।]+)$", re.IGNORECASE),
    re.compile(r",\s*([^,।]+?)\s+(?:ke\s+paas|ke\s+pas|के\s+पास|அருகில்)$", re.IGNORECASE),
)

# Lone pincode correction turn (e.g. "Sorry, 411021 hai", "மன்னிக்கவும், 641012")
_PINCODE_ONLY_RE = re.compile(r"\b(\d{4,6})\b")
_STREET_HINT_RE = re.compile(
    r"\b(?:flat|house|plot|lane|sector|block|road|rd|street|st|cross|nagar|colony|"
    r"apartments|apartment|apt|park|extension|floor|b-\d+|h-\d+)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedAddress:
    line1: str | None
    landmark: str | None
    pincode: str | None
    is_pincode_only: bool = False
    raw_span: str = ""


def parse_address(text: str) -> ParsedAddress | None:
    """Parse line1, landmark, and pincode locally from raw customer text.

    Handles both full address updates and lone pincode correction replies.
    """
    if not text or not text.strip():
        return None
    cleaned = text.strip()

    # Check pincode-only correction turn first (short message with digits and no street words).
    pin_matches = _PINCODE_ONLY_RE.findall(cleaned)
    has_landmark_marker = any(p.search(cleaned) for p in _LANDMARK_PATTERNS)
    if (
        len(pin_matches) == 1
        and not _STREET_HINT_RE.search(cleaned)
        and not has_landmark_marker
        and len(cleaned) <= 60
        and not _PREFIX_RE.match(cleaned)
    ):
        return ParsedAddress(
            line1=None,
            landmark=None,
            pincode=pin_matches[0],
            is_pincode_only=True,
            raw_span=cleaned,
        )

    # Full address parsing: strip known conversational prefix.
    prefix_match = _PREFIX_RE.match(cleaned)
    span_start = prefix_match.end() if prefix_match else 0
    body = cleaned[span_start:].strip()
    if not body:
        return None

    # Only treat as an address if it has a street hint, prefix, landmark marker, or pincode marker.
    has_pin_label = bool(
        re.search(r"pincode|pin\s*code|\bpin\b|पिनकोड|பின்கோடு", cleaned, re.IGNORECASE)
    )
    if not (prefix_match or _STREET_HINT_RE.search(body) or has_landmark_marker or has_pin_label):
        return None

    raw_span = body
    pincode: str | None = None
    pin_m = _PINCODE_TAIL_RE.search(body)
    if pin_m:
        pincode = pin_m.group(1)
        body = body[: pin_m.start()].strip()
    else:
        bare_m = _BARE_PINCODE_TAIL_RE.search(body)
        if bare_m:
            pincode = bare_m.group(1)
            body = body[: bare_m.start()].strip()

    landmark: str | None = None
    for pat in _LANDMARK_PATTERNS:
        lm = pat.search(body)
        if lm:
            landmark = lm.group(1).strip(" ,.।:")
            body = body[: lm.start()].strip()
            break

    line1 = body.strip(" ,.।:") or None
    if line1 is None and pincode is None:
        return None

    return ParsedAddress(
        line1=line1,
        landmark=landmark,
        pincode=pincode,
        is_pincode_only=False,
        raw_span=raw_span,
    )
