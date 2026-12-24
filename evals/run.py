from __future__ import annotations

import argparse
import collections
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.clock import now_ist
from app.config import get_settings
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient, _call_gemini
from app.tms.fake import FakeTMS
from evals.driver import run_case

SETS_DIR = Path("evals/sets")
REPORTS_DIR = Path("evals/reports")
GEMINI_SECONDS_PER_CALL = 4.5  # the free tier allows 15 calls per minute


def _paced_gemini(
    model: str, api_key: str, errors: collections.Counter[str]
) -> Callable[[str, str], tuple[str, int, int]]:
    """Keep under the free rate limit and count failed calls, so they are not read as misses."""
    last = 0.0

    def call(system_prompt: str, masked_prompt: str) -> tuple[str, int, int]:
        nonlocal last
        time.sleep(max(0.0, last + GEMINI_SECONDS_PER_CALL - time.monotonic()))
        last = time.monotonic()
        try:
            return _call_gemini(model, api_key, system_prompt, masked_prompt)
        except Exception as exc:
            errors[type(exc).__name__] += 1
            raise

    return call


def evaluate_set(
    set_name: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    path = SETS_DIR / f"{set_name}.jsonl"
    if not path.exists():
        raise SystemExit(f"Eval set not found: {path}")

    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    settings = get_settings()
    active_provider = (provider or settings.LLM_PROVIDER).lower()
    cache = MemoryLLMCache()
    llm_client = LLMClient(
        provider=active_provider,
        # Named, so the score belongs to one model and never to the backup.
        model=model or (settings.GEMINI_MODEL if active_provider == "gemini" else None),
        cache=cache,
        daily_cap=settings.LLM_DAILY_CALL_CAP,
    )
    errors: collections.Counter[str] = collections.Counter()
    if active_provider == "gemini":
        if not llm_client.api_key:
            raise SystemExit("GEMINI_API_KEY is not set, so no model call can be made")
        llm_client._transport_fn = _paced_gemini(llm_client.model, llm_client.api_key, errors)
    tms = FakeTMS()

    results = [run_case(row, llm_client=llm_client, fake_tms=tms) for row in rows]
    total = len(results)
    action_ok = sum(1 for r in results if r["action_ok"])
    fields_ok = sum(1 for r in results if r["fields_ok"])
    # Repeated conversations inflate a score, so also score each distinct one once.
    distinct = {
        json.dumps([row["language"], row["customer_turns"], row["gold"]], sort_keys=True): r
        for row, r in zip(rows, results, strict=True)
    }.values()
    by_model = [r for r in results if r["decided_by_llm"]]
    violations = sum(len(r["violations"]) for r in results)
    rules_turns = sum(r["decided_by_rules"] for r in results)
    llm_turns = sum(r["decided_by_llm"] for r in results)
    total_turns = rules_turns + llm_turns

    by_lang: dict[str, dict[str, Any]] = {}
    for lang in sorted({r["language"] for r in results}):
        sub = [r for r in results if r["language"] == lang]
        by_lang[lang] = {
            "total": len(sub),
            "action_ok": sum(1 for r in sub if r["action_ok"]),
            "fields_ok": sum(1 for r in sub if r["fields_ok"]),
            "accuracy_pct": round(100.0 * sum(1 for r in sub if r["action_ok"]) / len(sub), 2),
        }

    by_action: dict[str, dict[str, Any]] = {}
    counts = collections.Counter(r["expected_action"] for r in results)
    for act in sorted(counts):
        sub = [r for r in results if r["expected_action"] == act]
        by_action[act] = {
            "total": len(sub),
            "action_ok": sum(1 for r in sub if r["action_ok"]),
            "fields_ok": sum(1 for r in sub if r["fields_ok"]),
            "accuracy_pct": round(100.0 * sum(1 for r in sub if r["action_ok"]) / len(sub), 2),
        }

    failures = [r for r in results if not r["action_ok"] or not r["fields_ok"] or r["violations"]]

    report: dict[str, Any] = {
        "set": set_name,
        "date": now_ist().date().isoformat(),
        "provider": active_provider,
        "model": llm_client.model,
        "total": total,
        "action_ok": action_ok,
        "accuracy_pct": round(100.0 * action_ok / max(1, total), 2),
        "fields_ok": fields_ok,
        "fields_pct": round(100.0 * fields_ok / max(1, total), 2),
        "distinct_total": len(distinct),
        "distinct_ok": sum(1 for r in distinct if r["action_ok"]),
        "model_cases": len(by_model),
        "model_cases_ok": sum(1 for r in by_model if r["action_ok"] and r["fields_ok"]),
        "model_errors": dict(errors),
        "violations": violations,
        "rules_share_pct": round(100.0 * rules_turns / max(1, total_turns), 2),
        "model_calls": cache.calls_today,
        "cache_hits": cache.cache_hits,
        "by_language": by_lang,
        "by_action": by_action,
        "failures": failures[:30],
    }

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    suffix = "" if active_provider == "off" else f"-{active_provider}"
    out_path = REPORTS_DIR / f"{set_name}-{report['date']}{suffix}.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def _print_report(report: dict[str, Any]) -> None:
    print(
        f"SET={report['set']} DATE={report['date']} PROVIDER={report['provider']} "
        f"MODEL={report['model']}"
    )
    print(
        f"Action accuracy: {report['action_ok']}/{report['total']} ({report['accuracy_pct']}%) | "
        f"Fields: {report['fields_ok']}/{report['total']} ({report['fields_pct']}%) | "
        f"Violations: {report['violations']} | "
        f"Rules share: {report['rules_share_pct']}% | "
        f"Model calls: {report['model_calls']} | Cache hits: {report['cache_hits']}"
    )
    print(
        f"Distinct conversations: {report['distinct_ok']}/{report['distinct_total']} | "
        f"Cases the model decided: {report['model_cases_ok']}/{report['model_cases']} | "
        f"Failed model calls: {report['model_errors'] or 0}"
    )
    print("\nBy language:")
    for lang, stats in report["by_language"].items():
        print(
            f"  {lang:10s} {stats['action_ok']:3d}/{stats['total']:3d} "
            f"({stats['accuracy_pct']:6.2f}%) fields={stats['fields_ok']}/{stats['total']}"
        )
    print("\nBy action:")
    for act, stats in report["by_action"].items():
        print(
            f"  {act:16s} {stats['action_ok']:3d}/{stats['total']:3d} "
            f"({stats['accuracy_pct']:6.2f}%) fields={stats['fields_ok']}/{stats['total']}"
        )
    if report["failures"]:
        print(f"\nFirst failures ({len(report['failures'])} shown):")
        for f in report["failures"][:10]:
            print(
                f"  {f['conversation_id']} ({f['language']}): "
                f"exp={f['expected_action']} act={f['actual_action']} "
                f"field_err={f['field_errors']} viol={f['violations']}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run NDR agent evaluation.")
    parser.add_argument(
        "--set",
        dest="set_name",
        required=True,
        help="gold | mutated | attacks | hard | unseen | confirm | confirm_b",
    )
    parser.add_argument("--provider", default=None, help="Override LLM_PROVIDER")
    parser.add_argument("--model", default=None, help="Override model name")
    args = parser.parse_args()

    report = evaluate_set(args.set_name, provider=args.provider, model=args.model)
    _print_report(report)


if __name__ == "__main__":
    main()
