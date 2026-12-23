"""The two hooks for the brief's test customers, against an in-memory TMS."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.chat import eval_hooks, routes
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
    assert hooks.tms.shipments[awb]["payment_mode"] == "PREPAID"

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
