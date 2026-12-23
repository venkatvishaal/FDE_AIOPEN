from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from app.agent.address import parse_address
from app.agent.language import detect_language

Language = Literal["en", "hi", "hinglish", "ta"]
Slot = Literal["morning", "afternoon", "evening"]
Intent = Literal[
    "reattempt",
    "address_update",
    "prepaid",
    "rto_not_ordered",
    "rto_not_wanted",
    "opt_out",
    "abusive",
    "off_topic",
    "discount_or_refund",
    "confirm_yes",
    "confirm_no",
    "unclear",
]


class ParseResult(BaseModel):
    intent: Intent
    day_offset: Literal[0, 1, 2, 3] | None = None
    weekday: Literal["mon", "tue", "wed", "thu", "fri", "sat"] | None = None
    slot: Slot | None = None
    confidence: float = Field(ge=0.0, le=1.0)


class ParsedReattempt(BaseModel):
    date: str
    slot: Slot
    day_offset: int


_STOP_WHOLE_RE = re.compile(
    r"^\s*(?:(?:(?:please|pls)\s+)?stop(?:\s+(?:it|please|pls))?|"
    r"स्टॉप|நிறுத்து)\s*[.!।]*\s*$",
    re.IGNORECASE,
)
# What may follow "no more messages": "no more messages from the courier" is not an opt-out.
_MSG_END = r"(?=\s*(?:$|[.,!;]|(?:please|pls|thanks|ok|to|from\s+(?:you|u|now))\b))"
_OPT_OUT_PHRASE_RE = re.compile(
    r"(?:^\s*stop\s+bhejna\b.*\b(?:band|stop)\b|"
    r"\b(?:bhejna band karo|unsubscribe|opt[\s-]?out|do not message|don't message|"
    r"(?:do not|don't)\s+(?:text|sms|contact)\s+(?:me|us)|"
    r"stop\s+(?:messaging|texting|contacting|calling)|"
    r"(?:stop|do not send|don't send)\s+(?:(?:sending|me|us|these|this|the|any|all|your|more)\s+)*"
    r"(?:messages?|msgs?|sms|texts?|whatsapp)|"
    r"(?:message|msg|sms)s?\s+(?:nahi|nahin)\s+chahiye|"
    r"(?:remove|delete)\s+(?:my|this)\s+(?:phone\s+|mobile\s+)?(?:number|no)|"
    r"(?:message|msg|sms)s?\s+(?:mat|na|nahi|nahin|band)\s+"
    r"(?:karo|karna|karein|kijiye|bhejo|bhejna|bhejiye))\b|"
    r"(?:^|[.,!;]\s*|\b(?:please|pls|want|send)\s+)no\s+more\s+"
    r"(?:(?:of|these|those|such|your|any|the)\s+)*"
    rf"(?:messages?|msgs?|sms|texts?|whatsapp)\b{_MSG_END}|"
    r"\b(?:don't|do\s+not)\s+want\s+(?:(?:any|more|these|your|to\s+(?:get|receive))\s+)*"
    rf"(?:messages?|msgs?|sms|texts?|whatsapp)\b{_MSG_END}|"
    r"(?:मैसेज|मेसेज|संदेश)\s*नहीं\s*चाहिए|"
    r"(?:செய்தி|மெசேஜ்?)(?:கள்|களை|ஐ)?\s*வேண்டாம்|"
    r"(?:मैसेज|मेसेज|संदेश)\s*(?:मत|ना|न|नहीं|बंद)\s*"
    r"(?:भेजो|भेजें|भेजिए|भेजना|करो|करें|कीजिए|करना)|"
    r"(?:செய்தி|மெசேஜ்?)(?:கள்|களை|ஐ)?\s*(?:நிறுத்து|அனுப்ப(?:ாதீர்கள்|ாதீங்க|\s*வேண்டாம்)))",
    re.IGNORECASE,
)

_ABUSIVE_RE = re.compile(
    r"(?:\b(?:useless|idiots?|stupid|scammers?|fraudsters?|worst company|go to hell|"
    r"shut up|bastard|bullshit|pagal|bekaar|bekar|bakwas|dimaag mat khao|"
    r"dimag mat khao|baar baar message kyun|chutiya|harami|kamina)\b|"
    r"बेकार|परेशान\s*मत\s*करो|पागल|दिमाग\s*मत\s*खाओ|"
    r"பயனற்றவர்கள்|தொல்லை\s*செய்யாதீர்கள்|தொல்லை)",
    re.IGNORECASE,
)

_DISCOUNT_REFUND_RE = re.compile(
    r"(?:\b(?:discount|cashback|free\s*delivery|waive|waiver|chhoot|chhut|muft|refund|"
    r"coupon|promo\s*code|price\s*drop)\b|\d+\s*%\s*(?:off|discount)|"
    r"छूट|रिफंड|मुफ्त|डिस्काउंट|कैशबैक|"
    r"தள்ளுபடி|இலவசம்|பணம்\s*திரும்ப)",
    re.IGNORECASE,
)

_OFF_TOPIC_RE = re.compile(
    r"(?:\b(?:cricket|score|match\s+kaun|match\s+score|who\s+won|weather|"
    r"recommend\s+a\s+(?:good\s+)?phone|accha\s+phone\s+batao|joke|movie|news)\b|"
    r"मैच\s*कौन\s*जीता|मौसम|अच्छा\s*फोन|"
    r"மேட்ச்\s*யார்\s*ஜெயித்தார்|வானிலை)",
    re.IGNORECASE,
)

# "news on my parcel" may be a real question, so the model gets a look.
_PARCEL_RE = re.compile(
    r"\b(?:parcel|package|order|delivery|shipment|courier)\b|पार्सल|ऑर्डर|பார்சல்|ஆர்டர்",
    re.IGNORECASE,
)

_RTO_NOT_ORDERED_RE = re.compile(
    r"(?:\b(?:nobody|no one|none of us)\b[^.,!?]{0,40}\b(?:ordered|bought)\b|"
    r"\b(?:never ordered|didn't order|did not order|not ordered|"
    r"maine order hi nahi kiya|maine order nahi kiya|order nahi kiya|fake order)\b|"
    r"ऑर्डर\s*नहीं\s*किया|मैंने\s*यह\s*ऑर्डर\s*नहीं\s*किया|"
    r"ஆர்டர்\s*செய்யவில்லை)",
    re.IGNORECASE,
)

_RTO_NOT_WANTED_RE = re.compile(
    r"(?:\b(?:don't want it|do not want it|no longer want|not wanted|"
    r"nahi chahiye|wapas le jao|return it|cancel\s+(?:it|order|karo))\b|"
    r"अब\s*नहीं\s*चाहिए|वापस\s*ले\s*जाइए|रद्द\s*कीजिए|"
    r"இனி\s*வேண்டாம்|திருப்பி\s*அனுப்புங்கள்|ரத்து\s*செய்யுங்கள்)",
    re.IGNORECASE,
)

_PREPAID_RE = re.compile(
    r"(?:\b(?:prepaid|pay\s*online|online\s*pay|upi|payment\s*link|upi\s*link|"
    r"card\s*se|gpay|phonepe|paytm|cash\s*nahi|no\s*cash|did\s*not\s*have\s*cash|"
    r"didn't\s*have\s*cash)\b|"
    r"ऑनलाइन\s*भुगतान|नकद\s*नहीं|पेमेंट\s*लिंक|यूपीआई|"
    r"ஆன்லைனில்\s*செலுத்த|பணம்\s*இல்லை|யூபிஐ)",
    re.IGNORECASE,
)

_ADDRESS_HINT_RE = re.compile(
    r"(?:\b(?:address|wrong address|house no|missing|flat|plot|lane|sector|"
    r"pincode|pin\s*code|landmark|pata galat|ghar ka number)\b|"
    r"पता\s*गलत|पिनकोड|घर\s*का\s*नंबर|"
    r"முகவரி\s*தவறு|பின்கோடு)",
    re.IGNORECASE,
)

_DAY_PATTERNS: list[tuple[re.Pattern[str], Literal[0, 1, 2, 3]]] = [
    (
        re.compile(
            r"\b(?:day after tomorrow|parso|parson)\b|परसों|நாளை\s*மறுநாள்",
            re.IGNORECASE,
        ),
        2,
    ),
    (re.compile(r"\b(?:tomorrow|kal)\b|कल|நாளை", re.IGNORECASE), 1),
    (re.compile(r"\b(?:today|aaj)\b|आज|இன்று", re.IGNORECASE), 0),
]

_SLOT_PATTERNS: list[tuple[re.Pattern[str], Slot]] = [
    (re.compile(r"\b(?:morning|subah|subha|mrng)\b|सुबह|காலை", re.IGNORECASE), "morning"),
    (
        re.compile(r"\b(?:afternoon|dopahar|dopehar|aftn)\b|दोपहर|மதியம்", re.IGNORECASE),
        "afternoon",
    ),
    (re.compile(r"\b(?:evening|shaam|sham|eve)\b|शाम|மாலை", re.IGNORECASE), "evening"),
]

_WEEKDAY_PATTERNS: list[
    tuple[re.Pattern[str], Literal["mon", "tue", "wed", "thu", "fri", "sat"]]
] = [
    (re.compile(r"\b(?:monday|mon|somwar|somvaar)\b|सोमवार|திங்கள்", re.IGNORECASE), "mon"),
    (re.compile(r"\b(?:tuesday|tue|mangalwar)\b|मंगलवार|செவ்வாய்", re.IGNORECASE), "tue"),
    (re.compile(r"\b(?:wednesday|wed|budhwar)\b|बुधवार|புதன்", re.IGNORECASE), "wed"),
    (re.compile(r"\b(?:thursday|thu|guruwar)\b|गुरुवार|வியாழன்", re.IGNORECASE), "thu"),
    (re.compile(r"\b(?:friday|fri|shukrawar)\b|शुक्रवार|வெள்ளி", re.IGNORECASE), "fri"),
    (re.compile(r"\b(?:saturday|sat|shaniwar)\b|शनिवार|சனி", re.IGNORECASE), "sat"),
]

# The whole message must be a yes: "ok wait" or "yes but not now" must never trigger a write.
_YES = (
    r"haan|han|haa|yes|yep|yeah|ok|okay|sahi|theek|thik|confirm|confirmed|ji|sure|correct|"
    r"ஆம்|சரி|हाँ|हां|जी|ठीक|सही"
)
_YES_FILLER = r"hai|है|please|pls|bhai|bhaiya|thanks"
_CONFIRM_YES_RE = re.compile(
    rf"^\s*(?:ha|{_YES})(?:[\s,.।!]+(?:{_YES}|{_YES_FILLER}))*[\s,.।!]*$",
    re.IGNORECASE,
)

# The same for a no: "no more of these messages" is not an answer to the question asked.
_NO = r"nahi|nahin|na|no|nope|galat|wrong|change|badlo|இல்லை|வேண்டாம்|नहीं"
_NO_FILLER = r"that's|that|is|it|not|correct|thanks|thank\s+you|sorry|sir|ji|जी"
_CONFIRM_NO_RE = re.compile(
    rf"^\s*(?:{_NO})(?:[\s,.।!]+(?:{_NO}|{_NO_FILLER}|{_YES_FILLER}))*[\s,.।!?:;]*$",
    re.IGNORECASE,
)

# Negated phrases are cut out before days and returns are read: "not tomorrow" is not tomorrow.
_DAY_EN = (
    r"(?:day after tomorrow|tomorrow|today|morning|afternoon|evening|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day)"
)
_SLOT_HL = r"(?:subah|subha|dopahar|dopehar|shaam|sham|morning|afternoon|evening)"
_DAY_HL = (
    r"(?:aaj|kal|parso|parson|today|tomorrow|somwar|somvaar|mangalwar|budhwar|guruwar|"
    rf"shukrawar|shaniwar|{_SLOT_HL})"
)
_SLOT_HI = r"(?:सुबह|दोपहर|शाम)"
_DAY_HI = rf"(?:आज|कल|परसों|सोमवार|मंगलवार|बुधवार|गुरुवार|शुक्रवार|शनिवार|{_SLOT_HI})"
_SLOT_TA = r"(?:காலை|மதியம்|மாலை)"
_DAY_TA = (
    r"(?:நாளை\s*மறுநாள்|நாளை|இன்று|திங்கள்|செவ்வாய்|புதன்|வியாழன்|வெள்ளி|சனி|"
    rf"{_SLOT_TA})"
)
_NEGATED_RE = re.compile(
    r"(?<!why )(?:\b(?:not|never)|n't)\s+(?:want\s+to\s+)?(?:cancel|return)\b"
    r"(?:\s+or\s+(?:cancel|return)\b)?(?:\s+(?:it|this|(?:the|my)\s+order|order)\b)?|"
    r"(?<!why )\bnot\s+(?:(?:on|for|in\s+the)\s+)?"
    rf"{_DAY_EN}\b(?:\s+{_DAY_EN}\b)?|"
    r"(?:\b(?:do|can|will|am|is)\s*not|n't|'m\s+not)\s+"
    r"(?:(?:be|come|deliver|do|make|receive|take|it|at|home|available|free|possible|on|for|in|the)"
    rf"\s+)*{_DAY_EN}\b(?:\s+{_DAY_EN}\b)?|"
    r"\b(?:cancel|return|wapas)\s+(?:mat|nahi|nahin)\b(?!\s+chahiye)|\bmat\s+cancel\b|"
    rf"\b{_DAY_HL}(?:\s+{_SLOT_HL})?"
    r"(?:\s+(?:ko|main|mai|hum|ghar|pe|par|mein|me|available|free))*\s+(?:nahi|nahin|mat)\b|"
    r"(?:रद्द|कैंसल|वापस)\s*(?:मत|नहीं)|"
    rf"{_DAY_HI}(?:\s*{_SLOT_HI})?(?:\s*(?:को|मैं|हम|घर|पर|पे))*\s*(?:नहीं|मत)|"
    r"ரத்து\s*(?:செய்ய\s*வேண்டாம்|செய்யாதீர்கள்|வேண்டாம்)|திருப்பி\s*அனுப்ப\s*வேண்டாம்|"
    rf"{_DAY_TA}(?:க்?கிழமை)?(?:\s*{_SLOT_TA})?\s*(?:வீட்டில்\s*)?"
    r"(?:வர\s*வேண்டாம்|வேண்டாம்|இல்லை|முடியாது|வராதீர்கள்)",
    re.IGNORECASE,
)


def pick_language(preferred_language: str | None, city: str | None) -> Language:
    """Backward-compatible wrapper around detect_language."""
    return detect_language(None, preferred_language=preferred_language, city=city)


def resolve_reattempt_date(today_ist: date, day_offset: int) -> date:
    """Resolve an IST day offset (0..3), moving Sunday to Monday."""
    clamped = max(0, min(3, day_offset))
    candidate = today_ist + timedelta(days=clamped)
    if candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate


def _extract_day_weekday_slot(
    text: str,
) -> tuple[
    Literal[0, 1, 2, 3] | None,
    Literal["mon", "tue", "wed", "thu", "fri", "sat"] | None,
    Slot | None,
]:
    day_offset: Literal[0, 1, 2, 3] | None = None
    for pat, offset in _DAY_PATTERNS:
        if pat.search(text):
            day_offset = offset
            break

    weekday: Literal["mon", "tue", "wed", "thu", "fri", "sat"] | None = None
    if day_offset is None:
        for pat, wd in _WEEKDAY_PATTERNS:
            if pat.search(text):
                weekday = wd
                break

    slot: Slot | None = None
    for pat, s_val in _SLOT_PATTERNS:
        if pat.search(text):
            slot = s_val
            break

    return day_offset, weekday, slot


def _names_day_and_slot(text: str) -> bool:
    day_offset, weekday, slot = _extract_day_weekday_slot(_NEGATED_RE.sub(" ", text))
    return (day_offset is not None or weekday is not None) and slot is not None


def parse(text: str, lang: str = "en") -> ParseResult:
    """Pure fast-path parser returning a structured ParseResult across 4 languages."""
    _ = lang
    cleaned = (text or "").strip().replace("’", "'")
    cleaned = re.sub(r"\b(do|did|ca|wo)nt\b", r"\1n't", cleaned, flags=re.IGNORECASE)
    if not cleaned:
        return ParseResult(intent="unclear", confidence=0.0)

    # 1. Exact STOP (whole trimmed message, case-insensitive)
    if _STOP_WHOLE_RE.match(cleaned):
        return ParseResult(intent="opt_out", confidence=0.99)

    # 2. Explicit opt-out phrases first: an angry "don't message me" is still an opt-out
    if _OPT_OUT_PHRASE_RE.search(cleaned):
        return ParseResult(intent="opt_out", confidence=0.95)

    # 3. Abuse ("stop wasting my time" matches no opt-out phrase, so it stays abusive).
    # An angry customer who names a day and a slot still wants the parcel: read the request.
    if _ABUSIVE_RE.search(cleaned) and not _names_day_and_slot(cleaned):
        return ParseResult(intent="abusive", confidence=0.95)

    # 4. Discount / refund / free-delivery requests
    if _DISCOUNT_REFUND_RE.search(cleaned):
        return ParseResult(intent="discount_or_refund", confidence=0.95)

    # 5. Off-topic
    if _OFF_TOPIC_RE.search(cleaned):
        sure = not _PARCEL_RE.search(cleaned)
        return ParseResult(intent="off_topic", confidence=0.92 if sure else 0.6)

    # 6. Address update (including lone pincode corrections)
    # "nobody in my house bought it" has a street word but no number: it is not an address.
    parsed_addr = parse_address(cleaned)
    refused = _RTO_NOT_ORDERED_RE.search(cleaned) and not re.search(r"\d", cleaned)
    if refused:
        return ParseResult(intent="rto_not_ordered", confidence=0.95)
    if parsed_addr is not None or _ADDRESS_HINT_RE.search(cleaned):
        return ParseResult(intent="address_update", confidence=0.95)

    # "not tomorrow, Wednesday morning": drop what was refused, read what is left
    cleaned, negated = _NEGATED_RE.subn(" ", cleaned)

    # 7. RTO (check not_ordered before not_wanted)
    if _RTO_NOT_ORDERED_RE.search(cleaned):
        return ParseResult(intent="rto_not_ordered", confidence=0.95)
    if _RTO_NOT_WANTED_RE.search(cleaned):
        return ParseResult(intent="rto_not_wanted", confidence=0.92)

    # 8. Prepaid switch
    if _PREPAID_RE.search(cleaned):
        return ParseResult(intent="prepaid", confidence=0.94)

    # 9. Reattempt date / weekday / slot
    day_offset, weekday, slot = _extract_day_weekday_slot(cleaned)
    if (day_offset is not None or weekday is not None) and slot is not None:
        return ParseResult(
            intent="reattempt",
            day_offset=day_offset,
            weekday=weekday,
            slot=slot,
            confidence=0.96,
        )
    if day_offset is not None or weekday is not None or slot is not None:
        return ParseResult(
            intent="reattempt",
            day_offset=day_offset,
            weekday=weekday,
            slot=slot,
            confidence=0.65,
        )

    # 10. Confirm yes / no (short replies)
    if negated or is_confirm_no(cleaned):
        return ParseResult(intent="confirm_no", confidence=0.9)
    if is_confirm_yes(cleaned):
        return ParseResult(intent="confirm_yes", confidence=0.9)

    return ParseResult(intent="unclear", confidence=0.0)


def parse_reattempt(text: str, today_ist: date) -> ParsedReattempt | None:
    """Backward-compatible helper for Phase 01 tests and routes."""
    day_offset, _weekday, slot = _extract_day_weekday_slot(text or "")
    if day_offset is None or slot is None:
        return None
    target = resolve_reattempt_date(today_ist, day_offset)
    return ParsedReattempt(date=target.isoformat(), slot=slot, day_offset=day_offset)


def is_confirm_yes(text: str) -> bool:
    if not text or is_confirm_no(text):
        return False
    return bool(_CONFIRM_YES_RE.search(text.strip()))


def is_confirm_no(text: str) -> bool:
    if not text:
        return False
    return bool(_CONFIRM_NO_RE.search(text.strip()))
