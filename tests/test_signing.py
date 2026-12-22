from __future__ import annotations

import copy
from datetime import datetime

import pytest

from app.clock import IST
from app.policy.signing import (
    IntentRejected,
    compute_payload_hash,
    sign_intent,
    verify_intent,
)

TEST_KEY = "test-signing-key-0123456789abcdef"


def _sample_intent(exp: int) -> dict:
    action = {"type": "reattempt", "date": "2026-12-23", "slot": "morning"}
    intent = {
        "intent_id": "11111111-1111-4111-8111-111111111111",
        "ndr_id": "NDRTEST0001",
        "awb": "DLVTEST100001",
        "action": action,
        "payload_hash": compute_payload_hash(action),
        "exp": exp,
    }
    intent["sig"] = sign_intent(intent, key=TEST_KEY)
    return intent


def test_valid_intent_passes() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    intent = _sample_intent(int(now.timestamp()) + 1800)
    verify_intent(intent, now=now, key=TEST_KEY)


def test_tampered_action_rejected() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    intent = _sample_intent(int(now.timestamp()) + 1800)
    bad = copy.deepcopy(intent)
    bad["action"]["slot"] = "evening"
    with pytest.raises(IntentRejected) as exc_info:
        verify_intent(bad, now=now, key=TEST_KEY)
    assert exc_info.value.reason == "payload_hash_mismatch"


def test_tampered_action_with_recomputed_hash_but_old_sig_rejected() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    intent = _sample_intent(int(now.timestamp()) + 1800)
    bad = copy.deepcopy(intent)
    bad["action"]["slot"] = "evening"
    bad["payload_hash"] = compute_payload_hash(bad["action"])
    with pytest.raises(IntentRejected) as exc_info:
        verify_intent(bad, now=now, key=TEST_KEY)
    assert exc_info.value.reason == "bad_signature"


def test_expired_intent_rejected() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    intent = _sample_intent(int(now.timestamp()) - 1)
    with pytest.raises(IntentRejected) as exc_info:
        verify_intent(intent, now=now, key=TEST_KEY)
    assert exc_info.value.reason == "expired"


def test_wrong_key_rejected() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    intent = _sample_intent(int(now.timestamp()) + 1800)
    with pytest.raises(IntentRejected) as exc_info:
        verify_intent(intent, now=now, key="different-wrong-key")
    assert exc_info.value.reason == "bad_signature"


def test_missing_signature_rejected() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=IST)
    intent = _sample_intent(int(now.timestamp()) + 1800)
    intent.pop("sig")
    with pytest.raises(IntentRejected) as exc_info:
        verify_intent(intent, now=now, key=TEST_KEY)
    assert exc_info.value.reason == "missing_signature"
