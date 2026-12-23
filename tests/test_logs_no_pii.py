from __future__ import annotations

import json
import logging

from app.logging import JsonIdFormatter, configure_logging


def test_json_formatter_drops_pii_and_redacts_phones() -> None:
    fmt = JsonIdFormatter()
    rec = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=json.dumps(
            {
                "event": "chat_started",
                "conversation_id": "conv-123",
                "ndr_id": "NDR123",
                "phone": "9876543210",
                "name": "Kavya Sharma",
                "text": "Call me at 9876543210",
                "token": "secret-chat-token",
            }
        ),
        args=(),
        exc_info=None,
    )
    out = fmt.format(rec)
    parsed = json.loads(out)
    assert parsed["conversation_id"] == "conv-123"
    assert parsed["ndr_id"] == "NDR123"
    assert "9876543210" not in out
    assert "Kavya" not in out
    assert "secret-chat-token" not in out
    assert "text" not in parsed


def test_access_log_with_secret_paths_is_off() -> None:
    configure_logging()
    assert logging.getLogger("uvicorn.access").disabled
