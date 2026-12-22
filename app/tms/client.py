from __future__ import annotations

from typing import Any

import httpx

from app.config import get_settings
from app.tms import paths


class TMSClient:
    """Plain httpx client for the Dellivery TMS sandbox (retries/bucket added in phase 02)."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.TMS_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.TMS_API_KEY
        self.timeout = timeout

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if extra:
            headers.update(extra)
        return headers

    def list_ndrs(
        self,
        *,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.get(
                paths.NDR_LIST,
                params={"status": status, "page": page, "per_page": per_page},
                headers=self._headers(),
            )
            resp.raise_for_status()
            return dict(resp.json())

    def get_shipment(self, awb: str) -> dict[str, Any]:
        url = paths.SHIPMENT.format(awb=awb)
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.get(url, headers=self._headers())
            resp.raise_for_status()
            return dict(resp.json())

    def reattempt(
        self,
        awb: str,
        date: str,
        slot: str,
        *,
        note: str = "Customer confirmed via NDR chat",
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        url = paths.REATTEMPT.format(awb=awb)
        payload = {"date": date, "slot": slot, "note": note}
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.post(
                url,
                json=payload,
                headers=self._headers({"Idempotency-Key": idempotency_key}),
            )
            resp.raise_for_status()
            return resp.status_code, dict(resp.json())
