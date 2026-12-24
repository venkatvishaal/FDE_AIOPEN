# AI tools used

| Phase | Tool | What it did | Why | What I checked by hand |
|---|---|---|---|---|
| Planning | Antigravity | Build plan, these docs | Faster scoping across brief, data and rules | Read every doc, confirmed numbers against the data pack |
| Code fixing and error rectification | Claude (Claude Code) | Fixed code and corrected errors | Faster debugging, with tests and lint run after each fix | |
| 10 | Claude (Claude Code), with a separate session for the test set | Message rules, address and slot in one message, tests; the separate session wrote the 80 unseen chats | More everyday wording understood without the model, and a test set not written by the author of the rules | |

<!-- Each phase adds a row: tool, task, reason, and what was verified manually. -->

## In the product

| Where | Model | Role | Guardrail |
|---|---|---|---|
| `app/llm/client.py` | Gemini Flash-Lite (free tier) | Classifies hard customer replies into one intent | Masked input, schema-checked output, no tools, policy gate decides |
| `evals/` local runs | Ollama `qwen3:4b` | Same role during development | Runs on the laptop, no data leaves it |
