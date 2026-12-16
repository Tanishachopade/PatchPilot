# PatchPilot

An evaluated and observable AI agent for resolving software issues. The agent works through a fixed set of controlled tools, uses test feedback, and waits for human approval before anything is exported.

> **Status: Phase 5 Stage 5B (Jaeger export, dashboard, end-to-end verification) complete; awaiting review.** Phases 0–4 and Stage 5A are approved. The agent loop, the six tools, a hardened Docker test runner, patch validation, an approval-gated export, and an evaluation framework (baseline vs agent, hidden-test grading, metrics, failure taxonomy, SQLite results, ablations) work. **No real-model evaluation has been run yet.** Runs and evaluations can be traced with OpenTelemetry (off by default) and viewed in a local Jaeger, and evaluation results can be browsed in a read-only Streamlit dashboard (see [`docs/observability.md`](docs/observability.md)). See [`PROJECT_STATUS.md`](PROJECT_STATUS.md) for exactly what works today, [`docs/evaluation.md`](docs/evaluation.md) for the evaluation method, [`docs/security.md`](docs/security.md) for the security model, and [`docs/design/phase0-technical-design.md`](docs/design/phase0-technical-design.md) for the approved design.

## Problem statement

Can an AI agent resolve real software issues using repository tools and test feedback, and how reliably and efficiently does it do so? PatchPilot is built to answer that with measurements:
- Each patch is judged by hidden tests, not by the agent's own claim of success.
- Every run is traced.
- No patch leaves the system without human approval.

PatchPilot never pushes to GitHub or opens pull requests.

## What works today

**Web agent workspace: browser UI (Stage 3) on the Stage 2 backend** (details in [`docs/web.md`](docs/web.md))
- **`patchpilot web`** opens a Streamlit UI on 127.0.0.1 only, behind a per-start access token. In the browser: enter a public GitHub repository URL, describe the issue, choose a model profile and start a run; watch live progress (state, step, tool events, test results); cancel or run again; review the patch (diff, files, test runs, fingerprint); approve or reject; and export an approved patch to a new local file. There is no download button, and approval never applies, commits or pushes anything. The six observability pages are included unchanged and read-only.
- The UI process gets an allow-listed environment (no API key or other credentials) and refuses to start if it finds any. It never runs an agent or repository code.
- **`patchpilot worker`**, the only web process that holds the API key, runs queued jobs one at a time. For each job it shallow-clones a public `https://github.com/<owner>/<repo>` anonymously with a hardened git (no hooks, no credentials, https only, size, file-count and time limits), runs the same agent as `agent run` on a separate working copy, and saves a submitted patch for the existing fingerprint-checked review gate. Nothing is applied, committed or pushed.
- **File-based job queue** with a single-worker lock, at-most-once claims, duplicate-submission detection, cancellation, crash and stale-job recovery, removal of leftover containers and working copies, and storage limits with retention.
- **Fixed model profiles** (`configs/web.toml`): the browser chooses a profile by name, never a model string. A paid profile must set a cost limit.
- **Live progress**: structured progress events and per-call test-result summaries, without model text, tool arguments, file contents or patches.
- **Worker liveness** that does not trust a PID alone (heartbeat, process start time, boot id, worker instance id), **review-aware retention** (approved patches that are not exported yet are never deleted; new runs are refused instead when storage is full), and review/export actions protected against pruning.

**Phase 5: observability** (details, verification and limits in [`docs/observability.md`](docs/observability.md))
- **OpenTelemetry traces** of agent runs, LLM requests and retries, tool calls, sandbox test runs, patch submission, baseline runs, evaluation runs and grading. Off by default. Only safe structured values are exported (identifiers, counts, durations, statuses, error types); prompts, file contents, tool arguments, patch text, error messages and paths are never recorded, which the tracing wrapper enforces.
- **Jaeger** over OTLP/HTTP: `docker/observability.compose.yaml` runs a digest-pinned Jaeger v2 on 127.0.0.1 only. A down or hanging collector never changes a run's result or delays exit by more than the configured timeouts.
- **Read-only Streamlit dashboard** (`patchpilot dashboard`): overview, baseline vs agent, failure analysis, performance, experiment history and saved runs, with links to each run's trace. It reads the SQLite results read-only, never shows patch text or other sensitive fields, and shows unmeasured values as "unavailable", never 0.

**Phase 4: evaluation** (details, trust boundaries and limits in [`docs/evaluation.md`](docs/evaluation.md))
- **Benchmark tasks** with a validated schema: issue, snapshot, hidden tests kept outside the snapshot, a reference fix, and recorded provenance (synthetic or historical, never mixed up). The current dataset is **5 synthetic tasks** (3 dev, 2 held-out), each verified with real test runs.
- **Two systems on equal inputs:** a single-pass baseline (one LLM call, PatchPilot-retrieved context, no tools or test feedback) and the iterative agent. Both produce patches through the same tools and patch policy.
- **Hidden-test grading** after the run, on a fresh copy: the patch is validated, may not touch test configuration, listed test files are restored, hidden tests are added, and exactly the listed tests run in the Docker sandbox. Resolved means every fail-to-pass and pass-to-pass test passed.
- **Metrics** (resolution, hidden-test pass, regression, patch and tool-call validity, steps, tool calls, tokens, cost, time, latency) with "unavailable" kept distinct from zero; **failure taxonomy** with automatic and human labels; **repeats and ablations** (one factor per variant); **append-only SQLite results** with configs, dataset digest and git commit.

**Phase 3: sandbox hardening and human approval** (details and limits in [`docs/security.md`](docs/security.md))
- **Hardened test container:** in addition to Phase 2's controls, a private IPC and cgroup namespace, no daemon logs, no core dumps, bounded open files, a `noexec` `/tmp`, the image run by its pinned ID, and a refusal to run if the daemon has seccomp disabled. Capability drop, no-new-privileges, CPU and process limits are now tested against real Docker.
- **Race-free file access:** tools open files component by component without following symlinks, refuse FIFOs and other special files, and write atomically, so a write cannot escape through a swapped directory, a symlink or a hard link.
- **Byte-exact, validated patches:** CRLF and gitignored files are handled correctly, a repository's `.gitattributes` cannot alter the patch, and a strict validator refuses deletions, renames, mode changes, symlinks, binaries, unsafe paths and malformed hunks. The fingerprint (SHA-256) is deterministic.
- **Human approval gate:** `agent run --save-dir` stores the run; `review show`, `review approve`/`reject` (you must type the patch fingerprint) and `review export`. Export is refused unless the latest decision approves the exact current patch, never writes inside the original repository, never overwrites, and checks the patch still applies. Nothing is pushed or applied for you.

**Phase 2: agent and tools**
- **Agent loop** (`agent/loop.py`): sends the conversation and tool specs to the provider, validates every tool call, executes valid ones, returns a result for every call, and repeats until the model submits a patch or a limit stops it.
  - Limits: steps, tool calls, test runs, wall-clock time, tokens, optional cost (fails closed when cost is unknown), consecutive invalid outputs, consecutive tool errors, identical repeated calls.
  - `termination_reason` (why the loop stopped) is kept separate from `outcome`, which stays `not_evaluated`: a submitted patch is **not** a resolved issue.
- **Exactly six tools** behind a central registry: `list_files`, `read_file`, `search_code` (ripgrep), `run_tests`, `apply_edit`, `submit_patch`. Each has a strict Pydantic input schema (`additionalProperties: false`), path checks against traversal, `.git` and symlink escapes, and structured errors.
- **Working copies:** the agent only ever touches a temporary copy of the repository with its own baseline git commit; the original is never written to.
- **Docker test runner:** pytest runs in a container with no network, CPU/memory/PID limits, a read-only root filesystem and read-only workspace, a non-root user, all capabilities dropped, no host environment variables, and a wall-clock timeout. The model can only choose pytest targets.

**Phase 1: foundation**

- **Typed configuration:**
  - loaded from TOML (`configs/default.toml`) and validated with Pydantic;
  - unknown keys are rejected, so secrets cannot be put in config files.
- **Credentials:** read only from the `ANTHROPIC_API_KEY` or `OPENROUTER_API_KEY` environment variable, held as a masked `SecretStr`.
- **Provider-independent LLM interface:** messages, tool calls, tool results, opaque provider blocks, token usage (with "unavailable" kept distinct from zero), and stop reasons.
- **Deterministic replay provider** for tests and CI. It plays back scripted responses and errors (valid and invalid tool calls, retryable and fatal errors), and can check what each request contained.
- **Anthropic adapter** (official `anthropic` SDK):
  - unit-tested against a fake SDK call;
  - **not yet run against the live API**.
- **OpenRouter adapter** (OpenAI-compatible Chat Completions, `llm/openrouter_provider.py`): free and paid OpenRouter models, including the `openrouter-free` web profile. Unit-tested against mocked HTTP; the opt-in live test needs your key. See [docs/providers.md](docs/providers.md).
- **Retry wrapper:** bounded exponential backoff with full jitter, honouring `retry-after`, with every attempt counted.
- **Cost estimation** from a price table with recorded sources. Unknown prices give "unavailable" instead of a guess.
- **Logging** that redacts API-key-shaped strings.
- **CLI:** `patchpilot version`, `patchpilot config show`, `patchpilot llm smoke`, `patchpilot llm check` (one real call: key, model, tool calling), (Phase 2) `patchpilot agent run`, (Phase 3) `patchpilot review show|approve|reject|export`, (Phase 4) `patchpilot eval validate|run|list|report|label`, (Phase 5) `patchpilot dashboard`, and (web) `patchpilot worker` and `patchpilot web`.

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

Review and export a patch (human approval gate):
```bash
uv run patchpilot agent run --repo tests/fixtures/sample_repo --issue-file tests/fixtures/sample_repo/ISSUE.md --script configs/replay/agent_demo.json --save-dir runs
```
```bash
uv run patchpilot review show runs/<RUN_ID>
```
```bash
uv run patchpilot review approve runs/<RUN_ID> --fingerprint <FINGERPRINT> --reviewer "Your Name"
```
```bash
uv run patchpilot review export runs/<RUN_ID> --out fix.patch
```
`scripts/demo_review.sh` runs this whole flow, including the refusals, and is part of CI.

Trace a run in a local Jaeger (needs Docker), then open http://localhost:16686 (service `patchpilot`):
```bash
docker compose -f docker/observability.compose.yaml up -d --wait
```
```bash
uv run patchpilot agent run --repo tests/fixtures/sample_repo --issue-file tests/fixtures/sample_repo/ISSUE.md --script configs/replay/agent_demo.json --config configs/telemetry-otlp.toml
```

Evaluate (scripted replay "model", real Docker grading; demonstrates the pipeline, **not** model capability):
```bash
uv run patchpilot eval validate --verify
```
```bash
uv run patchpilot eval run configs/eval/replay-smoke.toml
```
```bash
uv run patchpilot eval report
```

Browse the results in the read-only dashboard (optional extra), then open http://127.0.0.1:8501:
```bash
uv sync --extra dashboard
```
```bash
uv run patchpilot dashboard --db results/evaluations.sqlite3 --runs-dir runs --jaeger-url http://localhost:16686
```

Run the web UI and, in a second terminal, the worker (jobs in `~/.local/state/patchpilot/web`, exports in `~/PatchPilot-exports`; both need the `dashboard` extra for the UI):
```bash
uv run patchpilot web
```
```bash
uv run patchpilot worker
```
Open the sign-in link that `patchpilot web` prints. The `replay-demo` profile makes no API calls; `claude-opus` needs `ANTHROPIC_API_KEY` and `openrouter-free` (a free model through OpenRouter) needs `OPENROUTER_API_KEY`, each in the worker's environment only:
```bash
export OPENROUTER_API_KEY='sk-or-v1-...'
```
```bash
uv run patchpilot llm check --config configs/web/openrouter-free.toml
```
```bash
uv run patchpilot worker
```
Free models change and are rate-limited; see [docs/providers.md](docs/providers.md).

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

The test suite blocks all outbound network connections and removes `ANTHROPIC_API_KEY` and `OPENROUTER_API_KEY`. This proves that no test needs a paid API call or a credential. Tests marked `docker` need Docker and the sandbox image; they are skipped without them, unless `PATCHPILOT_REQUIRE_DOCKER=1` is set (as in CI), in which case they fail. The dashboard tests need the `dashboard` extra (`uv sync --all-extras`); `PATCHPILOT_REQUIRE_DASHBOARD=1` makes a missing Streamlit fail them. Tests marked `jaeger` need a running Jaeger (start it as above) and skip otherwise; `PATCHPILOT_REQUIRE_JAEGER=1` makes them fail (CI's `jaeger` job). The test marked `openrouter` calls OpenRouter's free model with your key and runs only with `PATCHPILOT_OPENROUTER_TESTS=1` and `OPENROUTER_API_KEY` set.

## Technology stack

Python 3.12, Pydantic, Typer, the Anthropic Python SDK, Docker, ripgrep, pytest, SQLite (Python's built-in `sqlite3`), Ruff, mypy, uv, and GitHub Actions. OpenTelemetry (API, SDK and the OTLP/HTTP exporter) for tracing, Jaeger v2 (Docker Compose) to view traces, and Streamlit (optional `dashboard` extra) for the dashboard.

## Evaluation methodology, results and limitations

- **Evaluation:** the methodology is in [`docs/evaluation.md`](docs/evaluation.md).
- **Results:** **none measured yet.** Only scripted replay evaluations have run; they test the pipeline and say nothing about model capability. Measured results will go in `docs/results.md` (Phase 6).
- **Limitations today:**
  - the agent and the baseline have only been driven by scripted replay responses, never by a real model;
  - the benchmark has 5 synthetic tasks, far below the 30–40 target, and no historical tasks;
  - during grading, patched code runs in the same process as pytest, so a deliberately malicious patch could tamper with the result (see `docs/evaluation.md` §4);
  - the Anthropic adapter is unverified against the live API;
  - approval records are local files, not signed: they record a decision but cannot prove who made it;
  - Docker isolation has known limits (root daemon, shared kernel, no user namespaces, uncapped output-directory disk use); see [`docs/security.md`](docs/security.md).
