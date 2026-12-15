# Observability: OpenTelemetry tracing

Status: **Phase 5 Stage 5A** — instrumentation and a console exporter. Export to
Jaeger over OTLP is Stage 5B; the Streamlit dashboard is Stage 5C. Neither exists yet.

## 1. What a trace is, briefly

A **trace** is the record of one operation from start to finish, such as one agent run. It is a
tree of **spans**: each span is one timed piece of work (an LLM request, a tool call,
a test run) with a start and end time, **attributes** (key/value metadata), optional
**events** (timestamped notes inside the span) and a **status** (unset, or error).
A span started while another span is active becomes its child, so the tree shows
which work happened inside which. OpenTelemetry (OTel) is the vendor-neutral standard
for producing these; an **exporter** sends finished spans somewhere (stderr today,
Jaeger in Stage 5B).

## 2. Design

| Decision | Why |
|---|---|
| Spans are opened by PatchPilot's own code at existing boundaries (agent loop, retry wrapper, tool registry, `submit_patch`, Docker runner, baseline, grader, experiment runner). | These are exactly the operations the project already defines; no agent framework or auto-instrumentation is needed. |
| **No auto-instrumentation** of HTTP libraries (httpx, used by the Anthropic SDK). | It would record URLs and headers PatchPilot does not control; the LLM request is traced one level up, at the provider interface, where only safe fields are chosen. |
| One wrapper, `observability/tracing.py`: `span(name, attrs)`, `current_span()`, `configure_tracing()`, `shutdown_tracing()`, `tracing_session()`. | Every safety rule (redaction, length caps, dropping `None`, error isolation) lives in one place instead of at every call site. |
| Attributes for existing records come from pure functions in `observability/attributes.py`. | The agent, baseline and Docker runner describe LLM responses, results and test runs identically; easy to unit-test. |
| PatchPilot keeps its **own** `TracerProvider` and does not install a global one. | The OTel global can be set only once per process; a private provider lets tests switch tracing on and off, and affects nothing else in the process. |
| Off by default; when off, `span()` returns a shared no-op handle without calling OTel. | Near-zero overhead and identical behaviour for anyone not using tracing. |
| Every telemetry step is isolated: OTel calls, attribute cleaning and redaction, the exception description, tracer creation, context attach/detach and span end. A failure is reported and ignored; a value that cannot be redacted is **dropped, never exported as it was**. Nothing in a span's exit path can raise, so an exception from the traced code is always the one re-raised. | "Instrumentation failures do not break the agent." Tested with a broken redactor, tracer, context attach/detach, span end, span methods, exporter and diagnostic logging (`tests/unit/test_tracing_isolation.py`). |
| Telemetry failures are logged with the operation and the exception **type** only (no message, no stack trace); the first of each kind per session at WARNING, repeats at DEBUG; a failure of that logging is itself ignored. | An exception message could contain the value being recorded; a broken exporter must not flood the log. |
| If redaction cannot be prepared (the known secrets cannot be loaded) or the tracer cannot be created, tracing stays off and a partly built provider is shut down. | Fail closed: no tracing is better than unredacted tracing. |
| Synchronous export in tests (`SimpleSpanProcessor`), batched in the CLI (`BatchSpanProcessor`), flushed when the command ends. | Deterministic tests; low overhead in real runs. |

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
| `patchpilot.agent.run` | `patchpilot.run_id` (same as the result's `run_id`), `task_id`, `llm.provider`, `llm.model`, `prompt_version`, `tools.enabled`, `limits.*`, `termination_reason`, `termination_detail`, `outcome` (always `not_evaluated`), `metrics.*` (steps, tool calls, valid/invalid, tool errors, test runs, wall time, calls without usage, tokens, cost), `patch.submitted`, `patch.sha256`, `patch.files_changed` |
| `patchpilot.agent.step` | `step`, `decision.actions`, `decision.rejected`, `decision.tools` (tool **names** only). Events: `patchpilot.tool.rejected` (unknown tool, invalid arguments, repeated call), `patchpilot.tool.refused` (limit reached) |
| `patchpilot.llm.request` | `llm.provider`, `llm.model`, `llm.stop_reason`, `llm.attempts`, `llm.usage.*` (each only if reported), `llm.usage.reported`, `llm.cost_usd` (only if computable). Events: `patchpilot.llm.retry` (attempt, error type, delay), `patchpilot.llm.retries_exhausted` |
| `patchpilot.llm.attempt` | `llm.attempt` (1, 2, …); error status with `error.type` on a failed try |
| `patchpilot.tool.execute` | `tool.name`, `tool.call_id`, `tool.status`, `tool.duration_s`, on error `tool.fatal` and `error.type` (the tool's error code) |
| `patchpilot.tests.run` | `tests.targets` (count), `sandbox.image`, `tests.status`, `tests.exit_code`, `tests.duration_s`, `tests.total/passed/failed/errors/skipped` (only when a JUnit report was read), `tests.output_truncated` |
| `patchpilot.patch.submit` | `patch.sha256`, `patch.files_changed`, `patch.insertions`, `patch.deletions` |
| `patchpilot.baseline.run` | as `agent.run` (no step spans; one LLM request) |
| `patchpilot.eval.experiment` | `eval.experiment_id`, `eval.experiment_name`, `eval.planned_runs`, `eval.tasks`, `eval.status` (`completed` / `interrupted`) |
| `patchpilot.eval.run` | `eval.run_id` (the SQLite row ID), `eval.experiment_id`, `task_id`, `eval.system`, `eval.variant`, `eval.repeat_index`, `eval.outcome` (`resolved` / `unresolved` / `error`), `eval.primary_failure` |
| `patchpilot.eval.grade` | `task_id`, `grade.stage`, `grade.patch_valid`, `grade.resolved`; when the hidden tests ran: `grade.regression`, `grade.hidden_passed`, `grade.hidden_total`, `grade.duration_s` |

All attribute names above are prefixed `patchpilot.` (shortened in the table), except
`error.type`, which follows the OTel convention. Termination is recorded twice: as
attributes on the run span and as a `patchpilot.agent.terminated` event on the span
where the run was stopped (a step, an LLM request, or the run span for a limit
checked between steps).

### Error status

A span is marked as an error when its operation failed: an exception, an LLM error, a
tool error, a test run that timed out or could not run (`error`), an infrastructure
failure in an evaluation run, or an agent run that ended with `model_error` or
`tool_error`. Failing tests are a normal test result, not an error. Reaching a limit
(`max_steps_reached`, `execution_timeout`, …) is recorded in attributes but not marked
as an error, because it is an expected way for a run to end.

## 4. What is never recorded

- prompts, the issue text, model rationales and model text;
- tool arguments (paths, search patterns, edit text) and tool output (file contents,
  search results, test output);
- patch text and the `submit_patch` summary (only the SHA-256 fingerprint and counts);
- hidden test names, files or output (only counts and the verdict);
- stack traces (exceptions are recorded as type plus redacted message).

Every string attribute and event value goes through the same redaction as the logs
(`sk-ant-…` keys and the configured `ANTHROPIC_API_KEY` value) and is cut to 300
characters; lists are cut to 20 items. Free-text values that can appear are error
messages and termination details written by PatchPilot (they may contain a file path
from the repository, never file contents).

Tests check this directly: a full replay run is searched for the issue text, edit text,
search pattern, file path argument, patch text and summary; an evaluation run is
searched for every hidden test name.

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
enabled = false          # default
exporter = "console"     # finished spans as JSON on stderr ("otlp" arrives in Stage 5B)
service_name = "patchpilot"
```

Tracing is enabled per command by the config file passed with `--config` (for
`agent run`) or the experiment's `patchpilot_config` (for `eval run`). Other commands
(`llm smoke`, `review …`, `eval report`) are not traced. The config is strict: an
unknown key or exporter is rejected.

## 7. Verifying it manually

```bash
printf '[telemetry]\nenabled = true\n' > /tmp/tracing.toml
```
```bash
uv run patchpilot agent run --repo tests/fixtures/sample_repo --issue-file tests/fixtures/sample_repo/ISSUE.md --script configs/replay/agent_demo.json --config /tmp/tracing.toml 2> /tmp/spans.txt
```
```bash
grep -o '"name": "patchpilot[^"]*"' /tmp/spans.txt | sort | uniq -c
```

stdout shows the usual run summary and patch; stderr holds one JSON object per span
(the agent run, 7 steps, 7 LLM requests and attempts, 7 tool executions, 2 Docker
test runs, 1 patch submission) plus the `patchpilot.agent.terminated` event, all in one
trace. The same check without the `--config` flag produces no spans.

## 8. Limitations

- **No trace viewer yet.** Spans go to stderr as JSON until OTLP/Jaeger (Stage 5B).
- **Traces are not linked to stored results yet.** The SQLite store does not record
  trace IDs; spans carry the run IDs (`patchpilot.run_id`, `patchpilot.eval.run_id`)
  so the two can be matched by hand. Linking them is planned for the dashboard stage.
- **No span for the approval step.** `review approve/export` is not traced yet
  (planned with the dashboard's review interface).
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
- **Redaction is pattern-based**: it removes Anthropic-key-shaped strings and the
  configured key. It does not recognise other kinds of secret that might appear in an
  error message (for example a password in a repository's own text); the main
  protection is that spans never carry file contents or tool output.
- **Tool and repository paths** can appear in error messages and termination details.
- **Durations of retries include the backoff wait** in the `llm.request` span (the
  wait itself is not a separate span; its length is on the `llm.retry` event).
- In `agent run`, the working copy is created before `patchpilot.agent.run` starts,
  so copy time is not in that trace. During evaluations it is inside
  `patchpilot.eval.run`.
