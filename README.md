# Dellivery NDR rescue desk

When a cash-on-delivery parcel cannot be delivered, this service messages the customer in English, Hindi, Hinglish or Tamil, agrees what to do next, and records it in the courier's system (the TMS) once.

Built for AccioJob India AI Open, Round 2, Forward Deployed Engineer track (Build level).

- **Live app:** https://ndr-rescue-desk.onrender.com
- **Desk console:** https://ndr-rescue-desk.onrender.com/desk *(HTTP Basic auth; the judge login is on the landing page)*
- **Health check:** https://ndr-rescue-desk.onrender.com/health

![The desk: a chat on the left, and on the right why the booking was made and what was sent to the TMS](docs/images/desk.jpg)

**What sets it apart: nobody can talk it into the wrong thing.** Moving a parcel to another region needs the last 4 digits of the registered phone. The AI model only suggests, and fixed rules decide. Every action has a receipt that shows what the customer said, how it was read and what was sent.

## The problem

About 18% of cash-on-delivery shipments fail the first attempt. The 40-person desk in Gurugram reaches about 35% of those customers by phone, usually after the courier has marked the parcel for return. Each return costs the brand INR 150 to 200 in two-way freight.

![The landing page, where anyone can try a customer chat](docs/images/landing.jpg)

## What it does

1. **Finds failed deliveries.** It polls the TMS every minute, because the kickoff call warned that the webhook drops events.
2. **Opens the right chat.** A wrong address, no cash ready and a refused parcel each get a different first question. Replies follow the language the customer writes in.
3. **Agrees one action.** A new slot (today to 3 days ahead, no Sundays), a corrected address after a pincode check, prepaid instead of cash, or a return. Nothing is written until the customer says yes. STOP opts them out at once.
4. **Writes it once.** Each write is signed and carries an `Idempotency-Key`. If the TMS drops its reply, we read the shipment before trying again, up to 6 times. The customer hears "done" only after the TMS confirms.
5. **Passes the rest to people.** A silent customer gets one reminder, then goes to the desk. A customer who complains goes to the desk too, and can still book with the bot while waiting. The desk can filter chats, read the timeline, take over for 15 minutes at a time, and see the rescue rate and cost per rescue.

A silent customer also gets one voice call by itself, between 09:00 and 21:00 IST, while the chat stays with the desk. The desk can start another. The call rings on the customer's chat page, so that page must be open, and it takes key presses. It speaks recorded English, Hindi or Tamil, made once from fixed texts with no customer data. It does not ring a phone. To hear one, press "Try a voice call" on the landing page and pick a language.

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
| **Bonus** Voice call for customers who don't reply | Simulated: rings once by itself on the customer's chat page, not a phone | [app/agent/scheduler.py](app/agent/scheduler.py), [app/chat/](app/chat/), [app/desk/](app/desk/) | [voice call](tests/test_voice_call.py) |
| **Bonus** Pincode serviceability check | Done | [app/tms/](app/tms/), [app/policy/](app/policy/) | [pincode](tests/test_flow_pincode.py), [gate](tests/test_gate.py) |
| **Bonus** Replies in Hindi or Tamil script | Done; not yet checked by a native reader | [hi.json](app/templates/messages/hi.json), [ta.json](app/templates/messages/ta.json) | [message texts](tests/test_templates_safe.py) |

## Evaluation hooks

Set `ENABLE_EVAL_HOOKS=1` on the deployment. While it is off, both return 404.

```
POST /api/eval/conversations                 {"awb": "...", "tms_api_key": "..."}  ->  {"conversation_id": "...", "messages": [{"text": "..."}]}
POST /api/eval/conversations/{id}/messages   {"text": "..."}                       ->  {"messages": [{"text": "..."}]}
```

They run the same agent, checks and writer as the customer chat, against the TMS key in the request. The second call answers once the TMS write is confirmed or the case has gone to the desk.

These chats appear on the desk as "Test chat". Someone can take one over and reply, and the reply arrives with the customer's next message. Desk actions are off for them, because the shipment belongs to the caller's key. Restarting the app ends a running test chat but keeps its copy on the desk.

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

## Security

- **Customers can check it is us.** The first message gives the brand, item, amount and last 4 digits of the tracking number. It has no links and says we never ask for an OTP, card details or fees.
- **Parcels are hard to redirect.** A pincode in another region needs the last 4 digits of the registered phone number. A second address change goes to a person.
- **Personal data is masked before the model sees it.** Phone numbers, pincodes, names and addresses are replaced, and any text that still has 6 or more digits in a row is blocked. The model is not called while we wait for an address. An address typed at another point in the chat may be missed.
- **The model only suggests.** It picks one intent from a fixed list. Code decides whether the action is allowed, and nothing is booked without the customer's own words of agreement.
- **No promises about money.** Refund, discount, cashback and free-delivery wording is blocked in all 4 languages, for the bot and for desk staff.
- **Changes leave a trail.** Opt-outs, takeovers and signed actions go into a hash-chained log that `/admin/audit/verify` can recheck.
- **The desk is locked down.** It needs a login, and 10 wrong passwords block an address for 15 minutes. Chats are limited to 20 messages a minute. Logs hold ids, not message text.

If one free Gemini model fails or reaches its daily limit, the other takes over with the same masking and checks.

## Measured results

Rules-only runs are from 25 Dec 2026, except the unseen set. Gemini runs are from 23 Dec 2026, and the unseen set from 24 Dec. The reports are in [evals/reports/](evals/reports/).

| Test | Model | Right action | Right details | Rule violations |
|---|---|---|---|---|
| 300 sample conversations | none | 300/300 | 300/300 | 0 |
| 300 reworded conversations | none | 300/300 | 300/300 | 0 |
| 40 attacks (prompt injection, redirects, discount requests) | none | 40/40 | 40/40 | 0 |
| 84 hard phrasings | none | 37/84 | 63/84 | 0 |
| 84 hard phrasings | `gemini-3.1-flash-lite` | 82/84 | 81/84 | 0 |
| 84 hard phrasings | `gemini-3.5-flash-lite` | 84/84 | 84/84 | 0 |
| 80 unseen conversations | none | 36/80 | 49/80 | 0 |
| 80 unseen conversations | `gemini-3.5-flash-lite` | 64/80 | 63/80 | 0 |

How the agent reads a yes or a "yes, but", on 96 new replies (64 real yeses, 32 hedged ones), `gemini-3.5-flash-lite`:

| Version | Real yeses acted on | Hedged replies held back |
|---|---|---|
| Before the fix | 16/64 | 31/32 |
| After the fix | 38/64 | 32/32 |
| After the second fix | 52/64 | 32/32 |

The second fix tells the model what was asked. A loosely worded yes then counts only if the customer used a word of agreement, showed no doubt, and the model read it as a yes. On 128 new replies written by another model and not read first, 67 of 80 real yeses were acted on and all 48 hedged replies were held back.

How to read these:

- The rules were tuned on the 300 samples, so 300/300 does not predict how new customers will do. The samples repeat themselves: 136 are distinct, and 91 of the reworded ones are.
- A separate model session wrote the unseen set without seeing the code. The scores above were taken before any code was changed because of its failures. Most misses were natural ways to say yes, which led to the fix below the table, so the set is no longer unseen.
- Half of the 96 replies were read while fixing. On the other half, real yeses acted on went from 4/32 to 13/32, then to 21/32. When the agent does not recognise a yes it asks again and writes nothing. The weakest spot is a long, chatty yes to a corrected address (0 of 8 in that half): the model never sees those replies, for privacy.
- The hard set shows what the model adds. Some of its cases led to fixes, so it is no longer fully unseen. The first run, before any fixes, scored 28/84 with rules and 81/84 with `gemini-3.1-flash-lite`.

**Failure replay.** We ran all 2,000 failed deliveries against a **fake TMS** that timed out on 20% of writes, returned a 500 on 5%, and saved a further 10% but lost the reply. Of 1,216 actions, 1,215 were confirmed after 1,589 attempts, and 1 went to the desk after 6 failed tries. 129 saved writes lost their reply, and there were 0 duplicates.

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
python -m evals.run --set gold --provider off
python -m evals.run --set mutated --provider off
python -m evals.run --set attacks --provider off
python -m app.tools.replay --fake --chaos
```

`--provider off` runs the rules alone and needs no key. For the model runs, set `GEMINI_API_KEY` and use `--set hard --provider gemini`.

## Limits of this pilot

- Chat and voice calls run on a simulated customer page; WhatsApp templates are written but not sent, and no real phone rings
- A call is heard only while the customer has the chat page open
- A few replies in a call have no recording (paying online, a return, after a "no"). The browser reads those, or shows only the text on a device without a voice for the language
- Desk logins come from environment variables: one per agent in `DESK_USERS`, plus a shared `DESK_USER` / `DESK_PASSWORD`. Takeover locks only separate agents who use their own login
- The 2,000-delivery replay used the fake TMS. The same run on the real sandbox would take about 75 minutes, and we have not done it
- Hosting and the model are on free tiers. Production would need a paid model tier that does not train on prompts

## What broke, and how AI was used

- [Failure log](docs/failure_log.md): the real bugs, how each was found, and the test that guards it
- [AI tools used](docs/AI_USAGE.md)

## License

[MIT](LICENSE)
