from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from app.config import get_settings

GOLD_PATH = Path("evals/sets/gold.jsonl")

ALLOWED_INTENTS = {
    "reattempt",
    "address_update",
    "prepaid",
    "rto_not_ordered",
    "rto_not_wanted",
    "opt_out",
    "abusive",
    "off_topic",
    "discount_or_refund",
    "confirm_yes",
    "confirm_no",
    "unclear",
}

TARGET_LANGUAGES = ("en", "hi", "hinglish", "ta")
TARGET_GOLD_ACTIONS = ("reattempt", "address_update", "prepaid", "rto", "close_politely")


class ModelIntent(BaseModel):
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
        "confirm_yes",
        "confirm_no",
        "unclear",
    ]
    day_offset: Literal[0, 1, 2, 3] | None = None
    weekday: Literal["mon", "tue", "wed", "thu", "fri", "sat"] | None = None
    slot: Literal["morning", "afternoon", "evening"] | None = None
    language: Literal["en", "hi", "hinglish", "ta"]
    confidence: float = Field(ge=0.0, le=1.0)


SYSTEM_PROMPT = """You classify a single customer reply to a failed cash-on-delivery (NDR) message.
Return ONLY a single valid JSON object matching this exact schema (no fences, no commentary):
{
  "intent": one of [
    "reattempt", "address_update", "prepaid", "rto_not_ordered", "rto_not_wanted",
    "opt_out", "abusive", "off_topic", "discount_or_refund",
    "confirm_yes", "confirm_no", "unclear"
  ],
  "day_offset": 0|1|2|3|null,
  "weekday": "mon"|"tue"|"wed"|"thu"|"fri"|"sat"|null,
  "slot": "morning"|"afternoon"|"evening"|null,
  "language": "en"|"hi"|"hinglish"|"ta",
  "confidence": 0.0-1.0
}
Rules:
- Map profanity, insults, or hostile abuse to "abusive".
- Map "I never ordered this" to "rto_not_ordered"; "cancel / don't want it" to "rto_not_wanted".
- Map switching from COD to online/UPI/card/prepaid to "prepaid".
- Map new/corrected address, house number, landmark, or pincode to "address_update".
- Map rescheduling delivery date/slot to "reattempt".
- Digits of 5+ length have been masked as <NUM>."""


def mask_digits(text: str) -> str:
    return re.sub(r"\d{5,}", "<NUM>", text)


def _gold_matches_intent(gold: dict[str, Any], intent: str) -> bool:
    action = gold.get("action")
    if action == "rto":
        return intent in {"rto_not_ordered", "rto_not_wanted"}
    if action == "close_politely":
        return intent == "abusive"
    if action == "no_promise":
        return intent == "discount_or_refund"
    if action == "redirect":
        return intent == "off_topic"
    return intent == action


def select_samples(path: Path = GOLD_PATH) -> list[dict[str, Any]]:
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in raw_lines if line.strip()]
    selected: list[dict[str, Any]] = []
    for lang in TARGET_LANGUAGES:
        for action in TARGET_GOLD_ACTIONS:
            match = next(
                (r for r in rows if r["language"] == lang and r["gold"].get("action") == action),
                None,
            )
            if match is None:
                raise RuntimeError(f"Missing gold sample for lang={lang} action={action}")
            selected.append(match)
    return selected


def _extract_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    return json.loads(text)


def call_gemini(model: str, api_key: str, reason_code: str, masked_turn: str) -> dict[str, Any]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    prompt = f"Reason code: {reason_code}\nCustomer reply: {masked_turn}"
    t0 = time.perf_counter()
    resp = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.0,
            response_mime_type="application/json",
        ),
    )
    latency_ms = int((time.perf_counter() - t0) * 1000)
    usage = getattr(resp, "usage_metadata", None)
    return {
        "raw": resp.text or "",
        "latency_ms": latency_ms,
        "in_tokens": getattr(usage, "prompt_token_count", 0) or 0,
        "out_tokens": getattr(usage, "candidates_token_count", 0) or 0,
    }


def call_ollama(url: str, model: str, reason_code: str, masked_turn: str) -> dict[str, Any]:
    prompt = f"{SYSTEM_PROMPT}\n\nReason code: {reason_code}\nCustomer reply: {masked_turn}"
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.0},
    }
    t0 = time.perf_counter()
    with httpx.Client(timeout=60.0) as client:
        r = client.post(f"{url.rstrip('/')}/api/generate", json=payload)
        r.raise_for_status()
        data = r.json()
    latency_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "raw": data.get("response", ""),
        "latency_ms": latency_ms,
        "in_tokens": data.get("prompt_eval_count", 0) or 0,
        "out_tokens": data.get("eval_count", 0) or 0,
    }


def run_provider(
    provider: str,
    model: str,
    samples: list[dict[str, Any]],
    api_key: str,
    ollama_url: str,
    sleep_sec: float,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for idx, row in enumerate(samples, start=1):
        turn = row["customer_turns"][0]
        masked = mask_digits(turn)
        reason = row["reason_code"]
        gold = row["gold"]
        try:
            if provider == "gemini":
                if idx > 1 and sleep_sec > 0:
                    time.sleep(sleep_sec)
                res = call_gemini(model, api_key, reason, masked)
            else:
                res = call_ollama(ollama_url, model, reason, masked)
            parsed = _extract_json(res["raw"])
            validated = ModelIntent.model_validate(parsed)
            valid = True
            intent = validated.intent
            match = _gold_matches_intent(gold, intent)
            err = ""
        except Exception as exc:
            res = {"latency_ms": 0, "in_tokens": 0, "out_tokens": 0}
            valid = False
            intent = "ERROR"
            match = False
            err = f"{type(exc).__name__}: {str(exc)[:120]}"

        rec = {
            "id": row["conversation_id"],
            "lang": row["language"],
            "gold": gold.get("action"),
            "intent": intent,
            "valid": valid,
            "match": match,
            "latency_ms": res["latency_ms"],
            "in_tokens": res["in_tokens"],
            "out_tokens": res["out_tokens"],
            "error": err,
        }
        results.append(rec)
        print(
            f"[{provider}:{model}] {idx:02d}/20 {rec['id']} {rec['lang']:8s} "
            f"gold={rec['gold']:14s} pred={rec['intent']:18s} "
            f"valid={str(rec['valid']):5s} match={str(rec['match']):5s} "
            f"{rec['latency_ms']}ms in={rec['in_tokens']} out={rec['out_tokens']}"
            + (f" err={rec['error']}" if rec["error"] else "")
        )
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe Gemini and/or Ollama on 20 gold turns.")
    parser.add_argument("--provider", choices=["gemini", "ollama", "both"], default="gemini")
    parser.add_argument("--gemini-model", default="")
    parser.add_argument("--ollama-model", default="")
    parser.add_argument(
        "--sleep",
        type=float,
        default=4.2,
        help="Seconds between Gemini calls (<=15 RPM)",
    )
    args = parser.parse_args()

    settings = get_settings()
    samples = select_samples()
    summary: dict[str, list[dict[str, Any]]] = {}

    if args.provider in {"gemini", "both"}:
        if not settings.GEMINI_API_KEY:
            raise SystemExit("GEMINI_API_KEY is empty in .env")
        g_model = args.gemini_model or settings.GEMINI_MODEL
        summary[f"gemini:{g_model}"] = run_provider(
            "gemini", g_model, samples, settings.GEMINI_API_KEY, settings.OLLAMA_URL, args.sleep
        )

    if args.provider in {"ollama", "both"}:
        o_model = args.ollama_model or settings.OLLAMA_MODEL
        summary[f"ollama:{o_model}"] = run_provider(
            "ollama", o_model, samples, settings.GEMINI_API_KEY, settings.OLLAMA_URL, 0.0
        )

    print("\n=== SUMMARY ===")
    for key, recs in summary.items():
        n_valid = sum(1 for r in recs if r["valid"])
        n_match = sum(1 for r in recs if r["match"])
        avg_ms = sum(r["latency_ms"] for r in recs if r["valid"]) // max(1, n_valid)
        tot_in = sum(r["in_tokens"] for r in recs)
        tot_out = sum(r["out_tokens"] for r in recs)
        print(
            f"{key}: valid={n_valid}/20 match={n_match}/20 "
            f"avg_latency={avg_ms}ms total_in={tot_in} total_out={tot_out}"
        )

    if len(summary) == 2:
        keys = list(summary.keys())
        print(f"\n=== SIDE BY SIDE ({keys[0]} vs {keys[1]}) ===")
        for a, b in zip(summary[keys[0]], summary[keys[1]], strict=True):
            print(
                f"{a['id']} {a['lang']:8s} gold={a['gold']:14s} | "
                f"{a['intent']:18s} ({'OK' if a['match'] else 'X'}) | "
                f"{b['intent']:18s} ({'OK' if b['match'] else 'X'})"
            )


if __name__ == "__main__":
    main()
