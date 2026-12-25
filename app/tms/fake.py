from __future__ import annotations

import json
import random
import re
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from app.clock import now_ist

GOLD_PATH = Path("evals/sets/gold.jsonl")


def _load_gold_rejected_pincodes(path: Path = GOLD_PATH) -> set[str]:
    rejected: set[str] = set()
    if not path.exists():
        return rejected
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        bad = (row.get("gold") or {}).get("must_reject_pincode")
        if bad:
            rejected.add(str(bad))
    return rejected


class FakeTMS:
    """In-memory TMS sandbox matching TMSClient interface with idempotency and fault injection."""

    def __init__(
        self,
        *,
        fail_500_rate: float = 0.0,
        timeout_rate: float = 0.0,
        lost_reply_rate: float = 0.0,
        seed: int = 42,
        rejected_pincodes: set[str] | None = None,
    ) -> None:
        self.fail_500_rate = fail_500_rate
        self.timeout_rate = timeout_rate
        self.lost_reply_rate = lost_reply_rate  # the write is saved, then its reply times out
        self.faults: Counter[str] = Counter()
        self._rng = random.Random(seed)
        self.rejected_pincodes = (
            set(rejected_pincodes)
            if rejected_pincodes is not None
            else _load_gold_rejected_pincodes()
        )
        self.ndrs: dict[str, dict[str, Any]] = {}
        self.shipments: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, tuple[int, dict[str, Any]]] = {}
        self.write_log: list[dict[str, Any]] = []
        self.read_log: list[str] = []
        self.webhooks: list[dict[str, Any]] = []
        self._scripted_write_outcomes: list[str | int] = []

    def seed_shipment(
        self,
        awb: str,
        *,
        brand: str = "Wakefit",
        city: str = "Mumbai",
        pincode: str = "400013",
        cod_amount: int = 499,
        payment_mode: str = "COD",
    ) -> None:
        self.shipments[awb] = {
            "awb": awb,
            "brand": brand,
            "status": "NDR",
            "payment_mode": payment_mode,
            "cod_amount": cod_amount,
            "address": {"line1": "101 Main Rd", "city": city, "pincode": pincode},
            "next_attempt": None,
            "payment_link": None,
            "opted_out": False,
            "timeline": [
                {
                    "at": now_ist().isoformat(),
                    "event": "DELIVERY_FAILED",
                    "detail": "CUSTOMER_NOT_REACHABLE",
                }
            ],
        }

    def script_write_outcomes(self, outcomes: list[str | int]) -> None:
        """Queue deterministic write outcomes ('timeout', 500, 200) for tests."""
        self._scripted_write_outcomes.extend(outcomes)

    def _maybe_inject_fault(self, method: str, url: str) -> None:
        req = httpx.Request(method, f"https://fake.tms{url}")
        if self._scripted_write_outcomes:
            outcome = self._scripted_write_outcomes.pop(0)
            if outcome == "timeout":
                self.faults["timeout"] += 1
                raise httpx.ReadTimeout("Simulated TMS timeout", request=req)
            if isinstance(outcome, int) and outcome >= 500:
                self.faults["http_5xx"] += 1
                resp = httpx.Response(outcome, json={"error": "simulated_5xx"}, request=req)
                raise httpx.HTTPStatusError(
                    f"Server error {outcome}",
                    request=req,
                    response=resp,
                )
            return

        roll = self._rng.random()
        if roll < self.timeout_rate:
            self.faults["timeout"] += 1
            raise httpx.ReadTimeout("Simulated TMS timeout", request=req)
        if roll < self.timeout_rate + self.fail_500_rate:
            self.faults["http_5xx"] += 1
            resp = httpx.Response(500, json={"error": "simulated_500"}, request=req)
            raise httpx.HTTPStatusError("Server error 500", request=req, response=resp)

    def _ensure_shipment(self, awb: str) -> dict[str, Any]:
        if awb not in self.shipments:
            self.seed_shipment(awb)
        return self.shipments[awb]

    def _execute_write(
        self,
        op: str,
        awb: str,
        idempotency_key: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        url = f"/v1/shipments/{awb}/{op}"
        self.write_log.append(
            {"op": op, "awb": awb, "idempotency_key": idempotency_key, "payload": dict(payload)}
        )
        self._maybe_inject_fault("POST", url)

        if idempotency_key in self._idempotency:
            return self._idempotency[idempotency_key]

        ship = self._ensure_shipment(awb)
        ts = now_ist().isoformat()

        if op == "reattempt":
            ship["status"] = "REATTEMPT_SCHEDULED"
            ship["next_attempt"] = {"date": payload["date"], "slot": payload["slot"]}
            detail = f"{payload['date']} {payload['slot']}: {payload.get('note', '')}"
            ship["timeline"].append({"at": ts, "event": "REATTEMPT_SCHEDULED", "detail": detail})
        elif op == "address":
            ship["address"] = {
                "line1": payload["line1"],
                "landmark": payload.get("landmark"),
                "city": payload.get("city", ship["address"]["city"]),
                "pincode": payload["pincode"],
            }
            ship["status"] = "ADDRESS_UPDATED"
            ship["timeline"].append({"at": ts, "event": "ADDRESS_UPDATED", "detail": "updated"})
        elif op == "payment-mode":
            ship["payment_mode"] = "PREPAID_PENDING"  # as the real sandbox answers
            ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
            ship["timeline"].append({"at": ts, "event": "PREPAID_LINK_SENT", "detail": "prepaid"})
        elif op == "rto":
            ship["status"] = "RTO"
            ship["timeline"].append(
                {"at": ts, "event": "RTO_INITIATED", "detail": payload["reason"]}
            )
        elif op == "opt-out":
            ship["opted_out"] = True
            ship["timeline"].append({"at": ts, "event": "OPTED_OUT", "detail": "customer_stop"})

        result = (
            200,
            {
                "awb": ship["awb"],
                "status": ship["status"],
                "next_attempt": ship["next_attempt"],
                "address": dict(ship["address"]),
                "payment_mode": ship["payment_mode"],
                "payment_link": ship["payment_link"],
                "opted_out": ship["opted_out"],
            },
        )
        self._idempotency[idempotency_key] = result
        if self.lost_reply_rate and self._rng.random() < self.lost_reply_rate:
            self.faults["lost_reply"] += 1
            raise httpx.ReadTimeout(
                "Simulated lost reply", request=httpx.Request("POST", f"https://fake.tms{url}")
            )
        return result

    def list_ndrs(
        self,
        *,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
        awb: str | None = None,
    ) -> dict[str, Any]:
        self.read_log.append(f"GET /v1/ndr?status={status}&page={page}")
        items = list(self.ndrs.values())
        if awb:
            items = [i for i in items if i.get("awb") == awb]
        start = (page - 1) * per_page
        chunk = items[start : start + per_page]
        next_page = page + 1 if start + per_page < len(items) else None
        return {
            "data": chunk,
            "page": page,
            "per_page": per_page,
            "total": len(items),
            "next_page": next_page,
        }

    def get_shipment(self, awb: str) -> dict[str, Any]:
        self.read_log.append(f"GET /v1/shipments/{awb}")
        ship = self._ensure_shipment(awb)
        return json.loads(json.dumps(ship))

    def check_pincode(self, pincode: str) -> dict[str, Any]:
        self.read_log.append(f"GET /v1/pincodes/{pincode}")
        valid = bool(re.fullmatch(r"\d{6}", pincode))
        serviceable = valid and pincode not in self.rejected_pincodes
        return {"pincode": pincode, "valid": valid, "serviceable": serviceable}

    def reattempt(
        self,
        awb: str,
        date: str,
        slot: str,
        *,
        note: str = "Customer confirmed via NDR chat",
        idempotency_key: str,
    ) -> tuple[int, dict[str, Any]]:
        return self._execute_write(
            "reattempt", awb, idempotency_key, {"date": date, "slot": slot, "note": note}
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
        return self._execute_write(
            "address",
            awb,
            idempotency_key,
            {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode},
        )

    def switch_prepaid(self, awb: str, *, idempotency_key: str) -> tuple[int, dict[str, Any]]:
        return self._execute_write("payment-mode", awb, idempotency_key, {"mode": "prepaid"})

    def rto(self, awb: str, reason: str, *, idempotency_key: str) -> tuple[int, dict[str, Any]]:
        return self._execute_write("rto", awb, idempotency_key, {"reason": reason})

    def opt_out(self, awb: str, *, idempotency_key: str) -> tuple[int, dict[str, Any]]:
        return self._execute_write("opt-out", awb, idempotency_key, {})

    def register_webhook(self, url: str) -> dict[str, Any]:
        entry = {"url": url}
        self.webhooks.append(entry)
        return {"ok": True, **entry}

    def create_sandbox_ndr(
        self,
        reason_code: str,
        language: str,
        customer_name: str,
    ) -> dict[str, Any]:
        idx = len(self.ndrs) + 1
        ndr_id = f"NDRFAKE{idx:05d}"
        awb = f"DLVFAKE{100000 + idx}"
        event = {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": "Wakefit",
            "reason_code": reason_code,
            "attempt_no": 1,
            "attempted_at": now_ist().isoformat(),
            "payment_mode": "COD",
            "cod_amount": 499,
            "customer": {
                "name": customer_name,
                "phone": "9000000001",
                "preferred_language": language,
            },
            "address": {"line1": "1 Fake St", "city": "Mumbai", "pincode": "400013"},
            "items": [{"sku": "SKU1", "name": "Kurta", "qty": 1}],
        }
        self.ndrs[ndr_id] = event
        self.seed_shipment(awb)
        return event
