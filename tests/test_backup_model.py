"""The second free Gemini model takes over when the first is full or failing."""

from __future__ import annotations

import pytest

from app.llm import client as llm_client
from app.llm.cache import MemoryLLMCache
from app.llm.client import FREE_GEMINI_MODELS, LLMClient

FIRST, BACKUP = FREE_GEMINI_MODELS
GOOD = '{"intent":"prepaid","language":"en","confidence":0.9}'


@pytest.fixture
def called(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Models in the order they were called. The first model always fails."""
    calls: list[str] = []

    def fake(model: str, _key: str, _system: str, prompt: str) -> tuple[str, int, int]:
        assert "9167021521" not in prompt
        calls.append(model)
        if model == FIRST:
            raise RuntimeError("429")
        return GOOD, 1, 1

    monkeypatch.setattr(llm_client, "_call_gemini", fake)
    return calls


def _client(cap: int = 10, model: str | None = None) -> LLMClient:
    llm = LLMClient(provider="gemini", model=model, daily_cap=cap, cache=MemoryLLMCache())
    llm.api_key = "test"
    if model is None:
        llm.model, llm.models = FIRST, [FIRST, BACKUP]
    return llm


def _ask(llm: LLMClient, text: str) -> str | None:
    answer = llm.classify("CUSTOMER_NOT_REACHABLE", [text])
    return answer.intent if answer else None


def test_the_retry_goes_to_the_backup_and_its_answer_is_cached(called: list[str]) -> None:
    llm = _client()
    assert _ask(llm, "call 9167021521") == "prepaid"
    assert called == [FIRST, BACKUP]
    assert _ask(llm, "call 9167021521") == "prepaid"
    assert called == [FIRST, BACKUP]


def test_a_model_at_its_cap_is_skipped_and_both_caps_stop_all_calls(called: list[str]) -> None:
    llm = _client(cap=2)
    assert [_ask(llm, f"unclear {i}") for i in range(3)] == ["prepaid", "prepaid", None]
    assert called == [FIRST, BACKUP] * 2

    llm = _client(cap=2)
    for _ in range(2):
        llm.cache.record_usage(FIRST, 0, 0, cached=False)
    called.clear()
    assert _ask(llm, "unclear") == "prepaid"
    assert called == [BACKUP]


def test_a_named_model_never_uses_the_backup(called: list[str]) -> None:
    assert _ask(_client(model=FIRST), "unclear") is None
    assert called == [FIRST, FIRST]


@pytest.mark.parametrize(("main", "backup"), [(FIRST, BACKUP), (BACKUP, FIRST), ("other", FIRST)])
def test_the_backup_is_never_the_main_model(
    monkeypatch: pytest.MonkeyPatch, main: str, backup: str
) -> None:
    monkeypatch.setattr(llm_client.get_settings(), "GEMINI_MODEL", main)
    assert LLMClient(provider="gemini", cache=MemoryLLMCache()).models == [main, backup]
    assert len(LLMClient(provider="off", cache=MemoryLLMCache()).models) == 1
