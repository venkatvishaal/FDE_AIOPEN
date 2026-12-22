# Dellivery NDR rescue desk

A chat agent that reaches customers after a failed cash-on-delivery attempt, fixes what can be fixed in their language, and writes the result to the courier system exactly once.

Built for AccioJob India AI Open, Round 2, Forward Deployed Engineer track (Build level).

## The problem

About 18% of Dellivery's cash-on-delivery shipments fail the first attempt. The 40-person desk in Gurugram reaches about 35% of those customers by phone, usually after the courier has marked the parcel for return. Each return costs the brand INR 150 to 200 in two-way freight. (Source: client brief in the delivery pack.)

## What it does

- Messages every open NDR, newest second attempts first, in English, Hindi, Hinglish or Tamil
- Books a new slot, corrects an address after a pincode check, or switches the order to prepaid
- Writes each outcome to the TMS with a signed intent and an Idempotency-Key, so retries never double-book a courier
- Lets the desk see every conversation, take over, and track rescues and cost per rescue

## Security, built in

- Outreach carries no links and proves itself with order facts, so it cannot be confused with the "update your address" parcel scam
- Address changes that move a parcel to another region need a step-up check or go to the desk
- The language model has no tools and can only pick from a fixed list of actions; code decides
- Phone numbers, addresses and names never reach the model; a canary test in CI fails the build if they do
- STOP and desk actions are kept in a hash-chained audit log

## Run it locally

Clone this repo, open a terminal in its folder, then:

```
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env   # fill in values
python -m app.db.migrate
uvicorn app.main:app --reload
```

## Tests and evals

```
pytest -q
python -m evals.run --set gold
python -m evals.run --set mutated
python -m evals.run --set attacks
```

## Limits of this pilot

- Chat runs on a simulated customer page; WhatsApp templates are written but not sent
- One shared desk login
- Free-tier hosting and model; production would move to a model tier that does not use prompts for training

## License

MIT
