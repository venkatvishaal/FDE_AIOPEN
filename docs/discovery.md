# Discovery note: Dellivery NDR rescue pilot

Sources: `data/client_brief.md`, `data/kickoff_transcript.md` and the 2,000 NDRs in `data/ndr_events.jsonl`. Anything we assumed is marked as an assumption.

## The problem

About 18% of cash-on-delivery (COD) shipments fail the first attempt. This is called an NDR, a non-delivery report. The desk reaches about 35% of these customers, usually after the courier has already marked the parcel for return. Each return (RTO) costs the brand INR 150 to 200, and brands are leaving over it.

## Users

| User | What they need |
|---|---|
| Customer who missed a delivery | Fix it in one short chat, in their own language, without being asked for an OTP or a fee |
| Desk agent (Fatima's team, 40 people) | See every chat, get only the ones that need a person, take over without the bot talking over them |
| Ops head (Ritu) | See how many were rescued, how fast, and at what cost |
| TMS team (Karan) | No double bookings, no more than 30 requests a minute |
| Brand | Fewer returns, and no refund, discount or free-delivery promise made in its name |

## Today's process

1. A delivery fails and the TMS records an NDR with a reason.
2. The desk works through a spreadsheet and phones customers one by one.
3. About 65% are never reached. Many of the rest are reached after the return has started.
4. The agent records the outcome in the TMS by hand (assumption).

What the sample data shows:

- Customer not reachable 757, address issue 462, future delivery requested 270, refused 266, cash not ready 245. Each needs a different first question.
- 1,015 of the 2,000 are second attempts, so speed matters.
- 613 have no preferred language, so the agent has to work it out.

## Success metrics

| Metric | Today | Target in 4 weeks | How we measure it |
|---|---|---|---|
| RTO rate on pilot brands | 31% | Below 24% | TMS outcomes per brand. Needs a live pilot |
| Re-attempt success | Not given | Above 70% | Booked re-attempts that end in delivery, from the TMS |
| Median time to resolve | Not given | Under 2 hours | Failed attempt to confirmed TMS write, on the desk screen |
| First message sent | Not given | Within 30 minutes | Failed attempt to first message |
| Cost per rescue | Not given | Under INR 10 | Messages plus model tokens, on the desk screen |
| Double bookings | Has happened | 0 | Shipment timelines after the failure replay |

The first two can only be proven with live deliveries. The pilot build measures the rest.

## In scope

- Read open NDRs from the TMS and open a chat that fits the failure reason
- English, Hindi, Hinglish and Tamil, following the language the customer writes in
- New slot, corrected address after a pincode check, switch to prepaid, return, opt-out
- One confirmed action per shipment, written to the TMS once, even when the TMS loses its reply
- One reminder, then the desk. At that point the customer gets one automatic voice call in the chat page, which each brand can switch off, and the desk can start another
- Desk screen: live list, filters, chat, timeline, takeover and metrics
- Settings per brand: tone, allowed actions and languages

## Out of scope

- Real WhatsApp sending and real phone calls (both are simulated on a web page)
- Refunds, discounts or any price change
- Predicting which parcels will be returned
- Choosing the courier or planning routes
- Delivery dates beyond 3 days ahead, or on Sundays

## Why not buy SmartNDR?

[Delhivery SmartNDR](https://help.delhivery.com/docs/smartndr) (read 25 Dec 2026) uses WhatsApp for 90 minutes, then up to 3 AI calls in English or Hindi, for INR 5 per attempt. It says clients saw 6 to 10% lower COD returns. Its page does not mention address changes. We add Tamil and Hinglish, a security question before a parcel moves to another region, and a receipt for every action. Our messages and calls are still simulated. If a pilot cannot beat that result, buying is the better choice.

## Risks

| Risk | What we do about it |
|---|---|
| The TMS fails, or applies a write and loses the reply | The same Idempotency-Key on every retry; read the shipment before sending again; after 6 tries it goes to the desk |
| Real AI phone calls bring telecom rules (caller registration and declaration) | The pilot makes none. Legal must confirm the rules first |
| Customer data reaches an AI provider | Names, phones, pincodes and addresses are masked, and the model is not called while an address is expected |
| Someone redirects a parcel by changing its address | A pincode in another region needs the last 4 digits of the registered phone; a second change goes to the desk |
| The model misreads a customer | It only suggests; fixed rules decide, and only the customer's own clear yes books anything |
| Wrong wording in Hindi or Tamil | A native speaker must review the templates before launch. Not done yet |
| 30 requests a minute is too slow for large days | The poller and writer share one limit. A higher limit is needed before a full rollout |

## Questions for Dellivery

1. What hours do the three slots cover? We assume morning ends at 12:00, afternoon at 16:00 and evening at 20:00.
2. Which brands join the pilot, and does any brand forbid an action or a language? The brief gives none, so every brand starts with everything allowed.
3. How long may chat messages be kept?
