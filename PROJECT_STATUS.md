# PatchPilot — Project Status

## Current phase
**Phase 5: Observability and dashboard — Stage 5A (OpenTelemetry instrumentation).**
Stage 5A is implemented, with a telemetry error-isolation hardening pass and two follow-up fixes, and is **awaiting review and explicit approval**. Stages 5B (Jaeger/OTLP),
5C (Streamlit dashboard) and 5D (end-to-end verification) have **not** started.
Stage 5A changes are **uncommitted** in the working tree (not committed or pushed, as instructed).

## Approval status
| Phase | Status |
|---|---|
| 0 Inspection & design | Approved (decisions D1–D8, see `docs/design/phase0-technical-design.md` §8) |
| 1 Foundation | Approved |
| 2 Agent and tools | Approved |
| 3 Sandbox and approval | Approved (pushed at `14d3c89`, including the WSL file-mode fix) |
| 4 Evaluation | Approved (pushed at `46f8591`; MIT licensing pushed by the owner at `9e86d63`) |
| 5A Tracing instrumentation | Submitted for review, not yet approved |
| 5B–5D, 6 | Not started |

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
Stage 5B, Jaeger integration (not started; needs explicit approval of Stage 5A):
- an OTLP exporter option in `[telemetry]` (endpoint from config or the standard `OTEL_EXPORTER_OTLP_*` variables, no hard-coded host);
- a Docker Compose file for a local Jaeger, with start/stop instructions;
- tests that an unreachable collector never breaks a run, and a manual check that traces appear in the Jaeger UI with the expected hierarchy.
Then 5C (Streamlit dashboard on the Phase 4 SQLite store) and 5D (end-to-end verification), each after approval.
