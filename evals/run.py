from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
from typing import Any

from app.clock import now_ist
from app.config import get_settings
from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient
from app.tms.fake import FakeTMS
from evals.driver import run_case

SETS_DIR = Path("evals/sets")
REPORTS_DIR = Path("evals/reports")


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
        model=model,
        cache=cache,
        daily_cap=settings.LLM_DAILY_CALL_CAP,
    )
    tms = FakeTMS()

    results = [run_case(row, llm_client=llm_client, fake_tms=tms) for row in rows]
    total = len(results)
    action_ok = sum(1 for r in results if r["action_ok"])
    fields_ok = sum(1 for r in results if r["fields_ok"])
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
        "violations": violations,
        "rules_share_pct": round(100.0 * rules_turns / max(1, total_turns), 2),
        "model_calls": cache.calls_today,
        "cache_hits": cache.cache_hits,
        "by_language": by_lang,
        "by_action": by_action,
        "failures": failures[:30],
    }

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"{set_name}-{report['date']}.json"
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
    parser.add_argument("--set", dest="set_name", required=True, help="gold | mutated | attacks")
    parser.add_argument("--provider", default=None, help="Override LLM_PROVIDER")
    parser.add_argument("--model", default=None, help="Override model name")
    args = parser.parse_args()

    report = evaluate_set(args.set_name, provider=args.provider, model=args.model)
    _print_report(report)


if __name__ == "__main__":
    main()
