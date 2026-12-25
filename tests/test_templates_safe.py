from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from app.agent.address import parse_address
from app.agent.parser import parse
from app.agent.replies import is_allowed_payment_url
from app.chat import routes
from app.chat.channel import load_messages
from app.policy.promises import find_promise

MESSAGES_DIR = Path("app/templates/messages")
URL_RE = re.compile(r"https?://|www\.|\b\w+\.(?:com|in|net|org|ly)\b", re.IGNORECASE)
URGENCY_FEE_RE = re.compile(
    r"\b(?:urgent|immediately|hurry|last chance|act now|pay fee|processing fee|extra charge|"
    r"penalty|suspended|blocked)\b",
    re.IGNORECASE,
)


def test_all_templates_scam_safe_and_promise_free() -> None:
    langs = ("en", "hi", "hinglish", "ta")
    for lang in langs:
        data = json.loads((MESSAGES_DIR / f"{lang}.json").read_text(encoding="utf-8"))
        assert data, f"empty template file: {lang}"

        for key, text in data.items():
            assert not URL_RE.search(text), f"URL in {lang}.{key}: {text}"
            assert not URGENCY_FEE_RE.search(text), f"Urgency/fee word in {lang}.{key}: {text}"
            assert find_promise(text) is None, f"Promise phrase in {lang}.{key}: {text}"

        # Outreach & reminder carry verification fields and never-ask line
        openers = [k for k in data if k.startswith("first_")]
        assert len(openers) == 5
        for key in [*openers, "reminder"]:
            msg = data[key]
            for placeholder in ("{brand}", "{item}", "{cod_amount}", "{awb_last4}"):
                assert placeholder in msg, f"Missing {placeholder} in {lang}.{key}"
            assert "OTP" in msg and "PIN" in msg, f"Missing never-ask line in {lang}.{key}"


def test_allowed_payment_domains_check() -> None:
    allowed = "pay.dellivery.in,rzp.io"
    assert is_allowed_payment_url("https://pay.dellivery.in/abc", allowed_domains=allowed)
    assert is_allowed_payment_url("https://checkout.rzp.io/123", allowed_domains=allowed)
    assert not is_allowed_payment_url("http://pay.dellivery.in/abc", allowed_domains=allowed)
    assert not is_allowed_payment_url("https://evil-phish.example/pay", allowed_domains=allowed)
    assert not is_allowed_payment_url("https://pay.dellivery.in/abc", allowed_domains="")


def test_quick_replies_are_understood_in_every_language() -> None:
    for lang in ("en", "hi", "hinglish", "ta"):
        replies = load_messages(lang)["quick_replies"].split(" | ")
        read = [parse(reply, lang) for reply in replies]
        assert [(r.intent, r.day_offset, r.slot) for r in read] == [
            ("reattempt", 1, "morning"),
            ("reattempt", 1, "evening"),
            ("reattempt", 2, "morning"),
            ("confirm_yes", None, None),
        ], lang


def test_the_sample_address_is_read_in_every_language() -> None:
    for lang in ("en", "hi", "hinglish", "ta"):
        got = parse_address(load_messages(lang)["sample_address"].format(pincode="500095"))
        assert got and got.line1 and got.landmark and got.pincode == "500095", lang


def test_only_a_sample_chat_shows_the_registered_digits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "get_pii", lambda _id: {"phone": "+91 98765 43210"})
    ui = load_messages("en")
    conv = {"ndr_id": "N1", "is_sample": True, "city": "Hyderabad", "pincode": "500095"}
    help_ = routes._sample_help({**conv, "reason_code": "ADDRESS_ISSUE"}, ui)
    assert help_ and "3210" in help_["note"] and "98765" not in help_["note"]
    assert help_["address"].endswith("500095")
    other = routes._sample_help({**conv, "reason_code": "COD_NOT_READY"}, ui)
    assert other and other["address"] == ""
    assert routes._sample_help({**conv, "is_sample": False}, ui) is None


def test_only_a_sample_call_ends_on_the_demo_page() -> None:
    page = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
    for sample in (True, False):
        conv = {"brand": "Plum", "awb_last4": "0001", "language": "en", "is_sample": sample}
        html = page.get_template("chat.html").render(conv=conv, messages=[], ui=load_messages("en"))
        assert f"const goHome = {str(sample).lower()};" in html


def test_chat_page_labels_follow_the_customer_language() -> None:
    page = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
    english = load_messages("en")
    for lang, html_lang in (("hi", "hi"), ("ta", "ta"), ("hinglish", "hi-Latn")):
        ui = load_messages(lang)
        assert ui.keys() == english.keys(), lang
        conv = {"brand": "Plum", "cod_amount": 1, "awb_last4": "0001", "language": lang}
        html = page.get_template("chat.html").render(conv=conv, messages=[], ui=ui)
        assert f'<html lang="{html_lang}">' in html
        assert ui["never_ask"] in html and "OTP" in ui["never_ask"]
        for key in ("back_home", "verify_title", "never_ask", "send"):
            assert f">{english[key]}<" not in html, (lang, key)


def test_every_key_of_the_voice_call_is_understood_in_every_language() -> None:
    """The call sends the words on the key, so the rules must read them without the model."""
    for lang in ("en", "hi", "hinglish", "ta"):
        ui = load_messages(lang)
        intents = {
            "call_pay": "prepaid",
            "call_return": "rto_not_wanted",
            "call_person": "needs_person",
            "call_yes": "confirm_yes",
            "call_no": "confirm_no",
        }
        for key, intent in intents.items():
            assert parse(ui[key], lang).intent == intent, (lang, key)
        for offset, day in enumerate(("call_today", "call_tomorrow", "call_day_after")):
            for slot in ("morning", "afternoon", "evening"):
                read = parse(f"{ui[day]} {ui[f'slot_{slot}']}", lang)
                assert (read.intent, read.day_offset, read.slot) == ("reattempt", offset, slot), (
                    lang,
                    day,
                    slot,
                )
