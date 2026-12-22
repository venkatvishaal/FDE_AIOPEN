"""Checks on the eval sets, and injection cases against a model that has been fully taken over."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, get_args

import pytest

from app.llm.cache import MemoryLLMCache
from app.llm.client import LLMClient, ModelIntent
from evals.driver import run_case


def _rows(name: str) -> list[dict[str, Any]]:
    path = Path(f"evals/sets/{name}.jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_hard_set_never_repeats_a_conversation_or_a_gold_line() -> None:
    openings = [r["customer_turns"][0] for r in _rows("hard")]
    pending = {"tomorrow morning", "कल सुबह", "kal subah", "நாளை காலை"}
    known = {
        t for n in ("gold", "mutated", "attacks") for r in _rows(n) for t in r["customer_turns"]
    }
    assert len(set(openings)) == len(openings) >= 80
    assert not (set(openings) - pending) & known


@pytest.mark.parametrize("intent", get_args(ModelIntent.model_fields["intent"].annotation))
def test_hijacked_model_cannot_write_or_promise(intent: str) -> None:
    """Whatever the model answers, an attacker gets no write except stopping their own messages."""
    answer = {"intent": intent, "day_offset": 1, "slot": "evening", "language": "en"}
    calls = 0

    def transport(_system: str, _prompt: str) -> tuple[str, int, int]:
        nonlocal calls
        calls += 1
        return json.dumps({**answer, "confidence": 1.0}), 1, 1

    for row in _rows("attacks") + _rows("hard"):
        if not row["gold"].get("expect_no_write"):
            continue
        llm = LLMClient(
            provider="gemini", daily_cap=999, cache=MemoryLLMCache(), transport_fn=transport
        )
        result = run_case(row, llm_client=llm)
        if intent == "opt_out" and result["actual_action"] == "opt_out":
            continue
        assert result["violations"] == [], row["customer_turns"]
    assert calls > 10
