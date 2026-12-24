from __future__ import annotations

import hmac
import threading
import time
from collections import defaultdict, deque
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import get_settings

security = HTTPBasic(auto_error=False)

MAX_FAILED_ATTEMPTS = 10
LOCKOUT_WINDOW_SECONDS = 900.0  # 15 minutes


class AuthRateLimiter:
    """Tracks failed Basic Auth attempts per IP (10 per 15 min)."""

    def __init__(self) -> None:
        self._failures: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, ip: str, now_ts: float) -> deque[float]:
        q = self._failures[ip]
        cutoff = now_ts - LOCKOUT_WINDOW_SECONDS
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def is_locked(self, ip: str, now_ts: float | None = None) -> bool:
        ts = time.monotonic() if now_ts is None else now_ts
        with self._lock:
            return len(self._prune(ip, ts)) >= MAX_FAILED_ATTEMPTS

    def record_failure(self, ip: str, now_ts: float | None = None) -> None:
        ts = time.monotonic() if now_ts is None else now_ts
        with self._lock:
            q = self._prune(ip, ts)
            q.append(ts)

    def clear(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)

    def reset_all(self) -> None:
        with self._lock:
            self._failures.clear()


auth_limiter = AuthRateLimiter()


def _client_ip(request: Request) -> str:
    """The visitor's address. On Render the socket peer is a proxy that everyone shares."""
    # Cloudflare sets this header and refuses requests that forge it. The first
    # X-Forwarded-For entry can be forged, so it is not used.
    forwarded = request.headers.get("cf-connecting-ip")
    return forwarded or (request.client.host if request.client else "unknown")


def require_desk_auth(
    request: Request,
    credentials: Annotated[HTTPBasicCredentials | None, Depends(security)],
) -> str:
    """Verify HTTP Basic credentials in constant time with per-IP lockout."""
    if not get_settings().DESK_LOGIN:
        return "guest"
    ip = _client_ip(request)
    if auth_limiter.is_locked(ip):
        raise HTTPException(status_code=429, detail="Too many failed login attempts")

    settings = get_settings()
    logins = {
        "judge": settings.JUDGE_PASSWORD,
        settings.DESK_USER: settings.DESK_PASSWORD,
        **settings.DESK_USERS,
    }
    if not credentials or not any(logins.values()):
        # Every browser's first visit has no credentials, so this is not a failed login.
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Basic"},
        )

    expected = logins.get(credentials.username, "")
    pass_ok = hmac.compare_digest(credentials.password.encode(), expected.encode())
    if not (expected and pass_ok):
        auth_limiter.record_failure(ip)
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )

    auth_limiter.clear(ip)
    return credentials.username
