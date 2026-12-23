from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent.scheduler import scheduler_loop
from app.chat.eval_hooks import router as eval_router
from app.chat.routes import router as chat_router
from app.config import get_settings
from app.db.conn import check_db, close_pool
from app.db.repo import reset_sample_chats
from app.desk.routes import router as desk_router
from app.llm.cache import PostgresLLMCache
from app.logging import configure_logging
from app.outbox.writer import writer_loop
from app.security import audit
from app.security.headers import SecurityHeadersMiddleware
from app.tms.poller import run_once
from app.tms.webhook import router as webhook_router

logger = logging.getLogger(__name__)

_tms_status: Literal["ok", "degraded"] = "ok"


def set_tms_status(status: Literal["ok", "degraded"]) -> None:
    global _tms_status
    _tms_status = status


def get_tms_status() -> Literal["ok", "degraded"]:
    return _tms_status


async def _resilient_poll_loop(interval_seconds: int = 60) -> None:
    """Wrapper that marks /health tms='degraded' when a poll cycle fails."""
    while True:
        try:
            await asyncio.to_thread(run_once)
            set_tms_status("ok")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(json.dumps({"event": "poll_error", "error": type(exc).__name__}))
            if not isinstance(exc, psycopg.Error):  # /health reports the database on its own
                set_tms_status("degraded")
        await asyncio.sleep(interval_seconds)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    poller_task: asyncio.Task[None] | None = None
    writer_task: asyncio.Task[None] | None = None
    scheduler_task: asyncio.Task[None] | None = None
    settings = get_settings()
    missing = [k for k in ("AUDIT_CHAIN_KEY", "PII_HASH_SALT") if not getattr(settings, k)]
    if settings.APP_ENV == "prod" and missing:
        raise RuntimeError(f"Set these before starting in prod: {', '.join(missing)}")
    if os.getenv("ENABLE_POLLER", "1") != "0":
        poller_task = asyncio.create_task(_resilient_poll_loop(interval_seconds=60))
    if os.getenv("ENABLE_WRITER", "1") != "0":
        writer_task = asyncio.create_task(writer_loop(interval_seconds=2.0))
    if os.getenv("ENABLE_SCHEDULER", "1") != "0":
        scheduler_task = asyncio.create_task(scheduler_loop(interval_seconds=60.0))
    try:
        yield
    finally:
        for task in (scheduler_task, writer_task, poller_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        close_pool()


configure_logging()
app = FastAPI(title="Dellivery NDR rescue desk", lifespan=lifespan)
app.add_middleware(SecurityHeadersMiddleware)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(chat_router)
app.include_router(eval_router)
app.include_router(desk_router)
app.include_router(webhook_router)


def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
    expected = get_settings().ADMIN_TOKEN
    if not expected or not hmac.compare_digest((x_admin_token or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


@app.get("/admin/audit/verify", dependencies=[Depends(require_admin)])
def admin_audit_verify() -> dict[str, object]:
    return audit.verify_db()


@app.post("/admin/reset-demo", dependencies=[Depends(require_admin)])
def admin_reset_demo() -> dict[str, int]:
    count = reset_sample_chats()
    audit.append("demo_reset", "samples", {"count": count}, actor="admin")
    return {"reset": count}


@app.exception_handler(psycopg.OperationalError)
async def handle_db_error(_request: Request, _exc: psycopg.OperationalError) -> PlainTextResponse:
    return PlainTextResponse(
        "Database temporarily unavailable. Please try again shortly.",
        status_code=503,
    )


class HealthResponse(BaseModel):
    ok: bool
    db: Literal["ok", "down"]
    tms: Literal["ok", "degraded"]
    llm: Literal["gemini", "ollama", "off"]
    llm_calls_today: int


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    settings = get_settings()
    db_ok = check_db()
    tms_stat = get_tms_status()
    return HealthResponse(
        ok=db_ok and tms_stat == "ok",
        db="ok" if db_ok else "down",
        tms=tms_stat,
        llm=settings.LLM_PROVIDER,
        llm_calls_today=PostgresLLMCache().count_today() if db_ok else 0,
    )
