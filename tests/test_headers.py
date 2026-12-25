from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi.testclient import TestClient

from app.clock import IST


def test_security_headers_and_no_cors(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    from app.main import app

    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert "Content-Security-Policy" in r.headers
        assert "default-src 'self'" in r.headers["Content-Security-Policy"]
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        assert r.headers.get("Referrer-Policy") == "no-referrer"
        assert r.headers.get("X-Frame-Options") == "DENY"
        assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def test_jinja_autoescapes_script_in_chat_message(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    from app.chat import routes as chat_routes

    xss = "<script>alert(1)</script>"
    conv = {
        "id": "conv-xss",
        "ndr_id": "NDRXSS",
        "token": "x" * 43,
        "language": "en",
        "state": "awaiting_reply",
        "owner": "bot",
        "outcome": None,
        "awb": "DLVXSS1234",
        "awb_last4": "1234",
        "brand": "Wakefit",
        "item_name": "Kurta",
        "cod_amount": 399,
        "payment_mode": "COD",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "attempt_no": 1,
        "city": "Mumbai",
        "is_sample": True,
    }
    msgs = [
        {
            "id": "m1",
            "direction": "in",
            "author": "customer",
            "text": xss,
            "created_at": datetime(2026, 12, 22, 12, 0, tzinfo=IST),
        }
    ]
    monkeypatch.setattr(chat_routes, "get_conversation_by_token", lambda _t: conv)
    monkeypatch.setattr(chat_routes, "list_messages", lambda _id: msgs)
    monkeypatch.setattr(chat_routes, "get_pii", lambda _id: {})
    chat_routes.chat_rate_limiter.reset()

    from app.main import app

    with TestClient(app) as client:
        r = client.get(f"/c/{conv['token']}")
        assert r.status_code == 200
        assert "<script>alert(1)</script>" not in r.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text
