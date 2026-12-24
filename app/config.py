from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_ENV: Literal["local", "prod"] = "local"
    BASE_URL: str = "http://localhost:8000"

    # Supabase Postgres, both through the shared pooler (the direct host is IPv6-only).
    # DATABASE_URL: transaction mode, port 6543, for app traffic.
    # DATABASE_URL_UNPOOLED: session mode, port 5432, for migrations.
    DATABASE_URL: str = ""
    DATABASE_URL_UNPOOLED: str = ""

    # Dellivery TMS sandbox
    TMS_MODE: Literal["live", "fake"] = "live"
    TMS_BASE_URL: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    TMS_API_KEY: str = ""
    TMS_RATE_PER_MIN: int = 28

    # Signing and hashing
    ACTION_SIGNING_KEY: str = ""
    PII_HASH_SALT: str = ""
    AUDIT_CHAIN_KEY: str = ""

    # Language model
    LLM_PROVIDER: Literal["gemini", "ollama", "off"] = "gemini"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    OLLAMA_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "qwen3:4b"
    LLM_DAILY_CALL_CAP: int = 200  # per model

    # Speech service for scripts/make_voice.py. Local only, never set on Render.
    SARVAM_API_KEY: str = ""

    # Desk console login
    # Off lets anyone with the link read and act on the desk. For testing only.
    DESK_LOGIN: bool = True
    DESK_USER: str = "desk"
    DESK_PASSWORD: str = ""
    # One login per desk agent, as JSON: {"asha": "password"}. Takeover locks need this.
    DESK_USERS: dict[str, str] = {}
    # Login "judge", printed on the public landing page. Empty turns it off.
    JUDGE_PASSWORD: str = ""
    ADMIN_TOKEN: str = ""
    WEBHOOK_PATH_TOKEN: str = ""

    # Conversation timing (minutes)
    REMINDER_AFTER_MIN: int = 60
    HANDOFF_AFTER_MIN: int = 120

    # POST /api/eval/conversations for the judges' test customers; 404 while off
    ENABLE_EVAL_HOOKS: bool = False

    # Allowed payment link domains (comma-separated)
    ALLOWED_PAYMENT_DOMAINS: str = ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
