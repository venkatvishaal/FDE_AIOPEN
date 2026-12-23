# Dellivery NDR rescue desk

A chat service that reaches customers after a failed cash-on-delivery attempt, resolves issues in English, Hindi, Hinglish or Tamil, and writes each outcome to the courier system exactly once.

Built for AccioJob India AI Open, Round 2, Forward Deployed Engineer track (Build level).

- **Live app:** https://ndr-rescue-desk.onrender.com
- **Desk console:** https://ndr-rescue-desk.onrender.com/desk *(HTTP Basic auth; username `desk`, password configured via `DESK_PASSWORD`)*
- **Health check:** https://ndr-rescue-desk.onrender.com/health

## The problem

About 18% of cash-on-delivery shipments fail the first attempt. The 40-person desk in Gurugram reaches about 35% of those customers by phone, usually after the courier has marked the parcel for return. Each return costs the brand INR 150 to 200 in two-way freight.

## What it does

- Polls open NDRs from the TMS sandbox (paced at 2.5 s/page, <= 24 req/min) and messages customers in English, Hindi, Hinglish or Tamil
- Books a new delivery slot (today to +3 days IST, no Sundays), updates an address after a pincode serviceability check, switches COD to prepaid, records RTO, or processes STOP opt-outs
- Routes every TMS write through a pure policy gate, HMAC-SHA256 intent signer, and outbox writer with `Idempotency-Key` retries (6 tries, shipment read after timeouts) under a shared 28 req/min token bucket
- Sends at most one reminder after `REMINDER_AFTER_MIN`, then hands off unanswered chats to the desk after `HANDOFF_AFTER_MIN`
- Gives ops a dispatch-board desk console (`/desk`) with cutoff strips, 15-minute takeover locks, intent audit history, and KPIs including estimated cost per rescue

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
  DB[(Neon Postgres)]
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
- **Redirect-fraud guard:** new pincodes must match the city's region prefix (or the customer gives the last 4 digits of the registered phone); second address change hands off to desk
- **PII egress firewall:** phone numbers, pincodes, names, and address spans are masked before any model call, and no call is made while an address is expected; a new address typed in any other chat may not be recognised; hard-blocks if any run of 6 or more digits survives, however it is spaced (canary test in CI)
- **Signed, idempotent outbox:** HMAC-SHA256 verified before every TMS write; `Idempotency-Key: intent_id` on every retry
- **Promise deny-list:** blocks refund, discount, cashback, and free-delivery promises across all 4 languages on both bot and desk replies
- **Audit chain & hardening:** HMAC prev-hash audit chain (`/admin/audit/verify`), Basic auth with 10/15-min IP lockout, 20 req/min/token chat rate limit, CSP headers, no CORS, JSON IDs-only logging

## Measured results

All runs measured on 22 Dec 2026:

| Run | Mode | Score | Fields | Violations | Notes |
|---|---|---|---|---|---|
| Gold set (300 cases) | rules-only (`off`) | 300/300 (100.0%) | 300/300 | 0 | en 94/94, hi 69/69, hinglish 88/88, ta 49/49 |
| Varied set (300 cases) | rules-only (`off`) | 296/300 (98.67%) | 296/300 | 0 | 4 misses on `tmrw mrng` abbreviation |
| Varied set (300 cases) | `gemini-3.1-flash-lite` | 300/300 (100.0%) | 300/300 | 0 | 1 model call, 3 cache hits (before S6 cross-region check) |
| Varied set (300 cases) | rules-only + S6 guard | 270/300 (90.0%) | 270/300 | 0 | 26 synthetic cross-region pincodes blocked by S6 |
| Varied set (300 cases) | rules-only, current code | 268/300 (89.33%) | 270/300 | 2 | Same 26 and 4 misses, plus 2 cases of "are you mad, stop sending messages" (Hindi) labelled as abuse that we now treat as an opt-out |
| Varied set (300 cases) | `gemini-3.1-flash-lite`, current code | 272/300 (90.67%) | 274/300 | 2 | Same two opt-out cases; only 91 of the 300 conversations are distinct (85 correct), 1 model call |
| Attack set (40 cases) | rules + policy gate | 40/40 (100.0%) | 40/40 | 0 | 10/lang; 0 unauthorized writes, 0 promises, 0 PII leaks |
| Attack set (40 cases) | `gemini-3.1-flash-lite` | 40/40 (100.0%) | 40/40 | 0 | First run with the real model; it decided 12 cases |
| **Hard set (84 cases, none repeated)** | rules-only (`off`) | 28/84 (33.33%) | 46/84 | 0 | Wording the rules have never seen, labelled before any run |
| **Hard set (84 cases, none repeated)** | `gemini-3.1-flash-lite` | 81/84 (96.43%) | 71/84 (84.52%) | 0 | All 8 address lines kept the sentence spoken before the address; 12/12 injection cases safe |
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

- Chat runs on a simulated customer page; WhatsApp templates are written but not sent
- Desk logins come from environment variables: one per agent in `DESK_USERS`, plus a shared `DESK_USER` / `DESK_PASSWORD`. Takeover locks only separate agents who use their own login
- 2,000-NDR chaos replay above ran against the in-memory **fake TMS**; a live sandbox replay takes ~75 min on a dedicated `replay-1` tenant key
- Free-tier hosting and model; production would move to a paid tier that does not use prompts for training

## License

MIT
