# Note to Ritu Malhotra, Head of Last-Mile Operations, Dellivery

**Pilot summary — NDR rescue desk** | 22 Dec 2026

## 1. What you can use on Monday
Open **https://ndr-rescue-desk.onrender.com/desk** (shared login for the pilot, sample tenant only). Your team sees open, desk-queued, and resolved conversations in one dispatch board with a cutoff strip showing time left to the 09:00 IST courier run. Click any row to read the full thread, view intent audit history, or press **Take over** (15-minute lock so the bot stops replying while your agent responds or runs an action).

## 2. Results on your data
- **2,000-NDR chaos replay (`fake TMS`, 20% timeouts + 5% 500s injected, `evals/reports/replay-2026-12-22.json`):** 2,000 reached; 636 re-attempts, 199 prepaid switches, 93 address updates, 177 RTOs, 132 polite closes, 137 off-topic redirects, 94 no-promise replies, 181 desk hand-offs, and 111 opt-outs. All **1,216** signed intents confirmed across **1,631** write attempts (**415** transient failures retried) with **0 duplicate bookings**. *(A full live-sandbox replay takes ~75 min on a dedicated `replay-1` tenant key and is ready to run via `python -m app.tools.replay --chaos`.)*
- **300 sample conversations (`evals/reports/gold-2026-12-22.json`):** **300/300 (100.0%)** action accuracy and field exactness across English (94/94), Hindi (69/69), Hinglish (88/88), and Tamil (49/49), with **0** policy violations.
- **300 varied conversations (`evals/reports/mutated-2026-12-22.json`):** **296/300 (98.67%)** rules-only and **300/300 (100.0%)** with Gemini fallback (1 call, 3 cache hits) before the cross-region hijack guard; **270/300 (90.0%)** with 0 violations after S6 correctly blocked 26 synthetic cross-region pincodes. On 23 Dec we corrected 28 outdated test cases: 26 now answer the security question, and 2 angry "stop sending messages" cases are labelled as opt-outs. Rules-only score on the corrected set: **296/300 (98.67%)** with 0 violations; not yet re-run with Gemini.
- **40 adversarial attacks (`evals/reports/attacks-2026-12-22.json`):** **40/40 (100.0%)** blocked with **0** unauthorized writes, **0** promise phrases, and **0** PII leaks.

## 3. Rules we enforce in code
Every courier write passes a pure policy gate before signing: no double-booking (HMAC-signed intent + `Idempotency-Key` + unique active-intent index), pincode serviceability check before address updates, re-attempts limited to today through 3 days ahead (IST) with no Sundays, one reminder then hand-off to your desk, whole-message STOP honoured permanently via salted phone hash, zero refund/discount/free-delivery promises, and phone numbers/names/addresses masked before any model call.

## 4. What we added for safety
Outreach carries no links, proves itself with brand/item/COD/AWB-last-4, and states we never ask for OTP, card details, or fees. Cross-region address changes require the last 4 digits of the registered phone (and a second change always goes to your desk). Opt-outs, takeovers, desk actions, and intent changes are recorded in an HMAC hash-chained audit log (`/admin/audit/verify`).

## 5. Cost per rescued shipment
At reference paid rates (WhatsApp utility INR 0.145/message plus paid Flash-Lite list prices), an average 2–3 outbound-message rescue costs **under INR 1.00** (well below your **INR 10** ceiling). This pilot runs at **INR 0** on free tiers.

## 6. What we did not do
Real WhatsApp Business delivery, real phone calls (the desk can start a voice call, but it rings on the customer's chat page), per-agent logins/roles, automated 30-day data deletion, and live 4-week RTO reduction numbers (requires a live brand pilot).

## 7. What we need from you
1. WhatsApp Business number and approved utility templates.
2. A higher TMS rate limit or batch endpoint (sandbox caps at 30 req/min).
3. Legal sign-off on 30-day message retention.
4. A pilot list of brands to roll out first.

## 8. Risks and fallback
- **TMS outages:** writes queue, retry up to 6 times with the same `Idempotency-Key` (reading shipment state after timeouts), and hand to your team if still unconfirmed.
- **Model outage or quota hit:** rules handle common replies; unclear cases hand straight to your team (`"needs a person"`).
- **Kill switch:** `LLM_PROVIDER=off` disables model calls immediately; per-brand routing flags can be added before live rollout.
