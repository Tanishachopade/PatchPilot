# PatchPilot

An evaluated and observable AI agent for resolving software issues. The agent works through a fixed set of controlled tools, uses test feedback, and waits for human approval before anything is exported.

> **Status: Phase 2 (Agent and tools) complete; awaiting review.** The agent loop, the six tools and a minimal Docker test runner work. Approval-gated patch export, evaluation, tracing and the dashboard are **not implemented yet**. See [`PROJECT_STATUS.md`](PROJECT_STATUS.md) for exactly what works today and [`docs/design/phase0-technical-design.md`](docs/design/phase0-technical-design.md) for the approved design.

## Problem statement

Can an AI agent resolve real software issues using repository tools and test feedback, and how reliably and efficiently does it do so? PatchPilot is built to answer that with measurements:
- Each patch is judged by hidden tests, not by the agent's own claim of success.
- Every run is traced.
- No patch leaves the system without human approval.

PatchPilot never pushes to GitHub or opens pull requests.

## What works today

**Phase 2: agent and tools**
- **Agent loop** (`agent/loop.py`): sends the conversation and tool specs to the provider, validates every tool call, executes valid ones, returns a result for every call, and repeats until the model submits a patch or a limit stops it.
  - Limits: steps, tool calls, test runs, wall-clock time, tokens, optional cost (fails closed when cost is unknown), consecutive invalid outputs, consecutive tool errors, identical repeated calls.
  - `termination_reason` (why the loop stopped) is kept separate from `outcome`, which stays `not_evaluated`: a submitted patch is **not** a resolved issue.
- **Exactly six tools** behind a central registry: `list_files`, `read_file`, `search_code` (ripgrep), `run_tests`, `apply_edit`, `submit_patch`. Each has a strict Pydantic input schema (`additionalProperties: false`), path checks against traversal, `.git` and symlink escapes, and structured errors.
- **Working copies:** the agent only ever touches a temporary copy of the repository with its own baseline git commit; the original is never written to.
- **Minimal Docker test runner:** pytest runs in a container with no network, CPU/memory/PID limits, a read-only root filesystem and read-only workspace, a non-root user, all capabilities dropped, no host environment variables, and a wall-clock timeout. The model can only choose pytest targets.

**Phase 1: foundation**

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
- **CLI:** `patchpilot version`, `patchpilot config show`, `patchpilot llm smoke`, and (Phase 2) `patchpilot agent run`.

## Setup

Requires Python 3.12, [uv](https://docs.astral.sh/uv/), ripgrep (`rg`), and Docker with a running daemon.

```bash
uv sync
```

Check Docker, then build the sandbox image (downloads hash-pinned wheels on the host, then builds with no network):
```bash
scripts/ensure_docker.sh
```
```bash
scripts/build_images.sh
```
On a Linux machine where Docker is installed but not running, `sudo scripts/ensure_docker.sh --start-daemon` starts it.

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

Run the agent on the **synthetic** sample repository with a **scripted** (replay) model. The tests run for real in Docker; the original repository is not modified:
```bash
uv run patchpilot agent run --repo tests/fixtures/sample_repo --issue-file tests/fixtures/sample_repo/ISSUE.md --script configs/replay/agent_demo.json
```
The replay script is written by hand, so this demonstrates the machinery, not model capability.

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

The test suite blocks all outbound network connections and removes `ANTHROPIC_API_KEY`. This proves that no test needs a paid API call or a credential. Tests marked `docker` need Docker and the sandbox image; they are skipped without them, unless `PATCHPILOT_REQUIRE_DOCKER=1` is set (as in CI), in which case they fail.

## Technology stack

Python 3.12, Pydantic, Typer, the Anthropic Python SDK, Docker, ripgrep, pytest, Ruff, mypy, uv, and GitHub Actions. OpenTelemetry/Jaeger, SQLite and Streamlit arrive in later phases, as set out in the design document.

## Evaluation methodology, results and limitations

- **Evaluation and results:** no evaluation has been run and no results exist yet. The methodology is defined in the design document and will be documented in `docs/evaluation.md` in Phase 4.
- **Limitations today:**
  - the agent has only been driven by scripted replay responses, never by a real model;
  - the Anthropic adapter is unverified against the live API;
  - proposed patches are printed, not exported; approval-gated export is Phase 3;
  - Docker isolation has known limits (root daemon, shared kernel, uncapped workspace disk use); see `PROJECT_STATUS.md` and the design document §9.
