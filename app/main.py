from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.chat.routes import router as chat_router
from app.config import get_settings
from app.db.conn import check_db
from app.tms.poller import poll_loop


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    poller_task: asyncio.Task[None] | None = None
    if os.getenv("ENABLE_POLLER", "1") != "0":
        poller_task = asyncio.create_task(poll_loop(interval_seconds=60))
    try:
        yield
    finally:
        if poller_task is not None:
            poller_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poller_task


app = FastAPI(title="Dellivery NDR rescue desk", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(chat_router)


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
    return HealthResponse(
        ok=db_ok,
        db="ok" if db_ok else "down",
        tms="ok",
        llm=settings.LLM_PROVIDER,
        llm_calls_today=0,
    )
