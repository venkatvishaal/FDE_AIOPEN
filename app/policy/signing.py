from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from app.clock import now_ist
from app.config import get_settings

REQUIRED_FIELDS = ("intent_id", "ndr_id", "awb", "action", "payload_hash", "exp")


class IntentRejected(ValueError):
    """Raised when an action intent fails hash, expiry, or HMAC signature verification."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Intent rejected: {reason}")


def canonical_json(obj: Any) -> str:
    """Canonical JSON per docs/API.md section 5."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_payload_hash(action: Mapping[str, Any]) -> str:
    """SHA-256 hex digest of canonical JSON for an action payload."""
    return hashlib.sha256(canonical_json(dict(action)).encode("utf-8")).hexdigest()


def _signing_payload(intent: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "intent_id": str(intent["intent_id"]),
        "ndr_id": str(intent["ndr_id"]),
        "awb": str(intent["awb"]),
        "action": dict(intent["action"]),
        "payload_hash": str(intent["payload_hash"]),
        "exp": int(intent["exp"]),
    }


def _resolve_key(key: str | None) -> str:
    resolved = key if key is not None else get_settings().ACTION_SIGNING_KEY
    if not resolved:
        raise IntentRejected("missing_signing_key")
    return resolved


def sign_intent(intent: Mapping[str, Any], *, key: str | None = None) -> str:
    """Compute HMAC-SHA256 hex signature over the canonical intent fields."""
    secret = _resolve_key(key).encode("utf-8")
    payload = canonical_json(_signing_payload(intent)).encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def _to_unix_seconds(now: int | float | datetime | None) -> int:
    if now is None:
        return int(now_ist().timestamp())
    if isinstance(now, datetime):
        return int(now.timestamp())
    return int(now)


def verify_intent(
    intent: Mapping[str, Any],
    now: int | float | datetime | None = None,
    *,
    key: str | None = None,
) -> None:
    """Verify payload hash, expiry, and HMAC signature. Raises IntentRejected on any failure."""
    for field in REQUIRED_FIELDS:
        if field not in intent or intent[field] is None:
            raise IntentRejected(f"missing_field:{field}")

    sig = intent.get("sig")
    if not isinstance(sig, str) or not sig:
        raise IntentRejected("missing_signature")

    if not isinstance(intent["action"], Mapping):
        raise IntentRejected("invalid_action")

    expected_hash = compute_payload_hash(intent["action"])
    if not hmac.compare_digest(str(intent["payload_hash"]), expected_hash):
        raise IntentRejected("payload_hash_mismatch")

    now_ts = _to_unix_seconds(now)
    try:
        exp_ts = int(intent["exp"])
    except (TypeError, ValueError) as exc:
        raise IntentRejected("invalid_expiry") from exc
    if now_ts > exp_ts:
        raise IntentRejected("expired")

    expected_sig = sign_intent(intent, key=key)
    if not hmac.compare_digest(sig, expected_sig):
        raise IntentRejected("bad_signature")
