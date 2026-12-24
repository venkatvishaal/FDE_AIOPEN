"""Receipts of chats played through the real agent, so they are read from its real wording."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from app.agent.replies import confirmed_text, first_message, render_safe
from app.agent.state import AgentState, handle_timeout_tick, handle_turn
from app.clock import IST
from app.desk.receipt import BY_DESK, NOT_FOUND, STOP_NEEDS_NO_YES, Receipt, build_receipt

THURSDAY = datetime(2026, 12, 24, 10, 0, tzinfo=IST)
FACTS = {"brand": "Plum", "item": "Kurta", "awb_last4": "1001"}


class Chat:
    """The live chat's order of events: customer message, intent, reply, TMS confirmation."""

    def __init__(self, language: str = "en", reason: str = "CUSTOMER_NOT_REACHABLE") -> None:
        self.now = THURSDAY
        self.agent = AgentState(
            language=language,
            reason_code=reason,
            brand="Plum",
            item_name="Kurta",
            cod_amount=749,
            awb_last4="1001",
            phone_last4="3210",
            city="Pune",
        )
        self.conv: dict[str, Any] = {
            "messages": [],
            "intents": [],
            "attempted_at": THURSDAY - timedelta(hours=1),
        }
        self._add("bot", first_message(language, reason, cod_amount=749, **FACTS))

    def _add(self, author: str, text: str) -> None:
        self.now += timedelta(seconds=1)
        self.conv["messages"].append({"author": author, "text": text, "created_at": self.now})

    def book(self, action: dict[str, Any], created_by: str | None = None) -> None:
        self.now += timedelta(seconds=1)
        for old in self.conv["intents"]:
            if old["status"] == "confirmed" and old["action"]["type"] == action["type"]:
                old["status"] = "superseded"
        self.conv["intents"].append(
            {
                "intent_id": f"{len(self.conv['intents']) + 1:08d}-key",
                "action": action,
                "status": "confirmed",
                "attempts": 1,
                "last_error": None,
                "created_at": self.now,
                "sent_at": self.now + timedelta(seconds=2),
                "confirmed_at": self.now + timedelta(seconds=2),
                "created_by": created_by,
            }
        )

    def say(self, *texts: str) -> None:
        for text in texts:
            self.now += timedelta(minutes=1)
            self._add("customer", text)
            before = len(self.conv["intents"])
            replies = handle_turn(self.agent, text, self.now, enqueue_fn=self.book)
            for reply in replies:
                self._add("bot", reply)
            if len(self.conv["intents"]) > before:
                self.agent.in_flight = False
                self.agent.past = self.conv["intents"]
                done = confirmed_text(
                    self.agent.language,
                    self.conv["intents"][-1]["action"],
                    slot_booked=any(
                        i["action"]["type"] == "reattempt" for i in self.conv["intents"]
                    ),
                    slot_offer=self.agent.slot_offer,
                    **FACTS,
                )
                if done:
                    self._add("bot", done)

    def receipt(self, n: int = -1) -> Receipt:
        return build_receipt(self.conv, self.conv["intents"][n])


def test_a_normal_booking() -> None:
    chat = Chat()
    chat.say("day after tomorrow morning", "yes")
    r = chat.receipt()
    assert r.asked == ["day after tomorrow morning"]
    assert r.read_as == "24 Dec + 2 days = Sat 26 Dec, morning"
    assert "on Sat 26 Dec (morning). Please reply YES" in r.read_back
    assert r.confirmed_by == "yes"
    assert r.sent == "Key 00000001, 1 try, sent 24 Dec 10:02, confirmed 24 Dec 10:02"
    assert (r.title, r.status_label) == ("Delivery slot: Sat 26 Dec, morning", "Confirmed")


@pytest.mark.parametrize(
    ("language", "ask", "yes"),
    [("hi", "परसों सुबह", "हाँ"), ("hinglish", "parso subah", "haan"), ("ta", "நாளை மறுநாள் காலை", "ஆம்")],
)
def test_every_language(language: str, ask: str, yes: str) -> None:
    chat = Chat(language)
    chat.say(ask, yes)
    r = chat.receipt()
    assert (r.asked, r.confirmed_by) == ([ask], yes)
    assert r.read_as == "24 Dec + 2 days = Sat 26 Dec, morning"
    assert r.read_back != NOT_FOUND


def test_two_offers_before_one_yes() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "Saturday evening", "yes")
    r = chat.receipt()
    assert r.asked == ["Saturday evening"]
    assert r.read_as == "24 Dec + 2 days = Sat 26 Dec, evening"
    assert "Sat 26 Dec (evening)" in r.read_back


def test_an_offer_refused_and_then_asked_for_again() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "no", "ok tomorrow morning then", "yes")
    assert chat.receipt().asked == ["ok tomorrow morning then"]


def test_a_time_after_a_plain_no_keeps_the_day_message() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "no", "evening", "yes")
    r = chat.receipt()
    assert r.asked == ["tomorrow morning", "evening"]
    assert r.read_as == "24 Dec + 1 day = Fri 25 Dec, evening"


def test_the_day_counts_from_the_date_it_was_named() -> None:
    chat = Chat()
    chat.now = THURSDAY.replace(hour=23, minute=58)
    chat.say("tomorrow", "evening", "yes")  # the evening and the yes arrive on 25 Dec
    assert chat.conv["messages"][3]["created_at"].day == 25
    assert chat.receipt().read_as == "24 Dec + 1 day = Fri 25 Dec, evening"


def test_a_question_and_a_reminder_do_not_hide_the_request() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "how much do I pay?")
    for text in handle_timeout_tick(chat.agent, 61):
        chat._add("bot", text)
    chat.say("yes")
    r = chat.receipt()
    assert (r.asked, r.confirmed_by) == (["tomorrow morning"], "yes")
    assert "Fri 25 Dec (morning)" in r.read_back


def test_wording_only_the_model_understood_is_still_the_request() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "yes")
    chat.conv["messages"][1]["text"] = "once the sun is up, the day after this one"
    r = chat.receipt()
    assert r.asked == ["once the sun is up, the day after this one"]
    assert r.read_as == "24 Dec + 1 day = Fri 25 Dec, morning"


def test_a_sunday_shows_the_day_offered_instead() -> None:
    chat = Chat()
    chat.now = THURSDAY + timedelta(days=1)
    chat.say("Sunday morning", "yes")
    r = chat.receipt()
    assert r.asked == ["Sunday morning"]
    assert r.read_as == "25 Dec + 3 days = Mon 28 Dec, morning"
    assert "do not deliver on Sundays" in r.read_back


def test_a_slot_given_with_the_address() -> None:
    chat = Chat(reason="ADDRESS_ISSUE")
    request = "Flat 9, Lake Road, near SBI bank, 411004, tomorrow evening"
    chat.say(request, "yes", "yes please")
    address, slot = chat.receipt(0), chat.receipt(1)
    assert address.asked == slot.asked == [request]
    assert "pincode 411004" in address.read_back and "411004" in address.read_as
    assert (address.confirmed_by, slot.confirmed_by) == ("yes", "yes please")
    assert slot.read_as == "24 Dec + 1 day = Fri 25 Dec, evening"
    assert "Fri 25 Dec (evening)" in slot.read_back


def test_an_address_after_the_safety_question() -> None:
    chat = Chat(reason="ADDRESS_ISSUE")
    chat.say("Flat 9, Lake Road", "110001", "3210", "yes")
    r = chat.receipt()
    assert r.asked == ["Flat 9, Lake Road", "110001"]  # not the phone digits
    assert r.confirmed_by == "yes"


def test_two_bookings_in_one_chat() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "yes", "make it evening instead", "yes, evening")
    old, new = chat.receipt(0), chat.receipt(1)
    assert (old.asked, old.confirmed_by) == (["tomorrow morning"], "yes")
    assert (old.status_label, old.replaced_by) == (
        "Replaced",
        "Fri 25 Dec, evening (key 00000002)",
    )
    assert new.asked == ["tomorrow morning", "make it evening instead"]
    assert (new.confirmed_by, new.replaced_by) == ("yes, evening", None)


def test_a_desk_booking_never_names_the_customer() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "yes")
    chat.book({"type": "reattempt", "date": "2026-12-26", "slot": "evening"}, created_by="guest")
    r = chat.receipt()
    assert r.confirmed_by == "Desk: guest"
    assert (r.asked, r.read_back) == ([BY_DESK], BY_DESK)
    assert r.read_as == "Sat 26 Dec, evening"
    assert chat.receipt(0).replaced_by == "Sat 26 Dec, evening (key 00000002)"


@pytest.mark.parametrize("lost", ["the offer", "everything", "a desk booking from before 007"])
def test_what_is_missing_is_not_guessed(lost: str) -> None:
    chat = Chat()
    chat.say("tomorrow morning", "yes")
    if lost == "the offer":
        del chat.conv["messages"][2]
    elif lost == "everything":
        chat.conv["messages"] = []
    else:
        chat.book({"type": "reattempt", "date": "2026-12-26", "slot": "evening"})
    r = chat.receipt()
    assert (r.asked, r.read_back, r.confirmed_by) == ([NOT_FOUND], NOT_FOUND, NOT_FOUND)


@pytest.mark.parametrize("restart", ["a new attempt", "a demo reset"])
def test_a_booking_ended_by_a_restart_was_not_replaced(restart: str) -> None:
    chat = Chat()
    chat.say("tomorrow morning", "yes")
    between = chat.now + timedelta(minutes=5)
    chat.now = between
    chat.book({"type": "reattempt", "date": "2026-12-26", "slot": "evening"})
    if restart == "a new attempt":
        chat.conv["attempted_at"] = between
    else:
        chat.conv["messages"] = [{"author": "bot", "text": "Hello", "created_at": between}]
    r = chat.receipt(0)
    assert (r.status_label, r.replaced_by) == ("No longer current", None)


def test_payment_return_and_stop() -> None:
    chat = Chat()
    chat.say("I will pay online", "yes")
    assert (chat.receipt().asked, chat.receipt().confirmed_by) == (["I will pay online"], "yes")
    assert "online payment" in chat.receipt().read_back

    chat = Chat()
    chat.say("I don't want it, return it", "yes")
    assert chat.receipt().asked == ["I don't want it, return it"]
    assert chat.receipt().read_as == "Return, no longer wanted"

    chat.say("STOP")
    r = chat.receipt()
    assert (r.asked, r.read_back, r.confirmed_by) == (["STOP"], STOP_NEEDS_NO_YES, "STOP")


def test_a_failed_action_says_so() -> None:
    chat = Chat()
    chat.say("tomorrow morning", "yes")
    chat.conv["intents"][0] |= {
        "status": "failed",
        "attempts": 6,
        "confirmed_at": None,
        "last_error": "http_500",
    }
    r = chat.receipt()
    assert (r.status_label, r.sent) == (
        "Failed",
        "Key 00000001, 6 tries, sent 24 Dec 10:02, error http_500",
    )


def test_the_correction_message_has_both_slots_in_every_language() -> None:
    slots = {"old_date": "OLDD", "old_slot": "OLDS", "date": "NEWD", "slot": "NEWS"}
    for language in ("en", "hi", "hinglish", "ta"):
        text = render_safe(language, "booking_corrected", **slots, **FACTS)
        assert [text.index(v) for v in slots.values()] == sorted(
            text.index(v) for v in slots.values()
        )
