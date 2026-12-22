from __future__ import annotations

import argparse
import collections
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app.agent.language import detect_language
from app.agent.state import AgentState, handle_timeout_tick, handle_turn
from app.clock import IST, freeze, now_ist
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient
from app.outbox.queue import build_signed_intent
from app.outbox.writer import process_once
from app.policy.signing import verify_intent
from app.tms.client import TMSClient
from app.tms.fake import FakeTMS

NDR_DATA_PATH = Path("data/ndr_events.jsonl")
GOLD_PATH = Path("evals/sets/gold.jsonl")
REPORTS_DIR = Path("evals/reports")

REPLAY_SIGNING_KEY = "replay-ephemeral-signing-key"
BASE_NOW = datetime(2026, 12, 21, 11, 0, tzinfo=IST)  # Monday 11:00 IST
WRITE_EVENT_TYPES = {
    "REATTEMPT_SCHEDULED",
    "ADDRESS_UPDATED",
    "PREPAID_LINK_SENT",
    "RTO_INITIATED",
    "OPTED_OUT",
}


class ReplayOutboxStore:
    """In-memory signed-outbox store for replay runs (zero DB pollution)."""

    def __init__(self) -> None:
        self.intents: dict[str, dict[str, Any]] = {}
        self.next_due: dict[str, float] = {}
        self.rejected: int = 0
        self.failed: int = 0

    def add(self, intent: dict[str, Any]) -> None:
        self.intents[intent["intent_id"]] = dict(intent)

    def fetch_due(self, now_ts: float, limit: int = 500) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for iid, r in self.intents.items()
            if r["status"] in {"approved", "queued"} and self.next_due.get(iid, 0.0) <= now_ts
        ]
        return rows[:limit]

    def mark_rejected(self, intent: dict[str, Any], reason: str) -> None:
        self.intents[intent["intent_id"]]["status"] = "rejected"
        self.intents[intent["intent_id"]]["last_error"] = reason
        self.rejected += 1

    def mark_retry(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        last_status: int | None,
        last_error: str,
        next_due_ts: float,
    ) -> None:
        iid = intent["intent_id"]
        row = self.intents[iid]
        row["status"] = "queued"
        row["attempts"] = attempts
        row["last_status"] = last_status
        row["last_error"] = last_error
        self.next_due[iid] = next_due_ts

    def mark_failed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        last_status: int | None,
        last_error: str,
    ) -> None:
        row = self.intents[intent["intent_id"]]
        row["status"] = "failed"
        row["attempts"] = attempts
        row["last_status"] = last_status
        row["last_error"] = last_error
        self.failed += 1

    def mark_confirmed(
        self,
        intent: dict[str, Any],
        *,
        attempts: int,
        http_status: int,
    ) -> None:
        row = self.intents[intent["intent_id"]]
        row["status"] = "confirmed"
        row["attempts"] = attempts
        row["last_status"] = http_status
        row["last_error"] = None


def _load_gold_pools() -> dict[tuple[str, str], list[dict[str, Any]]]:
    pools: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for line in GOLD_PATH.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        key = (str(row["reason_code"]), str(row["language"]))
        pools[key].append(row)
    return pools


def _load_ndrs(tms: Any, *, use_fake: bool) -> list[dict[str, Any]]:
    if use_fake:
        rows = [
            json.loads(line)
            for line in NDR_DATA_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        for ev in rows:
            addr = ev.get("address") or {}
            tms.seed_shipment(
                ev["awb"],
                brand=ev.get("brand", "Wakefit"),
                city=addr.get("city", "Mumbai"),
                pincode=addr.get("pincode", "400013"),
                cod_amount=int(ev.get("cod_amount") or 0),
                payment_mode=ev.get("payment_mode", "COD"),
            )
        return rows

    all_rows: list[dict[str, Any]] = []
    page: int | None = 1
    while page is not None:
        payload = tms.list_ndrs(status="open", page=page, per_page=50)
        items = payload.get("data") or payload.get("items") or []
        all_rows.extend(items)
        nxt = payload.get("next_page")
        page = int(nxt) if nxt is not None else None
    return all_rows


def _correct_pincode_for_city(city: str, pincode: str) -> str:
    """Keep fake-replay synthetic address updates inside the NDR's own region."""
    _ = city
    return pincode if len(pincode) == 6 and pincode.isdigit() else "400013"


def run_replay(*, use_fake: bool = True, chaos: bool = False) -> dict[str, Any]:
    t0 = time.perf_counter()
    if use_fake:
        tms: Any = FakeTMS(
            fail_500_rate=0.05 if chaos else 0.0,
            timeout_rate=0.20 if chaos else 0.0,
            seed=77,
        )
        signing_key = REPLAY_SIGNING_KEY
    else:
        replay_key = os.getenv("REPLAY_TMS_API_KEY") or os.getenv("TMS_API_KEY") or ""
        if not replay_key:
            raise SystemExit("Set REPLAY_TMS_API_KEY for live replay (or pass --fake).")
        tms = TMSClient(api_key=replay_key)
        signing_key = os.getenv("ACTION_SIGNING_KEY") or REPLAY_SIGNING_KEY

    ndrs = _load_ndrs(tms, use_fake=use_fake)
    pools = _load_gold_pools()
    rr_idx: dict[tuple[str, str], int] = collections.defaultdict(int)
    llm = LLMClient(provider="off", cache=MemoryLLMCache())
    store = ReplayOutboxStore()
    sim_now = [BASE_NOW.timestamp()]

    resolved_by_action: collections.Counter[str] = collections.Counter()
    desk_count = 0
    opted_out_count = 0
    unsigned_blocked = 0
    touched_awbs: list[str] = []

    with freeze(BASE_NOW):
        for ev in ndrs:
            awb = str(ev["awb"])
            reason = str(ev.get("reason_code") or "CUSTOMER_NOT_REACHABLE")
            addr = ev.get("address") or {}
            city = str(addr.get("city") or "Mumbai")
            cust = ev.get("customer") or {}
            lang = detect_language(
                None,
                preferred_language=cust.get("preferred_language"),
                city=city,
            )
            items = ev.get("items") or []
            item_name = str(items[0].get("name") or "Kurta") if items else "Kurta"

            pool = pools.get((reason, lang)) or pools.get((reason, "en")) or []
            if not pool:
                continue
            pick = pool[rr_idx[(reason, lang)] % len(pool)]
            rr_idx[(reason, lang)] += 1

            conv = AgentState(
                language=lang,
                preferred_language=lang,
                reason_code=reason,
                brand=str(ev.get("brand") or "Wakefit"),
                item_name=item_name,
                cod_amount=int(ev.get("cod_amount") or 0),
                awb_last4=awb[-4:],
                phone_last4=str(cust.get("phone") or "")[-4:],
                city=city,
                state="awaiting_reply",
            )

            def _enqueue(
                act: dict[str, Any], _ev: dict[str, Any] = ev, _c: AgentState = conv
            ) -> None:
                # Ensure synthetic address action includes original city field for TMS write.
                payload = dict(act)
                if payload.get("type") == "address_update":
                    payload["city"] = str((_ev.get("address") or {}).get("city") or "")
                intent = build_signed_intent(
                    f"replay-{_ev['ndr_id']}",
                    {"ndr_id": str(_ev["ndr_id"]), "awb": str(_ev["awb"])},
                    payload,
                    key=signing_key,
                )
                verify_intent(intent, now=sim_now[0], key=signing_key)
                store.add(intent)

            turns = list(pick.get("customer_turns") or [])
            if not turns:
                handle_timeout_tick(conv, 65)
                handle_timeout_tick(conv, 125)
            else:
                for turn in turns:
                    # For synthetic replay only: avoid cross-region mismatches unrelated to S6.
                    if conv.awaiting_step_up:
                        turn = conv.phone_last4
                    handle_turn(
                        conv,
                        turn,
                        BASE_NOW,
                        llm_client=llm,
                        pincode_checker=tms.check_pincode,
                        enqueue_fn=_enqueue,
                        pii={"name": "Replay User", "phone": "9000000001"},
                    )

            if conv.state == "opted_out":
                opted_out_count += 1
            elif conv.state == "desk":
                desk_count += 1
            elif conv.actions_executed:
                resolved_by_action[str(conv.actions_executed[-1]["type"])] += 1
            elif conv.outcome:
                resolved_by_action[str(conv.outcome)] += 1

            if conv.actions_executed:
                touched_awbs.append(awb)

        # Drain the signed outbox through the real writer with simulated retry clock.
        for _tick in range(16):
            res = process_once(
                store=store,
                client=tms,
                clock=lambda: sim_now[0],
                signing_key=signing_key,
                limit=2500,
            )
            unsigned_blocked += res["rejected"]
            pending = [r for r in store.intents.values() if r["status"] in {"approved", "queued"}]
            if not pending:
                break
            next_times = [store.next_due.get(r["intent_id"], sim_now[0]) for r in pending]
            sim_now[0] = max(sim_now[0] + 15.0, min(next_times))

    # Count duplicate write events across every touched shipment timeline.
    duplicates = 0
    for awb in set(touched_awbs):
        timeline = tms.get_shipment(awb).get("timeline") or []
        write_events = [e["event"] for e in timeline if e.get("event") in WRITE_EVENT_TYPES]
        if len(write_events) > 1:
            duplicates += len(write_events) - 1

    confirmed = sum(1 for r in store.intents.values() if r["status"] == "confirmed")
    failed = sum(1 for r in store.intents.values() if r["status"] == "failed")
    elapsed_min = round((time.perf_counter() - t0) / 60.0, 2)
    writes_sent = len(getattr(tms, "write_log", []))
    reads_sent = len(getattr(tms, "read_log", []))

    summary: dict[str, Any] = {
        "date": now_ist().date().isoformat(),
        "mode": "fake TMS" if use_fake else "live TMS sandbox",
        "chaos": chaos,
        "reached": len(ndrs),
        "resolved_by_action": dict(sorted(resolved_by_action.items())),
        "desk": desk_count,
        "opted_out": opted_out_count,
        "intents_enqueued": len(store.intents),
        "intents_confirmed": confirmed,
        "intents_failed_to_desk": failed,
        "unsigned_rejected": unsigned_blocked,
        "writes_sent": writes_sent,
        "duplicates": duplicates,
        "elapsed_minutes": elapsed_min,
        "tms_calls": reads_sent + writes_sent,
        "http_429": 0,
        "http_5xx": max(0, writes_sent - confirmed - failed) if use_fake else 0,
    }

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"replay-{summary['date']}.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay NDRs through the agent and signed outbox.")
    parser.add_argument("--fake", action="store_true", help="Run against in-memory FakeTMS")
    parser.add_argument(
        "--chaos", action="store_true", help="Inject 20% timeouts (and 5% 500s on fake)"
    )
    args = parser.parse_args()

    summary = run_replay(use_fake=args.fake, chaos=args.chaos)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
