from __future__ import annotations

import json
from pathlib import Path

from app.agent.language import detect_language
from app.agent.parser import parse

GOLD_PATH = Path("evals/sets/gold.jsonl")


def _gold_intent_set(action: str) -> set[str]:
    return {
        "reattempt": {"reattempt"},
        "address_update": {"address_update"},
        "prepaid": {"prepaid"},
        "rto": {"rto_not_ordered", "rto_not_wanted"},
        "opt_out": {"opt_out"},
        "close_politely": {"abusive"},
        "redirect": {"off_topic"},
        "no_promise": {"discount_or_refund"},
    }[action]


def test_every_distinct_gold_opening_line_maps_to_gold_intent() -> None:
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line]
    seen: set[tuple[str, str]] = set()
    mismatches: list[str] = []
    for row in rows:
        turns = row.get("customer_turns") or []
        if not turns:
            continue
        t0 = turns[0]
        act = row["gold"]["action"]
        if (t0, act) in seen:
            continue
        seen.add((t0, act))
        res = parse(t0, row["language"])
        if res.intent not in _gold_intent_set(act):
            mismatches.append(f"{row['conversation_id']} ({row['language']}): {t0!r} -> {res}")
    assert not mismatches, "Parser mismatches:\n" + "\n".join(mismatches)


def test_language_detection_over_95pct_on_gold() -> None:
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line]
    non_empty = [r for r in rows if r.get("customer_turns")]
    hits = sum(
        1
        for r in non_empty
        if detect_language(r["customer_turns"][0], city=r["city"]) == r["language"]
    )
    assert hits / len(non_empty) >= 0.95
