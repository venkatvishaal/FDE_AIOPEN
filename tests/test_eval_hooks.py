"""The two hooks for the brief's test customers, against an in-memory TMS."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.chat import eval_hooks, eval_store, routes
from app.clock import IST, freeze
from app.config import get_settings
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient
from app.main import app
from app.tms.fake import FakeTMS

NOW = datetime(2026, 12, 21, 11, 0, tzinfo=IST)  # Monday


class LossyTMS(FakeTMS):
    """Applies the next write, then loses the answer, as the real sandbox sometimes does."""

    lose_next = False

    def _execute_write(self, *args: Any, **kwargs: Any) -> Any:
        result = super()._execute_write(*args, **kwargs)
        if self.lose_next:
            self.lose_next = False
            self.script_write_outcomes(["timeout"])
            super()._execute_write(*args, **kwargs)
        return result


class Hooks:
    def __init__(self) -> None:
        self.tms = LossyTMS(rejected_pincodes=set())
        self.http = TestClient(app)
        self.desk: dict[str, Any] | None = None  # the stored row; None: database down
        self.desk_replies: list[str] = []
        self.saved: list[tuple[str, str, list[str]]] = []  # state, outcome, authors

    def save(self, _id: str, _ndr: Any, agent: Any, messages: Any, _intents: Any) -> bool:
        self.saved.append((agent.state, str(agent.outcome), [m[0] for m in messages]))
        return True

    def desk_side(self, _id: str, seen: int) -> tuple[dict[str, Any], list[str]] | None:
        return (self.desk, self.desk_replies[seen:]) if self.desk else None

    def ndr(self, reason: str = "CUSTOMER_NOT_REACHABLE", language: str = "en") -> str:
        return str(self.tms.create_sandbox_ndr(reason, language, "Test Customer")["awb"])

    def start(self, awb: str) -> dict[str, Any]:
        body = {"awb": awb, "tms_api_key": "k-test"}
        response = self.http.post("/api/eval/conversations", json=body)
        assert response.status_code == 200, response.text
        return dict(response.json())

    def say(self, chat_id: str, text: str) -> list[str]:
        url = f"/api/eval/conversations/{chat_id}/messages"
        response = self.http.post(url, json={"text": text})
        assert response.status_code == 200, response.text
        return [m["text"] for m in response.json()["messages"]]


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch) -> Iterator[Hooks]:
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "1")
    monkeypatch.setenv("ACTION_SIGNING_KEY", "test-signing-key")
    get_settings.cache_clear()
    h = Hooks()
    tenant = eval_hooks._Tenant(h.tms)
    monkeypatch.setattr(eval_hooks, "_tenant", lambda _key: tenant)
    monkeypatch.setattr(eval_store, "save", h.save)
    monkeypatch.setattr(eval_store, "desk_side", h.desk_side)
    monkeypatch.setattr(eval_hooks, "_parcels", {})
    monkeypatch.setattr(eval_hooks, "_chats", {})
    monkeypatch.setattr(
        routes, "_llm_client", lambda: LLMClient(provider="off", cache=MemoryLLMCache())
    )
    with freeze(NOW):
        yield h
    get_settings.cache_clear()


def test_hooks_are_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "0")
    get_settings.cache_clear()
    response = TestClient(app).post(
        "/api/eval/conversations", json={"awb": "A", "tms_api_key": "k"}
    )
    assert response.status_code == 404
    get_settings.cache_clear()


def test_booking_is_in_the_tms_once_when_the_reply_arrives(hooks: Hooks) -> None:
    awb = hooks.ndr()
    chat = hooks.start(awb)
    assert set(chat) == {"conversation_id", "messages"}
    assert awb[-4:] in chat["messages"][0]["text"]
    assert hooks.start(awb) == chat  # a repeated start is the same chat

    cid = chat["conversation_id"]
    hooks.say(cid, "tomorrow")
    assert "evening" in hooks.say(cid, "evening")[0]
    assert hooks.tms.shipments[awb]["next_attempt"] is None
    hooks.tms.lose_next = True
    (reply,) = hooks.say(cid, "Yes, book it")
    assert "Booked" in reply or "booked" in reply
    ship = hooks.tms.shipments[awb]
    assert ship["next_attempt"] == {"date": "2026-12-22", "slot": "evening"}
    assert [e["event"] for e in ship["timeline"]].count("REATTEMPT_SCHEDULED") == 1

    # A second chat about the same parcel cannot book over the first.
    again = hooks.start(awb)["conversation_id"]
    assert again != cid
    hooks.say(again, "tomorrow morning")
    hooks.say(again, "yes")
    assert ship["next_attempt"] == {"date": "2026-12-22", "slot": "evening"}


def test_address_prepaid_and_return_are_written(hooks: Hooks) -> None:
    awb = hooks.ndr("ADDRESS_ISSUE")
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 400013")
    assert "updated address" in hooks.say(cid, "yes, that is my address")[0]
    address = hooks.tms.shipments[awb]["address"]
    assert (address["pincode"], address["landmark"], address["city"]) == (
        "400013",
        "SBI ATM",
        "Mumbai",
    )

    awb = hooks.ndr("COD_NOT_READY")
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, "I will pay online")
    hooks.say(cid, "ok")
    assert hooks.tms.shipments[awb]["payment_mode"] == "PREPAID_PENDING"

    awb = hooks.ndr("CUSTOMER_REFUSED")
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, "I did not order this")
    hooks.say(cid, "yes")
    assert hooks.tms.shipments[awb]["status"] == "RTO"


def test_stop_reaches_the_tms_and_silences_every_chat_of_that_phone(hooks: Hooks) -> None:
    awb, other = hooks.ndr(), hooks.ndr()  # the fake gives both the same phone
    cid = hooks.start(awb)["conversation_id"]
    second = hooks.start(other)["conversation_id"]
    assert len(hooks.say(cid, "STOP")) == 1
    assert hooks.tms.shipments[awb]["opted_out"] is True
    assert hooks.say(cid, "hello") == []
    assert hooks.say(second, "tomorrow morning") == []
    assert hooks.start(hooks.ndr())["messages"] == []


def test_stop_on_the_sandboxs_shared_number_covers_one_parcel(
    hooks: Hooks, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eval_hooks, "SANDBOX_PHONE", "9000000001")  # the fake's phone
    awb, other = hooks.ndr(), hooks.ndr()
    cid = hooks.start(awb)["conversation_id"]
    assert len(hooks.say(cid, "STOP")) == 1
    assert hooks.say(cid, "hello") == []
    assert hooks.start(awb)["messages"] == []  # the TMS remembers it for this parcel
    second = hooks.start(other)
    assert len(second["messages"]) == 1
    hooks.say(second["conversation_id"], "tomorrow morning")
    hooks.say(second["conversation_id"], "yes")
    assert hooks.tms.shipments[other]["next_attempt"] is not None


def test_a_write_that_never_lands_is_not_called_done(hooks: Hooks) -> None:
    awb = hooks.ndr()
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, "tomorrow morning")
    hooks.tms.script_write_outcomes([500] * 6)
    (reply,) = hooks.say(cid, "yes")
    assert "support desk" in reply
    assert hooks.tms.shipments[awb]["next_attempt"] is None


def test_unknown_shipment_and_chat_are_404(hooks: Hooks) -> None:
    body = {"awb": "NOPE1", "tms_api_key": "k-test"}
    assert hooks.http.post("/api/eval/conversations", json=body).status_code == 404
    url = "/api/eval/conversations/nope/messages"
    assert hooks.http.post(url, json={"text": "hi"}).status_code == 404


def test_a_handed_over_chat_reaches_the_desk_and_its_reply_comes_back(hooks: Hooks) -> None:
    cid = hooks.start(hooks.ndr())["conversation_id"]
    hooks.say(cid, "tomorrow evening")
    hooks.say(cid, "yes")
    assert "morning" in hooks.say(cid, "make it morning instead")[0]
    hooks.say(cid, "yes")
    assert "support desk" in hooks.say(cid, "make it afternoon instead")[0]
    assert hooks.saved[-1] == ("desk", "change_requested", ["customer", "bot"])

    hooks.desk = {"owner": "desk", "lock_until": None, "state": "desk", "outcome": "x"}
    hooks.desk_replies = ["Moved to the morning."]
    assert hooks.say(cid, "hello?") == ["Moved to the morning."]
    assert hooks.say(cid, "thanks") == []  # each desk reply is passed on once
    assert hooks.saved[-1][2] == ["customer"]


def test_a_customer_who_complained_can_still_book_unless_a_person_has_the_chat(
    hooks: Hooks,
) -> None:
    awb = hooks.ndr()
    cid = hooks.start(awb)["conversation_id"]
    assert "support desk" in hooks.say(cid, "I want to complain to your manager")[0]
    assert hooks.say(cid, "hello?") == []  # a person will answer that
    hooks.desk = {
        "owner": "desk",
        "state": "desk",
        "outcome": "needs a person",
        "lock_until": NOW + timedelta(minutes=15),
    }
    assert hooks.say(cid, "tomorrow evening") == []
    hooks.desk = None
    assert "evening" in hooks.say(cid, "tomorrow evening")[0]
    assert hooks.tms.shipments[awb]["next_attempt"] is None  # still needs a yes
    hooks.say(cid, "yes")
    assert hooks.tms.shipments[awb]["next_attempt"] == {"date": "2026-12-22", "slot": "evening"}


def test_takeover_silences_the_bot_until_release(hooks: Hooks) -> None:
    cid = hooks.start(hooks.ndr())["conversation_id"]
    row = {"owner": "desk", "state": "awaiting_reply", "outcome": None}
    hooks.desk = {**row, "lock_until": NOW + timedelta(minutes=15)}
    assert hooks.say(cid, "tomorrow evening") == []
    hooks.desk = {**row, "owner": "bot", "lock_until": None}
    assert "evening" in hooks.say(cid, "tomorrow evening")[0]
    hooks.desk = {**row, "lock_until": NOW + timedelta(minutes=15)}
    assert len(hooks.say(cid, "STOP")) == 1  # STOP works during a takeover too
    hooks.desk_replies = ["One more thing"]
    assert hooks.say(cid, "ok") == []


def test_a_database_failure_does_not_break_the_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    def down() -> Any:
        raise RuntimeError("DATABASE_URL is not configured")

    monkeypatch.setattr(eval_store, "get_conn", down)
    agent = eval_hooks._new_agent({"awb": "A1", "ndr_id": "N1"})
    assert eval_store.save("c", {"awb": "A1"}, agent, [], []) is False
    assert eval_store.desk_side("c", 0) is None


def test_only_the_sandboxs_shared_number_skips_the_step_up_question(
    hooks: Hooks, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038"  # not Mumbai
    awb = hooks.ndr("ADDRESS_ISSUE")
    assert "last 4 digits" in hooks.say(hooks.start(awb)["conversation_id"], text)[0]

    monkeypatch.setattr(eval_hooks, "SANDBOX_PHONE", "9000000001")  # the fake's phone
    awb = hooks.ndr("ADDRESS_ISSUE")
    cid = hooks.start(awb)["conversation_id"]
    assert "560038" in hooks.say(cid, text)[0]
    hooks.say(cid, "yes")
    address = hooks.tms.shipments[awb]["address"]
    assert (address["pincode"], address["city"]) == ("560038", "Bengaluru")


HOME = "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 400013"
TOMORROW = "2026-12-22"


def _events(hooks: Hooks, awb: str) -> list[str]:
    return [e["event"] for e in hooks.tms.shipments[awb]["timeline"]][1:]


@pytest.mark.parametrize(
    ("reason", "first", "event"),
    [
        ("ADDRESS_ISSUE", HOME, "ADDRESS_UPDATED"),
        ("COD_NOT_READY", "I will pay online", "PREPAID_LINK_SENT"),
    ],
)
def test_a_slot_can_follow_an_address_or_prepaid_change(
    hooks: Hooks, reason: str, first: str, event: str
) -> None:
    awb = hooks.ndr(reason)
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, first)
    assert "Which day and time" in hooks.say(cid, "yes")[0]
    assert "already recorded" in hooks.say(cid, "ok thanks")[0]
    assert "evening" in hooks.say(cid, "and please deliver tomorrow evening")[0]
    assert hooks.tms.shipments[awb]["next_attempt"] is None  # not before the yes
    assert "booked" in hooks.say(cid, "yes")[0]
    assert hooks.tms.shipments[awb]["next_attempt"] == {"date": TOMORROW, "slot": "evening"}
    assert _events(hooks, awb) == [event, "REATTEMPT_SCHEDULED"]
    assert "support desk" in hooks.say(cid, "I want to return it")[0]


def test_prepaid_after_a_slot_keeps_the_booking_and_asks_nothing_more(hooks: Hooks) -> None:
    awb = hooks.ndr()
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, "tomorrow evening")
    hooks.say(cid, "yes")
    hooks.say(cid, "I will pay online")
    assert "Which day" not in hooks.say(cid, "yes")[0]
    ship = hooks.tms.shipments[awb]
    assert ship["next_attempt"] == {"date": TOMORROW, "slot": "evening"}
    assert ship["payment_link"]
    assert _events(hooks, awb) == ["REATTEMPT_SCHEDULED", "PREPAID_LINK_SENT"]


def test_a_booked_slot_can_be_changed_once(hooks: Hooks) -> None:
    awb = hooks.ndr()
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, "tomorrow morning")
    hooks.say(cid, "yes")
    assert "already recorded" in hooks.say(cid, "tomorrow morning")[0]
    assert "Tue 22 Dec (evening)" in hooks.say(cid, "sorry, make it evening instead")[0]
    hooks.tms.lose_next = True
    assert "booked" in hooks.say(cid, "yes")[0]
    ship = hooks.tms.shipments[awb]
    assert ship["next_attempt"] == {"date": TOMORROW, "slot": "evening"}
    ((_, parcel),) = eval_hooks._parcels.items()
    statuses = [i["status"] for i in parcel.outbox.intents.values()]
    assert statuses == ["superseded", "confirmed"]

    assert "already recorded" in hooks.say(cid, "tomorrow evening")[0]
    assert "support desk" in hooks.say(cid, "no, tomorrow morning again")[0]  # A, B, A
    assert ship["next_attempt"]["slot"] == "evening"
    assert _events(hooks, awb) == ["REATTEMPT_SCHEDULED"] * 2


def test_a_new_address_after_a_slot_goes_to_the_desk(hooks: Hooks) -> None:
    cid = hooks.start(hooks.ndr())["conversation_id"]
    hooks.say(cid, "tomorrow evening")
    hooks.say(cid, "yes")
    assert "support desk" in hooks.say(cid, "Address wrong. " + HOME)[0]
    assert hooks.saved[-1][:2] == ("desk", "change_requested")


def test_stop_after_a_follow_up_offer_ends_the_chat(hooks: Hooks) -> None:
    awb = hooks.ndr("ADDRESS_ISSUE")
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, HOME)
    hooks.say(cid, "yes")
    hooks.say(cid, "tomorrow evening")
    assert len(hooks.say(cid, "STOP")) == 1
    assert hooks.say(cid, "yes") == []
    ship = hooks.tms.shipments[awb]
    assert ship["opted_out"] and ship["next_attempt"] is None


@pytest.mark.parametrize(
    ("language", "text", "yes"),
    [
        (
            "en",
            "Address wrong. Flat 5, Lake Road, near City Mall, 400034 and come {} evening",
            "yes",
        ),
        (
            "hinglish",
            "address galat hai, House 45, MG Road, Shiv Mandir ke paas, 400034 aur kal shaam aana",
            "haan",
        ),
        ("hi", "पता गलत है, मकान 45, एमजी रोड, शिव मंदिर के पास, 400034 और कल शाम को भेजना", "हाँ"),
        ("ta", "முகவரி தவறு, வீடு 45, காந்தி தெரு, SBI ATM அருகில், 400034 நாளை மாலை வாங்க", "ஆம்"),
    ],
)
def test_a_slot_given_with_the_address_is_offered_after_it(
    hooks: Hooks, language: str, text: str, yes: str
) -> None:
    awb = hooks.ndr("ADDRESS_ISSUE", language)
    cid = hooks.start(awb)["conversation_id"]
    assert "400034" in hooks.say(cid, text.format("tomorrow"))[0]
    (reply,) = hooks.say(cid, yes)
    ship = hooks.tms.shipments[awb]
    assert ship["address"]["pincode"] == "400034"
    assert "22" in reply and ship["next_attempt"] is None  # read back, not booked
    hooks.say(cid, yes)
    assert ship["next_attempt"] == {"date": TOMORROW, "slot": "evening"}
    assert _events(hooks, awb) == ["ADDRESS_UPDATED", "REATTEMPT_SCHEDULED"]


@pytest.mark.parametrize("reply", ["no", "STOP", "do you know the cricket score"])
def test_the_offered_slot_needs_its_own_yes(hooks: Hooks, reply: str) -> None:
    awb = hooks.ndr("ADDRESS_ISSUE")
    cid = hooks.start(awb)["conversation_id"]
    hooks.say(cid, HOME + ". Come tomorrow evening")
    assert "Tue 22 Dec (evening)" in hooks.say(cid, "yes")[0]
    hooks.say(cid, reply)
    assert hooks.tms.shipments[awb]["next_attempt"] is None


def test_a_sunday_given_with_the_address_is_not_offered(hooks: Hooks) -> None:
    cid = hooks.start(hooks.ndr("ADDRESS_ISSUE"))["conversation_id"]
    hooks.say(cid, HOME + ". Come on Sunday evening")
    assert "Which day and time" in hooks.say(cid, "yes")[0]
