# AI tools used

| Phase | Tool | What it did | Why | What I checked by hand |
|---|---|---|---|---|
| Planning | Antigravity | Build plan, these docs | Faster scoping across brief, data and rules | Read every doc, confirmed numbers against the data pack |
| Code fixing and error rectification | Claude (Claude Code) | Fixed code and corrected errors | Faster debugging, with tests and lint run after each fix | |

<!-- Each phase adds a row: tool, task, reason, and what was verified manually. -->

## In the product

| Where | Model | Role | Guardrail |
|---|---|---|---|
| `app/llm/client.py` | Gemini Flash-Lite (free tier) | Classifies hard customer replies into one intent | Masked input, schema-checked output, no tools, policy gate decides |
| `evals/` local runs | Ollama `qwen3:4b` | Same role during development | Runs on the laptop, no data leaves it |
