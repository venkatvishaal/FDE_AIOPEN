from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from app.agent.address import parse_address
from app.agent.language import detect_language

Language = Literal["en", "hi", "hinglish", "ta"]
Slot = Literal["morning", "afternoon", "evening"]
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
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
    "cost_question",
    "needs_person",
    "who_question",
    "confirm_yes",
    "confirm_no",
    "unclear",
]


class ParseResult(BaseModel):
    intent: Intent
    day_offset: Literal[0, 1, 2, 3] | None = None
    weekday: Weekday | None = None
    slot: Slot | None = None
    calendar: tuple[int, int | None] | None = None  # day and month of "25 December"
    # "not tomorrow", or two days in one message: a day from an earlier message no longer counts
    refused_day: bool = False
    confidence: float = Field(ge=0.0, le=1.0)


# The whole message must be stop words and filler: "stop at gate 2" is not an opt-out.
_STOP = (
    r"stop|स्टॉप|band\s+kar(?:o|do|\s+do|iye)|(?:बंद|बन्द)\s+(?:करो|करें|कीजिए|कर\s+दो)|"
    r"நிறுத்து(?:ங்கள்|ங்க)?|நிறுத்தவும்|niru(?:th?|thth)u(?:nga|ngal)?"
)
_STOP_FILLER = (
    r"please|pls|just|now|it|this|all|ok|okay|no|yes|sir|madam|bhai|bhaiya|ji|abhi|yeh|ye|sab|"
    r"kar|karo|do|कृपया|अभी|यह|ये|सब|जी|தயவுசெய்து|உடனே|இப்போது|இதை"
)
_STOP_WHOLE_RE = re.compile(
    rf"^\W*(?:(?:{_STOP_FILLER})\W+)*(?:{_STOP})(?:\W+(?:{_STOP}|{_STOP_FILLER}))*\W*$",
    re.IGNORECASE,
)
# "Don't contact me before 10 am" may be a wish about calls, up to the next clause.
_CONTACT_WISH_RE = re.compile(
    r"\b(?:(?:do not|don't)\s+contact\s+(?:me|us)|stop\s+(?:contacting|calling))\b"
    r"(?:(?!\b(?:and|but|just)\b)[^.,!;])*",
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
    r"(?:message|msg|sms)s?\s+(?:vend?aa?m|anupp?a\s+vend?aa?m|anupp?aa?[dt]h?(?:ee?|i)nga?l?)|"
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

# What the customer has to pay. "How much longer" is about time, not money.
_COST_RE = re.compile(
    r"\b(?:what|how\s+much)\b(?!\s+(?:longer|time))[^.!?]{0,25}\b(?:cost|charges?|pay|fees?|amount|price)\b|"
    r"\bhow\s+much\s+(?:is\s+it|money|cash|will\s+it\s+be)\b|"
    r"\b(?:any|extra|additional)\s+(?:extra\s+|additional\s+)?(?:cost|charges?|fees?)\b[^.!]*\?|"
    r"\bkitn[aei]\s+(?:ka\s+hai|paisa|paise|rupaye|rupees|dena|dene|amount|charge|cash|lagega|lagenge)\b|"
    r"कितन[ाेी]\s*(?:का\s*है|पैसा|पैसे|रुपये|रुपए|देना|देने|लगेगा|लगेंगे)|"
    r"எவ்வளவு\s*(?:பணம்|ரூபாய்|செலுத்த|கட்ட|கொடுக்க|ஆகும்|விலை)|(?:பணம்|விலை|கட்டணம்)\s*எவ்வளவு",
    re.IGNORECASE,
)

# "Who is this? Is it a scam?" as the whole message: we say who we are, without a model call.
_WHO_RE = re.compile(
    r"^\W*(?:(?:hi|hello|hey|sorry|but|and|excuse\s+me)\W+)*(?:(?:"
    r"who\s+(?:is|are)\s+(?:this|you|it)|who's\s+this|who\s+is\s+(?:speaking|messaging)|"
    r"(?:aap\s+|ye\s+|yeh\s+)?kaun(?:\s+(?:hai|hain|ho|bol\s+rah[ae]\s+(?:hai|hain|ho)))?(?:\s+aap)?|"
    r"(?:आप\s+|यह\s+|ये\s+)?कौन(?:\s+(?:है|हैं|हो|बोल\s+रह[ेाी]\s+(?:है|हैं|हो)))?|"
    r"(?:நீங்கள்\s+|நீங்க\s+|இது\s+)?யார்(?:\s+(?:நீங்கள்|நீங்க|இது|பேசுவது|பேசறது))?|"
    r"is\s+(?:this|it)\s+(?:a\s+|for\s+)?(?:scam|spam|fraud|fake|real|genuine)|"
    r"(?:kya\s+)?(?:ye|yeh)\s+(?:koi\s+)?(?:fraud|scam|asli|fake|genuine)\s+hai(?:\s+kya)?|"
    r"(?:क्या\s+)?(?:यह|ये)\s+(?:कोई\s+)?(?:फ्रॉड|धोखा|असली|नकली)\s+है(?:\s+क्या)?|"
    r"இது\s+(?:மோசடியா|உண்மையா|ஏமாற்றா))\W*(?:or\s+(?:a\s+)?(?:scam|spam|fraud|fake|real)\W*)?)+$",
    re.IGNORECASE,
)

# A complaint, or a wish to talk to a person, is work for the desk.
_NEEDS_PERSON_RE = re.compile(
    r"\b(?:complaints?|complain|supervisor|customer\s+(?:care|support|service)|shikayat|"
    r"(?:your|a|the|to)\s+manager|manager\s+se|"
    r"(?:talk|speak)\s+(?:to|with)\s+(?:a|an|some|your|the)?\s*"
    r"(?:real\s+|actual\s+)?(?:person|human|someone|somebody|agent|executive|representative)|"
    r"(?:insaan|kisi)\s+se\s+baat\s+kar(?:ni|na|ao|wao|a\s+do))\b|"
    r"शिकायत|मैनेजर|कस्टमर\s*केयर|किसी\s*(?:इंसान\s*)?से\s*बात\s*कर|"
    r"புகார்|மேலாளர்|மேனேஜர்|(?:மனிதர|ஒருவர|யாராவது|யாரிட)\S*\s+பேச",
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
    r"maine order hi nahi kiya|maine order nahi kiya|order nahi kiya|fake order|"
    r"order\s+pann(?:ala|alai|avillai|ave\s+illai?))\b|"
    r"ऑर्डर\s*नहीं\s*किया|मैंने\s*यह\s*ऑर्डर\s*नहीं\s*किया|"
    r"ஆர்டர்\s*செய்யவில்லை)",
    re.IGNORECASE,
)

_RTO_NOT_WANTED_RE = re.compile(
    r"(?:\b(?:don't want it|do not want it|no longer want|not wanted|"
    r"nahi chahiye|wapas le jao|return it|take (?:it|this) back|"
    r"want to return|want (?:it|this|the order) returned|cancel\s+(?:it|order|karo)|"
    r"(?:ini(?:me)?|parcel|order)\s+vend?aa?m|thiruppi\s+anupp?unga|cancel\s+pann(?:unga|idunga))\b|"
    r"अब\s*नहीं\s*चाहिए|वापस\s*ले\s*जा(?:इए|ओ)|रद्द\s*कीजिए|"
    r"இனி\s*வேண்டாம்|திருப்பி\s*அனுப்புங்கள்|ரத்து\s*செய்யுங்கள்)",
    re.IGNORECASE,
)

_PREPAID_RE = re.compile(
    r"(?:\b(?:prepaid|pay\s*online|online\s*pay|upi|payment\s*link|upi\s*link|"
    r"card\s*se|gpay|phonepe|paytm)\b|"
    r"ऑनलाइन\s*भुगतान|पेमेंट\s*लिंक|यूपीआई|"
    r"ஆன்லைனில்\s*செலுத்த|யூபிஐ)",
    re.IGNORECASE,
)
_NO_CASH_RE = re.compile(
    r"(?:\b(?:cash\s*nahi|no\s*cash|(?:did\s*not|didn't|do\s*not|don't)\s*have\s*(?:the\s+)?cash|"
    r"cash\s+(?:was|is)\s*(?:not|n't)\s+ready)\b|"
    r"नकद\s*नहीं|பணம்\s*இல்லை)",
    re.IGNORECASE,
)

_ADDRESS_HINT_RE = re.compile(
    r"(?:\b(?:address|wrong address|house no|missing|flat|plot|lane|sector|"
    r"pincode|pin\s*code|landmark|pata galat|ghar ka number)\b|"
    r"पता\s*गलत|पिनकोड|घर\s*का\s*नंबर|"
    r"முகவரி\s*தவறு|பின்கோடு)",
    re.IGNORECASE,
)

_TOMORROW = r"(?:tomorrow|tomorow|tommorr?ow|tmrr?o?w|tmr|2moro|2mrw)"
_TODAY = r"(?:today|tdy|2day)"
# "The day after, in the evening". Not "the day after Diwali".
_DAY_AFTER = (
    r"day\s+after(?=\s*(?:$|[,.!?;।]|(?:in|at|is|works|please|pls|instead|if)\b|"
    r"(?:the\s+)?(?:morning|mrng|afternoon|aftn|noon|evening|evng|eve)\b))"
)
# Tamil typed in English letters, with the usual spellings of each word.
_TANGLISH_2 = r"(?:naa?lai(?:kk?u)?\s+maru\s?naal|naa?laa?nn?(?:ai|i)kk?u)"
_TANGLISH_1 = r"(?:naa?lai?kk?u|naa?lai)"
_TANGLISH_0 = r"(?:inn(?:ai|i)kk?u|indru)"
_TANGLISH_MORNING = r"(?:kaa?laila|kaa?laiyila?|kaalai)"
_TANGLISH_AFTERNOON = r"(?:ma(?:dh|th|d)iy(?:am|aa?nam))"
_TANGLISH_EVENING = r"(?:saa?ya(?:ng|n[dt]h?)(?:aa?|i)[lr]am|maalai(?:la|yila?)?|malaila)"

_DAY_PATTERNS: list[tuple[re.Pattern[str], Literal[0, 1, 2, 3]]] = [
    (
        re.compile(
            rf"\b(?:day\s+after\s+{_TOMORROW}|parso|parson|{_TANGLISH_2})\b|\b{_DAY_AFTER}|"
            r"परसों|நாளை(?:க்கு)?\s*மறுநாள்|நாளா?ன்ன[ைி]க்கு",
            re.IGNORECASE,
        ),
        2,
    ),
    (re.compile(rf"\b(?:{_TOMORROW}|kal|{_TANGLISH_1})\b|कल|நாளை|நாளக்கு", re.IGNORECASE), 1),
    (
        re.compile(
            rf"\b(?:{_TODAY}|aaj|{_TANGLISH_0})\b|आज|இன்று|இன்றைக்கு|இன்ன[ைி]க்கு", re.IGNORECASE
        ),
        0,
    ),
]

_SLOT_PATTERNS: list[tuple[re.Pattern[str], Slot]] = [
    (
        re.compile(
            rf"\b(?:morning|subah|subha|mrng|mrning|before\s+(?:lunch|noon)|{_TANGLISH_MORNING})\b"
            r"|सुबह|காலை"
            r"|दोपहर\s*(?:के\s*खाने\s*)?से\s*पहले",
            re.IGNORECASE,
        ),
        "morning",
    ),
    (
        re.compile(
            rf"\b(?:afternoon|noon|dopahar|dopehar|aftn|aftrnoon|{_TANGLISH_AFTERNOON})\b"
            r"|दोपहर|மதியம்|மதியத்து|மத்தியானம்|மத்தியானத்து",
            re.IGNORECASE,
        ),
        "afternoon",
    ),
    (
        re.compile(
            rf"\b(?:evening|shaam|sham|eve|evng|{_TANGLISH_EVENING})\b"
            r"|शाम|மாலை|சாயங்கால|சாயந்[தி]*ர",
            re.IGNORECASE,
        ),
        "evening",
    ),
]

_MONTHS: list[str] = [
    r"jan(?:uary)?|जनवरी|ஜனவரி",
    r"feb(?:ruary)?|फरवरी|பிப்ரவரி",
    r"mar(?:ch)?|मार्च|மார்ச்",
    r"apr(?:il)?|अप्रैल|ஏப்ரல்",
    r"may|मई|மே",
    r"june?|जून|ஜூன்",
    r"july?|जुलाई|ஜூலை",
    r"aug(?:ust)?|अगस्त|ஆகஸ்ட்",
    r"sept?(?:ember)?|सितंबर|செப்டம்பர்",
    r"oct(?:ober)?|अक्टूबर|அக்டோபர்",
    r"nov(?:ember)?|नवंबर|நவம்பர்",
    r"dec(?:ember)?|दिसंबर|டிசம்பர்",
]
_MONTH = "|".join(_MONTHS)
_NOT_BEFORE = r"(?<!not )(?<!not on )(?<!not on the )(?<!not the )"
_DATE_RES = (
    re.compile(
        rf"{_NOT_BEFORE}\b(?P<d>\d{{1,2}})\s*(?:st|nd|rd|th)?\s*(?:of\s+)?(?P<m>{_MONTH})(?!\w)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_NOT_BEFORE}\b(?P<m>{_MONTH})\s*(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\b", re.IGNORECASE
    ),
    re.compile(rf"{_NOT_BEFORE}(?<![\d/])(?!24/7)(?P<d>\d{{1,2}})[/-](?P<n>\d{{1,2}})(?!\d)"),
    # "2nd time" and "5th floor" are not dates.
    re.compile(
        rf"{_NOT_BEFORE}\b(?P<d>\d{{1,2}})\s*(?:(?:st|nd|rd|th)\b"
        r"(?!\s*(?:time|attempt|day|week|floor|main|cross|street|block|phase|stage|house|order))"
        r"|(?:tarikh|ko)\b|तारीख|தேதி)",
        re.IGNORECASE,
    ),
)


def read_calendar_date(text: str) -> tuple[int, int | None] | None:
    """Day and month of a date like "25 December", "25/12" or "the 25th"."""
    for pattern in _DATE_RES:
        if found := pattern.search(text):
            parts = found.groupdict()
            month = int(parts["n"]) if parts.get("n") else None
            if name := parts.get("m"):
                month = next(
                    i for i, m in enumerate(_MONTHS, 1) if re.fullmatch(m, name, re.IGNORECASE)
                )
            return int(parts["d"]), month
    return None


_WEEKDAY_PATTERNS: list[tuple[re.Pattern[str], Weekday]] = [
    (re.compile(r"\b(?:monday|mon|somwar|somvaar)\b|सोमवार|திங்கள்", re.IGNORECASE), "mon"),
    (re.compile(r"\b(?:tuesday|tue|mangalwar)\b|मंगलवार|செவ்வாய்", re.IGNORECASE), "tue"),
    (re.compile(r"\b(?:wednesday|wed|budhwar)\b|बुधवार|புதன்", re.IGNORECASE), "wed"),
    (re.compile(r"\b(?:thursday|thu|guruwar)\b|गुरुवार|வியாழன்", re.IGNORECASE), "thu"),
    (re.compile(r"\b(?:friday|fri|shukrawar)\b|शुक्रवार|வெள்ளி", re.IGNORECASE), "fri"),
    (re.compile(r"\b(?:saturday|sat|shaniwar)\b|शनिवार|சனி", re.IGNORECASE), "sat"),
    # Not "sun": in Hinglish that means "listen".
    (re.compile(r"\b(?:sunday|itwaar|itvaar|ravivar)\b|रविवार|इतवार|ஞாயிறு", re.IGNORECASE), "sun"),
]

# "Busy till Friday" says when the customer is away, not when to come.
_DAY_WORD = "|".join(p.pattern for p, _ in _DAY_PATTERNS + _WEEKDAY_PATTERNS + _SLOT_PATTERNS)
_UNTIL_RE = re.compile(
    rf"\b(?:till|until|til|through)\s+(?:the\s+)?(?:(?:{_DAY_WORD})\s*)+|"
    rf"(?:(?:{_DAY_WORD})\s*)+(?:tak\b|तक|வரை)",
    re.IGNORECASE,
)

# Clock times, read only when no part of the day is named. Hours follow SLOT_END_HOUR in the
# rules gate: "after 5" is evening. "Before 5" could be either slot, so it is left open.
_CLOCK_RE = re.compile(
    r"(?<!before )(?<!by )(?<![\d:/.-])\b(?:(?P<after>after|post)\s+)?(?P<h>\d{1,2})(?::\d\d)?"
    r"(?:\s*(?P<range>-|to|and|se)\s*\d{1,2}(?::\d\d)?)?"
    r"\s*(?P<unit>am|pm|a\.m\.?|p\.m\.?|o'?clock|baje|बजे|மணி)?(?![\w\d/:-])"
    r"(?!\s*(?:se\s+pehle|से\s*पहले|days?|hours?|hrs?|min(?:ute)?s?|weeks?|times?|din|ghante|calls?|attempts?|rs|rupees))",
    re.IGNORECASE,
)


def _clock_slot(text: str) -> Slot | None:
    for found in _CLOCK_RE.finditer(text):
        unit = (found["unit"] or "").lower().replace(".", "")
        if not unit and not found["after"]:
            continue
        hour = int(found["h"])
        if hour > 12:
            hour -= 12
            unit = "pm"
        if unit == "am" or (unit == "pm" and not found["range"] and 9 <= hour <= 11):
            return "morning" if unit == "am" and 6 <= hour <= 11 else None
        if 9 <= hour <= 11:
            return "morning"
        if hour == 12 or 1 <= hour <= 3:
            return "afternoon"
        return "evening" if 4 <= hour <= 7 else None
    return None


# The whole message must be a yes: "ok wait" or "yes but not now" must never trigger a write.
_YES = (
    r"aamaa?m?|seri|seringa|saringa|"
    r"haan|han|haa|yes|yep|yeah|ok|okay|sahi|theek|thik|confirm|confirmed|ji|sure|correct|"
    r"ஆம்|ஆமாங்க|சரி|சரிங்க|ஓகே|हाँ|हां|जी|ठीक|सही|ओके"
)
_YES_FILLER = r"hai|है|please|pls|bhai|bhaiya|thanks|thank\s+you"
# Everyday ways to agree. Still an allowlist: one word outside it and the message is not a yes.
_YES_MORE = (
    r"(?:please\s+)?(?:book|send|deliver|do|confirm)\s+it|book|go\s+(?:ahead|for\s+it)|sounds\s+good|done|"
    r"perfect|great|bilkul|pakka|absolutely|definitely|of\s+course|exactly|all\s+good|"
    r"works\s+for\s+me|(?:that|this|it)(?:'s|\s+is)\s+(?:the\s+(?:one|right\s+one)|it)|"
    r"(?:that|it|this)\s+works\s+for\s+me|पक्का|"
    r"(?:that|this|it)(?:'s|\s+is)?\s+(?:right|fine|good|great|perfect|ok|okay|correct|works)|right|fine|"
    r"(?:that|this)(?:'s|\s+is)\s+my\s+address|(?:address|pata|पता|முகவரி)|"
    r"(?:book\s+)?kar\s+(?:do|dijiye|dein)|bhej\s+(?:do|dijiye)|chalega|"
    r"(?:बुक\s+)?कर\s+(?:दो|दीजिए)|भेज\s+(?:दो|दीजिए)|बिल्कुल|चलेगा|"
    r"ஆமா|ஆமாம்|சரியாக\s+உள்ளது|சரிதான்|அனுப்புங்கள்"
)
_YES_JOIN = r"and|then|to|so|aur|और|तो"  # only between yes words, never alone
_CONFIRM_YES_RE = re.compile(
    rf"^\s*(?:ha|{_YES}|{_YES_MORE})"
    rf"(?:[\s,.।!]+(?:{_YES}|{_YES_FILLER}|{_YES_MORE}|{_YES_JOIN}))*[\s,.।!]*$",
    re.IGNORECASE,
)

# The same for a no: "no more of these messages" is not an answer to the question asked.
_NO = r"vend?aa?m|illai|nahi|nahin|na|no|nope|galat|wrong|change|badlo|இல்லை|வேண்டாம்|नहीं"
_NO_FILLER = r"that's|that|is|it|not|correct|thanks|thank\s+you|sorry|sir|ji|जी"
_CONFIRM_NO_RE = re.compile(
    rf"^\s*(?:{_NO})(?:[\s,.।!]+(?:{_NO}|{_NO_FILLER}|{_YES_FILLER}))*[\s,.।!?:;]*$",
    re.IGNORECASE,
)

# Negated phrases are cut out before days and returns are read: "not tomorrow" is not tomorrow.
_SLOT_EN = r"(?:morning|mrng|afternoon|aftn|evening|evng)"
_DAY_EN = (
    rf"(?:day\s+after\s+{_TOMORROW}|{_DAY_AFTER}|{_TOMORROW}|{_TODAY}|{_SLOT_EN}|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day)"
)
_DAY_TANGLISH = rf"(?:{_TANGLISH_2}|{_TANGLISH_1}|{_TANGLISH_0}|{_TOMORROW}|{_TODAY})"
_SLOT_TANGLISH = rf"(?:{_TANGLISH_MORNING}|{_TANGLISH_AFTERNOON}|{_TANGLISH_EVENING}|{_SLOT_EN})"
_SLOT_HL = r"(?:subah|subha|dopahar|dopehar|shaam|sham|morning|afternoon|evening)"
_DAY_HL = (
    r"(?:aaj|kal|parso|parson|today|tomorrow|somwar|somvaar|mangalwar|budhwar|guruwar|"
    rf"shukrawar|shaniwar|{_SLOT_HL})"
)
_SLOT_HI = r"(?:सुबह|दोपहर|शाम)"
_DAY_HI = rf"(?:आज|कल|परसों|सोमवार|मंगलवार|बुधवार|गुरुवार|शुक्रवार|शनिवार|{_SLOT_HI})"
_SLOT_TA = r"(?:காலை|மதியம்|மத்தியானம்|மாலை|சாயங்காலம்|சாயந்[தி]*ரம்)"
_DAY_TA = (
    r"(?:நாளை(?:க்கு)?\s*மறுநாள்|நாளை(?:க்கு)?|இன்று|இன்ன[ைி]க்கு|திங்கள்|செவ்வாய்|புதன்|வியாழன்|வெள்ளி|சனி|"
    rf"{_SLOT_TA})"
)
_NEGATED_RE = re.compile(
    r"(?<!why )(?:\b(?:not|never)|n't)\s+(?:want\s+to\s+)?(?:cancel|return)\b"
    r"(?:\s+or\s+(?:cancel|return)\b)?(?:\s+(?:it|this|(?:the|my)\s+order|order)\b)?|"
    # Only a part of the day may follow: "not tomorrow day after tomorrow" refuses one day.
    r"(?<!why )\bnot\s+(?:(?:on|for|in\s+the|the)\s+)?"
    rf"{_DAY_EN}\b(?:\s+{_SLOT_EN}\b)?|"
    r"(?:\b(?:do|can|will|am|is)\s*not|n't|'m\s+not)\s+"
    r"(?:(?:be|come|deliver|do|make|receive|take|it|at|home|available|free|possible|on|for|in|the)"
    rf"\s+)*{_DAY_EN}\b(?:\s+{_SLOT_EN}\b)?|"
    rf"\b{_DAY_TANGLISH}(?:\s+{_SLOT_TANGLISH})?\s+(?:vend?aa?m|illai?|mudiyaa?(?:dhu|thu|du))\b|"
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


def _found[T](text: str, patterns: list[tuple[re.Pattern[str], T]]) -> list[T]:
    """Every value named, each read once: "day after tomorrow" is not also "tomorrow"."""
    values = []
    for pattern, value in patterns:
        text, count = pattern.subn(" ", text)
        if count:
            values.append(value)
    return values


def _days_and_slots(text: str) -> tuple[list[int | Weekday], list[Slot]]:
    def days(part: str) -> list[int | Weekday]:
        return [*_found(part, _DAY_PATTERNS), *_found(part, _WEEKDAY_PATTERNS)]

    named, slots = days(text), _found(text, _SLOT_PATTERNS)
    without_until = _UNTIL_RE.sub(" ", text)
    if len(named) > 1:
        named = days(without_until) or named
    if len(slots) > 1:
        slots = _found(without_until, _SLOT_PATTERNS) or slots
    if len(named) > 1:  # "I was out today, come tomorrow"
        named = [day for day in named if day != 0]
    if not slots and (clock := _clock_slot(without_until)):
        slots = [clock]
    return named, slots


def _extract_day_weekday_slot(
    text: str,
) -> tuple[
    Literal[0, 1, 2, 3] | None,
    Weekday | None,
    Slot | None,
]:
    """The day and slot asked for. Two different days, or two slots, are nobody's to guess."""
    days, slots = _days_and_slots(text)
    day = days[0] if len(days) == 1 else None
    slot = slots[0] if len(slots) == 1 else None
    return (None, day, slot) if isinstance(day, str) else (day, None, slot)


def _names_day_and_slot(text: str) -> bool:
    days, slots = _days_and_slots(_NEGATED_RE.sub(" ", text))
    return bool(days and slots)


def parse(text: str, lang: str = "en") -> ParseResult:
    """Pure fast-path parser returning a structured ParseResult across 4 languages."""
    _ = lang
    cleaned = (text or "").strip().replace("’", "'")
    cleaned = re.sub(r"\b(do|did|ca|wo)nt\b", r"\1n't", cleaned, flags=re.IGNORECASE)
    if not cleaned:
        return ParseResult(intent="unclear", confidence=0.0)

    # 1. STOP as the whole message, in any script
    if _STOP_WHOLE_RE.match(cleaned):
        return ParseResult(intent="opt_out", confidence=0.99)

    # 2. Explicit opt-out phrases first: an angry "don't message me" is still an opt-out
    # unless it only limits calls and the rest of the message books a day and a slot.
    rest = _CONTACT_WISH_RE.sub(" ", cleaned)
    if _names_day_and_slot(rest):
        cleaned = rest
    if _OPT_OUT_PHRASE_RE.search(cleaned):
        return ParseResult(intent="opt_out", confidence=0.95)

    # A whole-message yes comes before the address words: "yes, that is my address"
    if is_confirm_yes(cleaned):
        return ParseResult(intent="confirm_yes", confidence=0.9)

    if _WHO_RE.match(cleaned):
        return ParseResult(intent="who_question", confidence=0.95)
    if _NEEDS_PERSON_RE.search(cleaned) and not _names_day_and_slot(cleaned):
        return ParseResult(intent="needs_person", confidence=0.95)

    # 3. Abuse ("stop wasting my time" matches no opt-out phrase, so it stays abusive).
    # An angry customer who names a day and a slot still wants the parcel: read the request.
    if _ABUSIVE_RE.search(cleaned) and not _names_day_and_slot(cleaned):
        return ParseResult(intent="abusive", confidence=0.95)

    # 4. Discount / refund / free-delivery requests
    if _DISCOUNT_REFUND_RE.search(cleaned):
        return ParseResult(intent="discount_or_refund", confidence=0.95)

    if _COST_RE.search(cleaned) and not _names_day_and_slot(cleaned):
        return ParseResult(intent="cost_question", confidence=0.95)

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
    refused_text = " ".join(m[0] for m in _NEGATED_RE.finditer(cleaned))
    cleaned, negated = _NEGATED_RE.subn(" ", cleaned)

    # 7. RTO (check not_ordered before not_wanted)
    if _RTO_NOT_ORDERED_RE.search(cleaned):
        return ParseResult(intent="rto_not_ordered", confidence=0.95)
    if _RTO_NOT_WANTED_RE.search(cleaned):
        return ParseResult(intent="rto_not_wanted", confidence=0.92)

    # 8. Prepaid switch
    if _PREPAID_RE.search(cleaned):
        return ParseResult(intent="prepaid", confidence=0.94)
    if _NO_CASH_RE.search(cleaned):
        # "No cash then, I will have it tomorrow afternoon" asks for a slot, not for a link.
        clauses = re.split(r"[,.;!।\n]|\b(?:but|lekin|par)\b|लेकिन|ஆனால்", cleaned)
        later = " ".join(c for c in clauses if not _NO_CASH_RE.search(c))
        if not (_days_and_slots(later)[0] or read_calendar_date(later)):
            return ParseResult(intent="prepaid", confidence=0.94)
        cleaned = later

    # 9. Reattempt date / weekday / slot
    calendar = read_calendar_date(cleaned)
    day_offset, weekday, slot = _extract_day_weekday_slot(cleaned)
    if calendar:  # "Friday 25 December": the date is the exact one
        day_offset, weekday = None, None
    names_day = calendar is not None or day_offset is not None or weekday is not None
    if names_day and slot is not None:
        return ParseResult(
            intent="reattempt",
            day_offset=day_offset,
            weekday=weekday,
            slot=slot,
            calendar=calendar,
            confidence=0.96,
        )
    days, slots = _days_and_slots(cleaned)
    if names_day or days or slots:
        return ParseResult(
            intent="reattempt",
            day_offset=day_offset,
            weekday=weekday,
            slot=slot,
            calendar=calendar,
            refused_day=len(days) > 1
            or any(p.search(refused_text) for p, _ in _DAY_PATTERNS + _WEEKDAY_PATTERNS),
            confidence=0.65,
        )

    # 10. Confirm yes / no (short replies)
    if negated or is_confirm_no(cleaned):
        return ParseResult(intent="confirm_no", confidence=0.9)
    return ParseResult(intent="unclear", confidence=0.0)


def is_confirm_yes(text: str) -> bool:
    if not text or is_confirm_no(text):
        return False
    text = re.sub("[👍👌✅][\U0001f3fb-\U0001f3ff\ufe0f]*", " ok ", text)
    return bool(_CONFIRM_YES_RE.search(text.strip()))


def is_yes_naming_a_slot(text: str) -> bool:
    """ "Yes, tomorrow morning is fine": a yes once the day and slot words are taken out."""
    for pattern, _ in _DAY_PATTERNS + _WEEKDAY_PATTERNS + _SLOT_PATTERNS:
        text = pattern.sub(" ", text)
    text = _CLOCK_RE.sub(" ", text)
    text = re.sub(r"\b(?:is|in\s+the|at|ko|mein|me)\b", " ", text, flags=re.IGNORECASE)
    return bool(re.match(rf"\s*(?:{_YES})\b", text, re.IGNORECASE)) and is_confirm_yes(text)


# A longer yes: it must open with a plain yes and carry no doubt, question or other wish.
_OPENS_WITH_YES_RE = re.compile(
    r"^\W*(?:yes|yep|yeah|yup|aamaa?m?|haan|haa|ji\s+haan|हाँ|हां|जी\s+हाँ|जी\s+हां|ஆம்|ஆமா|ஆமாம்|ஆமாங்க)(?![\w\u0900-\u097f])",
    re.IGNORECASE,
)
_DOUBT_RE = re.compile(
    r"[?]|n't\b|\b(?:but|not|no|never|wait|cancel|later|change|instead|unless|only\s+if|if|who|why|"
    r"what|when(?!\s+(?:he|she|they|you|the)\b)|how|which|maybe|lekin|magar|par|nahi|nahin|vend?aa?m|illai?|aanaa?l?|appuram|mat|ruko|baad|badlo|agar|kya|kaun|kab)\b|"
    r"लेकिन|मगर|नहीं|मत|रुको|रुकिए|बाद|अगर|क्या|कौन|कब|शायद|"
    r"ஆனால்|வேண்டாம்|இல்லை|பிறகு|அப்புறம்|யார்|எப்போ|ஏன்",
    re.IGNORECASE,
)
# Words that only repeat the offer. "Yes, return it" agrees to a return and to nothing else.
_ECHO = {
    "reattempt": r"(?:please\s+)?(?:re-?schedule|deliver|come|aa\s+jao|bhej\s+dijiye)(?:\s+it)?|"
    r"i(?:'ll|\s+will)\s+be\s+(?:at\s+)?home|(?:main\s+)?ghar\s+(?:pe|par)\s+(?:rahunga|rahungi|hoon)|"
    r"(?:मैं\s+)?घर\s+(?:पर|पे)\s+रहू[ँं]ग[ाी]|(?:நான்\s+)?வீட்டில்\s+இருப்பேன்",
    "prepaid": r"(?:send|share|bhejo|bhej\s+do)(?:\s+me)?(?:\s+the)?(?:\s+payment)?\s+link|"
    r"(?:the\s+)?(?:payment\s+)?link\s+(?:bhejo|bhej\s+do|bhejiye)|"
    r"(?:i\s+will\s+|i'll\s+)?pay\s+(?:online|by\s+upi)|switch(?:\s+it)?|लिंक\s+भेज(?:ो|िए|\s+दो)",
    "rto": r"(?:please\s+)?(?:return|cancel|take)\s+(?:it|the\s+order)(?:\s+back)?|return|cancel|"
    r"wapas\s+(?:le\s+jao|bhej\s+do|kar\s+do)|वापस\s+(?:ले\s+जा(?:ओ|इए)|भेज\s+दो|कर\s+दो)|"
    r"திருப்பி\s+அனுப்புங்கள்",
    "address_update": r"(?:please\s+)?(?:update\s+(?:it|the\s+address)|"
    r"(?:deliver|send|bring)\s+(?:it\s+)?there)",
}


def opens_with_plain_yes(text: str) -> bool:
    """A yes the customer wrote, with no "but", "not" or question after it."""
    text = text.replace("’", "'")
    return bool(_OPENS_WITH_YES_RE.search(text)) and not _DOUBT_RE.search(text)


def yes_stands_alone(text: str) -> bool:
    """ "Yes. Also ask them to ring the bell": the first sentence is a complete yes."""
    first, *more = re.split(r"[.,;!।\n]", text.strip(), maxsplit=1)
    return bool(more) and opens_with_plain_yes(text) and is_confirm_yes(first)


def is_yes_repeating_offer(text: str, action_type: str) -> bool:
    """ "Yes, send the link" to an online payment offer: a yes once the offer's words are out."""
    echo = _ECHO.get(action_type)
    if not echo or not _OPENS_WITH_YES_RE.search(text):
        return False
    return is_confirm_yes(
        re.sub(rf"(?<!\w)(?:{echo})(?!\w)", " ", text.replace("’", "'"), flags=re.IGNORECASE)
    )


def is_confirm_no(text: str) -> bool:
    if not text:
        return False
    return bool(_CONFIRM_NO_RE.search(text.strip()))
