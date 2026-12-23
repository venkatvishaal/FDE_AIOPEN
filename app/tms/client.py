from __future__ import annotations

import random
import time
from functools import lru_cache
from typing import Any

import httpx

from app.config import get_settings
from app.tms import paths
from app.tms.bucket import TokenBucket
from app.tms.fake import FakeTMS

READ_BACKOFF_SECONDS = (0.5, 1.0, 2.0)

_default_bucket: TokenBucket | None = None


def get_default_bucket() -> TokenBucket:
    """Return the process-wide shared token bucket for all TMS reads and writes."""
    global _default_bucket
    if _default_bucket is None:
        settings = get_settings()
        _default_bucket = TokenBucket(rate_per_min=float(settings.TMS_RATE_PER_MIN))
    return _default_bucket


def _parse_retry_after(resp: httpx.Response) -> float:
    raw = resp.headers.get("Retry-After", "0")
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


class TMSClient:
    """Typed httpx client for Dellivery TMS.

    - All reads and writes go through the shared TokenBucket.
    - Reads retry 5xx up to 3 times with backoff 0.5, 1, 2 s + jitter.
    - Writes do NOT retry here; the outbox writer owns write retries.
    - Timeout is 10 s.
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 10.0,
        bucket: TokenBucket | None = None,
        sleep_fn: Any = time.sleep,
        jitter_fn: Any = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.TMS_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.TMS_API_KEY
        self.timeout = timeout
        self.bucket = bucket if bucket is not None else get_default_bucket()
        self._sleep = sleep_fn
        self._jitter = jitter_fn if jitter_fn is not None else (lambda: random.uniform(0.0, 0.25))
        self._transport = transport

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if extra:
            headers.update(extra)
        return headers

    def _get_json(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(len(READ_BACKOFF_SECONDS) + 1):
            self.bucket.acquire_sync()
            try:
                with httpx.Client(
                    base_url=self.base_url,
                    timeout=self.timeout,
                    transport=self._transport,
                ) as client:
                    resp = client.get(path, params=params, headers=self._headers())
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < len(READ_BACKOFF_SECONDS):
                    self._sleep(READ_BACKOFF_SECONDS[attempt] + float(self._jitter()))
                    continue
                raise

            if resp.status_code == 429:
                self.bucket.on_429(_parse_retry_after(resp))
                resp.raise_for_status()
            if 500 <= resp.status_code < 600:
                last_exc = httpx.HTTPStatusError(
                    f"Server error {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
                if attempt < len(READ_BACKOFF_SECONDS):
                    self._sleep(READ_BACKOFF_SECONDS[attempt] + float(self._jitter()))
                    continue
                resp.raise_for_status()

            resp.raise_for_status()
            return dict(resp.json())

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("GET failed unexpectedly")

    def _post_write(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        """Single write attempt through the bucket. Never retries inside the client."""
        self.bucket.acquire_sync()
        with httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            transport=self._transport,
        ) as client:
            resp = client.post(
                path,
                json=payload,
                headers=self._headers({"Idempotency-Key": idempotency_key}),
            )
        if resp.status_code == 429:
            self.bucket.on_429(_parse_retry_after(resp))
        resp.raise_for_status()
        return resp.status_code, dict(resp.json())

    def list_ndrs(
        self,
        *,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
        awb: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"status": status, "page": page, "per_page": per_page}
        if awb:
            params["awb"] = awb
        return self._get_json(paths.NDR_LIST, params=params)

    def get_shipment(self, awb: str) -> dict[str, Any]:
        return self._get_json(paths.SHIPMENT.format(awb=awb))

    def check_pincode(self, pincode: str) -> dict[str, Any]:
        return self._get_json(paths.PINCODE.format(pincode=pincode))

    def reattempt(
        self,
        awb: str,
        date: str,
        slot: str,
        *,
        note: str = "Customer confirmed via NDR chat",
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        return self._post_write(
            paths.REATTEMPT.format(awb=awb),
            {"date": date, "slot": slot, "note": note},
            idempotency_key=idempotency_key,
        )

    def update_address(
        self,
        awb: str,
        line1: str,
        landmark: str | None,
        city: str,
        pincode: str,
        *,
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        return self._post_write(
            paths.ADDRESS.format(awb=awb),
            {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode},
            idempotency_key=idempotency_key,
        )

    def switch_prepaid(self, awb: str, *, idempotency_key: str) -> tuple[int, dict[str, Any]]:
        return self._post_write(
            paths.PAYMENT_MODE.format(awb=awb),
            {"mode": "prepaid"},
            idempotency_key=idempotency_key,
        )

    def rto(self, awb: str, reason: str, *, idempotency_key: str) -> tuple[int, dict[str, Any]]:
        return self._post_write(
            paths.RTO.format(awb=awb),
            {"reason": reason},
            idempotency_key=idempotency_key,
        )

    def opt_out(self, awb: str, *, idempotency_key: str) -> tuple[int, dict[str, Any]]:
        return self._post_write(
            paths.OPT_OUT.format(awb=awb),
            {},
            idempotency_key=idempotency_key,
        )

    def register_webhook(self, url: str) -> dict[str, Any]:
        self.bucket.acquire_sync()
        with httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            transport=self._transport,
        ) as client:
            resp = client.post(paths.WEBHOOKS, json={"url": url}, headers=self._headers())
        if resp.status_code == 429:
            self.bucket.on_429(_parse_retry_after(resp))
        resp.raise_for_status()
        return dict(resp.json())

    def create_sandbox_ndr(
        self,
        reason_code: str,
        language: str,
        customer_name: str,
    ) -> dict[str, Any]:
        self.bucket.acquire_sync()
        with httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            transport=self._transport,
        ) as client:
            resp = client.post(
                paths.SANDBOX_NDR,
                json={
                    "reason_code": reason_code,
                    "language": language,
                    "customer_name": customer_name,
                },
                headers=self._headers(),
            )
        if resp.status_code == 429:
            self.bucket.on_429(_parse_retry_after(resp))
        resp.raise_for_status()
        return dict(resp.json())


@lru_cache(maxsize=1)
def _shared_fake() -> FakeTMS:
    """One fake for the whole process, so it remembers bookings and used keys."""
    return FakeTMS()


def get_tms_client() -> TMSClient | FakeTMS:
    """Return FakeTMS when TMS_MODE=fake, otherwise the live TMSClient."""
    if get_settings().TMS_MODE == "fake":
        return _shared_fake()
    return TMSClient()
