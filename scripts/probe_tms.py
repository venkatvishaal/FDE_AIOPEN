from __future__ import annotations

import argparse
import re
import time
import uuid
from datetime import timedelta
from typing import Any

import httpx

from app.clock import now_ist
from app.config import get_settings


def _mask_last2(val: str) -> str:
    if len(val) <= 2:
        return "*" * len(val)
    return "*" * (len(val) - 2) + val[-2:]


def mask_pii(obj: Any) -> Any:
    """Recursively mask customer name and phone to the last 2 characters."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = k.lower()
            if kl in {"phone", "name", "customer_name", "customer_phone"} and isinstance(v, str):
                out[k] = _mask_last2(v)
            elif kl in {"line1", "address_line1"} and isinstance(v, str):
                out[k] = "<masked_addr>"
            else:
                out[k] = mask_pii(v)
        return out
    if isinstance(obj, list):
        return [mask_pii(item) for item in obj]
    return obj


def _next_valid_date() -> str:
    d = now_ist().date() + timedelta(days=1)
    if d.weekday() == 6:  # Sunday
        d += timedelta(days=1)
    return d.isoformat()


def _discover_paths(client: httpx.Client) -> dict[str, Any]:
    resp = client.get("/")
    text = resp.text
    endpoints = sorted(set(re.findall(r"/v1/[a-zA-Z0-9_/{}-]+", text)))
    return {
        "status": resp.status_code,
        "content_type": resp.headers.get("content-type", ""),
        "endpoints_found": endpoints,
        "snippet": text[:2500],
    }


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return mask_pii(resp.json())
    except Exception:
        return resp.text[:500]


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe the Dellivery TMS sandbox.")
    parser.add_argument("--discover-only", action="store_true", help="Only fetch docs page /")
    parser.add_argument("--list-only", action="store_true", help="Only call GET /v1/ndr?page=1")
    parser.add_argument(
        "--reattempt-subpath",
        default="",
        help="Confirmed reattempt sub-path under /v1/shipments/{awb}/",
    )
    parser.add_argument(
        "--skip-load",
        action="store_true",
        help="Skip the 50-call 5xx measurement loop",
    )
    parser.add_argument(
        "--load-calls",
        type=int,
        default=50,
        help="Number of GET calls for 5xx test",
    )
    args = parser.parse_args()

    settings = get_settings()
    if not settings.TMS_API_KEY:
        raise SystemExit("TMS_API_KEY is empty in .env")

    headers = {"Authorization": f"Bearer {settings.TMS_API_KEY}"}
    with httpx.Client(
        base_url=settings.TMS_BASE_URL.rstrip("/"),
        headers=headers,
        timeout=30.0,
    ) as client:
        if args.discover_only:
            print("DOCS PAGE:", _discover_paths(client))
            return

        r_list = client.get("/v1/ndr", params={"status": "open", "page": 1})
        list_body = _safe_json(r_list)
        print(f"GET /v1/ndr?status=open&page=1 -> {r_list.status_code}")
        if isinstance(list_body, dict):
            items = list_body.get("items") or list_body.get("data") or list_body.get("ndrs") or []
            trimmed = {k: v for k, v in list_body.items() if k not in {"items", "data", "ndrs"}}
            trimmed["count"] = len(items)
            trimmed["sample_first"] = items[0] if items else None
            print("LIST RESPONSE (trimmed, masked):", trimmed)
        else:
            items = []
            print("LIST RESPONSE:", list_body)

        if args.list_only:
            return

        if not items:
            print("No NDR items found on page 1; stopping.")
            return

        first = items[0]
        awb = first.get("awb")
        pincode = (first.get("address") or {}).get("pincode") or first.get("pincode")
        print(f"Selected first NDR: ndr_id={first.get('ndr_id')} awb={awb} pincode={pincode}")

        if awb:
            r_ship = client.get(f"/v1/shipments/{awb}")
            print(f"GET /v1/shipments/{awb} -> {r_ship.status_code}")
            print("SHIPMENT RESPONSE (masked):", _safe_json(r_ship))

        if pincode:
            r_pin_ok = client.get(f"/v1/pincodes/{pincode}")
            print(f"GET /v1/pincodes/{pincode} -> {r_pin_ok.status_code} {_safe_json(r_pin_ok)}")

        r_pin_bad = client.get("/v1/pincodes/41102")
        print(f"GET /v1/pincodes/41102 -> {r_pin_bad.status_code} {_safe_json(r_pin_bad)}")

        if args.reattempt_subpath and awb:
            sub = args.reattempt_subpath.strip("/")
            path = f"/v1/shipments/{awb}/{sub}"
            idem_key = f"probe-{uuid.uuid4()}"
            payload = {
                "date": _next_valid_date(),
                "slot": "morning",
                "note": "phase-00 probe",
            }
            print(f"POST {path} payload={payload} Idempotency-Key={idem_key}")
            r1 = client.post(path, json=payload, headers={"Idempotency-Key": idem_key})
            b1 = _safe_json(r1)
            print(f"  Attempt 1 -> {r1.status_code} {b1}")

            r2 = client.post(path, json=payload, headers={"Idempotency-Key": idem_key})
            b2 = _safe_json(r2)
            print(f"  Attempt 2 (same key) -> {r2.status_code} {b2}")
            print(f"  Same status={r1.status_code == r2.status_code} same_body={b1 == b2}")

            r_after = client.get(f"/v1/shipments/{awb}")
            print(f"GET /v1/shipments/{awb} (after) -> {r_after.status_code}")
            print("SHIPMENT AFTER (masked):", _safe_json(r_after))

        if not args.skip_load:
            interval = 60.0 / 25.0  # 25 req/min
            status_counts: dict[str, int] = {}
            five_xx = 0
            print(f"Starting {args.load_calls} GET /v1/ndr?page=1 calls at 25 req/min...")
            t_start = time.monotonic()
            for i in range(args.load_calls):
                target = t_start + i * interval
                sleep_for = target - time.monotonic()
                if sleep_for > 0:
                    time.sleep(sleep_for)
                try:
                    rr = client.get("/v1/ndr", params={"status": "open", "page": 1})
                    code = str(rr.status_code)
                    if 500 <= rr.status_code < 600:
                        five_xx += 1
                except httpx.HTTPError as exc:
                    code = f"ERR:{type(exc).__name__}"
                status_counts[code] = status_counts.get(code, 0) + 1
            print(f"LOAD TEST DONE: calls={args.load_calls} 5xx={five_xx} counts={status_counts}")


if __name__ == "__main__":
    main()
