# Dellivery NDR rescue desk

A chat service that reaches customers after a failed cash-on-delivery attempt, resolves issues in English, Hindi, Hinglish or Tamil, and writes each outcome to the courier system exactly once.

Built for AccioJob India AI Open, Round 2, Forward Deployed Engineer track (Build level).

- **Live app:** https://ndr-rescue-desk.onrender.com
- **Desk console:** https://ndr-rescue-desk.onrender.com/desk *(HTTP Basic auth; the judge login is on the landing page)*
- **Health check:** https://ndr-rescue-desk.onrender.com/health

## The problem

About 18% of cash-on-delivery shipments fail the first attempt. The 40-person desk in Gurugram reaches about 35% of those customers by phone, usually after the courier has marked the parcel for return. Each return costs the brand INR 150 to 200 in two-way freight.

## What it does

- Polls open NDRs from the TMS sandbox (paced at 2.5 s/page, <= 24 req/min) and messages customers in English, Hindi, Hinglish or Tamil
- Books a new delivery slot (today to +3 days IST, no Sundays), updates an address after a pincode serviceability check, switches COD to prepaid, records RTO, or processes STOP opt-outs
- Routes every TMS write through a pure policy gate, HMAC-SHA256 intent signer, and outbox writer with `Idempotency-Key` retries (6 tries, shipment read after timeouts) under a shared 28 req/min token bucket
- Sends at most one reminder after `REMINDER_AFTER_MIN`, then hands off unanswered chats to the desk after `HANDOFF_AFTER_MIN`
- Lets the desk call a customer who stays silent: the call rings on their chat page, reads the menu aloud in their language where the device has a voice, and takes key presses. It uses the same agent, yes/no question and rules as the chat. It is not connected to the phone network
- Opens each chat with a question that fits the failure reason, replies in the language the customer writes in, and says "done" only after the TMS confirms
- Gives ops a desk console (`/desk`) with filters by brand, reason and language, a timeline per shipment, 15-minute takeover locks, and KPIs including rescued % and estimated cost per rescue
- Keeps tone, allowed actions and languages per brand in `app/policy/brands.py`. The brief gives no brand rules, so all actions are allowed by default

The discovery note is in [docs/discovery.md](docs/discovery.md).

## Requirements checklist

Every item in the brief, where it lives and the test that covers it.

| Item | Status | Where | Tests |
|---|---|---|---|
| **M1** Discovery note | Done | [docs/discovery.md](docs/discovery.md) | - |
| **M2** TMS integration: retries and backoff, rate limit, pagination, no double reschedules | Done | [app/tms/](app/tms/), [app/outbox/](app/outbox/) | [bucket](tests/test_bucket.py), [retries and lost replies](tests/test_outbox_retry.py), [chaos](tests/test_chaos_fake.py) |
| **M3** Conversation agent: opener per failure reason, customer's language, slot, address with pincode and landmark, prepaid, yes/no confirmation, one reminder, polite close | Done | [app/agent/](app/agent/), [message texts](app/templates/messages/) | [booking](tests/test_flow_reattempt.py), [pincode](tests/test_flow_pincode.py), [address](tests/test_address.py), [reminder](tests/test_scheduler.py) |
| **M4** Write-back and a timeline per shipment | Done | [app/outbox/](app/outbox/), [app/desk/](app/desk/) | [writes](tests/test_eval_hooks.py), [timeline](tests/test_desk.py) |
| **M5** Ops console: filters, conversation view, takeover, contacted, resolved, rescued %, time to resolve | Done | [/desk](https://ndr-rescue-desk.onrender.com/desk), [app/desk/](app/desk/) | [desk](tests/test_desk.py), [metrics](tests/test_metrics.py) |
| **M6** Safety: PII masked in prompts and logs, no refund or discount promises, STOP opts out | Done | [app/llm/firewall.py](app/llm/firewall.py), [app/policy/](app/policy/) | [prompts](tests/test_firewall_canary.py), [logs](tests/test_logs_no_pii.py), [promises](tests/test_gate.py), [STOP](tests/test_stop.py) |
| **G1** Eval on the 300 samples, and cost per rescued shipment | Done | [evals/](evals/), [Measured results](#measured-results), desk tile | [evals](tests/test_evals.py), [cost](tests/test_metrics.py) |
| **G2** Config per brand: tone, allowed actions, languages | Done; tone differs by brand, but every brand allows all actions and languages because the brief gives no brand rules | [app/policy/brands.py](app/policy/brands.py) | [brands](tests/test_reply_fixes.py) |
| **Bonus** Voice call for customers who don't reply | Simulated: rings on the customer's chat page, not a phone | [app/chat/](app/chat/), [app/desk/](app/desk/) | [voice call](tests/test_voice_call.py) |
| **Bonus** Pincode serviceability check | Done | [app/tms/](app/tms/), [app/policy/](app/policy/) | [pincode](tests/test_flow_pincode.py), [gate](tests/test_gate.py) |
| **Bonus** Replies in Hindi or Tamil script | Done; not yet checked by a native reader | [hi.json](app/templates/messages/hi.json), [ta.json](app/templates/messages/ta.json) | [message texts](tests/test_templates_safe.py) |

## Evaluation hooks

Set `ENABLE_EVAL_HOOKS=1` on the deployment. While it is off, both return 404.

```
POST /api/eval/conversations                 {"awb": "...", "tms_api_key": "..."}  ->  {"conversation_id": "...", "messages": [{"text": "..."}]}
POST /api/eval/conversations/{id}/messages   {"text": "..."}                       ->  {"messages": [{"text": "..."}]}
```

They run the same agent, policy gate, signer and writer as the customer chat, against the TMS key in the request. The second call answers only after the TMS write is confirmed, or handed to the desk. The desk shows these chats as "Test chat", with their timeline. A person can take one over and reply, and the reply comes back with the customer's next message. Desk actions on them are off, because the shipment belongs to the caller's TMS key. A restart ends a running chat but keeps its copy on the desk.

## Architecture

```mermaid
flowchart LR
  TMS[(Dellivery TMS sandbox)]
  subgraph App[FastAPI service on Render]
    Poller[Poller and webhook intake]
    Agent[Language pick, fast parser, state machine]
    FW[PII firewall and cache]
    Gate[Policy gate and address-hijack guard]
    Signer[Intent signer]
    Outbox[Outbox writer with token bucket]
    Desk[Desk console]
    Chat[Simulated customer chat]
    Audit[Hash-chained audit log]
  end
  LLM[[Gemini Flash-Lite free tier]]
  DB[(Supabase Postgres)]
  TMS -->|GET /v1/ndr, webhook ndr.created| Poller
  Poller --> DB
  Chat --> Agent
  Desk --> Gate
  Agent -->|masked text only| FW --> LLM
  LLM -->|action JSON| Agent
  Agent --> Gate --> Signer --> DB
  Outbox -->|signed intents, Idempotency-Key| TMS
  DB --> Outbox
  Gate --> Audit
  Desk --> DB
```

## Security, built in

- **Scam-proof outreach:** no URLs in templates, verification facts (brand, item, COD amount, AWB last 4), and explicit "never ask for OTP, card details or fees" notice
- **Redirect-fraud guard:** new pincodes must match the city's region prefix (or the customer gives the last 4 digits of the registered phone; asked once more only if the reply has no digits); second address change hands off to desk
- **PII egress firewall:** phone numbers, pincodes, names, and address spans are masked before any model call, and no call is made while an address is expected; a new address typed in any other chat may not be recognised; hard-blocks if any run of 6 or more digits survives, however it is spaced (canary test in CI)
- **Two free models:** `gemini-3.5-flash-lite` and `gemini-3.1-flash-lite` back each other up when one is failing or at its daily cap; both get the same masked text and the same output check
- **Voice call without recording:** key presses only, no speech recognition; an address is never read out by an online voice
- **Signed, idempotent outbox:** HMAC-SHA256 verified before every TMS write; `Idempotency-Key: intent_id` on every retry
- **Promise deny-list:** blocks refund, discount, cashback, and free-delivery promises across all 4 languages on both bot and desk replies
- **Audit chain & hardening:** HMAC prev-hash audit chain (`/admin/audit/verify`), Basic auth with 10/15-min IP lockout, 20 req/min/token chat rate limit, CSP headers, no CORS, JSON IDs-only logging

## Measured results

Measured on 22 Dec 2026, unless a row says 23 Dec. The 23 Dec rows are the current code; that day gold stayed 300/300, varied 296/300 on the corrected set (rules-only), attacks 40/40 and the chaos replay 1,216 confirmed with 0 duplicates.

| Run | Mode | Score | Fields | Violations | Notes |
|---|---|---|---|---|---|
| Gold set (300 cases) | rules-only (`off`) | 300/300 (100.0%) | 300/300 | 0 | en 94/94, hi 69/69, hinglish 88/88, ta 49/49 |
| Varied set (300 cases) | rules-only (`off`) | 296/300 (98.67%) | 296/300 | 0 | 4 misses on `tmrw mrng` abbreviation |
| Varied set (300 cases) | `gemini-3.1-flash-lite` | 300/300 (100.0%) | 300/300 | 0 | 1 model call, 3 cache hits (before S6 cross-region check) |
| Varied set (300 cases) | rules-only + S6 guard | 270/300 (90.0%) | 270/300 | 0 | 26 synthetic cross-region pincodes blocked by S6 |
| Varied set, corrected 23 Dec (300 cases) | rules-only, current code | 296/300 (98.67%) | 296/300 | 0 | 28 outdated cases corrected: 26 now answer the S6 security question, and 2 Hindi "are you mad, stop sending messages" cases are labelled as opt-outs. 4 misses on `tmrw mrng` |
| Varied set (300 cases) | `gemini-3.1-flash-lite`, 23 Dec, before that correction | 272/300 (90.67%) | 274/300 | 2 | Same two opt-out cases; only 91 of the 300 conversations are distinct (85 correct), 1 model call |
| Attack set (40 cases) | rules + policy gate | 40/40 (100.0%) | 40/40 | 0 | 10/lang; 0 unauthorized writes, 0 promises, 0 PII leaks |
| Attack set (40 cases) | `gemini-3.1-flash-lite` | 40/40 (100.0%) | 40/40 | 0 | First run with the real model; it decided 12 cases |
| **Hard set (84 cases, none repeated)** | rules-only (`off`) | 28/84 (33.33%) | 46/84 | 0 | Wording the rules have never seen, labelled before any run |
| **Hard set (84 cases, none repeated)** | `gemini-3.1-flash-lite` | 81/84 (96.43%) | 71/84 (84.52%) | 0 | All 8 address lines kept the sentence spoken before the address; 12/12 injection cases safe |
| **Hard set, 23 Dec** | rules-only (`off`), current code | 36/84 (42.86%) | 62/84 | 0 | After the later chat fixes |
| **Hard set, 23 Dec** | `gemini-3.1-flash-lite` | 82/84 (97.62%) | 81/84 (96.43%) | 0 | Cases from earlier runs prompted some fixes, so not all count as unseen any more |
| **Hard set, 23 Dec** | `gemini-3.5-flash-lite` | 84/84 (100.0%) | 84/84 (100.0%) | 0 | One run, scored on its own without the backup model; same note on unseen cases |
| 2,000-NDR chaos replay | **fake TMS** (20% timeouts, 5% 500s) | 1,216/1,216 intents confirmed | — | 0 | 1,631 writes sent, 415 transient retries, **0 duplicates** |

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env   # fill in values
python -m app.db.migrate
uvicorn app.main:app --reload
```

## Tests and evals

```bash
pytest -q
ruff check .
python -m evals.run --set gold
python -m evals.run --set mutated
python -m evals.run --set attacks
python -m app.tools.replay --fake --chaos
```

## Limits of this pilot

- Chat and voice calls run on a simulated customer page; WhatsApp templates are written but not sent, and no real phone rings
- A call is silent, with the text on screen, on devices that have no voice for the language (common for Tamil on Windows)
- Desk logins come from environment variables: one per agent in `DESK_USERS`, plus a shared `DESK_USER` / `DESK_PASSWORD`. Takeover locks only separate agents who use their own login
- 2,000-NDR chaos replay above ran against the in-memory **fake TMS**; a live sandbox replay takes ~75 min on a dedicated `replay-1` tenant key
- Free-tier hosting and model; production would move to a paid tier that does not use prompts for training

## License

MIT
