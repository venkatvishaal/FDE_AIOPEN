from __future__ import annotations

import re
from dataclasses import dataclass

from app.policy.hijack import CITY_PINCODE_PREFIX

# Strip leading phrases ("Address wrong.", "my new address is") before the street address.
_PREFIX_RE = re.compile(
    r"^(?:(?:"
    r"(?:(?:the|my)\s+)?address\s+(?:is\s+)?(?:wrong|incorrect|galat)(?:\s+hai)?\b"
    r"|(?:wrong|incorrect|galat)\s+(?:address|pata)(?:\s+hai)?\b"
    r"|(?:(?:the|my|mera)\s+)?(?:new|correct|full|naya|sahi)\s+(?:address|pata)(?:\s+(?:is|hai))?\b"
    r"|(?:(?:the|my)\s+)?address\s+is\b(?!\s+(?:correct|right|same|fine|ok|sahi)\b)(?=.*\d)"
    r"|address\s*[:\-]"
    r"|(?:(?:the|my)\s+)?(?:house|flat|door)\s+(?:no|number)\s+is\s+(?:missing|wrong|incorrect)\b"
    r"|ghar ka number missing tha\b"
    r"|pata galat(?:\s+hai)?\b"
    r"|पता गलत है|नया पता|घर का नंबर नहीं था"
    r"|முகவரி தவறு|புதிய முகவரி"
    r")[\s.,:;!।\-]*(?:it(?:'s|\s+is|\s+should\s+be)\s+)?)+",
    re.IGNORECASE,
)

# Pincode tail: ", pincode 560038", ", pin 411021", ", पिनकोड 110016", ", பின்கோடு 600020", ", 40002"
_PINCODE_TAIL_RE = re.compile(
    r",?\s*(?:pincode|pin\s*code|pin|पिन(?:\s*कोड)?|பின்(?:\s*கோடு)?)\s*[:\-]?\s*(\d{4,6})\s*[।.]?\s*$",
    re.IGNORECASE,
)
# The same label with more text after it: "pincode is 400013. Please come tomorrow".
_PINCODE_LABELLED_RE = re.compile(
    r",?\s*(?:pincode|pin\s*code|pin|पिन(?:\s*कोड)?|பின்(?:\s*கோடு)?)"
    r"(?:\s+(?:is|hai|है))?\s*[:\-]?\s*(\d{4,6})(?!\d)",
    re.IGNORECASE,
)
# No label: "Mumbai 400050" or "Pune - 411045", at the end of a sentence or of the message.
_PINCODE_PLAIN_RE = re.compile(r"[\s,\-–]+([1-9]\d{2}\s?\d{3})(?=\s*(?:$|[.,!।\n]))")
_CITY = rf"[\s,]+(?:{'|'.join(CITY_PINCODE_PREFIX)}|bangalore|new\s+delhi)"
_CITY_TAIL_RE = re.compile(rf"{_CITY}[\s,\-–]*$", re.IGNORECASE)
_PINCODE_AFTER_CITY_RE = re.compile(
    rf"{_CITY}[\s,\-–]+([1-9]\d{{2}}\s?\d{{3}})(?!\d)", re.IGNORECASE
)
# "..., 400034 aur kal shaam ko bhejna": other words follow. Used only if they hold no address text.
_PINCODE_THEN_WORDS_RE = re.compile(r",\s*([1-9]\d{2}\s?\d{3})(?=\s+[^\W\d])")
_BARE_PINCODE_TAIL_RE = re.compile(r",\s*(\d{4,6})\s*[।.]?\s*$")

# Landmark extraction (near X, landmark X, X ke paas, X के पास, X அருகில்)
_LANDMARK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r",\s*(?:near|landmark|opp(?:osite)?)\s+([^,।]+)$", re.IGNORECASE),
    re.compile(r",\s*([^,।]+?)\s+(?:ke\s+pa+s+|के\s+पास|அருகில்|pakkath(?:ula|il))$", re.IGNORECASE),
    # "Behind" and "in front of" stay in the landmark: the courier needs to know which side.
    re.compile(
        r",\s*([^,।]+?\s+(?:ke\s+(?:peeche|piche|pichhe|peechhe|saa?mne|bagal(?:\s+(?:mein|me))?)|"
        r"के\s+(?:पीछे|सामने|बगल(?:\s+में)?)|பின்னால்|பின்புறம்|எதிரில்|எதிரே|பக்கத்தில்))"
        r"(?=\s*(?:,|$))",
        re.IGNORECASE,
    ),
    re.compile(
        r",\s*((?:behind|beside|next\s+to|in\s+front\s+of)\s+[^,।]+?)(?=\s*(?:,|$))",
        re.IGNORECASE,
    ),
)

# Lone pincode correction turn (e.g. "Sorry, 411021 hai", "மன்னிக்கவும், 641012")
_PINCODE_ONLY_RE = re.compile(r"\b(\d{4,6})\b")
_STREET_HINT_RE = re.compile(
    r"\b(?:flat|house|plot|lane|sector|block|road|rd|street|st|cross|nagar|colony|"
    r"apartments|apartment|apt|park|extension|floor|b-\d+|h-\d+)\b",
    re.IGNORECASE,
)
# These words alone are small talk ("गली में कोई नहीं आया"), so they need a door number too.
_LOCAL_STREET_RE = re.compile(
    r"\b(?:makaa?n|marg|gali|mohalla|theru|salai)\b|"
    r"मकान|फ्लैट|प्लॉट|गली|रोड|सड़क|मार्ग|नगर|कॉलोनी|सेक्टर|ब्लॉक|मोहल्ला|"
    r"தெரு|சாலை|நகர்|காலனி|பிளாட்|குறுக்கு",
    re.IGNORECASE,
)
# Not a clock time, a count or a pincode: "5 बजे", "3 बार", "226010".
_DOOR_NUMBER_RE = re.compile(
    r"(?<!\d)\d{1,4}(?!\d)(?!\s*(?:am|pm|baje|bar|baar|din|ghante|times?|days?|hours?|"
    r"बजे|बार|दिन|घंटे|மணி|முறை|தடவை|நாள்))",
    re.IGNORECASE,
)
# "The flat number may not be 12, I will ask."
_UNSURE_RE = re.compile(r"\b(?:nahi|nahin|shayad)\b|नहीं|शायद|இல்லை|தெரியா", re.IGNORECASE)
# "12, 4th Main, Indiranagar": a door number, then two more parts.
_DOOR_FIRST_RE = re.compile(
    r"^\W*(?:no\.?\s*)?[a-z]{0,3}[-/]?\d{1,4}(?:[-/]?\w{1,4})?\s*,[^,]*[^\W\d_]{3}[^,]*,\s*\w",
    re.IGNORECASE,
)


def _names_street(text: str) -> bool:
    return bool(
        _STREET_HINT_RE.search(text)
        or _DOOR_FIRST_RE.match(text)
        or (
            _LOCAL_STREET_RE.search(text)
            and _DOOR_NUMBER_RE.search(text)
            and not _UNSURE_RE.search(text)
        )
    )


# "New place is", "correct one:", "सही पता:". Used only to trim line1, never to decide that a
# message is an address: "the right one is 5 pm" is not one.
_INTRO_RE = re.compile(
    r"^(?:"
    r"(?:(?:so|and|now|(?:please|kindly)\s+note|here\s+is|here's)\s+)?"
    r"(?:(?:(?:please|kindly)\s+)?(?:use|(?:send|deliver|bring)\b[^.,:;!?।\d]*?\bto)\s+)?"
    r"(?:(?:the|my|our)\s+)?(?:new|correct|right|updated|current|actual)\s+"
    r"(?:address\b(?:\s+is\b)?|(?:place|one|home|location)(?:\s+is\b|\s*:))"
    r"|(?:ab\s+)?(?:(?:mera|hamara|humara)\s+)?(?:naya|sahi)\s+"
    r"(?:(?:pata|address)\b(?:\s+hai\b)?|ghar(?:\s+(?:yeh\s+|ye\s+)?hai\b|\s*:))"
    r"|(?:अब\s+)?(?:(?:मेरा|हमारा)\s+)?(?:नया|सही)\s+"
    r"(?:(?:पता|एड्रेस)(?:\s+है)?|घर(?:\s+(?:यह\s+|ये\s+)?है|\s*:))"
    r"|(?:(?:இப்போ|இப்போது|இப்ப)\s+)?(?:(?:என்|எங்கள்|எங்க)\s+)?(?:புதிய|புது|சரியான)\s+"
    r"(?:முகவரி|அட்ரஸ்)(?:\s+இது(?:தான்)?)?"
    # "Send to this address" can also point back at text already given, so it needs a colon or dash.
    r"|(?:(?:(?:please|kindly)\s+)?(?:use|(?:send|deliver|bring)\b[^.,:;!?।\d]*?\bto)\s+this\s+address"
    r"|(?:ab\s+)?(?:kripya\s+)?(?:is|naye|sahi)\s+(?:pate|address)\s+(?:par|pe)\s+"
    r"bhej(?:o|na|iye|\s+(?:do|dena|dijiye))"
    r"|(?:अब\s+)?(?:कृपया\s+)?(?:इस|नए|नये|सही)\s+(?:पते|एड्रेस)\s+(?:पर|पे)\s+"
    r"भेज(?:ो|ना|िए|िये|\s+(?:दो|देना|दीजिए|दीजिये))"
    r"|(?:இந்த|புதிய|புது|சரியான)\s+(?:முகவரிக்கு|அட்ரஸுக்கு)\s+"
    r"(?:அனுப்பு|அனுப்புங்க|அனுப்புங்கள்|அனுப்பவும்))(?=\s*[:\-])"
    r"|(?:yeh|ye)\s+hai\b|(?:यह|ये)\s+है"
    r")(?=[\s.,:;!।\-])[\s.,:;!।\-]*",
    re.IGNORECASE,
)
# "Wrong house number", "you have the old address". Like _INTRO_RE, it only trims line1.
_COMPLAINT_RE = re.compile(
    r"^(?:(?:the|my|mera|hamara|मेरा|हमारा|என்)\s+)?(?:"
    r"(?:wrong|incorrect|old|galat|purana|purani)\s+(?:house|flat|door|street|address|pata|makaa?n|ghar)"
    r"(?:\s+(?:no|number))?(?:\s+(?:hai|tha))?"
    r"|(?:house|flat|door|street|address)(?:\s+(?:no|number))?\s+(?:is|was)\s+(?:wrong|incorrect|old)"
    r"|(?:makaa?n|ghar|flat|house|pata|address)(?:\s+ka)?(?:\s+(?:no\.?|number))?\s+galat"
    r"(?:\s+(?:likha|diya))?(?:\s+(?:hai|tha))?(?:\s+(?:bhai|bhaiya))?"
    r"|you\s+(?:have|are\s+using|used)\s+(?:(?:the|my|an?)\s+)?(?:old|wrong)\s+address"
    r"|(?:i|we)(?:'ve|\s+have)?(?:\s+just)?\s+(?:moved|shifted)\s+to(?=\s+(?:flat\s+|house\s+)?\S*\d)"
    r"|sahi\s+(?:number\s+)?hai|सही\s+(?:नंबर\s+)?है"
    r"|(?:पता|मकान\s+नंबर|घर\s+का\s+नंबर)\s+(?:गलत|ग़लत)(?:\s+लिखा)?\s+है"
    r"|(?:முகவரி|வீட்டு\s+(?:எண்|நம்பர்))\s+தவறு"
    r")(?=[\s.,:;!।\-])[\s.,:;!।\-]*",
    re.IGNORECASE,
)
# "The rider went to the wrong building. Its 14/2, 3rd Cross": a sentence that says something is
# wrong and holds no digit or comma, then a door number.
_WRONG_RE = re.compile(
    r"\b(?:wrong|incorrect|old|galat|purana|purani|maathi)\b|गलत|ग़लत|पुराना|தப்பா|தவறு", re.IGNORECASE
)
_DOOR_NEXT_RE = re.compile(
    r"(?:(?:it(?:['’]?s|\s+is)|naya(?:\s+wala)?|नया(?:\s+वाला)?)\s+)?(?P<door>[a-z]{0,3}[-/]?\d)",
    re.IGNORECASE,
)
# "We are at Tower C, Flat 1104" and "hum B-204 ... mein rehte hain": a number must follow soon.
_HOME_RE = re.compile(
    r"^(?:(?:so|and|now|ab|abhi|अब|இப்போ|இப்ப)\s+)?(?:"
    r"(?:we|i)(?:(?:'re|'m|\s+are|\s+am)(?:\s+(?:now|living|staying))?|\s+(?:now\s+)?(?:live|stay))"
    r"\s+(?:at|in)\s+(?=(?:\S+\s+){0,4}\S*\d)"
    r"|(?:hum|main|mai|हम|मैं|நாங்கள்|நாங்க|நான்)\s+(?=(?:\S+\s+)?\S*\d))",
    re.IGNORECASE,
)
_HOME_TAIL_RE = re.compile(
    r"\s+(?:(?:me|mein|pe|par|में|पर)\s+)?(?:reht[eai]\s+(?:hain|hai|hoon|hun|hu|h)|"
    r"रहत[ेाी]\s+(?:हैं|है|हूँ|हूं)|இருக்க(?:ோம்|ிறோம்|ேன்|ிறேன்))[\s,।.]*$",
    re.IGNORECASE,
)
# "12 Hill Road near Bandra church", without a comma. Read only once a street is known.
_NEAR_TAIL_RE = re.compile(r"\s+(?:near|opp(?:osite)?)\.?\s+([^,।]+)$", re.IGNORECASE)
# "2 weeks ago": a digit that is not address text.
_TIME_AGO = (
    r"(?<!\S)\d+\s+(?:(?:days?|weeks?|months?|years?)\s+(?:ago|back)\b"
    r"|(?:din|hafte|mahine|saal)\s+(?:pehle|pahle)\b"
    r"|(?:दिन|हफ़्ते|हफ्ते|महीने|साल)\s+पहले"
    r"|(?:நாள்|வாரம்|மாசம்|மாதம்|வருஷம்|வருடம்)\s+(?:முன்னாடி|முன்பு|முன்))"
)
_TIME_AGO_RE = re.compile(_TIME_AGO, re.IGNORECASE)
# A comma starts a new sentence only after a bare "I moved,": "I moved to Rosewood," names a place.
_SENTENCE_START_RE = re.compile(
    r"^|[.!?।;\n]\s*"
    r"|^(?:i|we)(?:'ve|\s+have)?(?:\s+just)?\s+(?:moved|shifted)(?:\s+(?:out|house|home))?"
    rf"(?:\s+{_TIME_AGO})?\s*,\s*",
    re.IGNORECASE,
)
_GREETING_RE = re.compile(
    r"^(?:hi|hello|hey|sorry|yes|no|actually|sir|madam|bhai|haan|nahi|"
    r"नमस्ते|माफ़ कीजिए|हाँ|नहीं|வணக்கம்|மன்னிக்கவும்|ஆம்|இல்லை)\s*,",
    re.IGNORECASE,
)
# Signs that the words before an intro may be address text themselves. If so, nothing is cut.
_MAYBE_ADDRESS_RE = re.compile(
    r"[\d,]|\b(?:near|opp|opposite|behind|ke\s+pa+s|road|rd|street|st|lane|cross|nagar|colony|"
    r"sector|block|apartments?|apts?|residency|villa|towers?|society|layout|extension|marg|gali)\b|"
    r"के\s+पास|रोड|मार्ग|नगर|गली|कॉलोनी|सेक्टर|அருகில்|சாலை|தெரு|நகர்",
    re.IGNORECASE,
)

# Around a message that holds only a landmark: "yes, the landmark is Sony signal please".
_LANDMARK_LEAD_RE = re.compile(
    r"^(?:(?:yes|ok|okay|and|also|sorry|haan|ha|aur|it'?s|it\s+is|हाँ|हां|और|ஆம்)[\s,]+)*"
    r"(?P<label>(?:(?:the|my|nearest)\s+)?(?:landmark|लैंडमार्क|லேண்ட்மார்க்)"
    r"(?:\s+(?:is|hai|है)\b)?\s*[:\-]?\s*)?",
    re.IGNORECASE,
)
_LANDMARK_END_RE = re.compile(r"\s+(?:hai|है|please|pls)$", re.IGNORECASE)
# "Landmark is wrong" names none, and "Flat 4 mandir ke paas" is an address.
_NOT_A_LANDMARK_RE = re.compile(
    r"[,?\n]|\d{4}|^(?:\d|(?:h\.?\s*no|flat|house|plot|door)\b)|"
    r"\b(?:no|not|none|nahi|nahin|wrong|incorrect|galat|missing|change|illai?)\b|"
    r"नहीं|गलत|இல்லை|தவறு",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedAddress:
    line1: str | None
    landmark: str | None
    pincode: str | None
    is_pincode_only: bool = False
    raw_span: str = ""  # what the firewall masks; may be wider than line1


def _drop_spoken_lead_in(line1: str) -> str:
    """Drop sentences spoken before "new address is ..."; when in doubt keep every word."""
    best = line1
    for start in _SENTENCE_START_RE.finditer(line1):
        before = _TIME_AGO_RE.sub("", _GREETING_RE.sub("", line1[: start.start()]))
        door = _DOOR_NEXT_RE.match(line1, start.end())
        home = _HOME_RE.match(line1[start.end() :])
        if (door or home) and _WRONG_RE.search(before) and not re.search(r"[\d,]", before):
            best = line1[door.start("door") if door else start.end() + home.end() :]
            continue
        if _MAYBE_ADDRESS_RE.search(before):
            break
        rest = sentence = line1[start.end() :]
        while intro := (
            _INTRO_RE.match(rest)
            or _PREFIX_RE.match(rest)
            or _COMPLAINT_RE.match(rest)
            or _HOME_RE.match(rest)
        ):
            rest = rest[intro.end() :]
        if rest != sentence and (re.search(r"\d", rest) or _STREET_HINT_RE.search(rest)):
            best = rest
    return re.sub(r"^it(?:['’]?s|\s+is)\s+", "", best, flags=re.IGNORECASE)


def _cut_after_pincode(body: str) -> tuple[str, str] | None:
    """Split at the pincode. Later sentences go; a landmark right after it stays."""
    pin = (
        _PINCODE_LABELLED_RE.search(body)
        or _PINCODE_AFTER_CITY_RE.search(body)
        or _PINCODE_PLAIN_RE.search(body)
    )
    if not pin:
        pin = _PINCODE_THEN_WORDS_RE.search(body)
        # A clock time has digits and commas too, so only address words count here.
        if pin and _MAYBE_ADDRESS_RE.search(re.sub(r"[\d,]", " ", body[pin.end() :])):
            return None
    if not pin:
        return None
    landmark = re.match(r"\s*,?[^,.।!?]+", body[pin.end() :])
    keep = (
        landmark[0] if landmark and any(p.search(landmark[0]) for p in _LANDMARK_PATTERNS) else ""
    )
    return body[: pin.start()].strip() + keep, re.sub(r"\s", "", pin.group(1))


def text_after_pincode(text: str) -> str:
    """What follows the pincode, where a customer may add when to deliver."""
    return re.split(r"(?<!\d)[1-9]\d{2}\s?\d{3}(?!\d)", text, maxsplit=1)[-1]


def landmark_only(text: str) -> str | None:
    """The landmark, if the message holds nothing else: "near Sony signal", "mandir ke paas"."""
    cleaned = text.strip(" .।!")
    lead = _LANDMARK_LEAD_RE.match(cleaned)
    assert lead is not None  # every part of the pattern is optional
    body = _LANDMARK_END_RE.sub("", cleaned[lead.end() :])
    if not body or len(body) > 80 or _NOT_A_LANDMARK_RE.search(body):
        return None
    for pattern in _LANDMARK_PATTERNS:
        if found := pattern.fullmatch(f", {body}"):
            return found[1].strip()
    return body if lead["label"] else None


def parse_address(text: str) -> ParsedAddress | None:
    """Parse line1, landmark, and pincode locally from raw customer text.

    Handles both full address updates and lone pincode correction replies.
    """
    if not text or not text.strip():
        return None
    cleaned = text.strip()

    # Check pincode-only correction turn first (short message with digits and no street words).
    pin_matches = _PINCODE_ONLY_RE.findall(cleaned)
    cut = _cut_after_pincode(cleaned)
    before_pin = cut[0] if cut else cleaned
    has_landmark_marker = any(p.search(before_pin) for p in _LANDMARK_PATTERNS)
    # "No. 5, 2nd Main, pincode 560041" has no street word but is still a full address.
    has_door_number = before_pin != cleaned and re.search(r"\d.*,|,.*\d", before_pin)
    if (
        len(pin_matches) == 1
        and not _names_street(cleaned)
        and not has_landmark_marker
        and not has_door_number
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
    if not (
        prefix_match
        or _names_street(body)
        or has_landmark_marker
        or has_pin_label
        or has_door_number
    ):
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
        elif cut := _cut_after_pincode(body):
            body, pincode = cut

    if pincode:  # the TMS takes the city as its own field
        body = _CITY_TAIL_RE.sub("", body)
    body = _HOME_TAIL_RE.sub("", body)

    landmark: str | None = None
    for pat in _LANDMARK_PATTERNS:
        lm = pat.search(body)
        if lm:
            landmark = lm.group(1).strip(" ,.।:")
            body = (body[: lm.start()] + body[lm.end() :]).strip()
            break
    else:
        near = _NEAR_TAIL_RE.search(body)
        if near and re.search(r"\d", body[: near.start()]) and _names_street(body[: near.start()]):
            landmark = near[1].strip(" .।:")
            body = body[: near.start()]

    line1 = _drop_spoken_lead_in(body).strip(" ,.।:") or None
    if line1 is None and pincode is None:
        return None

    return ParsedAddress(
        line1=line1,
        landmark=landmark,
        pincode=pincode,
        is_pincode_only=False,
        raw_span=raw_span,
    )
