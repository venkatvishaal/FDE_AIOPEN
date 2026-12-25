# Failure log

Real bugs hit during the build, how each was caught, how it was fixed, and the test guarding it.

## 1. `google-genai==3.12.0` rejected integer enum in `response_schema`
- **What broke:** Passing `ModelIntent` (which has `day_offset: Literal[0, 1, 2, 3] | None`) directly to `types.GenerateContentConfig(response_schema=...)` raised a client-side `ValidationError` on all 20 probe calls (`Input should be a valid string`).
- **How found:** Running `scripts/probe_llm.py` in Phase 00 (0 quota burned because it failed before HTTP dispatch).
- **Fix:** Switched to `response_mime_type="application/json"` with strict `ModelIntent.model_validate(...)` post-parse validation in `app/llm/client.py` and `scripts/probe_llm.py`.
- **Guarding test:** `tests/test_firewall_canary.py` and `tests/test_failures.py::test_model_invalid_json_retries_once_then_hands_to_desk`.

## 2. Python regex `\b` failed after Devanagari and Tamil combining marks
- **What broke:** `_CONFIRM_YES_RE` used trailing `\b`, which does not match after Devanagari chandrabindu (`ँ`) or Tamil virama (`்`). Every Hindi and Tamil confirmation reply (`"हाँ, सही है"`, `"ஆம், சரி"`) fell through as `unclear`.
- **How found:** First Phase 03 gold eval (`--provider off`) scored `225/300 (75.0%)` with `hi` at `37.68%` and `ta` at `34.69%`.
- **Fix:** Replaced trailing `\b` with `(?=$|[\s,.।!?:;])` in `app/agent/parser.py`. Gold immediately jumped to `300/300 (100.0%)` with zero special-casing.
- **Guarding test:** `tests/test_parser.py` and `evals/run.py --set gold`.

## 3. Neon `us-east-2` DNS `RCODE_REFUSED` and slow per-row poll inserts
- **What broke:** Local ISP DNS intermittently returned `RCODE_REFUSED` for `*.aws.neon.tech`, and `upsert_ndr_batch()` issued 3 round-trips per row (150 RTTs per 50-row page), causing a 40-page poll to stall over cross-ocean latency.
- **How found:** Phase 01 live poll against Neon `production`.
- **Fix:** Verified IPv4 resolution via `8.8.8.8`, added `connect_timeout=10` in `app/db/conn.py`, and rewrote `upsert_ndr_batch()` in `app/db/repo.py` using `cur.executemany` (3 SQL statements per page). Render Ohio region colocation keeps prod latency low.
- **Guarding test:** `tests/test_flow_thin.py` (smoke + chat flow) and live Phase 01 poll (`1,999/1,999` synced).

## 4. `google-genai` HTTP call hung without timeout
- **What broke:** The first Phase 04 Gemini varied eval call stalled past 60 s without raising or falling back.
- **How found:** Running `python -m evals.run --set mutated --provider gemini --model gemini-3.1-flash-lite`.
- **Fix:** Passed `http_options=types.HttpOptions(timeout=15_000)` to `genai.Client(...)` in `app/llm/client.py`. Subsequent run completed in seconds (`300/300`, 1 call, 3 cache hits).
- **Guarding test:** `tests/test_failures.py::test_model_invalid_json_retries_once_then_hands_to_desk`.

## 5. Cache coalesced canary test prompts
- **What broke:** `test_firewall_canary_50_messages` asserted `50` outgoing transport calls, but only `1` reached the transport because the firewall replaced each unique message body with the same masked `<ADDR_2>` token, triggering 49 cache hits.
- **How found:** Running `pytest -q` in Phase 03.
- **Fix:** Gave each canary call a distinct `reason_code` (`ADDRESS_ISSUE_{i}`) so every one of the 50 masked payloads was actually captured and scanned for PII leaks.
- **Guarding test:** `tests/test_firewall_canary.py::test_firewall_canary_50_messages`.

## 6. S6 hijack guard blocked synthetic cross-region addresses in `mutated.jsonl`
- **What broke:** After enabling S6 (`app/policy/hijack.py`) in Phase 05, 26 synthetic `address_update` cases in `mutated.jsonl` flipped to `step_up_failed` because Phase 04 generated pincodes from different cities (e.g., Bengaluru city paired with Mumbai `400021`).
- **How found:** Phase 05 regression run of `python -m evals.run --set mutated --provider off` (`270/300`, 0 violations).
- **Fix:** Confirmed 0 of 55 real gold address cases cross regions (`300/300` gold unchanged). Left `mutated.jsonl` untouched per Phase 05 rules and documented that S6 correctly caught cross-region redirects; `app/tools/replay.py` supplies the item name when stepping up during synthetic replay. On 23 Dec 2026 the 26 cases were corrected to answer the security question, and all pass; failed answers are covered by 4 cases in `attacks.jsonl`.
- **Guarding test:** `tests/test_hijack.py`.

## 7. A customer asked for the evening and got the afternoon
- **What broke:** "நாளை மாலை கொண்டு வாங்க, காலையில் வீட்டில் இருக்க மாட்டேன்" (come tomorrow evening, I won't be home in the morning) names two parts of the day. The rules left the choice to the model, and `gemini-3.1-flash-lite` answered "afternoon". The agent read that back, the customer said "ok, send it", and it was booked.
- **How found:** 30 new chats written for an audit on 25 Dec 2026, run through the evaluation hooks on a local copy with a fake TMS. No real booking was affected.
- **Fix:** The rules now drop a time the customer says they are away. When two parts of the day are named, the model may only pick one of them; otherwise the agent asks (`app/agent/parser.py`, `app/agent/state.py`).
- **Guarding test:** `tests/test_audit_fixes.py`.

## 8. Complaints were saved as part of the address
- **What broke:** "wrong house number. its 14B Lake View Road" reached the TMS as the whole street line, in English, Hindi and Hinglish.
- **How found:** The same 30 chats.
- **Fix:** Complaint wording is cut from the front of the address. If it is not clearly a complaint, every word stays (`app/agent/address.py`).
- **Guarding test:** `tests/test_audit_fixes.py`.

## 9. The failure replay never lost a reply
- **What broke:** The fake TMS timed out before it saved a write, so the 2,000-delivery replay never tested a write that was saved but whose reply was lost. The writer handled that case, except when it was the 6th and last try: the desk was told the booking failed although the TMS had it.
- **How found:** Reading `app/tms/fake.py` against the brief on 25 Dec 2026.
- **Fix:** The fake can now save a write and lose its reply, and the replay uses it. After the last try the writer checks the shipment before it gives up (`app/outbox/writer.py`).
- **Guarding test:** `tests/test_audit_fixes.py::test_a_saved_write_with_a_lost_reply_is_confirmed_and_not_sent_again`.
