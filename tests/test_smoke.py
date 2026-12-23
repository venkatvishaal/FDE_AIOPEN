from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.clock import IST, freeze, now_ist
from app.config import Settings, get_settings
from app.main import app
from app.tms.client import get_tms_client
from app.tms.fake import FakeTMS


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


def test_prod_refuses_to_start_without_its_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("AUDIT_CHAIN_KEY", "")
    monkeypatch.setenv("PII_HASH_SALT", "salt")
    for loop in ("POLLER", "WRITER", "SCHEDULER"):
        monkeypatch.setenv(f"ENABLE_{loop}", "0")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="AUDIT_CHAIN_KEY"), TestClient(app):
        pass
    get_settings.cache_clear()


def test_fake_mode_never_uses_the_live_tms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMS_MODE", "fake")
    get_settings.cache_clear()
    assert isinstance(get_tms_client(), FakeTMS)
    assert get_tms_client() is get_tms_client()
    get_settings.cache_clear()
