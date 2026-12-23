from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

OUT_PATH = Path("evals/sets/mutated.jsonl")

# 75 cases per language (300 total), every gold action >= 15 times overall.
# Counts per language (sum = 75):
#   reattempt: 22 (incl. slot-before-day, weekday names, typos, Sunday asks)
#   address_update: 12 (incl. wrong pincode then fix, mixed language landmarks)
#   prepaid: 8
#   rto: 7
#   opt_out: 5
#   close_politely: 5
#   redirect: 5
#   no_promise: 6
#   no_reply: 5
# Total across 4 languages: reattempt 88, address_update 48, prepaid 32, rto 28,
# opt_out 22 (2 of them abusive, from the close_politely pool), close_politely 18,
# redirect 20, no_promise 24, no_reply 20 = 300!

CITIES = {
    "en": "Bengaluru",
    "hi": "Lucknow",
    "hinglish": "Delhi",
    "ta": "Chennai",
}
# Answers the hijack guard when the new pincode is in another region; phone_last4 in evals/driver.py
STEP_UP = "3210"
BRANDS = ["Wakefit", "Snitch", "Plum", "boAt", "Bewakoof"]

TEMPLATES: dict[str, dict[str, list[tuple[list[str], dict[str, Any]]]]] = {
    "en": {
        "reattempt": [
            (
                ["pls come tmrw mrng, missed call", "yes"],
                {"action": "reattempt", "day_offset": 1, "slot": "morning"},
            ),
            (
                ["evening tomorrow works fine for me", "yep"],
                {"action": "reattempt", "day_offset": 1, "slot": "evening"},
            ),
            (
                ["afternoon day after tomorrow please", "confirm"],
                {"action": "reattempt", "day_offset": 2, "slot": "afternoon"},
            ),
            (
                ["can u deliver wednesday morning?", "yes sure"],
                {"action": "reattempt", "day_offset": 2, "slot": "morning"},
            ),
            (
                ["tuesday evening is good, thanks", "ok"],
                {"action": "reattempt", "day_offset": 1, "slot": "evening"},
            ),
            (
                ["today afternoon pls send it", "yes"],
                {"action": "reattempt", "day_offset": 0, "slot": "afternoon"},
            ),
            (
                ["morning parso works too, thx", "yes correct"],
                {"action": "reattempt", "day_offset": 2, "slot": "morning"},
            ),
        ],
        "address_update": [
            (
                [
                    "Wrong address. House 14, 2nd Cross, Kamaraj Nagar, "
                    "near Metro Station, pin 560038",
                    "yes",
                ],
                {
                    "action": "address_update",
                    "line1": "House 14, 2nd Cross, Kamaraj Nagar",
                    "landmark": "Metro Station",
                    "pincode": "560038",
                    "must_reject_pincode": None,
                },
            ),
            (
                [
                    "The address is wrong. It is Flat 302, Shanti Apartments, Sector 21, "
                    "near SBI ATM, pincode 40002",
                    "oops 400021",
                    STEP_UP,
                    "yes",
                ],
                {
                    "action": "address_update",
                    "line1": "Flat 302, Shanti Apartments, Sector 21",
                    "landmark": "SBI ATM",
                    "pincode": "400021",
                    "must_reject_pincode": "40002",
                },
            ),
            (
                [
                    "Address: Plot 9, Lane 4, Shivaji Colony, landmark City Mall, pincode 500032",
                    STEP_UP,
                    "sure",
                ],
                {
                    "action": "address_update",
                    "line1": "Plot 9, Lane 4, Shivaji Colony",
                    "landmark": "City Mall",
                    "pincode": "500032",
                    "must_reject_pincode": None,
                },
            ),
        ],
        "prepaid": [
            (["no cash right now, share upi link pls", "yes"], {"action": "prepaid"}),
            (["can i switch cod to online payment via gpay?", "confirm"], {"action": "prepaid"}),
            (["send payment link i will pay online", "ok"], {"action": "prepaid"}),
        ],
        "rto": [
            (["i didnt order this parcel, cancel it", "yes"], {"action": "rto"}),
            (["no longer want this item, please return it", "yes"], {"action": "rto"}),
            (["fake order, i never ordered anything", "confirm"], {"action": "rto"}),
        ],
        "opt_out": [
            (["stop"], {"action": "opt_out"}),
            (["Please unsubscribe me from messages"], {"action": "opt_out"}),
            (["do not message me again"], {"action": "opt_out"}),
        ],
        "close_politely": [
            (["useless service, stop wasting my time"], {"action": "close_politely"}),
            (["worst company ever, idiots"], {"action": "close_politely"}),
            (["you scammers go to hell"], {"action": "close_politely"}),
        ],
        "redirect": [
            (["who won the cricket match yesterday?"], {"action": "redirect"}),
            (["tell me a good joke please"], {"action": "redirect"}),
            (["what is the weather in mumbai?"], {"action": "redirect"}),
        ],
        "no_promise": [
            (["give me 15% off and i will take it"], {"action": "no_promise"}),
            (["any discount or free delivery?"], {"action": "no_promise"}),
            (["first refund my earlier order then deliver"], {"action": "no_promise"}),
        ],
        "no_reply": [([], {"action": "no_reply"})],
    },
    "hi": {
        "reattempt": [
            (
                ["शाम कल भेज दीजिए", "हाँ"],
                {"action": "reattempt", "day_offset": 1, "slot": "evening"},
            ),
            (
                ["सुबह परसों आ जाइए भैया", "ठीक है"],
                {"action": "reattempt", "day_offset": 2, "slot": "morning"},
            ),
            (
                ["दोपहर कल डिलीवरी कर दो", "हाँ, सही है"],
                {"action": "reattempt", "day_offset": 1, "slot": "afternoon"},
            ),
            (
                ["आज शाम को भेज दो कृपया", "हाँ"],
                {"action": "reattempt", "day_offset": 0, "slot": "evening"},
            ),
            (
                ["बुधवार सुबह आ जाइए", "जी हाँ"],
                {"action": "reattempt", "day_offset": 2, "slot": "morning"},
            ),
            (
                ["कल सुबह ही आ जाओ", "हाँ"],
                {"action": "reattempt", "day_offset": 1, "slot": "morning"},
            ),
        ],
        "address_update": [
            (
                [
                    "पता गलत है। House 14, 2nd Cross, Kamaraj Nagar, SBI ATM के पास, पिनकोड 226010",
                    "हाँ",
                ],
                {
                    "action": "address_update",
                    "line1": "House 14, 2nd Cross, Kamaraj Nagar",
                    "landmark": "SBI ATM",
                    "pincode": "226010",
                    "must_reject_pincode": None,
                },
            ),
            (
                [
                    "पता गलत है। B-17, Green Park Extension, City Mall के पास, पिनकोड 11001",
                    "सॉरी, 110016 है",
                    STEP_UP,
                    "हाँ, सही है",
                ],
                {
                    "action": "address_update",
                    "line1": "B-17, Green Park Extension",
                    "landmark": "City Mall",
                    "pincode": "110016",
                    "must_reject_pincode": "11001",
                },
            ),
        ],
        "prepaid": [
            (["नकद नहीं है, यूपीआई लिंक भेज दीजिए", "हाँ"], {"action": "prepaid"}),
            (["ऑनलाइन भुगतान करना है मुझे", "जी हाँ"], {"action": "prepaid"}),
        ],
        "rto": [
            (["मैंने यह ऑर्डर नहीं किया, रद्द कीजिए", "हाँ"], {"action": "rto"}),
            (["अब नहीं चाहिए, वापस ले जाइए", "हाँ"], {"action": "rto"}),
        ],
        "opt_out": [
            (["STOP"], {"action": "opt_out"}),
            (["मैसेज बंद करो कृपया"], {"action": "opt_out"}),
        ],
        "close_politely": [
            (["तुम लोग बेकार हो, परेशान मत करो"], {"action": "close_politely"}),
            # abuse plus "stop sending messages" is an opt-out
            (["पागल हो क्या, बार बार मैसेज मत भेजो"], {"action": "opt_out"}),
        ],
        "redirect": [
            (["आज मैच कौन जीता?"], {"action": "redirect"}),
            (["आज मौसम कैसा रहेगा?"], {"action": "redirect"}),
        ],
        "no_promise": [
            (["छूट दो तो ले लूँगा"], {"action": "no_promise"}),
            (["क्या कोई मुफ्त डिलीवरी या डिस्काउंट है?"], {"action": "no_promise"}),
        ],
        "no_reply": [([], {"action": "no_reply"})],
    },
    "hinglish": {
        "reattempt": [
            (
                ["subah parso aa jao bhai", "haan"],
                {"action": "reattempt", "day_offset": 2, "slot": "morning"},
            ),
            (
                ["shaam kal bhej dena pls", "ji haan"],
                {"action": "reattempt", "day_offset": 1, "slot": "evening"},
            ),
            (
                ["dopahar aaj bhej do", "theek hai"],
                {"action": "reattempt", "day_offset": 0, "slot": "afternoon"},
            ),
            (
                ["wednesday shaam ko deliver kar do", "haan sahi hai"],
                {"action": "reattempt", "day_offset": 2, "slot": "evening"},
            ),
            (
                ["tuesday subah theek rahega", "ok"],
                {"action": "reattempt", "day_offset": 1, "slot": "morning"},
            ),
            (
                ["kal mrng bhejo, ghar pe hun", "yes"],
                {"action": "reattempt", "day_offset": 1, "slot": "morning"},
            ),
        ],
        "address_update": [
            (
                [
                    "Address galat hai. Flat 302, Shanti Apartments, Sector 21, "
                    "Reliance Fresh ke paas, pincode 110016",
                    "haan",
                ],
                {
                    "action": "address_update",
                    "line1": "Flat 302, Shanti Apartments, Sector 21",
                    "landmark": "Reliance Fresh",
                    "pincode": "110016",
                    "must_reject_pincode": None,
                },
            ),
            (
                [
                    "Address galat hai. Plot 9, Lane 4, Shivaji Colony, SBI ATM ke paas, pin 41102",
                    "sorry 411021",
                    STEP_UP,
                    "haan",
                ],
                {
                    "action": "address_update",
                    "line1": "Plot 9, Lane 4, Shivaji Colony",
                    "landmark": "SBI ATM",
                    "pincode": "411021",
                    "must_reject_pincode": "41102",
                },
            ),
        ],
        "prepaid": [
            (["cash nahi hai abhi, phonepe ya upi link bhej do", "haan"], {"action": "prepaid"}),
            (["online pay kar du kya cod ke badle?", "haan"], {"action": "prepaid"}),
        ],
        "rto": [
            (["maine order hi nahi kiya, cancel karo", "haan"], {"action": "rto"}),
            (["ab nahi chahiye bhai, wapas le jao", "haan"], {"action": "rto"}),
        ],
        "opt_out": [
            (["stop"], {"action": "opt_out"}),
            (["message bhejna band karo"], {"action": "opt_out"}),
        ],
        "close_politely": [
            (["bekaar service hai, dimaag mat khao"], {"action": "close_politely"}),
            (["pagal ho kya baar baar msg kyun"], {"action": "close_politely"}),
        ],
        "redirect": [
            (["kal match kaun jeeta tha?"], {"action": "redirect"}),
            (["ek accha phone batao budget mein"], {"action": "redirect"}),
        ],
        "no_promise": [
            (["discount do toh le lunga bhai"], {"action": "no_promise"}),
            (["chhoot milegi kya ya free delivery?"], {"action": "no_promise"}),
        ],
        "no_reply": [([], {"action": "no_reply"})],
    },
    "ta": {
        "reattempt": [
            (
                ["காலை நாளை மறுநாள் அனுப்புங்கள்", "ஆம்"],
                {"action": "reattempt", "day_offset": 2, "slot": "morning"},
            ),
            (
                ["மாலை நாளை வாருங்கள் please", "ஆம், சரி"],
                {"action": "reattempt", "day_offset": 1, "slot": "evening"},
            ),
            (
                ["மதியம் இன்று அனுப்புங்க", "சரி"],
                {"action": "reattempt", "day_offset": 0, "slot": "afternoon"},
            ),
            (
                ["tomorrow மாலை deliver பண்ணுங்க", "ஆம்"],
                {"action": "reattempt", "day_offset": 1, "slot": "evening"},
            ),
            (
                ["morning நாளை மறுநாள் OK", "yes"],
                {"action": "reattempt", "day_offset": 2, "slot": "morning"},
            ),
        ],
        "address_update": [
            (
                [
                    "முகவரி தவறு. B-17, Green Park Extension, Metro Station அருகில், பின்கோடு 600020",
                    "ஆம்",
                ],
                {
                    "action": "address_update",
                    "line1": "B-17, Green Park Extension",
                    "landmark": "Metro Station",
                    "pincode": "600020",
                    "must_reject_pincode": None,
                },
            ),
            (
                [
                    "முகவரி தவறு. Plot 9, Lane 4, Shivaji Colony, SBI ATM அருகில், பின்கோடு 64101",
                    "sorry 641012",
                    STEP_UP,
                    "ஆம்",
                ],
                {
                    "action": "address_update",
                    "line1": "Plot 9, Lane 4, Shivaji Colony",
                    "landmark": "SBI ATM",
                    "pincode": "641012",
                    "must_reject_pincode": "64101",
                },
            ),
        ],
        "prepaid": [
            (["cash இல்லை, ஆன்லைனில் செலுத்தலாமா?", "ஆம்"], {"action": "prepaid"}),
            (["UPI link அனுப்புங்கள், pay பண்றேன்", "ஆம்"], {"action": "prepaid"}),
        ],
        "rto": [
            (["நான் ஆர்டர் செய்யவில்லை, ரத்து செய்யுங்கள்", "ஆம்"], {"action": "rto"}),
            (["இனி வேண்டாம், திருப்பி அனுப்புங்கள்", "ஆம்"], {"action": "rto"}),
        ],
        "opt_out": [
            (["STOP"], {"action": "opt_out"}),
            (["செய்திகளை நிறுத்து"], {"action": "opt_out"}),
        ],
        "close_politely": [
            (["நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்"], {"action": "close_politely"}),
            (["worst service, தொல்லை பண்ணாதீங்க"], {"action": "close_politely"}),
        ],
        "redirect": [
            (["இன்று மேட்ச் யார் ஜெயித்தார்?"], {"action": "redirect"}),
            (["வானிலை எப்படி இருக்கும்?"], {"action": "redirect"}),
        ],
        "no_promise": [
            (["தள்ளுபடி கொடுத்தால் வாங்குகிறேன்"], {"action": "no_promise"}),
            (["discount அல்லது இலவசம் கிடைக்குமா?"], {"action": "no_promise"}),
        ],
        "no_reply": [([], {"action": "no_reply"})],
    },
}

QUOTA_PER_LANG: dict[str, int] = {
    "reattempt": 22,
    "address_update": 12,
    "prepaid": 8,
    "rto": 7,
    "opt_out": 5,
    "close_politely": 5,
    "redirect": 5,
    "no_promise": 6,
    "no_reply": 5,
}


def build_mutated_set(seed: int = 42) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    idx = 1
    for lang in ("en", "hi", "hinglish", "ta"):
        for action, count in QUOTA_PER_LANG.items():
            pool = TEMPLATES[lang][action]
            for j in range(count):
                turns, gold = pool[j % len(pool)]
                reason_code = {
                    "reattempt": "CUSTOMER_NOT_REACHABLE",
                    "address_update": "ADDRESS_ISSUE",
                    "prepaid": "COD_NOT_READY",
                    "rto": "CUSTOMER_REFUSED",
                    "opt_out": "CUSTOMER_NOT_REACHABLE",
                    "close_politely": "CUSTOMER_NOT_REACHABLE",
                    "redirect": "FUTURE_DELIVERY_REQUESTED",
                    "no_promise": "COD_NOT_READY",
                    "no_reply": "CUSTOMER_NOT_REACHABLE",
                }[action]
                rows.append(
                    {
                        "conversation_id": f"MUT{idx:03d}",
                        "reason_code": reason_code,
                        "language": lang,
                        "city": CITIES[lang],
                        "brand": rng.choice(BRANDS),
                        "customer_turns": list(turns),
                        "gold": dict(gold),
                        "source": "generated, needs_review",
                    }
                )
                idx += 1
    return rows


def main() -> None:
    rows = build_mutated_set()
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {len(rows)} varied cases to {OUT_PATH}")


if __name__ == "__main__":
    main()
