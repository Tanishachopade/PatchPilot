# PatchPilot — Project Status

## Current phase
**OpenRouter provider (free models), on top of web Stage 3.** Implemented and verified (below); **awaiting review**. Nothing is committed or pushed. The previous milestone follows.

**Web agent workspace — Stage 3 complete (3a–3h): the browser UI on the Stage 2 backend.**
The owner authorised completing all of Stage 3 without stopping between substeps. Stage 3 is implemented and verified (below) and is **awaiting review and explicit approval**. It is built in the working clone on top of Stage 2 (`3757d6a` + `patchpilot-phase5-final.patch` + `patchpilot-web-stage2.patch`) and delivered as one patch, `patchpilot-web-stage3.patch`; nothing is committed or pushed, as instructed. Phase 6 has not started.

## Approval status
| Phase | Status |
|---|---|
| 0 Inspection & design | Approved (decisions D1–D8, see `docs/design/phase0-technical-design.md` §8) |
| 1 Foundation | Approved |
| 2 Agent and tools | Approved |
| 3 Sandbox and approval | Approved (pushed at `14d3c89`, including the WSL file-mode fix) |
| 4 Evaluation | Approved (pushed at `46f8591`; MIT licensing pushed by the owner at `9e86d63`) |
| 5A Tracing instrumentation | Approved (committed and pushed by the owner at `3757d6a`) |
| 5B Jaeger, dashboard, end-to-end | Submitted for review with the fixes after review, not yet approved |
| Web 1 Inspection and plan | Approved with W1–W7 and additional requirements 1–6 |
| Web 2 Backend | Verified by the owner in their repository (930 passed, 4 skipped; Jaeger 3 passed; Ruff, format, mypy clean); Stage 3 plan approved with D1–D5 |
| Web 3 Browser UI (3a–3h) | Submitted for review as one patch, not yet approved |
| OpenRouter provider and `openrouter-free` profile | Submitted for review, not yet approved |
| 6 | Not started |

## OpenRouter provider (free models)
Full description in `docs/providers.md`.

### Implemented
- `llm/openrouter_provider.py`: OpenAI-compatible Chat Completions adapter over `httpx2` (already installed with the Anthropic SDK; now declared directly, no new package). It handles system, user and assistant messages, tool specs, several tool calls per response, JSON arguments (malformed ones are kept for schema rejection, never executed), tool results (`ERROR: ` prefix for errors), stop reasons, usage (cached tokens counted once; unreported never zero), request IDs, timeouts and connection failures. `reasoning_details` is echoed back opaquely; reasoning text is dropped.
- Errors mapped onto the existing hierarchy, so `RetryingProvider` retries only transient failures. New fatal types: `quota_exceeded` (a 429 that resets more than 5 minutes later, e.g. the daily free-model cap) and `unexpected_charge` (a charge reported for a `:free` model stops the run). Key never in messages (removed if echoed).
- Fixed base URL. No fallback model list or router is ever sent; `openrouter/...` routers are refused in config. The model must be an exact `vendor/model` ID.
- `OPENROUTER_API_KEY` (environment only): factory, `config show` (set/not set), redaction in logs and traces (`sk-or-…` and the value), removed from the dashboard's environment, never given to the UI, git or Docker.
- Web: profile `openrouter-free` → `configs/web/openrouter-free.toml` (`z-ai/glm-5.3:free`, `max_cost_usd = 0.05`). Every OpenRouter profile needs a cost limit; a profile named `…-free` must use a `:free` model. When a model call fails, the job message now says why (for example a rejected key or a rate limit).
- Price table: `z-ai/glm-5.3:free` at $0 with its source (OpenRouter models API, retrieved 2026-12-16). Other models stay "unknown", never zero.
- CLI: `patchpilot llm check --config …` makes one real call that offers a tool and reports missing or rejected key, unavailable model, no tool calling, rate limit or quota. It refuses paid models without `--allow-paid`.

### Model selection evidence (2026-12-16)
From `GET https://openrouter.ai/api/v1/models` and `/models/z-ai/glm-5.3:free/endpoints` (public, no key): prompt and completion price `0`; supported parameters include `tools` and `tool_choice`; one endpoint, status up, 100% recent uptime; 1M context. 16 free models were listed; routers and models without `tools`/`tool_choice` were excluded. **Not exercised with a live key** (none was available here); the opt-in live test and `llm check` do that.

### Tests executed (actual results, 2026-12-16)
| Check | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 PATCHPILOT_REQUIRE_DASHBOARD=1 uv run pytest` | **1185 passed, 6 skipped** (3 Jaeger, 1 network, 1 browser, 1 OpenRouter live: each opt-in, run below). Stage 3 had 1078 passed: 107 new tests (`test_openrouter_provider.py` 66, `test_openrouter_integration.py` 41). |
| `-m jaeger` (Jaeger up) / `-m network` / `-m browser` | 3 passed / 1 passed / 1 passed (the browser test now also puts an OpenRouter sentinel key in the parent environment and checks the UI process never has it) |
| `-m openrouter` without a key | 1 skipped (needs `PATCHPILOT_OPENROUTER_TESTS=1` and your `OPENROUTER_API_KEY`) |
| Ruff check / format check / mypy | all passed / 149 files already formatted / no issues in 141 source files |
| `llm smoke`, agent demo, `scripts/demo_review.sh` | exit 0 each |
| `patchpilot llm check --config configs/web/openrouter-free.toml` without a key | exit 2: "OPENROUTER_API_KEY environment variable is not set" |
| `git diff -- tests/fixtures evaluation_data` | unchanged |

Two existing tests had their expected values updated for intended changes, not loosened: the shipped profile list now includes `openrouter-free`, and the no-patch message of a model error now includes the reason.

### Limitations
- Free models change, are rate-limited per minute and per day, and vary in tool-calling quality; some free endpoints may log prompts (your issue text and code).
- In traces the OpenRouter model ID is `[filtered]` (the unchanged Stage 5 rule refuses values with a slash); the provider is shown and the full name stays in results.
- If OpenRouter reports a different model name in its response than the configured one, and the price table does not list it, the cost is unknown and the cost limit stops the run (fail closed).

## Web agent workspace, Stage 3 (3a–3h): browser UI
Full description in `docs/web.md` §4a–§4c (backend additions) and §8–§9 (UI and its tests).

### Stage 3b–3h: implemented functionality
- **3b Launcher and access token:** `patchpilot web` (`web/launch.py`, `web/auth.py`). Binds 127.0.0.1 with `server.allowedHosts` limited to `localhost`/`127.0.0.1`, CORS and XSRF protection on, no error details in the browser, no usage statistics. A new 256-bit token for every start, printed once as a sign-in link; the UI process gets only its SHA-256, in its environment. The UI's environment is an allow-list; the UI refuses to run if a non-empty credential-like variable is present.
- **3c App shell:** `web/app.py` (entry: environment check, sign-in, navigation) with two sections: Agent Workspace (New run, Runs, Run details) and Observability (read-only), the six existing pages rendered by the same `dashboard.app.render_page` that `patchpilot dashboard` uses (a pure extraction; the dashboard command is unchanged).
- **3d New run:** URL, issue and profile form against `JobStore.submit`, with clear refusals (bad URL, empty issue, full queue, storage limit) and duplicate handling.
- **3e Runs and progress:** runs table; run details with live progress (`st.fragment(run_every=…)` only while the run is active; refreshing stops when it ends), structured events and test summaries, a stalled-run warning based on worker liveness, **Cancel run** and **Run again**.
- **3f Review:** diff, fingerprint, files, test runs, latest decision; approve (name plus confirmation, bound to the fingerprint on screen), reject (reason), export to a new file in `exports_dir`, all through `web.review` and the unchanged gate. No download button; nothing applied, committed or pushed.
- **3g Tests:** AppTest suite (`test_web_app.py`, 37), launcher and token (`test_web_launch.py`, 19), view rows (`test_web_views.py`, 14), and an opt-in browser end-to-end test (`test_web_browser.py` with `tests/browser/web_flow.cjs`, Node Playwright).
- **3h:** `docs/web.md` §6, §8, §9; `README.md`; `docs/security.md` §2.8; a CI step that starts `patchpilot web`, checks its health endpoint and sign-in link, and runs the worker until idle.

### Stage 3 files (relative to Stage 2)
- New (26): `src/patchpilot/web/{app,auth,launch,liveness,review,ui,views}.py`, `src/patchpilot/web/ui_pages/{__init__,new_run,runs,run,obs_overview,obs_comparison,obs_failures,obs_performance,obs_history,obs_saved_runs}.py`, `tests/browser/{run_worker.py,web_flow.cjs}`, `tests/integration/test_web_browser.py`, `tests/unit/test_web_{app,launch,liveness,retention,review,views}.py`.
- Modified (14): `.github/workflows/ci.yml`, `PROJECT_STATUS.md`, `README.md`, `configs/web.toml`, `docs/security.md`, `docs/web.md`, `pyproject.toml` (a `browser` test marker only), `src/patchpilot/cli.py` (`web` command; `worker` uses `open_job_store` and the beacon), `src/patchpilot/dashboard/app.py` (`render_page` extracted from `main`), `src/patchpilot/web/{config,jobs,worker}.py`, `tests/unit/test_web_cli.py` (one assertion added), `tests/unit/test_web_worker.py` (tests added only).
- No dependency added (`uv.lock` unchanged). No existing test removed or weakened.

### Stage 3: tests executed (actual results, 2026-12-16, final state)
| Check | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 PATCHPILOT_REQUIRE_DASHBOARD=1 uv run pytest` | **1078 passed, 5 skipped** (3 Jaeger, 1 network, 1 browser: each run separately below). Stage 2 had 930 passed: 148 new tests. |
| `PATCHPILOT_BROWSER_TESTS=1 uv run pytest -m browser` (headless Chromium, real UI and worker processes, Docker) | 1 passed. The browser saw Queued → Running → Finished without reloading, approved and exported; the exported file equals the patch; the origin repository is unchanged; the UI process had neither the API key nor the GitHub token of its parent. |
| `PATCHPILOT_REQUIRE_JAEGER=1 uv run pytest -m jaeger` (Jaeger up) | 3 passed |
| `PATCHPILOT_NETWORK_TESTS=1 uv run pytest -m network` | 1 passed |
| `uv run ruff check` / `uv run ruff format --check` / `uv run mypy` | all passed / 144 files already formatted / no issues in 137 source files |
| Agent demo (CI command), `scripts/demo_review.sh`, the new CI web step (run locally) | exit 0 / exit 0 / exit 0 |
| `git diff --exit-code -- tests/fixtures evaluation_data` | unchanged |
| Manual: real `patchpilot web` and real `patchpilot worker`, run submitted in a browser for `octocat/Hello-World` | real clone (commit `7fd1a60…`), finished with `model_error` (the demo script only fits the sample repository), shown as "finished without submitting a patch"; worker stopped cleanly |

### Stage 3: decisions and limitations
- **Page files.** Pages are small scripts in `web/ui_pages/` (code in `web/ui.py`) so that Streamlit's AppTest can open each page; the directory is not called `pages/`, which Streamlit would auto-discover.
- **Browser test is opt-in** (`PATCHPILOT_BROWSER_TESTS=1`; Node.js with `playwright` and Docker). CI runs the AppTest suite and a start-up smoke step, not the browser test. In the browser test the worker clones a local origin instead of github.com (the demo script only fits the sample repository); the real clone is covered by the network test and the manual run.
- **Empty credential variables are ignored** by the UI's environment check: Streamlit sets `MAPBOX_API_KEY=""` itself. Any non-empty one stops the UI.
- Streamlit's table toolbar offers a CSV download of table contents (run metadata, events, test summaries; never the patch), and the patch code block has a copy button.
- The token protects against other local pages and programs, not against processes running as the same OS user. Single user, one machine.

### Ruff file count: owner's 229 vs the clone
Unchanged from the Stage 3a finding below: the clone now formats 144 files (Stage 2: 119). The difference in the owner's repository comes from extra `.py`/`.md` files there that are neither excluded nor gitignored; the read-only commands to list them are in the Stage 3a report.

## Web agent workspace, Stage 3a: backend additions
Stage 3 plan approved with D1 (access token), D2 (no model reasoning or raw tool arguments in the UI), D3 (no browser download; export to a new local file only), D4 (worker stays a separately started process), D5 (retention from the last review decision), and requirements: never auto-delete an approved, unexported patch (refuse submissions instead); robust worker liveness (not PID alone: stale heartbeats, PID reuse); investigate the Ruff file-count difference without touching recovery files; keep the six observability pages and Stage 2 guarantees; stay in scope; stop after each substep. Full description: `docs/web.md` §4a–§4c.

### Implemented functionality
- **Worker liveness** (`web/liveness.py`): `worker.json` written atomically at start and every `heartbeat_s` by a worker thread (idle or busy), removed on a clean stop. It records a random instance id, PID, process start time (`/proc/<pid>/stat` field 22), kernel boot id and current job. `worker_liveness()` reports `running` / `stale` (process exists, heartbeat too old) / `stopped` (no record, PID gone, PID reused by another process, record from before a reboot) / `unknown` (unreadable). Jobs record the claiming `worker_instance`; the running worker fails jobs claimed by any other instance, even with a live PID and fresh heartbeat.
- **Review service** (`web/review.py`): `load_review` (patch, fingerprint of exactly those bytes, files, gate state, structured test summaries; no reasoning text or tool arguments), `approve_job`, `reject_job`, `export_job`. Each holds the job lock and calls the existing gate unchanged. Export writes a new file in `exports_dir` named `patchpilot-<owner>-<repo>-<job12>-<sha12>.patch` (`-2`, `-3`… if taken); never a browser-supplied path, never an overwrite, never inside the jobs directory.
- **Retention (D5) and protection (requirement 1):** age counts from the later of the last status update and the last review decision. Pruning takes each job's lock without waiting and skips held jobs. Never auto-deleted: approved patches not exported since the approval (even above the size limit), and runs whose review records are unreadable or no longer match the submitted patch.
- **Storage limit at submission:** `JobStore.submit` raises `StorageLimitError` when storage exceeds `max_total_bytes` or free space is below `min_free_bytes`, with a message that approved patches are kept until exported or rejected. `web.config.open_job_store()` applies the limits (the worker uses it).
- **Config:** `exports_dir` (default `~/PatchPilot-exports`; must not contain or be inside `jobs_dir`) and `ui_port` (default 8502, 1024–65535) in `WebSettings` and `configs/web.toml`.

### Files changed in Stage 3a (relative to Stage 2)
- New: `src/patchpilot/web/liveness.py`, `src/patchpilot/web/review.py`, `tests/unit/test_web_liveness.py` (28), `tests/unit/test_web_retention.py` (20), `tests/unit/test_web_review.py` (18).
- Modified: `src/patchpilot/web/jobs.py` (`worker_instance`, `StorageLimitError`, storage limits in the constructor, `job_lock`, `run_store`, `retention`, locked review-aware `prune`), `src/patchpilot/web/worker.py` (instance id, `beacon()`, instance-aware recovery), `src/patchpilot/web/config.py` (`exports_dir`, `ui_port`, `open_job_store`), `src/patchpilot/cli.py` (`worker` uses `open_job_store` and runs inside the beacon), `configs/web.toml`, `docs/web.md`, `PROJECT_STATUS.md`, `tests/unit/test_web_worker.py` (12 tests added), `tests/unit/test_web_cli.py` (one assertion added: `worker.json` removed after a clean stop).
- Existing tests: none removed, none weakened. `recover_stale`, `claim_next` and `JobStore()` keep their earlier signatures (new parameters are optional).

### Tests executed (actual results, 2026-12-16)
| Check | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 PATCHPILOT_REQUIRE_DASHBOARD=1 uv run pytest` | **1008 passed, 4 skipped** (3 Jaeger tests, Jaeger not running; 1 opt-in network test). Stage 2 had 930 passed, 4 skipped: 78 new tests. |
| `PATCHPILOT_REQUIRE_JAEGER=1 uv run pytest -m jaeger` (Jaeger up, run separately) | 3 passed |
| `PATCHPILOT_NETWORK_TESTS=1 uv run pytest -m network` (run separately) | 1 passed |
| `uv run ruff check` / `uv run ruff format --check` / `uv run mypy` | all passed / 124 files already formatted / no issues in 117 source files |
| Agent demo (CI command) and `scripts/demo_review.sh` | exit 0 (`patch_submitted`, 7 steps) / exit 0, approval-gate demo passed |
| `git diff --exit-code -- tests/fixtures evaluation_data` | unchanged |
| Mutation checks (each made tests fail, then restored) | approval protection removed: 5 fail; prune without the job lock: 1; no start-time check: 2; no instance check: 2; no submit storage check: 3; retention from `updated_at` only: 2 |
| Manual: real `patchpilot worker` | `worker_liveness` reported `running` while it served and `stopped` after Ctrl-C (exit 0; `worker.json` removed) |
| Original repository `/home/user/PatchPilot` | still `3757d6a` with the same 31 status entries; not modified. Recovery patches in the deliver directory untouched. |

### Ruff file count: 229 (owner's repository) vs 119 (working clone)
Investigated read-only; nothing deleted or modified. The clone's 119 (now 124) is exactly the tracked and new project `.py` files plus 14 `.md` files (Ruff 0.17.6 also formats Python code blocks in Markdown), minus `tests/fixtures` and `evaluation_data` (`extend-exclude`). Per state: `46f8591` 85, `9e86d63` 85, `3757d6a` 94, Phase 5 105, Stage 2 119. The Ruff version is pinned by `uv.lock`, so the version does not explain the difference. Ruff skips `.venv` by default in any case, but applies `.gitignore` only inside a git repository (tested: without `.git`, a gitignored `build/` file was counted). The 110 extra files must therefore be `.py`/`.md` files in the owner's directory that are neither excluded nor gitignored, most likely restored or extracted copies of earlier states, or recovery folders inside the repository directory. This cannot be confirmed from here; read-only commands for the owner are in the Stage 3a report.

### Outstanding issues and limitations (Stage 3a)
- No UI yet: liveness, review and export are reachable from Python only until Stages 3b–3f.
- Approved patches are never pruned, so un-exported approvals can fill storage; submissions are then refused with a clear message until they are exported or rejected.
- Liveness is advisory (same-user processes can write `worker.json`) and needs the UI and worker in one PID namespace; without `/proc` only the heartbeat age is checked.
- `storage_used()` walks the jobs tree on every submission (bounded by the storage limit; acceptable for a single user).

## Web agent workspace, Stage 2: backend
Plan approved with W1–W7 and the owner's additional requirements: browser approval only through the existing fingerprint-checked gate (no automatic apply, commit or push; export writes a new file); the six observability pages stay read-only, with the Agent Workspace as a separate section (Stage 3); hardened worker (crashes, cancellation, duplicates, stale jobs, container cleanup, storage limits); all sandbox, secret, tracing and security guarantees kept. Full description: **`docs/web.md`**.

Before implementation the original repository (`/home/user/PatchPilot`) was compared with the working clone by content, not only by HEAD. Both are at `3757d6a` with the same 31 `git status` entries, but 7 files differ: the original holds Stage 5B before the review fixes (identical to `3757d6a` + `patchpilot-stage5b.patch`), the clone holds the complete Phase 5 (`3757d6a` + `patchpilot-phase5-final.patch`). Stage 2 was built in the clone; the original was not modified (re-checked after Stage 2: still identical to `3757d6a` + `patchpilot-stage5b.patch`).

### Implemented functionality
- **Shared run service** (`agent/service.py`): `run_agent(...)`, used by `patchpilot agent run` (its output is byte-for-byte the same as before, except the temporary path and wall time) and by the worker.
- **Agent loop hooks (W5):** an optional progress observer (structured `ProgressEvent`s only, no model text, arguments, file contents or patches; an observer error is logged and ignored) and an optional cancel check before every LLM call and tool call (`AgentCancelled`). Without them a run is identical to before.
- **Test-result summaries (W6):** `ToolCallRecord.test_summary` for successful `run_tests` calls (status, exit code, counts, up to 50 failing test IDs, a truncation flag, duration).
- **Hardened GitHub clone (W4):** a strict URL pattern, an anonymous shallow clone with an allowlisted environment, https only, no redirects, hooks, submodules or LFS, object checks, and time, size and file-count limits.
- **File-based job queue:** a single-worker lock, at-most-once claims, duplicate detection under a lock, a bounded queue, cancellation (queued and running), stale and crashed-worker recovery, capped events, retention and storage limits, no-follow and size-capped record reads.
- **Worker (W3):** `patchpilot worker [--until-idle]`. Clone, working copy, agent run with the job's label on sandbox containers, review-gate storage, cleanup of the working copy and the job's containers; on start, recovery of a crashed worker's jobs, working copies and containers. Ctrl-C or SIGTERM cancels the job in progress (lock-free) and exits.
- **Model profiles (W7):** `configs/web.toml` with `replay-demo` (no API calls) and `claude-opus` (paid, `max_cost_usd = 2.0`). A paid profile without a cost limit is refused at start.

### Files changed in Web Stage 2 (relative to the complete Phase 5)
- New: `src/patchpilot/agent/progress.py`, `src/patchpilot/agent/service.py`, `src/patchpilot/web/{__init__,github,jobs,config,worker}.py`, `configs/web.toml`, `configs/web/replay-demo.toml`, `configs/web/anthropic.toml`, `docs/web.md`, `tests/unit/test_agent_progress.py`, `tests/unit/test_web_github.py`, `tests/unit/test_web_jobs.py`, `tests/unit/test_web_worker.py`, `tests/unit/test_web_cli.py`, `tests/integration/test_web_docker.py`.
- Modified: `src/patchpilot/agent/loop.py` (observer, cancel check, test summaries), `src/patchpilot/agent/result.py` (`TestSummary`), `src/patchpilot/cli.py` (`agent run` uses the service; new `worker` command), `src/patchpilot/sandbox/docker_runner.py` (optional, validated extra container labels; no isolation flag changed), `pyproject.toml` (a `network` test marker), `README.md`, `docs/security.md`, `PROJECT_STATUS.md`, `tests/unit/test_docker_runner.py` (tests added only).
- Existing tests: none removed, none changed. Tests replace `cli.DockerTestRunner`, so the service takes the test runner as a parameter and that patch point still works.

### Tests executed (actual results, 2026-12-16)
| Check | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 PATCHPILOT_REQUIRE_DASHBOARD=1 uv run pytest` | **930 passed, 4 skipped** (3 Jaeger tests, Jaeger not running; 1 opt-in network test). Phase 5 had 787 passed, 3 skipped: 144 new tests. |
| `PATCHPILOT_REQUIRE_JAEGER=1 uv run pytest -m jaeger` (Jaeger up, run separately) | 3 passed |
| `PATCHPILOT_NETWORK_TESTS=1 uv run pytest -m network` (real clone of `octocat/Hello-World`, run separately) | 1 passed |
| `uv run ruff check` / `uv run ruff format --check` / `uv run mypy` | all passed / 119 files formatted / no issues in 112 source files |
| Agent demo (CI step) and `scripts/demo_review.sh` | exit 0; agent-demo output identical to Phase 5 (except temporary path and wall time); approval-gate demo passed |
| `git diff --exit-code -- tests/fixtures evaluation_data` | unchanged |
| Mutation checks | a check-then-remove claim and an unlocked submit each make a race test fail (4 real processes); a plain `git clone` runs a user-configured hook that the hardened clone does not |
| Manual: real worker process | real clone of `octocat/Hello-World` (commit `7fd1a60…`), duplicate submit returned the same job, job finished with `model_error` (the demo script does not fit that repository), no working copy or labelled container left; a second worker refused (exit 2); SIGINT stopped the worker cleanly |

### Decisions and deviations (for review)
- **Cancellation is not a termination reason.** A cancelled run raises `AgentCancelled` and produces no `AgentResult`; the job records `cancelled`. Adding a `TerminationReason` would have changed the Phase 0 vocabulary, the failure taxonomy and an existing test.
- **Container labels.** Leftover containers are found by a new `patchpilot.web-job=<id>` label, so the worker never removes containers of CLI or evaluation runs. This is the only change to the Docker runner; all isolation flags are unchanged.
- **Jobs directory** defaults to `~/.local/state/patchpilot/web` (Linux filesystem), not inside the repository: working copies are bind-mounted into Docker, and DrvFS on WSL caused the Phase 3 file-mode issue.
- **No submit command.** Jobs are queued through `JobStore.submit` (the Stage 3 UI will call it); until then from Python (`docs/web.md` §6).
- **Signal handling.** Ctrl-C only sets an in-memory flag that the cancel check reads; the handler does no file I/O, because it can run while the main thread holds a job lock.

### Outstanding issues and limitations (Web Stage 2)
- The browser UI, its review page (diff, approve, reject, export) and the Agent Workspace section are Stage 3 and not built.
- A cancel request waits for a test run already in progress (bounded by `sandbox.test_timeout_s`).
- If the worker is killed (SIGKILL), a running sandbox container keeps running until the next worker start removes it.
- Same-user processes can read and write the jobs directory; the queue uses `flock` (Linux, WSL; not native Windows).
- The paid profile has not been run against the live API (no paid calls were made).

## Phase 5 Stage 5B: Jaeger/OTLP, dashboard and end-to-end verification
Plan approved with decisions D1 (OTLP over HTTP), D2 (Jaeger v2, digest-pinned, in-memory, localhost only), D3 (Streamlit as an optional extra), D4 (Jaeger tag-search links, no migration), D5 (strictly read-only dashboard, no sensitive fields), D6 (CI runs OTLP and dashboard tests, plus a separate Jaeger job). Full description: **`docs/observability.md`** (§6–§11).

### Implemented functionality
- **Structured-only telemetry** (additional requirement 1). `tracing.py` now enforces that every exported string (attribute, event value, status description) is, after redaction, a short identifier token; anything else becomes `[filtered]`. `SpanHandle.fail(error_type)` no longer takes a description; exceptions are recorded by type name only (`exception.message` removed). Removed: the `patchpilot.termination_detail` attribute, the terminated event's `patchpilot.detail`, every free-text status description (exception, LLM-error, tool-error, test-runner-note, infrastructure-error messages) and `patchpilot.sandbox.image`. Tool names chosen by the model are traced only if registered, otherwise `unknown`. The details still exist in result records and SQLite.
- **OTLP export** (`exporter = "otlp"`): `opentelemetry-exporter-otlp-proto-http` 1.46.1 (new core dependency), imported only when selected. New config: `otlp_endpoint` (plain http(s) only: no credentials, query or fragment; unset defers to `OTEL_EXPORTER_OTLP_*`, config wins), `export_timeout_s` and `shutdown_timeout_s` (default 5 s, max 60). Spans are batched on a background thread.
- **Bounded shutdown** (additional requirement 2): no OTel atexit hook; `shutdown_tracing()` flushes on a daemon thread and gives up at `shutdown_timeout_s`, returning whether the flush finished.
- **Jaeger**: `docker/observability.compose.yaml` (Jaeger 2.20.0 pinned by multi-arch digest, in-memory, ports 16686 and 4318 on 127.0.0.1 only, non-root, read-only root filesystem, no capabilities, `no-new-privileges`, memory and PID limits, healthcheck) and `configs/telemetry-otlp.toml`.
- **Read-only store access** (additional requirement 3): `ResultStore.open_read_only()` (SQLite URI `mode=ro`, `PRAGMA query_only`, never creates a file or directory, rejects foreign or other-version databases) and `observation_categories()` (category names only, no evidence).
- **Dashboard** (`src/patchpilot/dashboard/`): `links.py` (validated, URL-encoded Jaeger tag-search links for agent runs `patchpilot.run_id` and eval runs `patchpilot.eval.run_id`, with a time window from stored timestamps; additional requirement 4), `data.py` (allow-listed views over the result database and `--save-dir` run directories, reusing `summaries()` and `aggregate()`), `app.py` (Streamlit: overview, baseline vs agent, failure analysis, performance, experiment history, saved runs; no controls that change anything), `launch.py` and the `patchpilot dashboard` command (127.0.0.1, headless, no usage statistics, no file watching, no API key passed). Streamlit 1.68.0 is the optional `dashboard` extra.
- **CI**: the main job installs all extras, requires the dashboard tests (`PATCHPILOT_REQUIRE_DASHBOARD=1`), and starts the real dashboard against the smoke-run database, checks its health endpoint and that the database is unchanged. A separate `jaeger` job starts the Compose Jaeger and runs the Jaeger integration tests with `PATCHPILOT_REQUIRE_JAEGER=1`. **Not yet run on GitHub** (nothing pushed).

### Files changed in Stage 5B (relative to `3757d6a`)
- New: `src/patchpilot/dashboard/{__init__,links,data,app,launch}.py`, `docker/observability.compose.yaml`, `configs/telemetry-otlp.toml`, `tests/otlp_helpers.py`, `tests/unit/test_tracing_otlp.py`, `tests/unit/test_dashboard_{links,data,app}.py`, `tests/integration/test_jaeger.py`.
- Modified: `src/patchpilot/observability/{tracing,attributes}.py`, `src/patchpilot/config.py`, `src/patchpilot/cli.py`, `src/patchpilot/agent/loop.py`, `src/patchpilot/evaluation/{baseline,experiment,store}.py`, `src/patchpilot/sandbox/docker_runner.py`, `src/patchpilot/tools/registry.py`, `configs/default.toml`, `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`, `tests/conftest.py` (opt-in `loopback_network` fixture), `tests/unit/test_tracing{,_agent,_isolation}.py`, `README.md`, `docs/observability.md`, `docs/security.md`, `PROJECT_STATUS.md`.

### Existing tests changed (reported for review; none removed, none weakened)
- `test_tracing.py::test_strings_are_redacted_and_capped` → replaced by `test_only_safe_tokens_are_exported` and `test_secrets_are_removed_even_when_token_shaped` (the 300-character cap no longer exists; free text is now filtered entirely, a stricter rule).
- `test_tracing.py::test_exceptions_are_recorded_redacted_and_reraised` → `..._by_type_only_...`: now asserts the message is **not** exported.
- `test_tracing.py::test_telemetry_config_is_strict`: asserted that `exporter = "otlp"` was rejected "before Stage 5B"; now asserts an unknown exporter (`zipkin`) is rejected.
- `test_tracing_agent.py::test_invalid_and_unknown_tool_calls_are_step_events`: the unregistered tool `shell` is now recorded as `unknown` (and asserted absent).
- `test_tracing_isolation.py`: one call to `fail()` updated to the one-argument form; the test's assertion is unchanged.

### Tests executed: initial Stage 5B verification (2026-12-15, before the fixes below)
| Command | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 PATCHPILOT_REQUIRE_JAEGER=1 PATCHPILOT_REQUIRE_DASHBOARD=1 uv run pytest` (Jaeger up) | **774 passed**, 0 skipped |
| `PATCHPILOT_REQUIRE_DOCKER=1 uv run pytest` (Jaeger stopped) | 771 passed, 3 skipped (the opt-in Jaeger tests: "Jaeger not reachable") |
| `PATCHPILOT_REQUIRE_JAEGER=1 uv run pytest tests/integration/test_jaeger.py` (Jaeger up) | 3 passed |
| Same with Jaeger stopped | 3 errors (fails as intended when required) |
| `uv run ruff check` / `ruff format --check` / `mypy` | All checks passed / 105 files formatted / no issues in 99 source files |
| Mutation check: unbounded wait in `_shutdown_within` | the 3 bounded-shutdown tests failed (CLI exit took 31 s); restored |

New tests: 28 OTLP (`test_tracing_otlp.py`, real exporter to an in-process fake collector: payload hierarchy and content, env/config endpoint, disabled mode, connection refused, hanging collector, HTTP 500/503/400/404, exporter construction failure, blocking provider, endpoint validation, timeout bounds, a real CLI process exiting within the deadline), 2 agent-level sensitive-value tests, 39 link tests, 25 data-layer tests, 21 app/launcher tests (Streamlit AppTest), 3 Jaeger integration tests, and one tracing test split in two. Suite total went from 655 to 774.

### Fixes after review (2026-12-15)
- **Test fix: CLI exit bound** (`tests/unit/test_tracing_otlp.py`). On a slow filesystem (WSL DrvFS) `test_cli_exit_is_bounded_when_the_collector_hangs` failed (about 31.5 s). Root cause, reproduced here with 1 ms injected per file system call: interpreter start-up and imports took 27 s *before* the run finished; the shutdown deadline still fired after 1 s and only daemon threads were left. The test timed process start-up, not exit. It now times from the "Agent run finished" log line to process exit (< 10 s; waiting for the hung export would take 30 s) and requires the deadline message. New test `test_abandoned_export_leaves_nothing_that_blocks_interpreter_exit`: after the deadline every leftover thread is a daemon and no atexit hook is registered. Both tests fail with an unbounded wait and with a non-daemon shutdown thread (exit then took 30.2 s). No product code changed.
- **Test fix: dashboard AppTest timeout** (`tests/unit/test_dashboard_app.py`). `test_missing_database_shows_guidance_and_creates_nothing` timed out after 30 s on DrvFS. Root cause: Streamlit's per-command usage tracking (active even with usage statistics off) calls `inspect.getmodule()` on the first `st.*` command, and the first such call in a process resolves the source path of every loaded module (73,958 file system calls here) inside AppTest's timed window. A module-scoped fixture now fills `inspect`'s cache before any render; a guard test fails if it stops covering the loaded modules. The timeout and every assertion are unchanged; the dashboard stays read-only. The live dashboard pays the same one-time cost on its first page load on a slow filesystem (no timeout there).
- **Telemetry privacy fix** (`src/patchpilot/tools/registry.py`, `src/patchpilot/observability/attributes.py`). `patchpilot.tool.call_id` (generated by the model) is no longer exported; tool name, status, duration, fatal status and error type are kept. `patchpilot.llm.model` (from configuration or the provider response) is exported only if it has the shape of a model identifier (`model_identifier()`: lowercase, starts with a letter, at most 64 characters, separator-delimited segments of at most 12 characters, mixed letter-digit segments at most 4), otherwise as `[filtered]`; a missing model stays unavailable. Secret redaction and the safe-token check still apply afterwards. 14 new tests in `test_tracing_agent.py`; against the unfixed code the call-id test fails and 5 of 7 unsafe model strings leak. `docs/observability.md` updated.

### Tests executed: final verification (2026-12-15, after all fixes)
| Command | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 uv run pytest` (Jaeger not running) | **787 passed, 3 skipped** (the 3 opt-in Jaeger tests: "Jaeger not reachable") |
| Jaeger started with `docker/observability.compose.yaml`, then `PATCHPILOT_REQUIRE_JAEGER=1 uv run pytest -m jaeger` | **3 passed** (run separately, not in the same run as the 787) |
| `uv run ruff check` | All checks passed |
| `uv run ruff format --check` | 105 files already formatted |
| `uv run mypy` (strict) | No issues in 99 source files |

The suite grew from 774 to 790 tests: 2 from the test fixes and 14 from the privacy fix.

### End-to-end verification (actually run; details in `docs/observability.md` §9)
Jaeger up → traced `agent run` (saved for review) → traced replay `eval run` (12 runs) → each of the 13 dashboard links found exactly its own trace through Jaeger's API, and the Jaeger UI opened one with 1 trace → 253 stored spans contained none of: issue text, patch line, 12 termination details, 8 evidence texts, 7 hidden test names, local paths, free-form keys → all 6 dashboard pages rendered in Chromium without errors; database SHA-256 unchanged → with Jaeger stopped the dashboard still worked and `agent run` exited 0 after about 5 s → tracing off produced no exporter output → `review export` still refused the unapproved run and `scripts/demo_review.sh` passed → fixtures and benchmark data unchanged.

### Outstanding issues and limitations (Stage 5B)
- **CI not yet run on GitHub**, including the new `jaeger` job and the dashboard health step (verified locally only).
- Jaeger keeps traces in memory; links to runs older than the current Jaeger find nothing.
- Links are tag searches: an evaluation run's link opens the whole experiment trace containing it; a large clock change could move a trace outside the ±10-minute window.
- The dashboard has no authentication; it relies on binding to 127.0.0.1. Jaeger likewise.
- If a collector is down, OpenTelemetry's own exporter logs errors to stderr (endpoint only) and exit can be delayed up to the configured timeouts (about 5 s by default).
- Approval commands are still not traced; the dashboard shows review status but cannot approve (by design, D5).
- WSL / Docker Desktop port forwarding was not tested.
- All earlier limitations still apply; **no real-model run has been made**, and the replay evaluations are pipeline demonstrations, not capability results.

## Phase 5 Stage 5A: OpenTelemetry instrumentation
Full description (span tree, attribute reference, what is never recorded, limits): **`docs/observability.md`**.

### Implemented functionality
- **Dependencies**: `opentelemetry-api` and `opentelemetry-sdk` (1.46.1 locked in `uv.lock`). No auto-instrumentation packages and no OTLP exporter yet (Stage 5B).
- **`observability/tracing.py`**: `span(name, attributes)` context manager, `current_span()`, `configure_tracing()`, `shutdown_tracing()`, `tracing_session()`. PatchPilot keeps its own `TracerProvider` (no global). Off by default; when off, no OTel call is made. Every OTel call is isolated: errors are logged and ignored; exceptions from traced code are recorded (type + redacted message, no stack trace) and re-raised. `None` attributes are dropped (unavailable ≠ 0); strings are redacted with the log redactor and capped at 300 characters, lists at 20 items.
- **`observability/attributes.py`**: pure functions that describe LLM responses, agent/baseline results and test runs as span attributes. Token attributes only when reported; run token totals only when every call reported usage; cost only when computable.
- **Configuration**: new strict `[telemetry]` section (`enabled = false`, `exporter = "console"`, `service_name`) in `PatchPilotConfig` and `configs/default.toml`. The console exporter writes JSON spans to **stderr**.
- **Instrumented boundaries** (existing code, no behaviour change):
  - `AgentRunner.run` → `patchpilot.agent.run`, `patchpilot.agent.step`, `patchpilot.llm.request`; termination, rejected and refused tool calls as span events. The run ID is now generated at the start of the run so the span and the result share it.
  - `RetryingProvider.complete` → `patchpilot.llm.attempt` per try, `patchpilot.llm.retry` / `retries_exhausted` events.
  - `ToolRegistry.execute` → `patchpilot.tool.execute` (name, call id, status, duration, error code; never arguments or output).
  - `SubmitPatchTool.run` → `patchpilot.patch.submit` (fingerprint and counts only).
  - `DockerTestRunner.run` → `patchpilot.tests.run` (status, exit code, counts, duration; no test names or output).
  - `BaselineRunner.run` → `patchpilot.baseline.run` + `patchpilot.llm.request`.
  - `grade()` → `patchpilot.eval.grade` (verdict and counts only; no hidden test names).
  - `EvaluationRunner` → `patchpilot.eval.experiment`, `patchpilot.eval.run`.
- **CLI**: `agent run` and `eval run` enable tracing from their config and always flush and shut it down when the command ends. The known `ANTHROPIC_API_KEY` value (if set) is added to redaction via a new `config.known_secrets()`.

### Files changed in Stage 5A
Created:
- `src/patchpilot/observability/{__init__,tracing,attributes}.py`
- `tests/tracing_helpers.py`, `tests/unit/test_tracing.py` (17 tests), `tests/unit/test_tracing_agent.py` (15), `tests/unit/test_tracing_eval.py` (5)
- `docs/observability.md`

Modified:
- `src/patchpilot/agent/loop.py`, `src/patchpilot/llm/retry.py`, `src/patchpilot/tools/registry.py`, `src/patchpilot/tools/submit_patch.py`, `src/patchpilot/sandbox/docker_runner.py`, `src/patchpilot/evaluation/{baseline,grader,experiment}.py` (spans around existing logic; the original bodies moved unchanged into private `_run`/`_execute`/`_submit`/`_grade` helpers where needed)
- `src/patchpilot/config.py` (`TelemetryConfig`, `known_secrets`), `configs/default.toml` (`[telemetry]`), `src/patchpilot/cli.py`, `src/patchpilot/eval_cli.py`
- `tests/conftest.py` (`spans` fixture), `tests/unit/test_cli_agent.py` (+2 tests), `tests/integration/test_docker_sandbox.py` (+1 real-Docker test) — additions only
- `pyproject.toml`, `uv.lock` (OpenTelemetry), `README.md`, `docs/security.md`, `PROJECT_STATUS.md`

Deleted: none. No existing test was modified or removed.

### Tests executed (actual results, 2026-12-13)
| Command | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 uv run pytest` | **638 passed, 0 failed, 0 skipped** (598 before + 40 new; 16 real-Docker tests) |
| `uv run ruff check` | All checks passed |
| `uv run ruff format --check` | 93 files already formatted |
| `uv run mypy` (strict, `src` + `tests`) | No issues in 87 source files |
| `agent run` replay demo with `[telemetry] enabled = true` (real Docker) | Exit 0, `patch_submitted`; 32 spans in 1 trace on stderr (1 run, 7 steps, 7 LLM requests, 7 attempts, 7 tool executions, 2 test runs, 1 patch submission); no span output on stdout |
| Same demo without the tracing config | Exit 0; 0 spans |
| `eval run` of `configs/eval/replay-smoke.toml` with tracing on (real Docker grading) | 12 of 12 runs completed; 1 experiment span, 12 `eval.run`, 6 agent + 6 baseline runs, 12 grade spans, 16 test runs; no hidden test name, `hidden_tests` path, `sk-ant-` string, traceback or warning in the trace output |
| `git status` of `evaluation_data/` and `tests/fixtures/` after all runs | Unchanged |
| Mutation check: 5 protections disabled one at a time (dropping `None`, run token totals only when complete, exception recording, redaction, tool-error status) | Every one made at least one tracing test fail |

The first edited test file used a wrong `search_code` argument name (`query` instead of `pattern`) and a `ModelPrice` without its required fields; both were test-code mistakes, fixed in the new tests. No product bug was found.

### Hardening pass: telemetry error isolation (requested by the reviewer, 2026-12-14)
Gaps found in `observability/tracing.py` and fixed (no change to span or attribute names, agent, tools, evaluation or CLI output):
- **Attribute cleaning was unguarded**: `_clean()` (redaction) ran outside `_safely()` in `SpanHandle.set`, `event` and `fail`. Now each value is cleaned separately; a value that cannot be cleaned is **dropped**, never exported uncleaned; `fail` then sets an error status without a description.
- **`record_exception` called `str(exc)` unguarded** inside `span()`'s `except` block: an exception whose `__str__` fails would have replaced the application's exception. Now the description is optional and the original exception is always re-raised.
- **Tracer creation was unguarded**: `provider.get_tracer()` and building the redactor ran outside `_safely()`. Now a failure leaves tracing off (fail closed) and a partly configured provider is shut down.
- **Context handling**: a failed `detach` left the ended span as the active context, so later spans nested under it. Now the previous context is attached again. Nothing in the exit path can raise, so detach/end failures never replace an application exception. `current_span()`'s `is_recording()` call is guarded.
- **Diagnostics**: `_safely()` logged with `exc_info=True` (full traceback, possibly including sensitive messages), and a failure inside logging (e.g. a raising filter) propagated, including from `span()`'s `finally`. Now `_report()` logs only the operation and the exception type, once per kind at WARNING then DEBUG, and ignores logging failures.

Files: `src/patchpilot/observability/tracing.py` (the fix), `tests/unit/test_tracing_isolation.py` (13 new tests), `docs/observability.md`, `PROJECT_STATUS.md`.

| Command | Result |
|---|---|
| `uv run pytest tests/unit/test_tracing_isolation.py` | 13 passed |
| Same 13 tests against the pre-hardening `tracing.py` | 10 failed, 3 passed (attach failure, end failure and broken span methods were already isolated; kept as regression guards) |
| `PATCHPILOT_REQUIRE_DOCKER=1 uv run pytest` | **651 passed**, 0 failed, 0 skipped (638 + 13) |
| `uv run ruff check` / `ruff format --check` / `mypy` | All checks passed / 94 files already formatted / no issues in 88 source files |

### Follow-up fixes after review (2026-12-15)
- **Partly configured provider when processor setup fails**: if the `TracerProvider` was created but adding its span processor failed, the provider was not shut down. `build()` in `configure_tracing()` now shuts it down and re-raises the original error, so `_safely()` reports it and tracing stays off (fail closed). A failure of that shutdown is only reported, so it cannot replace the configuration error. Successful configuration is unchanged.
- **Documentation**: `docs/observability.md` now states that restoring the context after a failed detach is best-effort: if re-attaching the previous context also fails (or it could not be read), the error is reported (operation and exception type only) and suppressed, and later spans may nest under the ended span.

Files: `src/patchpilot/observability/tracing.py`, `tests/unit/test_tracing_isolation.py` (4 new tests, 17 in total), `docs/observability.md`, `PROJECT_STATUS.md`.

| Command | Result |
|---|---|
| `uv run pytest tests/unit/test_tracing_isolation.py` | 17 passed |
| The 2 partial-provider tests against the previous `tracing.py` | Both failed (the other 2 new tests, success path and best-effort restore, pass on both versions as expected) |
| Tracing test files + `test_cli_agent.py` | 61 passed |
| `PATCHPILOT_REQUIRE_DOCKER=1 uv run pytest` | **655 passed**, 0 failed, 0 skipped (651 + 4) |
| `uv run ruff check` / `ruff format --check` / `mypy` | All checks passed / 94 files already formatted / no issues in 88 source files |

### Decisions and trade-offs (for review)
- **Own namespace (`patchpilot.*`) instead of the incubating OTel GenAI conventions** (`gen_ai.*`), whose names are still changing; only `error.type` uses the standard name.
- **Terminations by limit are not marked as errors**; `model_error` and `tool_error` are.
- **The termination event is placed on the span where the stop happened** (step, LLM request or run span), and the reason is also an attribute of the run span.
- **The `agent run` run ID is now created at the start of the run** instead of at the end, so the span and the stored result share it. Results are otherwise identical (tested: on, off and with a failing exporter give equal results).

### Outstanding issues and limitations (Stage 5A)
- No OTLP export or Jaeger yet (5B); spans are only printed to stderr.
- Trace IDs are not stored in the SQLite results; spans and results are matched by run ID.
- The review/approval commands are not traced.
- Redaction is pattern-based (Anthropic keys and the configured key); error messages and termination details can contain repository file paths.
- All Phase 4 limitations below still apply; no real-model run has been made.

## Phase 4 functionality (approved)
Full methodology, trust boundaries, metric definitions and limits: **`docs/evaluation.md`**.

- **Benchmark task format** (`evaluation/task.py`). A task is a directory: `task.toml` (strict Pydantic schema), `issue.md`, `repo/` (what the systems see), `hidden_tests/` (evaluator only), optional `reference.patch`. Provenance is a tagged union: `synthetic` (author, date, how the bug was made) or `historical` (repository URL, 40-hex pre-fix commit, issue URL, fix commit URL, SPDX license and URL, verifier and date — all required). `split` is `dev` or `heldout`. Static validation reports every problem at once, including a hidden test that also exists in `repo/`, unsafe or symlinked hidden files, tests whose file does not exist, no `fail_to_pass` test from a hidden file, and a reference patch that fails the Phase 3 patch policy.
- **Dataset** (`evaluation_data/`): **5 synthetic tasks** (3 dev, 2 held-out), each labelled synthetic in `task.toml` and `evaluation_data/README.md`. No historical tasks yet. All 5 pass `eval validate --verify` with real Docker: every `fail_to_pass` test fails on the snapshot, every `pass_to_pass` test passes, the reference fix passes all of them.
- **Single-pass baseline** (`evaluation/baseline.py`). One LLM call, no tools offered, no test feedback. PatchPilot (not the model) builds the context deterministically: the file tree, then whole files ranked by issue identifiers, within a character budget. The answer must be JSON edits in the `apply_edit` format; they go through the real `apply_edit` and `submit_patch` tools, so both systems share the same path checks and patch policy.
- **Grader** (`evaluation/grader.py`). After the system finishes, on a **new** copy of the snapshot: validate the patch (Phase 3 policy) → refuse patches touching `conftest.py`, `pytest.ini`, `tox.ini`, `setup.cfg`, `pyproject.toml`, `sitecustomize.py`, `usercustomize.py` → `git apply` → restore every listed test file to its snapshot content → write the hidden tests → run exactly the listed node IDs in the hardened Docker sandbox. Verdicts come from per-test JUnit outcomes; a test missing from the report is "missing" (not passed); a timeout is never resolved. **Resolved** = tests ran, no timeout, every `fail_to_pass` and `pass_to_pass` test passed.
- **Metrics** (`evaluation/metrics.py`): resolution, hidden-test pass count, regression, patch submitted/valid, steps, tool calls (valid/invalid), test runs, tokens, cost, system and grading wall time, mean measured LLM latency, termination reason, failure categories. Unavailable values are `None`/NULL, never 0; tokens are unavailable unless **every** call reported usage; tool metrics are "not applicable" for the baseline. Aggregation per (variant, system): counts (completed / errored / incomplete), rates with numerator and denominator, per-repeat resolution mean and sample SD, mean/SD/n for each metric, termination and failure counts, per-task resolution.
- **Failure taxonomy** (`evaluation/failures.py`): 13 categories with a fixed precedence; several observations per run; deterministic rules from mechanical evidence only; `incorrect_problem_understanding` is human-only (`eval label`, stored with `source = human`).
- **Result storage** (`evaluation/store.py`, stdlib `sqlite3`): append-only. Each experiment gets a random ID and stores its full config (+ resolved PatchPilot config) and SHA-256, a dataset digest, task IDs, PatchPilot version and git commit. A run row is inserted as `running` before the run and finished once in a transaction; an interrupted run stays `running` and is reported as incomplete; `UNIQUE(experiment, task, system, variant, repeat)`; a schema version check.
- **Experiment runner and ablations** (`evaluation/experiment.py`): tasks × variants × systems × repeats in a deterministic order. Each variant changes at most one factor (validated): `disabled_tools` (only `list_files`/`read_file`/`search_code`), `max_test_runs` (0 removes `run_tests`), `model`, `prompt_file`. Held-out tasks are refused unless `allow_heldout = true`. Each run checks the task snapshot is byte-for-byte unchanged afterwards (error otherwise). Infrastructure exceptions become `error` rows and the experiment continues; environment failures are stored as errors, not as system failures.
- **CLI** (`eval_cli.py`): `patchpilot eval validate [--verify]`, `eval run CONFIG [--db]`, `eval list`, `eval report [ID] [--json]`, `eval label RUN_ID --category --evidence`.
- **Configs**: `configs/eval/replay-smoke.toml` (dev tasks, both systems, 2 repeats), `configs/eval/ablation-replay.toml` (search and test-feedback variants), `configs/eval/anthropic-dev.toml` + `anthropic.toml` (real model; **not run**). Hand-written replay scripts in `configs/replay/eval/` (labelled as scripted in each file).
- **Small, backward-compatible hooks in Phase 1–3 code**: `DockerTestRunner` reports per-test outcomes (`test_outcomes`, not passed to the model) and accepts allow-listed pytest options (only `--continue-on-collection-errors`, used by the grader); duplicate JUnit entries keep the worse outcome; `StepRecord.latency_s` (measured); `AgentRunner(system_prompt=, prompt_version=)`; `Workspace.apply_patch`.
- **CI**: new steps `eval validate --verify`, the replay evaluation and report with real Docker grading, and a check that `evaluation_data/` and fixtures are unchanged.

### Phase 4: Files changed
Created:
- `src/patchpilot/evaluation/{__init__,task,baseline,grader,failures,metrics,store,experiment}.py`, `src/patchpilot/eval_cli.py`
- `evaluation_data/README.md`, `evaluation_data/tasks/<5 tasks>/` (task.toml, issue.md, repo/, hidden_tests/, reference.patch)
- `configs/eval/{replay-smoke,ablation-replay,anthropic-dev,anthropic}.toml`, `configs/replay/eval/<3 dev tasks>/{agent,baseline}.json`
- `tests/eval_helpers.py`, `tests/unit/test_eval_{task,grader,baseline,failures_metrics,experiment,cli}.py`, `tests/integration/test_eval_docker.py`
- `docs/evaluation.md`

Modified:
- `src/patchpilot/sandbox/docker_runner.py` (per-test outcomes, pytest option allow-list), `src/patchpilot/sandbox/workspace.py` (`apply_patch`), `src/patchpilot/agent/loop.py` and `agent/result.py` (latency, configurable prompt), `src/patchpilot/cli.py` (`eval` sub-command)
- `tests/unit/test_docker_runner.py`, `tests/unit/test_workspace.py`, `tests/unit/test_agent_loop.py` (tests **added only**: +68, +35, +28 lines, 0 removed)
- `.github/workflows/ci.yml`, `.gitignore` (`results/`), `pyproject.toml` (Ruff excludes `evaluation_data`), `README.md`, `PROJECT_STATUS.md`

Deleted: none. The six-tool interface and every tool schema are unchanged.

### Phase 4: Tests executed (actual results, 2026-12-11)
| Command | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 uv run pytest` | **598 passed, 0 failed, 0 skipped** (416 before Phase 4 + 182 new; 15 real-Docker integration tests) |
| `uv run ruff check` | All checks passed |
| `uv run ruff format --check` | 85 files already formatted |
| `uv run mypy` (strict, `src` + `tests`) | No issues in 80 source files |
| `uv run patchpilot eval validate --verify` (real Docker) | 5 of 5 tasks verified |
| `uv run patchpilot eval run configs/eval/replay-smoke.toml` + `eval report` (real Docker grading) | 12 of 12 runs completed; agent 4/6 resolved, baseline 2/6 — **scripted, not a measurement** (see `docs/evaluation.md` §9) |
| `uv run patchpilot eval run configs/eval/ablation-replay.toml` | 6 of 6 runs completed; the no-search and test-runs-0 variants each record exactly one invalid call to the removed tool |
| Agent demo and `scripts/demo_review.sh` (Phase 2–3) | Still pass |
| `git status` of `evaluation_data/` and `tests/fixtures/` after all runs | Unchanged |
| Mutation check: 13 protections disabled one at a time (protected-path check, test-file restore, hidden-test injection, missing-test default, timeout rule, hidden-in-repo check, snapshot-unchanged check, held-out refusal, `run_tests` removal, one-factor rule, finish-only-running-runs, unavailable-token rule, pytest option allow-list) | Every one made at least one test fail |

Tests per new file: `test_eval_experiment.py` 40, `test_eval_task.py` 37, `test_eval_failures_metrics.py` 33, `test_eval_grader.py` 26, `test_eval_baseline.py` 20, `test_eval_cli.py` 7, `integration/test_eval_docker.py` 3; added to existing files: `test_docker_runner.py` +9, `test_workspace.py` +4, `test_agent_loop.py` +3.

Bugs found by the new tests and fixed:
- `build_context` returned an empty context for a relative repository path (the safe file reader needs an absolute root).
- A baseline whose edits could not be applied was classified "no patch produced" instead of the more specific "patch validation failure" (precedence order fixed).

### Phase 4: Implementation decisions and deviations
- **Grading runs in the same Docker sandbox as the agent's tests**, with one allow-listed extra pytest option. A stronger separation (a second container that runs pytest from a read-only copy of trusted test infrastructure) is possible but was not built; the residual risk is documented.
- **The baseline gets PatchPilot-retrieved context**, not the model's own exploration; the heuristic is deterministic and documented as the main difference between the systems.
- **Synthetic dataset only.** Sourcing historical issues needs web access to verify provenance and licenses, which this environment does not have for arbitrary sites; I did not invent any. The schema and validation for historical tasks are implemented and tested.
- **`eval label` adds, never replaces**, automatic observations.
- **Experiment runs are sequential.**
- **Project license: MIT (finalized by the project owner).** `LICENSE` at the repository root (Copyright (c) 2026 PatchPilot contributors); `pyproject.toml` declares `license = "MIT"`. The synthetic benchmark tasks are MIT-licensed and every `task.toml` says so; a future historical task keeps its upstream license (`docs/evaluation.md` §3).

### Phase 4: Outstanding issues
- **No real-model evaluation has been run** (no API key authorised); every result so far is from scripted replay runs and measures nothing about model capability.
- The dataset is 5 tasks; the 30–40 task target is not met.
- At the time of the Phase 4 report its CI steps had not run on GitHub; the owner has since pushed Phase 4.

### Phase 4: Known limitations and risks
- Patched code runs in the same process as pytest during grading; a deliberately malicious patch could tamper with pytest or the JUnit report. Mitigations for grading integrity: protected config files, restored test files, hidden tests written last, and Docker isolation. These reduce risk but do not eliminate it. Human approval is a separate safeguard for patch export, not grading integrity.
- `relevant_code_not_found` vs `incorrect_code_change` assumes the reference fix's files are the right place to fix the bug.
- Grading judges only the listed tests; `expected.behavior` is for humans.
- With 3 dev tasks, one task moves the resolution rate by 33 points; results must be reported with counts.
- All Phase 3 limitations below still apply.

## Phase 3 functionality (approved)
The full security model, its tests and its limits are in **`docs/security.md`**.

- **Docker hardening** (`sandbox/docker_runner.py`). Added to the Phase 2 flags: `--ipc private`, `--cgroupns private`, `--log-driver none` (output is streamed to PatchPilot, not stored by the daemon), `--ulimit core=0`, `--ulimit nofile=1024:1024`, and `noexec` on the `/tmp` tmpfs. Before the first run a preflight:
  1. checks the daemon is reachable;
  2. refuses to run if the daemon reports seccomp disabled or `profile=unconfined` (fail closed);
  3. resolves the image tag to its `sha256:` ID once and runs by ID, so a re-tagged image cannot be swapped in.
  Capability drop, no-new-privileges, seccomp mode, non-root user, CPU quota, PID limit (fork bomb contained), noexec/size-limited `/tmp`, hidden host cgroup paths and log streaming are now **tested against real Docker**.
- **Race-free file access** (`sandbox/safe_fs.py`, new). `read_file` and `apply_edit` open files by walking from the workspace root with `O_NOFOLLOW`/`O_DIRECTORY` relative to directory descriptors, so a directory swapped for a symlink after the path check is refused at open time. Reads refuse FIFOs, sockets, devices and directories without blocking, with a size cap. Writes use a new temp file (`O_EXCL|O_NOFOLLOW`) renamed into place: never through a symlink or hard link, never half-written, permission bits only (no setuid).
- **Workspace** (`sandbox/workspace.py`):
  - refuses repositories containing FIFOs, sockets or device files;
  - git output is handled as bytes (fixes CRLF corruption found during inspection);
  - edits to gitignored files are now included (`add --force`, caches excluded);
  - `.git/info/attributes` neutralises a repository's `.gitattributes` (`-text -eol -filter -ident -working-tree-encoding !diff`) so it cannot alter or hide a change;
  - full blob IDs (`--full-index`);
  - new `patch_applies()` (`git apply --check`).
- **Patch validation** (`sandbox/patch.py`, new). A strict parser allows only modifications of existing regular files and new mode-100644 files. It refuses deletions, renames/copies, mode changes, symlinks, submodules, executables, binary patches, absolute/`..`/`.git`/quoted/control-character paths, header/path mismatches, wrong hunk line counts, duplicate files, a missing final newline, and patches over 2 MiB or 200 files. `patch_fingerprint()` is the SHA-256 of the exact UTF-8 bytes; the same edits in two different working copies give the same patch and fingerprint (tested).
- **`submit_patch`** now validates the patch and checks that its files are exactly the changed files and are regular files inside the workspace; violations are refused (`restricted`) and the run continues so the model can react.
- **Human approval gate** (`review/store.py`, `review/gate.py`, new):
  - `agent run --save-dir DIR` saves a submitted run as `DIR/<run_id>/` (0700; `manifest.json`, `result.json`, `patch.diff` at 0600, created with `O_EXCL`);
  - `review show` prints the patch, fingerprint, validation result and decisions;
  - `review approve|reject --fingerprint … --reviewer …` requires the fingerprint of the current patch (rejection also needs `--reason`), and is refused if `patch.diff` no longer matches what the agent submitted;
  - decisions are appended to `decisions.jsonl`; only the latest approve/reject verdict for the current fingerprint counts; a corrupt log fails closed;
  - `review export --out FILE` requires an approval of the exact current bytes, re-validates the patch, refuses destinations inside the original repository (also through symlinks), checks the patch still applies to a fresh copy of the original, writes with `O_EXCL|O_NOFOLLOW` (never overwrites), and records the export.
  - Nothing is ever applied to the original repository, pushed, or opened as a pull request.
- **CI**: new step `scripts/demo_review.sh`, the full CLI flow with real Docker: export refused before approval, approval with a wrong fingerprint refused, approval, export into the original repository refused, export succeeds with bytes identical to the submitted patch, second export to the same file refused, original repository unchanged.

### Correction after review: file modes on WSL DrvFS (reported by the reviewer)
- **Bug.** On WSL's DrvFS (`/mnt/<drive>`) every file reports mode 0777, although git tracks it as 100644. `Workspace.create()` copied files with `shutil.copytree()`, which preserved those bits, so the temporary baseline recorded `100755`. A later `chmod 755` then produced an empty diff, and `test_refuses_mode_change` failed on WSL.
- **Fix** (`sandbox/workspace.py`). Modes in the working copy are now set deliberately, never copied from the source filesystem:
  - a file tracked by the source's git index as `100755` gets 0755; every other file gets 0644, so a tracked `100644` file reported as 0777 stays 0644;
  - **untracked files and non-git sources** get 0644: no file becomes executable because its filesystem says so (a deliberate choice; an untracked script loses its execute bit in the copy);
  - directories get 0755; setuid/setgid/sticky and group/world write bits never survive; symlinks are untouched and never followed;
  - the source index is read with `git ls-files --stage -z` with optional locks off (the source `.git/index` is never rewritten), the repository's fsmonitor and hooks disabled, and no system or global config. If the source is not a usable git work tree, all files get 0644.
  - The copy's own git keeps `core.fileMode` on, so a genuine mode change after creation still appears in the diff and is refused by the patch validator.
- **Regression tests** (`tests/unit/test_workspace.py`, 7 new): tracked 100644 file reported as 0777 (emulated with `core.fileMode=false` + chmod 0777, as DrvFS does); tracked 100755 executable (kept even when the disk says 0644); real mode changes after creation in both directions, detected and refused; untracked files (0777 + setuid → 0644; directory → 0755); non-git source (0777 → 0644, then a chmod is detected); a hostile `core.fsmonitor` in the source does not run and the source index is unchanged. Against the original Phase 3 code, 5 of the 7 fail; with the fix all pass. No existing test was changed.

### Phase 3: Files changed in Phase 3
Created:
- `src/patchpilot/sandbox/safe_fs.py`, `src/patchpilot/sandbox/patch.py`
- `src/patchpilot/review/{__init__,store,gate}.py`
- `tests/unit/test_safe_fs.py`, `tests/unit/test_patch.py`, `tests/unit/test_review.py`
- `scripts/demo_review.sh`, `docs/security.md`

Modified:
- `src/patchpilot/sandbox/docker_runner.py` (flags, preflight, image pinning), `src/patchpilot/sandbox/workspace.py` (bytes, attributes, file-type check, `patch_applies`)
- `src/patchpilot/tools/read_file.py`, `src/patchpilot/tools/apply_edit.py` (use `safe_fs`), `src/patchpilot/tools/submit_patch.py` (validation)
- `src/patchpilot/cli.py` (`--save-dir`, `review` commands)
- `tests/unit/test_docker_runner.py`, `tests/unit/test_workspace.py`, `tests/unit/test_tools.py`, `tests/integration/test_docker_sandbox.py` (new tests; the fake Docker CLI now also answers the new `docker info` preflight call)
- `.github/workflows/ci.yml`, `.gitignore` (`runs/`), `README.md`, `PROJECT_STATUS.md`

Deleted: none. No existing test was removed or weakened. The six-tool interface and every tool's input schema are unchanged.

### Phase 3: Tests executed (actual results, 2026-12-11, rerun after the file-mode correction)
| Command | Result |
|---|---|
| `PATCHPILOT_REQUIRE_DOCKER=1 uv run pytest` | **416 passed, 0 failed, 0 skipped** (295 from Phase 2 + 121 new, including 7 for the file-mode correction; includes 12 real-Docker integration tests) |
| `uv run pytest tests/unit/test_patch.py tests/unit/test_workspace.py` | 66 passed |
| `uv run ruff check` | All checks passed |
| `uv run ruff format --check` | All files already formatted |
| `uv run mypy` (strict, `src` + `tests`) | No issues |
| `scripts/demo_review.sh` (real Docker, replay provider) | Passed; fingerprint `2a3513870b0dc187213cafca1cf15d3bc2459a4666a472966c00a8370cb2cfa3`, identical across separate runs |
| `git diff --exit-code -- tests/fixtures` after all of the above | Clean |
| Mutation check: 16 security checks disabled one at a time (O_NOFOLLOW directory walk, approval-required, verdict-for-this-fingerprint, manifest fingerprint, export-inside-source refusal, export apply check, approve fingerprint check, `O_EXCL|O_NOFOLLOW` on export, new-file mode, quoted paths, `.gitattributes` neutralisation, `add --force` in baseline and diff, tmpfs `noexec`, `--log-driver none`, seccomp `unconfined` refusal) | Every one made at least one test fail. One further mutant (`--force` in `diff_stats`) survives because `diff()` always stages first, so it is equivalent in practice |

Real bugs found by the new tests and fixed in this phase:
- `read_regular_file` on a directory raised `IsADirectoryError` from `os.fdopen` (and leaked the descriptor) instead of a clean "not a regular file" error.
- A repository `.gitattributes` with `-diff` turned a text edit into a `GIT binary patch`.
- (Found during inspection, before the tests:) CRLF corruption from reading git output as text, and edits to gitignored files missing from the patch.

Tests per file: `test_tools.py` 68, `test_patch.py` 43, `test_docker_runner.py` 38, `test_review.py` 31, `test_agent_loop.py` 30, `test_anthropic_provider.py` 29, `test_replay.py` 23, `test_config.py` 17, `test_workspace.py` 23, `test_paths.py` 16, `test_registry.py` 14, `test_llm_types.py` 14, `integration/test_docker_sandbox.py` 12, `test_safe_fs.py` 11, `test_decision.py` 11, `test_pricing_and_factory.py` 10, `test_retry.py` 9, `test_domain_and_logging.py` 6, `test_cli.py` 6, `test_cli_agent.py` 5.

### Phase 3: Implementation decisions and deviations from the Phase 0 design (for review)
- **Approval interface is the CLI for now.** The master prompt puts approval controls in the Streamlit dashboard (Phase 5). Phase 3 implements the gate itself in `review/gate.py` with a CLI front end; the dashboard will call the same functions.
- **Approval records are JSON files, not SQLite.** Run storage in SQLite belongs to Phase 4. The run directory format is versioned (`format_version: 1`) so Phase 4 can import or replace it.
- **Patch policy is stricter than git.** Deletions, renames and mode changes are refused because no PatchPilot tool can make them; seeing one means something other than the tools changed the workspace.
- **Image pinned by ID at preflight** rather than by digest in config: locally built images have no registry digest.
- **Seccomp: fail closed on the daemon's report** rather than shipping a custom profile; a custom profile would be more brittle across Docker versions.

### Phase 3: Outstanding issues
- **Never run with a real model.** The agent has only been driven by hand-written replay scripts; the Anthropic adapter has never made a real request (no key authorised).
- **The Phase 3 CI step has not run on GitHub yet** (it runs on the next push).

### Phase 3: Known limitations and security risks
See `docs/security.md` §4 for the full list. In short:
- the Docker daemon runs as root and socket access is root-equivalent; containers share the host kernel; no user namespaces, AppArmor or SELinux in this environment;
- the seccomp profile is the daemon default and is not itself inspected;
- the container's output directory has no disk quota;
- repository code can fake its own pytest results (hidden-test grading is Phase 4);
- approval records are not authenticated: a local user with access to the run directory can forge a decision (the gate still re-validates the patch and refuses unsafe patches);
- a human can approve a harmful patch; the gate guarantees only that the exported bytes are exactly the approved bytes;
- `safe_fs` is POSIX-only (Linux tested; macOS untested; native Windows unsupported, use WSL); Docker Desktop untested; the file-mode fix was tested by emulating DrvFS on Linux, not on a real `/mnt` drive;
- untracked files and files in non-git sources lose any execute bit in the working copy (tests that run such scripts directly would fail);
- prompt injection through issue text or repository files remains possible; tool restrictions and human review are the controls.

## Phase 2 functionality (approved; still accurate except where Phase 3 changed it)
- **Agent loop** (`agent/loop.py`, `AgentRunner`). One step = one LLM call. Each step:
  1. checks the wall clock, step, token and cost limits before calling the model;
  2. sends system prompt + conversation + the registry's tool specs through the provider-independent `LLMProvider`;
  3. turns the response into one `AgentDecision` (see below), executes its valid actions, and returns one tool result per action (errors included) to the model;
  4. stops on `submit_patch` or on the first limit or error that fires.
- **`AgentDecision`** (`agent/decision.py`): the structured decision for one model response, with a `rationale` (the model's visible text, capped at 2,000 characters, possibly empty) and an ordered list of `actions`. Several tool calls per response are supported. Each action is validated against its own tool's strict input schema through the registry and becomes either a `ToolAction` (typed, checked arguments, schema defaults filled in) or a `RejectedAction` (`unknown_tool` or `invalid_arguments`, with a message that never echoes argument values). Rejected actions are never executed, but each gets an error result so the model can correct itself. The model is strict (`extra="forbid"`) and immutable, and building it has no side effects. `ToolRegistry.bind` re-attaches validated arguments to their tool and refuses arguments validated for a different tool.
- **Termination reasons** (D3): `patch_submitted`, `max_steps_reached` (step or tool-call limit), `max_retries_reached` (test-run limit), `execution_timeout`, `token_budget_exceeded` (token or cost limit), `tool_error`, `model_error` (provider error, exhausted retries, refusal), `invalid_output`. `outcome` is always `not_evaluated`: the loop never claims an issue is resolved.
- **Limits** (`AgentLimits`, `configs/default.toml`): `max_steps`, `max_tool_calls`, `max_test_runs`, `max_wall_seconds`, `max_total_tokens`, optional `max_cost_usd` (fails closed: if any call's cost cannot be computed, the run stops rather than risk silently exceeding it), `max_consecutive_invalid_outputs`, `max_consecutive_tool_errors`, `max_identical_consecutive_calls`. The loop cannot run unboundedly: LLM calls are capped by `max_steps`, tool calls by `max_tool_calls`, time by the wall clock.
- **Run record** (`agent/result.py`): `AgentResult` with run ID, provider, model, prompt version, termination reason and detail, metrics (steps, tool calls, valid/invalid calls, tool errors, test runs, reported tokens, calls without usage, cost or "unavailable", wall time), per-step trajectory, and the submission. Serialises to JSON (`--json-out`).
- **Six tools** (`tools/`), registered in a central `ToolRegistry` that rejects any other tool name at construction:
  | Tool | Input (strict, `extra="forbid"`) | Boundaries |
  |---|---|---|
  | `list_files` | `path`, `max_depth` ≤10, `max_entries` ≤1000 | Inside the workspace; hides `.git`/caches; symlinks shown, never followed |
  | `read_file` | `path`, `start_line`, `end_line` | Regular UTF-8 files ≤2 MiB, ≤500 lines per read; symlinks must resolve inside |
  | `search_code` | `pattern`, `is_regex`, `path_glob`, `max_results` ≤200 | ripgrep via argv (no shell), `--regexp` so a pattern can't be a flag, `--no-follow`, `.git` excluded last, 1 MB file cap, 20 s timeout, `PATH`-only env |
  | `run_tests` | `targets` (≤20 pytest node IDs) | Strict regex (no leading `-`, no shell characters); file part must exist inside the workspace; runs only in the Docker runner |
  | `apply_edit` | `path`, `old_text`, `new_text` | Exactly-one match replacement or new-file creation; never through a symlink; never `.git`; UTF-8 ≤1 MiB; atomic write; line endings preserved |
  | `submit_patch` | `summary` | Requires a non-empty diff; records patch, SHA-256 and stats; ends the run |
  Expected failures are structured results with codes `validation_error`, `restricted`, `not_found`, `execution_error`, `environment_error`. Environment failures (no Docker image, no ripgrep) are *fatal* and end the run. Any other exception is a PatchPilot bug: logged with traceback, recorded, and the run ends with `tool_error`.
- **Registry** (`tools/registry.py`): validates names and arguments (Pydantic), reports unknown tools and malformed arguments to the model without echoing argument values, keeps execution separate from model decisions, truncates results to 20,000 characters, and builds approved subsets for later ablations (`submit_patch` always kept).
- **Working copies** (`sandbox/workspace.py`): the repository is copied (without its `.git`, symlinks copied as links) into a private (0700) temp directory, given its own `git init` and baseline commit, and diffed against that baseline. Git runs with hooks disabled and no global/system config.
- **Path safety** (`sandbox/paths.py`): rejects absolute paths, drive letters, backslashes, NUL, `..`, `.git`, and anything that resolves outside the workspace after following symlinks.
- **Minimal Docker test runner** (`sandbox/docker_runner.py`, D4). The host builds the entire `docker run` argv; the container runs only `python -m pytest <fixed options> <validated targets>`. Fixed flags: `--network none`, `--cpus`, `--memory` = `--memory-swap`, `--pids-limit`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--read-only` root with a 64 MB `/tmp` tmpfs, `--user 65534:65534`, `--pull never`, workspace mounted **read-only**, only two `--env` values, a separate private output directory for the JUnit report. Wall-clock timeout kills the container. The docker CLI itself gets an allow-listed environment. Results come from JUnit XML read with `O_NOFOLLOW`, a size cap and error handling (the file is written by untrusted code).
- **Sandbox image** (`docker/sandbox.Dockerfile`): `python:3.12-slim` pinned by digest; pytest and its dependencies installed from hash-pinned wheels (hashes from `uv.lock`) with `docker build --network none`.
- **Scripts** (D8): `scripts/ensure_docker.sh` (checks Docker; `--start-daemon` starts `dockerd` only as root on Linux when it is installed and not running; never changes daemon configuration) and `scripts/build_images.sh` (downloads hash-verified wheels on the host, offline build, retries base-image pulls).
- **CLI**: `patchpilot agent run --repo PATH --issue-file PATH [--script PATH] [--config PATH] [--task-id ID] [--json-out PATH] [--keep-workspace]`. Prints the trajectory, termination reason, metrics and the proposed patch. It does **not** write the patch anywhere or modify the repository. Exit 0 means "patch submitted", not "resolved".
- **Synthetic fixture and demo**: `tests/fixtures/sample_repo` (clearly labelled synthetic, injected bug) and `configs/replay/agent_demo.json` (hand-written replay script: explore → tests fail → edit → tests pass → submit; `expect` checks make it fail if tool results differ from what it assumes).
- **CI** now also installs ripgrep, builds the sandbox image, runs the Docker integration tests with `PATCHPILOT_REQUIRE_DOCKER=1` (fail instead of skip), runs the agent demo, and checks the fixture repository is unchanged.

## Phase 1 summary (approved)
Project setup (`src/` layout, uv, Ruff, strict mypy), Pydantic/TOML configuration with secrets only from `ANTHROPIC_API_KEY`, `TerminationReason`/`Outcome`, redacting logging, provider-independent LLM types, retry wrapper, deterministic replay provider, Anthropic adapter (unverified against the live API), pricing, CLI (`version`, `config show`, `llm smoke`), CI workflow.

## Next stage
Web Stage 3 (browser UI: Agent Workspace section with submit, live progress, review page, approve/reject/export through the existing gate) — **not started**; it needs explicit approval of Web Stage 2 first. Phase 6 (experiments, CI and final documentation) — not started.
