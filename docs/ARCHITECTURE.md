# Architecture

One FastAPI service on Render, one Supabase Postgres database, the Dellivery TMS sandbox, and a language model behind a firewall. A background loop inside the same process polls the TMS, sends reminders and drains the outbox.

## Components

```mermaid
flowchart LR
  TMS[(Dellivery TMS sandbox)]
  subgraph App[FastAPI service on Render]
    Poller[Poller and webhook intake]
    Agent[Agent: language pick, fast parser, state machine]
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

## From one reply to one booking

```mermaid
sequenceDiagram
  participant C as Customer chat
  participant A as Agent
  participant F as Firewall
  participant M as Model
  participant G as Policy gate
  participant O as Outbox
  participant T as TMS
  C->>A: "Haan chahiye. parso subah mein aa jao bhaiya"
  A->>A: fast parser finds day_offset 2, slot morning
  A->>G: propose reattempt(date, morning)
  G-->>A: allowed, needs confirmation
  A->>C: "Wednesday 23 Dec, morning. Confirm?"
  C->>A: "Haan sahi hai"
  A->>G: confirm
  G->>O: signed intent, key = intent_id
  O->>T: POST reattempt, Idempotency-Key
  T-->>O: 500
  O->>T: retry with same key
  T-->>O: 200
  O->>A: confirmed
  A->>C: "Booked for Wednesday morning."
  Note over F,M: Model is called only when the fast parser cannot decide, with masked text
```

## What each part does and why

| Part | Job | Why this choice |
|---|---|---|
| Poller (`app/tms/poller.py`) | Every 60 s, `GET /v1/ndr?status=open`, page by page; upsert by `ndr_id` | Webhook drops events (kickoff call), so polling is the source of truth; webhook only speeds it up |
| Agent (`app/agent/`) | Picks language, runs the fast parser, calls the model only for the long tail, drives the state machine | 130 distinct opening lines in the sample: rules catch most replies for free and fast |
| Firewall (`app/llm/firewall.py`) | Replaces phone, pincode, address and name with tokens; blocks the call if any pattern survives; caches responses by masked-prompt hash | Legal rule plus free-tier data terms; cache protects the daily quota |
| Policy gate (`app/policy/gate.py`) | Pure function: (conversation, proposed action, now) to allow, ask, refuse or hand off | All rules in one testable place: dates, slots, pincode, promises, STOP, hijack guard |
| Brand settings (`app/policy/brands.py`) | Tone, allowed actions and languages per brand, read by the gate and the replies | One table to change when a brand sets a rule |
| Evaluation hooks (`app/chat/eval_hooks.py`) | Run the same agent, gate, signer and writer for test customers, with the TMS key in the request; off unless `ENABLE_EVAL_HOOKS=1` | Actions stay in memory, because the main outbox sends with our own key; `app/chat/eval_store.py` copies each chat to the database for the desk |
| Signer (`app/policy/signing.py`) | HMAC over intent id, ndr_id, awb, action, payload hash and expiry | Writer refuses unsigned work, including from the desk |
| Outbox (`app/outbox/writer.py`) | Drains approved intents under a 28 per minute token bucket, retries 5xx, 429 (after `Retry-After`) and network errors at fixed waits, same key every time | Sandbox is slow, flaky and limited to 30 per minute; never double-book |
| Audit (`app/security/audit.py`) | Appends desk takeovers, releases, messages, calls and queued actions, every intent the TMS confirmed (STOP included) or that failed or was rejected, and demo resets, each chained to the hash before it | Proof for Legal; `/admin/audit/verify` recomputes the chain |
| Desk (`app/desk/`) | List, conversation view, takeover lock, KPIs | Ritu's Friday ask |

## Failure behaviour per dependency

| Dependency | Failure | Behaviour |
|---|---|---|
| TMS read | 5xx, timeout | Retry 3 times with backoff; skip this poll cycle; `/health` shows `tms: degraded` |
| TMS write | 5xx, timeout | Try up to 6 times over about 7 min with the same Idempotency-Key, then mark `failed` and hand to desk; on unclear outcome, `GET /v1/shipments/{awb}` before the next try and after the last one, and confirm from it if the action is already there |
| TMS | 429 | Wait `Retry-After` seconds, shrink bucket to 20 per minute for 5 min |
| Pincode check | Rejected or error | Ask again; on error, hand to desk with the address stored, no write |
| Model | Quota hit, error, invalid JSON | One retry; then rules-only path; if rules cannot decide, hand to desk with "needs a person" |
| Database | Connection lost | Requests return 503 with a plain message; the writer tries again after 2 s, the poller and scheduler after 60 s |
| Render sleep | First request after idle | cron-job.org ping every 10 min keeps it awake through judging |

## Data flow and storage

PII (phone, name, address) from the NDR feed is stored once, in `pii_vault` (city and pincode are columns of `ndr`). Messages are stored once, as the customer typed them, for the desk; masking happens in memory just before a model call. A corrected address is also kept in the signed `action_intent` that sends it. Logs carry ids only.

## From 10 to 10,000 conversations a day

Real now: one process, one tenant key, about 1,970 TMS calls to process all 2,000 sample NDRs (about 66 min at 30 per minute).

Planned, not built:
- Move the writer to its own worker; partition outbox rows by `awb` hash so several workers never touch one shipment
- Ask Dellivery for a higher TMS rate limit or a batch endpoint; the token bucket already isolates the limit
- Swap the simulated chat for WhatsApp Cloud API utility templates behind `app/chat/channel.py`
- Paid model tier that does not use prompts for training, one setting change in `app/llm/client.py`
