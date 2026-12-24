from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from app.config import get_settings
from app.llm.cache import MemoryLLMCache, prompt_hash
from app.llm.firewall import FirewallBlocked, assert_safe_for_llm, prepare_payload

logger = logging.getLogger(__name__)
# Each has its own free limits, so one takes over when the other is full or failing.
FREE_GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "classify_v1.txt"
CONFIRM_PATH = PROMPT_PATH.with_name("confirm_v1.txt")


class ModelIntent(BaseModel):
    """Strict output schema per docs/API.md section 6."""

    intent: Literal[
        "reattempt",
        "address_update",
        "prepaid",
        "rto_not_ordered",
        "rto_not_wanted",
        "opt_out",
        "abusive",
        "off_topic",
        "discount_or_refund",
        "needs_person",
        "confirm_yes",
        "confirm_no",
        "unclear",
    ]
    day_offset: Literal[0, 1, 2, 3] | None = None
    weekday: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"] | None = None
    slot: Literal["morning", "afternoon", "evening"] | None = None
    language: Literal["en", "hi", "hinglish", "ta"]
    confidence: float = Field(ge=0.0, le=1.0)


@lru_cache(maxsize=1)
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def load_confirm_prompt() -> str:
    return CONFIRM_PATH.read_text(encoding="utf-8")


def _extract_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    return dict(json.loads(text))


def _call_gemini(
    model: str,
    api_key: str,
    system_prompt: str,
    masked_prompt: str,
) -> tuple[str, int, int]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=15_000))
    resp = client.models.generate_content(
        model=model,
        contents=masked_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.0,
            response_mime_type="application/json",
        ),
    )
    usage = getattr(resp, "usage_metadata", None)
    in_tok = getattr(usage, "prompt_token_count", 0) or 0
    # Google bills thinking as output but reports it apart.
    out_tok = (getattr(usage, "candidates_token_count", 0) or 0) + (
        getattr(usage, "thoughts_token_count", 0) or 0
    )
    return resp.text or "", int(in_tok), int(out_tok)


def _call_ollama(
    base_url: str,
    model: str,
    system_prompt: str,
    masked_prompt: str,
) -> tuple[str, int, int]:
    payload = {
        "model": model,
        "prompt": f"{system_prompt}\n\n{masked_prompt}",
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.0},
    }
    with httpx.Client(timeout=60.0) as client:
        resp = client.post(f"{base_url.rstrip('/')}/api/generate", json=payload)
        resp.raise_for_status()
        data = resp.json()
    return (
        str(data.get("response", "")),
        int(data.get("prompt_eval_count", 0) or 0),
        int(data.get("eval_count", 0) or 0),
    )


class LLMClient:
    """Firewall-gated, cached, quota-capped model classifier (no tools, schema-validated)."""

    def __init__(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        daily_cap: int | None = None,
        cache: Any | None = None,
        transport_fn: Callable[[str, str], tuple[str, int, int]] | None = None,
    ) -> None:
        settings = get_settings()
        self.provider = (provider if provider is not None else settings.LLM_PROVIDER).lower()
        if model is not None:
            self.model = model
        elif self.provider == "ollama":
            self.model = settings.OLLAMA_MODEL
        else:
            self.model = settings.GEMINI_MODEL
        # A caller that names a model (an eval run) measures that model alone.
        self.models = [self.model]
        if self.provider == "gemini" and model is None:
            self.models += [m for m in FREE_GEMINI_MODELS if m != self.model][:1]
        self.daily_cap = daily_cap if daily_cap is not None else int(settings.LLM_DAILY_CALL_CAP)
        self.api_key = settings.GEMINI_API_KEY
        self.ollama_url = settings.OLLAMA_URL
        self.cache = cache if cache is not None else MemoryLLMCache()
        self._transport_fn = transport_fn
        self.system_prompt = load_system_prompt()

    def classify(
        self,
        reason_code: str,
        customer_turns: list[str],
        *,
        pii: Mapping[str, Any] | None = None,
        asked: str | None = None,
    ) -> ModelIntent | None:
        """Classify masked turns. Returns None on off, cap hit, firewall block, or error."""
        if self.provider == "off":
            return None

        try:
            masked_prompt, _ = prepare_payload(reason_code, customer_turns, pii=pii, asked=asked)
            # Redundant egress check right before cache/transport.
            assert_safe_for_llm(masked_prompt)
        except FirewallBlocked as exc:
            logger.warning(json.dumps({"event": "llm_firewall_blocked", "reason": exc.reason}))
            return None

        system_prompt = self.system_prompt + (f"\n{load_confirm_prompt()}" if asked else "")
        for model in self.models:
            cached = self.cache.get(prompt_hash(masked_prompt, model), model)
            if cached is not None:
                try:
                    validated = ModelIntent.model_validate(cached)
                    self.cache.record_usage(model, 0, 0, cached=True)
                    return validated
                except Exception:
                    pass

        # The cap is per model, like Google's daily limit.
        usable = [m for m in self.models if self.cache.count_today(m) < self.daily_cap]
        if not usable:
            logger.info(json.dumps({"event": "llm_daily_cap_hit", "cap": self.daily_cap}))
            return None

        # Retry once on invalid JSON or an error, on the other model if there is one.
        for attempt, model in enumerate((usable[0], usable[-1])):
            try:
                if self._transport_fn is not None:
                    raw, in_tok, out_tok = self._transport_fn(system_prompt, masked_prompt)
                elif self.provider == "gemini":
                    if not self.api_key:
                        return None
                    raw, in_tok, out_tok = _call_gemini(
                        model, self.api_key, system_prompt, masked_prompt
                    )
                elif self.provider == "ollama":
                    raw, in_tok, out_tok = _call_ollama(
                        self.ollama_url, model, system_prompt, masked_prompt
                    )
                else:
                    return None

                parsed = _extract_json(raw)
                validated = ModelIntent.model_validate(parsed)
                self.cache.set(prompt_hash(masked_prompt, model), model, validated.model_dump())
                self.cache.record_usage(model, in_tok, out_tok, cached=False)
                return validated
            except Exception as exc:
                self.cache.record_usage(model, 0, 0, cached=False)
                logger.warning(
                    json.dumps(
                        {
                            "event": "llm_call_error",
                            "model": model,
                            "attempt": attempt + 1,
                            "error": type(exc).__name__,
                        }
                    )
                )
        return None
