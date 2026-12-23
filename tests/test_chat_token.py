from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.chat import routes as chat_routes
from app.desk.auth import auth_limiter, require_desk_auth


def test_chat_token_404_and_rate_limit(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    chat_routes.chat_rate_limiter.reset()

    monkeypatch.setattr(chat_routes, "get_conversation_by_token", lambda _t: None)
    from app.main import app

    with TestClient(app) as client:
        for _ in range(20):
            r = client.get("/c/nonexistent-token")
            assert r.status_code == 404
        # 21st request within 60 s hits per-token rate limit
        r21 = client.get("/c/nonexistent-token")
        assert r21.status_code == 429
    chat_routes.chat_rate_limiter.reset()


def test_desk_basic_auth_and_lockout(monkeypatch: Any) -> None:
    monkeypatch.setenv("DESK_USER", "desk")
    monkeypatch.setenv("DESK_PASSWORD", "super-secret-desk-pw")
    from app.config import get_settings

    get_settings.cache_clear()
    auth_limiter.reset_all()

    test_app = FastAPI()

    @test_app.get("/protected")
    def protected(user: str = Depends(require_desk_auth)) -> dict[str, str]:
        return {"user": user}

    with TestClient(test_app) as client:
        # Opening the page without a password is not a failed login
        for _ in range(12):
            assert client.get("/protected").status_code == 401
        # Wrong password 10 times locks out IP on 11th
        for _ in range(10):
            r = client.get("/protected", auth=("desk", "wrong"))
            assert r.status_code == 401
        r_locked = client.get("/protected", auth=("desk", "super-secret-desk-pw"))
        assert r_locked.status_code == 429

    auth_limiter.reset_all()
    with TestClient(test_app) as client:
        r_ok = client.get("/protected", auth=("desk", "super-secret-desk-pw"))
        assert r_ok.status_code == 200
        assert r_ok.json() == {"user": "desk"}


def test_made_up_tokens_do_not_pile_up_in_memory() -> None:
    limiter = chat_routes.TokenRateLimiter(window=60.0)
    for i in range(10_001):
        limiter.allow(f"made-up-{i}", now_ts=0.0)
    limiter.allow("real", now_ts=61.0)
    assert list(limiter._hits) == ["real"]
