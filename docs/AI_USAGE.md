# AI tools used

AI coding agents wrote most of this project, in phases. I set the scope, made the product decisions and approved each phase before the next one started.

## Building it

| Work | Tool | What it did | How it was checked |
|---|---|---|---|
| Planning (21 to 22 Dec) | Antigravity | Build plan and first documents | I read every document and compared the numbers with the data pack |
| Phases 00 to 07 (22 Dec) | AI coding agent | TMS client, outbox, agent, evals, security, desk | Tests and evals after each phase; I approved each one from its report |
| Fixes and reviews (23 to 25 Dec) | Claude (Claude Code) | Reviewed the code with new messages, fixed what failed, wrote the tests | Tests, lint and rules-only evals after each round. The bugs are in the [failure log](failure_log.md) |
| Phases 09 to 12 (24 Dec) | Claude (Claude Code) | Follow-up requests, more wording, booking receipts, voice call | Live chats compared with the TMS; I approved each phase |
| Unseen test set (24 Dec) | Claude, in a separate session | Wrote 80 chats without seeing the code | Scored before any code was changed because of them |
| Voice clips (24 Dec) | Sarvam | Spoke 69 fixed sentences, with no customer data | Gemini transcribed all 69 and the words match. No native listener yet |

## Decisions I made, not the AI

- A loose yes counts only if the customer's own words and the model agree
- After one reminder the chat goes to the desk, and the customer gets one automatic call
- One slot change per chat, then a person takes over

## Where AI was not trusted

- **Money, dates and bookings:** fixed rules decide these. The model never calls the TMS.
- **Replies:** all of them are fixed texts. The model writes none.
- **Addresses:** they are not sent to the model while the agent is waiting for one.

## Not checked by a person yet

- The Hindi and Tamil texts need a native reader
- The Hindi and Tamil voice clips need a native listener

## In the product

| Where | Model | Role | Guardrail |
|---|---|---|---|
| `app/llm/client.py` | Gemini Flash-Lite (free tier) | Reads hard customer replies as one intent | Masked input, checked output, no tools; the rules decide |
