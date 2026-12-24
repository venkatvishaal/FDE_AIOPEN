from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.agent.address import parse_address
from app.llm.firewall import mask_text

GOLD_PATH = Path("evals/sets/gold.jsonl")


def test_all_55_gold_address_cases_exact() -> None:
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line]
    addr_rows = [r for r in rows if r["gold"]["action"] == "address_update"]
    assert len(addr_rows) == 55

    mismatches: list[str] = []
    for row in addr_rows:
        gold = row["gold"]
        turns = row["customer_turns"]
        parsed = parse_address(turns[0])
        if parsed is None:
            mismatches.append(f"{row['conversation_id']}: parsed None on turn0")
            continue

        line1 = parsed.line1
        landmark = parsed.landmark
        pincode = parsed.pincode

        if gold.get("must_reject_pincode"):
            if pincode != str(gold["must_reject_pincode"]):
                mismatches.append(
                    f"{row['conversation_id']}: bad_pin {pincode} != {gold['must_reject_pincode']}"
                )
            corr = parse_address(turns[1])
            assert corr is not None and corr.is_pincode_only, row["conversation_id"]
            pincode = corr.pincode

        if line1 != gold["line1"] or landmark != gold["landmark"] or pincode != gold["pincode"]:
            mismatches.append(
                f"{row['conversation_id']}: got=({line1!r}, {landmark!r}, {pincode!r}) "
                f"exp=({gold['line1']!r}, {gold['landmark']!r}, {gold['pincode']!r})"
            )

    assert not mismatches, "Address mismatches:\n" + "\n".join(mismatches)


@pytest.mark.parametrize(
    "opening",
    [
        "Address wrong. ",
        "address is wrong, ",
        "The address is wrong. It is ",
        "Wrong address, new address: ",
        "My address is ",
        "my new address is ",
        "Address galat hai, ",
        "galat address hai. naya pata: ",
        "पता गलत है, ",
        "முகவரி தவறு, ",
    ],
)
def test_opening_phrase_never_reaches_the_courier(opening: str) -> None:
    parsed = parse_address(opening + "Flat 9, MG Road, near SBI ATM, pincode 226083")
    assert parsed is not None
    assert (parsed.line1, parsed.landmark, parsed.pincode) == (
        "Flat 9, MG Road",
        "SBI ATM",
        "226083",
    )


@pytest.mark.parametrize("text", ["the address is correct, come tomorrow", "Address galat hai"])
def test_opening_phrase_alone_is_not_an_address(text: str) -> None:
    assert parse_address(text) is None


@pytest.mark.parametrize(
    ("text", "line1"),
    [
        (
            "Nobody lives there any more! My new home is C-12, Palm Grove, 3rd Cross, "
            "near Lotus School, pincode 560041",
            "C-12, Palm Grove, 3rd Cross",
        ),
        (
            "Sorry, I moved out. Please deliver it to my updated address: No. 5, 2nd Main, "
            "near Lotus School, pincode 560041",
            "No. 5, 2nd Main",
        ),
        (  # "lane" before the phrase may be address text, so every word is kept
            "The rider called from another lane? The right one is Flat 8, Dr. Rao Street, "
            "near Lotus School, pincode 560041",
            "The rider called from another lane? The right one is Flat 8, Dr. Rao Street",
        ),
        (
            "The rider got lost. Address is wrong, correct location: Flat 8, Dr. Rao Street, "
            "near Lotus School, pincode 560041",
            "Flat 8, Dr. Rao Street",
        ),
        (
            "हमने मकान बदल लिया है। हमारा नया पता यह है: फ्लैट 21, शांति कुंज, "
            "Lotus School के पास, पिनकोड 226010",
            "फ्लैट 21, शांति कुंज",
        ),
        ("सही पता: फ्लैट 21, शांति कुंज, Lotus School के पास, पिनकोड 226010", "फ्लैट 21, शांति कुंज"),
        (
            "Rider kahin aur chala gaya tha. Mera sahi address yeh hai - Flat 21, Shanti Kunj, "
            "Lotus School ke paas, pincode 110024",
            "Flat 21, Shanti Kunj",
        ),
        (
            "டெலிவரி வேறு இடத்துக்கு போயிடுச்சு. எங்கள் சரியான முகவரி: கதவு எண் 21, பாரதி சாலை, "
            "Lotus School அருகில், பின்கோடு 600040",
            "கதவு எண் 21, பாரதி சாலை",
        ),
    ],
)
def test_sentence_before_the_address_is_dropped(text: str, line1: str) -> None:
    parsed = parse_address(text)
    assert parsed is not None
    assert (parsed.line1, parsed.landmark) == (line1, "Lotus School")


@pytest.mark.parametrize(
    "lead_in",
    [
        "The guard refused it. Kindly use the new address: ",
        "Nobody is there. Please send it to this address: ",
        "I moved, my new address is ",
        "We have shifted 3 months ago, new address: ",
        "We moved 2 weeks ago. New address: ",
        "Woh purana ghar tha. Ab naya pata hai: ",
        "Hum 2 mahine pehle nikal gaye. Is pate par bhejo: ",
        "वह पुराना घर था। अब नया पता ",
        "हम 2 साल पहले चले गए। इस पते पर भेजिए: ",
        "வழி தவறிட்டார். சரியான முகவரி இது: ",
        "அது பழைய வீடு. இப்போ புது அட்ரஸ்: ",
        "2 வாரம் முன்பு மாறினோம். இந்த முகவரிக்கு அனுப்புங்க: ",
    ],
)
def test_more_lead_ins_are_dropped_but_still_masked(lead_in: str) -> None:
    text = lead_in + "C-12, Palm Grove, 3rd Cross, near Lotus School, pincode 560041"
    parsed = parse_address(text)
    assert parsed is not None
    assert (parsed.line1, parsed.landmark) == ("C-12, Palm Grove, 3rd Cross", "Lotus School")
    assert mask_text(text).masked_text == "<ADDR_1>"


@pytest.mark.parametrize(
    "line1",
    [
        "12, Dr. Rao Street",
        "St. Mary's Road, House 4",
        "No. 5, 2nd Main",
        "Door No: 7, Block: C, Gandhi Nagar",
        "Shanti Apts. Flat 302, M.G. Road",
        "New Place - 12, Temple Street",
        "Rose Villa, New Home Colony, 4th Cross",
        # Address text before the phrase: keep it all rather than guess.
        "Flat 5, Rose Villa. New address is 2nd floor",
        "Rose Villa, Gandhipuram. My new address is 2nd floor",
        "Rose Villa is my new address: 2nd floor",
        "Rose Villa. Kindly use the new address: 2nd floor",
        "Rosewood 5, 2 weeks ago. New address: 2nd floor",
        "I moved to Rosewood, my new address is 2nd floor",
        "I Block, my new address is 2nd floor",
        "Rosewood. Come to 2nd floor",
        # Without a colon, "this address" may be the one just given.
        "Rosewood. Send it to this address, 2nd floor",
        "Rosewood. Is pate par bhejo, 2nd floor",
        "Rosewood. Is pate par bhejo Palm Grove: 2nd floor",
        "Rose Villa. Ab naya pata hai: 2nd floor",
        "शांति कुंज। इस पते पर भेजिए, फ्लैट 2",
        "शांति नगर। अब नया पता फ्लैट 2",
        "ரோஸ்வுட். இந்த முகவரிக்கு அனுப்புங்க, 2வது மாடி",
        "காந்தி தெரு. இப்போ புது அட்ரஸ்: 2வது மாடி",
        "காந்தி தெரு. சரியான முகவரி இது: 2வது மாடி",
        "मकान 5, डॉ. राव मार्ग",
        "எண். 5, டாக்டர். ராவ் தெரு",
    ],
)
def test_real_address_text_is_never_cut(line1: str) -> None:
    parsed = parse_address(line1 + ", near Lotus School, pincode 560041")
    assert parsed is not None
    assert (parsed.line1, parsed.landmark, parsed.pincode) == (line1, "Lotus School", "560041")


def test_words_dropped_from_line1_are_still_masked_for_the_model() -> None:
    masked = mask_text(
        "We left Rosewood. New place is C-12, Palm Grove, near Lotus School, pincode 560041"
    ).masked_text
    assert masked == "<ADDR_1>"


def test_short_address_without_street_words_is_not_a_pincode_reply() -> None:
    text = "No. 5, 2nd Main, pincode 560041"
    parsed = parse_address(text)
    assert parsed is not None
    assert (parsed.line1, parsed.is_pincode_only) == ("No. 5, 2nd Main", False)
    assert mask_text(text).masked_text == "<ADDR_1>"


@pytest.mark.parametrize("text", ["Sorry, 411021 hai", "sorry, pin 411021", "pincode 411021"])
def test_pincode_reply_is_still_pincode_only(text: str) -> None:
    parsed = parse_address(text)
    assert parsed is not None and parsed.is_pincode_only and parsed.pincode == "411021"


@pytest.mark.parametrize(
    ("text", "line1", "landmark"),
    [
        (
            "address galat hai, House 45, MG Road, Shiv Mandir ke paas, 400034 aur kal shaam aana",
            "House 45, MG Road",
            "Shiv Mandir",
        ),
        (
            "Wrong address, Flat 5, Lake Road, near City Mall, 400034 and come tomorrow at 5 pm",
            "Flat 5, Lake Road",
            "City Mall",
        ),
        (
            "पता गलत है, मकान 45, एमजी रोड, शिव मंदिर के पास, 400034 और कल शाम को भेजना",
            "मकान 45, एमजी रोड",
            "शिव मंदिर",
        ),
        (
            "முகவரி தவறு, வீடு 45, காந்தி தெரு, SBI ATM அருகில், 400034 நாளை மாலை வாங்க",
            "வீடு 45, காந்தி தெரு",
            "SBI ATM",
        ),
    ],
)
def test_words_after_the_pincode_are_not_address_text(text: str, line1: str, landmark: str) -> None:
    parsed = parse_address(text)
    assert parsed is not None
    assert (parsed.line1, parsed.landmark, parsed.pincode) == (line1, landmark, "400034")


def test_address_text_after_the_pincode_is_not_cut_off() -> None:
    parsed = parse_address("House 45, 400034 MG Road")
    assert parsed is not None and parsed.line1 == "House 45, 400034 MG Road"
