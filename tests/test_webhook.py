from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from app.tms import webhook


def test_webhook_rejects_bad_token(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("WEBHOOK_PATH_TOKEN", "secret-hook-token")

    from app.config import get_settings

    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as client:
        r = client.post("/webhooks/tms/wrong-token", json={"awb": "DLV1"})
        assert r.status_code == 404


def test_webhook_forged_body_ignored_and_triggers_tms_reread(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_POLLER", "0")
    monkeypatch.setenv("ENABLE_WRITER", "0")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("WEBHOOK_PATH_TOKEN", "secret-hook-token")

    from app.config import get_settings

    get_settings.cache_clear()

    synced_awbs: list[str] = []
    upserted_events: list[dict[str, Any]] = []

    class FakeClient:
        def list_ndrs(self, *, status: str = "open", page: int = 1, per_page: int = 50, awb: str):
            synced_awbs.append(awb)
            return {
                "data": [
                    {
                        "ndr_id": "NDRTRUE1",
                        "awb": awb,
                        "address": {"line1": "TRUE ADDRESS", "city": "Mumbai", "pincode": "400013"},
                    }
                ]
            }

    monkeypatch.setattr(webhook, "get_tms_client", lambda: FakeClient())
    monkeypatch.setattr(
        webhook,
        "upsert_ndr_batch",
        lambda items, **_kw: (upserted_events.extend(items), (len(items), 0))[1],
    )

    from app.main import app

    with TestClient(app) as client:
        # Forged body tries to inject a hijacked address, which must not be trusted.
        r = client.post(
            "/webhooks/tms/secret-hook-token",
            json={
                "event": "ndr.created",
                "awb": "DLVREAL99",
                "address": {"line1": "ATTACKER ADDRESS", "pincode": "999999"},
            },
        )
        assert r.status_code == 202
        assert r.json() == {"accepted": True, "awb": "DLVREAL99"}

    assert synced_awbs == ["DLVREAL99"]
    assert len(upserted_events) == 1
    assert upserted_events[0]["address"]["line1"] == "TRUE ADDRESS"
