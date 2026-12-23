from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.clock import now_ist

_PHONE_10_RE = re.compile(r"(?<!\d)[6-9]\d{9}(?!\d)")
_ALLOWED_KEYS = {
    "event",
    "ndr_id",
    "conversation_id",
    "intent_id",
    "awb",
    "status",
    "attempts",
    "count",
    "pages",
    "seen",
    "created_conversations",
    "closed",
    "reason",
    "error",
}


def sanitize_log_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep IDs and operational fields only; drop any PII or phone-shaped values."""
    clean: dict[str, Any] = {}
    for k, v in payload.items():
        if k not in _ALLOWED_KEYS:
            continue
        if isinstance(v, str) and _PHONE_10_RE.search(v):
            clean[k] = "[redacted]"
        else:
            clean[k] = v
    return clean


class JsonIdFormatter(logging.Formatter):
    """Emit single-line JSON logs containing IDs only (never message text, tokens, or PII)."""

    def format(self, record: logging.LogRecord) -> str:
        raw_msg = record.getMessage()
        entry: dict[str, Any] = {
            "ts": now_ist().isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }
        try:
            parsed = json.loads(raw_msg)
            if isinstance(parsed, dict):
                entry.update(sanitize_log_payload(parsed))
                return json.dumps(entry, ensure_ascii=False)
        except Exception:
            pass
        entry["event"] = _PHONE_10_RE.sub("[redacted]", raw_msg)[:120]
        return json.dumps(entry, ensure_ascii=False)


def configure_logging() -> None:
    root = logging.getLogger()
    handler = logging.StreamHandler()
    handler.setFormatter(JsonIdFormatter())
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    # Its lines hold full paths, and chat and webhook paths contain secret tokens.
    logging.getLogger("uvicorn.access").disabled = True
