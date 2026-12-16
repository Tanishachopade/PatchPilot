# Observability: tracing, Jaeger and the dashboard

Status: **Phase 5**. Stage 5A added the OpenTelemetry instrumentation; Stage 5B added
OTLP export to a local Jaeger, a read-only Streamlit dashboard, and end-to-end
verification. Quick start: §7. Troubleshooting: §10.

## 1. What a trace is, briefly

A **trace** is the record of one operation from start to finish, such as one agent run. It is a
tree of **spans**: each span is one timed piece of work (an LLM request, a tool call,
a test run) with a start and end time, **attributes** (key/value metadata), optional
**events** (timestamped notes inside the span) and a **status** (unset, or error).
A span started while another span is active becomes its child, so the tree shows
which work happened inside which. OpenTelemetry (OTel) is the vendor-neutral standard
for producing these; an **exporter** sends finished spans somewhere: stderr
(`console`) or a collector such as Jaeger over **OTLP**, OTel's own wire protocol
(`otlp`; PatchPilot uses OTLP over HTTP with protobuf bodies, port 4318).

## 2. Design

| Decision | Why |
|---|---|
| Spans are opened by PatchPilot's own code at existing boundaries (agent loop, retry wrapper, tool registry, `submit_patch`, Docker runner, baseline, grader, experiment runner). | These are exactly the operations the project already defines; no agent framework or auto-instrumentation is needed. |
| **No auto-instrumentation** of HTTP libraries (httpx, used by the Anthropic SDK). | It would record URLs and headers PatchPilot does not control; the LLM request is traced one level up, at the provider interface, where only safe fields are chosen. |
| One wrapper, `observability/tracing.py`: `span(name, attrs)`, `current_span()`, `configure_tracing()`, `shutdown_tracing()`, `tracing_session()`. | Every safety rule (redaction, length caps, dropping `None`, error isolation) lives in one place instead of at every call site. |
| Attributes for existing records come from pure functions in `observability/attributes.py`. | The agent, baseline and Docker runner describe LLM responses, results and test runs identically; easy to unit-test. |
| PatchPilot keeps its **own** `TracerProvider` and does not install a global one. | The OTel global can be set only once per process; a private provider lets tests switch tracing on and off, and affects nothing else in the process. |
| Off by default; when off, `span()` returns a shared no-op handle without calling OTel. | Near-zero overhead and identical behaviour for anyone not using tracing. |
| **Only safe structured values are exported** (Stage 5B). Every string attribute, event value and status description must be a short identifier token (letters, digits, `._:+-`, no spaces or slashes, at most 128 characters) after redaction; anything else becomes `[filtered]`. There is no free-text description parameter: `fail(error_type)` takes an error type only, and exceptions are recorded by type name only. Tool names chosen by the model are recorded only if registered, otherwise as `unknown`. | Free-form termination details, error messages and file paths can carry repository content; enforcing the shape in the wrapper means no future call site can leak them by accident. The human-readable details remain in the result record and the SQLite database. |
| Every telemetry step is isolated: OTel calls, attribute cleaning and redaction, the exception description, tracer creation, context attach/detach and span end. A failure is reported and ignored; a value that cannot be redacted is **dropped, never exported as it was**. Nothing in a span's exit path can raise, so an exception from the traced code is always the one re-raised. | "Instrumentation failures do not break the agent." Tested with a broken redactor, tracer, context attach/detach, span end, span methods, exporter and diagnostic logging (`tests/unit/test_tracing_isolation.py`). |
| Telemetry failures are logged with the operation and the exception **type** only (no message, no stack trace); the first of each kind per session at WARNING, repeats at DEBUG; a failure of that logging is itself ignored. | An exception message could contain the value being recorded; a broken exporter must not flood the log. |
| If redaction cannot be prepared (the known secrets cannot be loaded) or the tracer cannot be created, tracing stays off and a partly built provider is shut down. | Fail closed: no tracing is better than unredacted tracing. |
| Synchronous export in tests (`SimpleSpanProcessor`), batched in the CLI (`BatchSpanProcessor`), flushed when the command ends. | Deterministic tests; low overhead in real runs. Spans are exported on a background thread, so a slow or unreachable collector never delays the run itself; a full queue drops spans rather than blocking. |
| **Bounded shutdown.** The provider is created without OTel's atexit hook; `shutdown_tracing()` flushes on a daemon thread and gives up after `shutdown_timeout_s` (default 5 s). Each export request, retries included, is abandoned after `export_timeout_s` (default 5 s). | A hanging collector cannot keep the command from exiting. Tested with a collector that accepts connections and never answers: the CLI exits within the deadline instead of the 30 s export timeout (`tests/unit/test_tracing_otlp.py`). |
| OTLP over **HTTP** (`opentelemetry-exporter-otlp-proto-http`), imported only when `exporter = "otlp"`. | One small dependency, no gRPC stack; Jaeger v2 accepts it natively. |

### Context propagation

Parent/child links use OTel's context (Python `contextvars`), so spans nest correctly
across the agent loop → retry wrapper → provider, and the loop → registry → tool →
Docker runner. Nothing in PatchPilot uses threads or async for this work.

The trace context is **not** propagated into the test container. Nothing inside the
container is instrumented, and passing a `TRACEPARENT` variable would break the
sandbox rule that no host environment reaches the container (`docs/security.md`).
The container run is represented by the host-side `patchpilot.tests.run` span, whose
duration includes container start-up.

## 3. Span reference

```
patchpilot.eval.experiment                    (eval run only)
└── patchpilot.eval.run                       one per (task, system, variant, repeat)
    ├── patchpilot.agent.run | patchpilot.baseline.run
    │   ├── patchpilot.agent.step             one per LLM call (agent only)
    │   │   ├── patchpilot.llm.request
    │   │   │   └── patchpilot.llm.attempt    one per try (retries)
    │   │   └── patchpilot.tool.execute       one per executed tool call
    │   │       ├── patchpilot.tests.run      (run_tests)
    │   │       └── patchpilot.patch.submit   (submit_patch)
    │   └── (baseline: llm.request, then tool.execute for apply_edit/submit_patch)
    └── patchpilot.eval.grade                 hidden tests, after the system finished
        └── patchpilot.tests.run
```

`patchpilot agent run` produces a trace whose root is `patchpilot.agent.run`.

| Span | Main attributes |
|---|---|
| `patchpilot.agent.run` | `patchpilot.run_id` (same as the result's `run_id`), `task_id`, `llm.provider`, `llm.model`, `prompt_version`, `tools.enabled`, `limits.*`, `termination_reason`, `outcome` (always `not_evaluated`), `metrics.*` (steps, tool calls, valid/invalid, tool errors, test runs, wall time, calls without usage, tokens, cost), `patch.submitted`, `patch.sha256`, `patch.files_changed` |
| `patchpilot.agent.step` | `step`, `decision.actions`, `decision.rejected`, `decision.tools` (registered tool **names** only; anything else is `unknown`). Events: `patchpilot.tool.rejected` (unknown tool, invalid arguments, repeated call), `patchpilot.tool.refused` (limit reached) |
| `patchpilot.llm.request` | `llm.provider`, `llm.model` (only if it has the shape of a model identifier, otherwise `[filtered]`; see `observability/attributes.py`), `llm.stop_reason`, `llm.attempts`, `llm.usage.*` (each only if reported), `llm.usage.reported`, `llm.cost_usd` (only if computable). Events: `patchpilot.llm.retry` (attempt, error type, delay), `patchpilot.llm.retries_exhausted` |
| `patchpilot.llm.attempt` | `llm.attempt` (1, 2, …); error status with `error.type` on a failed try |
| `patchpilot.tool.execute` | `tool.name`, `tool.status`, `tool.duration_s`, on error `tool.fatal` and `error.type` (the tool's error code). The tool-call id is not exported: the model generates it and no lookup needs it |
| `patchpilot.tests.run` | `tests.targets` (count), `tests.status`, `tests.exit_code`, `tests.duration_s`, `tests.total/passed/failed/errors/skipped` (only when a JUnit report was read), `tests.output_truncated` |
| `patchpilot.patch.submit` | `patch.sha256`, `patch.files_changed`, `patch.insertions`, `patch.deletions` |
| `patchpilot.baseline.run` | as `agent.run` (no step spans; one LLM request) |
| `patchpilot.eval.experiment` | `eval.experiment_id`, `eval.experiment_name`, `eval.planned_runs`, `eval.tasks`, `eval.status` (`completed` / `interrupted`) |
| `patchpilot.eval.run` | `eval.run_id` (the SQLite row ID), `eval.experiment_id`, `task_id`, `eval.system`, `eval.variant`, `eval.repeat_index`, `eval.outcome` (`resolved` / `unresolved` / `error`), `eval.primary_failure` |
| `patchpilot.eval.grade` | `task_id`, `grade.stage`, `grade.patch_valid`, `grade.resolved`; when the hidden tests ran: `grade.regression`, `grade.hidden_passed`, `grade.hidden_total`, `grade.duration_s` |

All attribute names above are prefixed `patchpilot.` (shortened in the table), except
`error.type`, which follows the OTel convention. Termination is recorded twice: as
attributes on the run span and as a `patchpilot.agent.terminated` event on the span
where the run was stopped (a step, an LLM request, or the run span for a limit
checked between steps). Only the reason is traced; the human-readable termination
detail stays in the result record.

### Error status

A span is marked as an error when its operation failed: an exception, an LLM error, a
tool error, a test run that timed out or could not run (`error`), an infrastructure
failure in an evaluation run, or an agent run that ended with `model_error` or
`tool_error`. Failing tests are a normal test result, not an error. Reaching a limit
(`max_steps_reached`, `execution_timeout`, …) is recorded in attributes but not marked
as an error, because it is an expected way for a run to end. The status description
is the error type (for example `model_error`, `not_found`, `timeout`, `ValueError`),
never a message.

## 4. What is never recorded

- prompts, the issue text, model rationales and model text;
- tool arguments (paths, search patterns, edit text) and tool output (file contents,
  search results, test output);
- patch text and the `submit_patch` summary (only the SHA-256 fingerprint and counts);
- hidden test names, files or output (only counts and the verdict);
- error messages, termination details, tool error messages and test-runner notes;
- file paths, URLs, and the sandbox image name;
- exception messages and stack traces (exceptions are recorded by type name only).

This is enforced by the wrapper, not only by the call sites: every string value goes
through the same redaction as the logs (`sk-ant-…` and `sk-or-…` keys and the
configured `ANTHROPIC_API_KEY` and `OPENROUTER_API_KEY` values) and must then be a safe identifier token, or it is replaced
by `[filtered]`; lists are cut to 20 items.

Tests check this directly: a full replay run is searched for the issue text, edit text,
search pattern, file path argument, patch text, summary, tool error message and
termination detail; an evaluation run is searched for every hidden test name; the
protobuf payload a collector receives is searched the same way; and the end-to-end
check in §9 searched everything stored in a real Jaeger.

## 5. Unavailable is not zero

`None` values are dropped, so an unmeasured value is **absent** from the span:

- `llm.usage.input_tokens` etc. exist only if the provider reported them;
  `llm.usage.reported` says whether it did;
- run-level token totals exist only if **every** call reported usage (a partial sum
  would undercount); `metrics.calls_without_usage` is always present;
- `metrics.cost_usd` and `llm.cost_usd` exist only when the cost could be computed
  from a price table entry;
- test counts exist only when a JUnit report was read; the exit code is absent after
  a timeout; grading numbers exist only when the hidden tests ran.

Span **durations** are measured by OTel from wall-clock timestamps; they are real
measurements of each operation, including PatchPilot's own overhead.

## 6. Configuration

```toml
[telemetry]
enabled = false            # default: no tracing, no network traffic
exporter = "console"       # "console": spans as JSON on stderr; "otlp": OTLP/HTTP
service_name = "patchpilot"
# otlp_endpoint = "http://localhost:4318/v1/traces"
export_timeout_s = 5.0     # per export request, retries included (0 < x <= 60)
shutdown_timeout_s = 5.0   # longest a command's exit waits to flush spans (0 < x <= 60)
```

- `otlp_endpoint` is the full traces URL. It must be a plain `http://` or `https://`
  URL: credentials, a query string or a fragment are rejected. When it is not set,
  the standard `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `OTEL_EXPORTER_OTLP_ENDPOINT`
  environment variables apply, then OpenTelemetry's default (`http://localhost:4318`).
  A value in the config file wins over the environment.
- `configs/telemetry-otlp.toml` is a ready-made config for the local Jaeger.
- Tracing is enabled per command by the config file passed with `--config` (for
  `agent run`) or the experiment's `patchpilot_config` (for `eval run`). Other
  commands (`llm smoke`, `review …`, `eval report`, `dashboard`) are not traced. The
  config is strict: an unknown key or exporter is rejected.

## 7. Jaeger (local trace viewer)

`docker/observability.compose.yaml` runs Jaeger v2 (all-in-one) with in-memory
storage. The image is pinned by digest (`jaegertracing/jaeger` 2.20.0); both ports
are published on **127.0.0.1 only** (UI and query API 16686, OTLP/HTTP 4318); the
container runs as a non-root user with a read-only root filesystem, no capabilities,
`no-new-privileges`, and memory and process limits. Jaeger has no authentication,
which is why it is not reachable from other machines. Traces disappear when it stops.

```bash
docker compose -f docker/observability.compose.yaml up -d --wait
```
```bash
uv run patchpilot agent run --repo tests/fixtures/sample_repo --issue-file tests/fixtures/sample_repo/ISSUE.md --script configs/replay/agent_demo.json --config configs/telemetry-otlp.toml
```

Then open http://localhost:16686, choose the service `patchpilot` and click **Find
Traces**. The trace's root is `patchpilot.agent.run`; expand it to see the steps,
LLM requests, tool executions, the two Docker test runs and the patch submission. To
find one run, search by the tag `patchpilot.run_id=<run id printed by the command>`.

To trace an evaluation, set `patchpilot_config = "configs/telemetry-otlp.toml"` in
the experiment file; each experiment is one trace and each run is a
`patchpilot.eval.run` span tagged `patchpilot.eval.run_id`.

```bash
docker compose -f docker/observability.compose.yaml down
```

## 8. Dashboard (read-only)

```bash
uv sync --extra dashboard
```
```bash
uv run patchpilot dashboard --db results/evaluations.sqlite3 --runs-dir runs --jaeger-url http://localhost:16686
```

Open http://127.0.0.1:8501. The server listens on 127.0.0.1 only, runs headless,
sends no usage statistics, watches no files, and receives no API key.

| View | Shows |
|---|---|
| Overview | experiments, evaluation runs, distinct tasks; per system (never pooled): resolution, hidden-test pass, regression, patch validity and tool-call validity rates, each with its counts |
| Baseline vs agent | one experiment: the same rates per (system, variant), bar charts, mean tool calls, iterations (LLM steps), wall time and LLM latency with SD and n |
| Failure analysis | primary failures and termination reasons per group; task-level outcomes with failure categories |
| Performance | tool calls, iterations, test runs, tokens and cost (mean ± SD, n) and every run's measurements |
| Experiment history | all experiments with version, git revision and config/dataset fingerprints; each variant's single changed factor; every run, with a Jaeger link |
| Saved agent runs | runs saved with `agent run --save-dir`: result, metrics, review status, Jaeger link |

**Data sources.** The evaluation database written by `patchpilot eval run`, opened
with `ResultStore.open_read_only` (SQLite `mode=ro` plus `query_only`): a missing file
is reported, never created; nothing can be written. Numbers come from the evaluation
package's own `summaries()` and `aggregate()`, so they match `patchpilot eval report`.
Standalone runs come from `--runs-dir`, read with the review store's safe reads
(no symlinks, size caps, validation); unreadable directories are counted and skipped.

**What it never shows**: patch text, trajectories (prompts, tool arguments, file
contents), grade records (hidden test names and output), failure evidence,
termination details, error messages (only whether an infrastructure error happened),
run configurations and stored paths, reviewer names, notes and export paths. This is
decided by an allow-list in `dashboard/data.py`; every displayed string must also be a
plain identifier. Database strings are shown only in tables, never as Markdown. There
are no buttons: approval and export stay in `patchpilot review`.

**Unavailable is not zero.** A value that was not measured is shown as
`unavailable` (a statistic as `unavailable (n=0)`), a real 0 as `0`; rates are shown
with their counts, and errored or unfinished runs are counted but never scored.

**Trace links.** No trace ID is stored (no database migration). A link is a Jaeger
tag search for the run ID every trace already carries (`patchpilot.run_id` for agent
runs, `patchpilot.eval.run_id` for evaluation runs) within a window around the run's
stored timestamps (±10 minutes; 7 days when the times are unknown). The base URL must
be a plain http(s) URL, the run ID 32 hex characters and the service a plain name;
otherwise no link is shown. The query string is built with `urlencode`. Without
`--jaeger-url` the dashboard works the same, just without links.

## 9. End-to-end verification (actually run, Stage 5B)

On a Linux container with Docker 29, Jaeger 2.20.0 and Streamlit 1.68.0:

1. `docker compose … up -d --wait`: Jaeger healthy in about 2 s.
2. `agent run` with `configs/telemetry-otlp.toml` and `--save-dir`: exit 0,
   `patch_submitted`; its trace (32 spans) reached Jaeger.
3. `eval run` of the replay smoke experiment with the OTLP config: 12 runs; one
   trace with 221 spans.
4. Every dashboard link (12 evaluation runs, 1 saved run) found exactly its own trace
   through Jaeger's query API, and the Jaeger UI opened a link with the tag and
   time window filled in, showing 1 trace.
5. Everything stored in Jaeger (2 traces, 253 spans) was searched for the issue
   text, the added patch line, all 12 termination details, all 8 failure evidence
   texts, all 7 hidden test names, local paths and the free-form attribute keys:
   none found.
6. All six dashboard pages rendered in Chromium with no errors; the result
   database's SHA-256 was unchanged afterwards.
7. With Jaeger stopped: the dashboard still served every page; `agent run` with OTLP
   configured still exited 0 (`patch_submitted`) after about 5 s (the export
   timeout), instead of about 2.5 s with Jaeger up.
8. With the default config (tracing off): no exporter output at all.
9. The saved, unapproved run was still refused by `patchpilot review export`, and
   `scripts/demo_review.sh` passed. Benchmark data and fixtures were unchanged.

## 10. Troubleshooting

- **No traces in Jaeger.** Check `[telemetry] enabled = true` and `exporter = "otlp"`
  in the config you passed; check Jaeger is up (`docker compose -f
  docker/observability.compose.yaml ps`); search the last hour for service
  `patchpilot`. If an HTTP proxy is set in your environment, add `localhost` and
  `127.0.0.1` to `NO_PROXY`, or the export goes to the proxy.
- **"Failed to export spans batch" on stderr.** OpenTelemetry's own log line when the
  collector is unreachable (it names the host and port only). The run's result is
  unaffected; exit is delayed by at most `export_timeout_s`/`shutdown_timeout_s`.
- **Port 4318 or 16686 already in use.** Stop the other service, or change the
  published port in the Compose file and `otlp_endpoint` to match.
- **WSL / Docker Desktop.** The ports are published on the Docker host's 127.0.0.1;
  with Docker Desktop on Windows they are normally reachable from Windows browsers
  as `localhost`. This was not tested here.
- **Dashboard says "No evaluation results".** Run `patchpilot eval run` first, or
  pass `--db` with an existing database; the dashboard never creates one.
- **`The dashboard needs Streamlit`.** Run `uv sync --extra dashboard`.
- **No trace links.** Pass `--jaeger-url http://localhost:16686`; a run older than
  Jaeger's start has no trace (storage is in memory).

## 11. Limitations

- **Jaeger storage is in memory.** Traces are lost when the container stops, so
  dashboard links to older runs find nothing. Persistent storage is out of scope.
- **Links are searches, not direct trace IDs.** They rely on the run ID tags and the
  stored timestamps; a host clock change larger than the window would hide a trace.
  An evaluation run's link opens the whole experiment trace, which contains that run.
- **Only runs saved with `--save-dir` appear as standalone runs**, and only runs
  that submitted a patch can be saved.
- **No span for the approval step.** `review approve/export` is not traced.
- **The dashboard has no authentication**; it relies on binding to 127.0.0.1.
  Anyone with a shell on the same machine can open it.
- **Bounded exit means abandoned spans.** If the collector does not answer within the
  deadline, the remaining spans are dropped (and OTel logs it).
- **OpenTelemetry's exporter logs to stderr** through its own logger, outside
  PatchPilot's diagnostics; those lines name the endpoint, never span contents.
- **Console output is verbose** and interleaves with log lines on stderr.
- **If detaching a span's context fails**, restoration is **best-effort**: PatchPilot
  tries to attach the context from before the span again, so later spans do not
  nest under the ended span, and the failed detach's token is left behind (a small,
  bounded leak in that unusual case). If that re-attach also fails, or the previous
  context could not be read when the span started, the error is reported (operation
  and exception type only) and suppressed to protect the application; later spans
  may then nest under the ended span until the context changes again.
- **A redaction failure loses telemetry**: every string attribute that cannot be
  cleaned is dropped, so traces can be incomplete while the run is unaffected.
- **Filtering loses detail**: an identifier that does not fit the token shape (for
  example a model name containing a slash, such as every OpenRouter model ID like
  `z-ai/glm-5.3:free`) is exported as `[filtered]`; `llm.provider` still shows
  `openrouter`, and the full model name stays in the run result and the database.
- **Redaction is pattern-based**: it removes Anthropic- and OpenRouter-key-shaped
  strings and the configured keys. Because only identifier tokens are exported, an unknown kind of
  secret could only leak if it looked like an identifier and was put in an attribute
  by PatchPilot itself.
- **Durations of retries include the backoff wait** in the `llm.request` span (the
  wait itself is not a separate span; its length is on the `llm.retry` event).
- In `agent run`, the working copy is created before `patchpilot.agent.run` starts,
  so copy time is not in that trace. During evaluations it is inside
  `patchpilot.eval.run`.
- **Replay runs are not measurements.** Durations are real, but the replay scripts'
  outcomes and token usage are scripted; the dashboard shows them, it does not make
  them capability results.
