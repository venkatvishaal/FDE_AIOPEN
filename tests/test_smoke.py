from __future__ import annotations

from datetime import datetime, timedelta

from app.clock import IST, freeze, now_ist
from app.config import Settings


def test_settings_fields_present() -> None:
    expected = {
        "APP_ENV",
        "BASE_URL",
        "DATABASE_URL",
        "DATABASE_URL_UNPOOLED",
        "TMS_MODE",
        "TMS_BASE_URL",
        "TMS_API_KEY",
        "TMS_RATE_PER_MIN",
        "ACTION_SIGNING_KEY",
        "PII_HASH_SALT",
        "AUDIT_CHAIN_KEY",
        "LLM_PROVIDER",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "OLLAMA_URL",
        "OLLAMA_MODEL",
        "LLM_DAILY_CALL_CAP",
        "DESK_USER",
        "DESK_PASSWORD",
        "ADMIN_TOKEN",
        "WEBHOOK_PATH_TOKEN",
        "REMINDER_AFTER_MIN",
        "HANDOFF_AFTER_MIN",
        "ALLOWED_PAYMENT_DOMAINS",
    }
    assert expected.issubset(set(Settings.model_fields))


def test_now_ist_offset() -> None:
    assert now_ist().utcoffset() == timedelta(hours=5, minutes=30)


def test_freeze_ist() -> None:
    target = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    with freeze(target):
        assert now_ist() == target
