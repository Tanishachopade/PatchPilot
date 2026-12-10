# PatchPilot

An evaluated and observable AI agent for resolving software issues. The agent works through a fixed set of controlled tools, uses test feedback, and waits for human approval before anything is exported.

> **Status: Phase 1 (Foundation) complete; awaiting review.** The agent, tools, sandbox, evaluation, tracing and dashboard are **not implemented yet**. See [`PROJECT_STATUS.md`](PROJECT_STATUS.md) for exactly what works today and [`docs/design/phase0-technical-design.md`](docs/design/phase0-technical-design.md) for the approved design.

## Problem statement

Can an AI agent resolve real software issues using repository tools and test feedback, and how reliably and efficiently does it do so? PatchPilot is built to answer that with measurements:
- Each patch is judged by hidden tests, not by the agent's own claim of success.
- Every run is traced.
- No patch leaves the system without human approval.

PatchPilot never pushes to GitHub or opens pull requests.

## What works today (Phase 1)

- **Typed configuration:**
  - loaded from TOML (`configs/default.toml`) and validated with Pydantic;
  - unknown keys are rejected, so secrets cannot be put in config files.
- **Credentials:** read only from the `ANTHROPIC_API_KEY` environment variable, held as a masked `SecretStr`.
- **Provider-independent LLM interface:** messages, tool calls, tool results, opaque provider blocks, token usage (with "unavailable" kept distinct from zero), and stop reasons.
- **Deterministic replay provider** for tests and CI. It plays back scripted responses and errors (valid and invalid tool calls, retryable and fatal errors), and can check what each request contained.
- **Anthropic adapter** (official `anthropic` SDK):
  - unit-tested against a fake SDK call;
  - **not yet run against the live API**.
- **Retry wrapper:** bounded exponential backoff with full jitter, honouring `retry-after`, with every attempt counted.
- **Cost estimation** from a price table with recorded sources. Unknown prices give "unavailable" instead of a guess.
- **Logging** that redacts API-key-shaped strings.
- **CLI:** `patchpilot version`, `patchpilot config show`, and `patchpilot llm smoke`.

## Setup

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Try it (no API key needed)

```bash
uv run patchpilot version
```
```bash
uv run patchpilot config show
```
```bash
uv run patchpilot llm smoke --script configs/replay/smoke.json
```

## Development checks (same as CI)

```bash
uv run ruff check
```
```bash
uv run ruff format --check
```
```bash
uv run mypy
```
```bash
uv run pytest
```

The test suite blocks all outbound network connections and removes `ANTHROPIC_API_KEY`. This proves that no test needs a paid API call or a credential.

## Technology stack

Python 3.12, Pydantic, Typer, the Anthropic Python SDK, pytest, Ruff, mypy, uv, and GitHub Actions. Docker, ripgrep, OpenTelemetry/Jaeger, SQLite and Streamlit arrive in later phases, as set out in the design document.

## Evaluation methodology, results and limitations

- **Evaluation and results:** no evaluation has been run and no results exist yet. The methodology is defined in the design document and will be documented in `docs/evaluation.md` in Phase 4.
- **Limitations today:**
  - the agent and tools do not exist yet;
  - the Anthropic adapter is unverified against the live API.
