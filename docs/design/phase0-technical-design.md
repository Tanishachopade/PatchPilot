# PatchPilot — Phase 0 Technical Design

Status: **proposal, awaiting approval**. Nothing in this document is implemented yet.
Date of environment inspection: 2026-12-09.

---

## 1. Repository inspection findings

| Item | Finding |
|---|---|
| Local repository | Empty. `git status` reports "No commits yet"; no files besides `.git/`. |
| Remote | `origin` → `github.com/Tanishachopade/PatchPilot`, public, default branch `main`, size 0, no branches with commits. |
| Working branch | `claude/wizardly-goldberg-xxsdc5` (no commits before this phase). |
| Existing config / code | None. There is no prior code to stay compatible with, so the architecture below is a clean design. |

## 2. Execution environment findings (measured, not assumed)

| Component | Result | How verified |
|---|---|---|
| OS | Ubuntu 24.04.5 LTS, x86_64, 4 vCPU, 15 GiB RAM | `/etc/os-release`, `nproc`, `free -h` |
| Python 3.12 | 3.12.3 at `/usr/bin/python3.12` (default `python3` is **3.13.18**) | `--version` |
| uv | 0.11.32 | `uv --version` |
| ripgrep | 14.1.0 | `rg --version` |
| git | 2.43.0 | `git --version` |
| SQLite | 3.45.1 (via Python stdlib `sqlite3`) | Python import |
| Docker CLI | 29.9.3 + compose v5.7.1 + buildx | `docker --version` |
| Docker daemon | **Not running by default.** Started manually with `dockerd`; it initialised successfully (overlayfs, cgroup v1, runc, seccomp builtin profile). No AppArmor, no user-namespace remapping, daemon runs as root. | `docker info` |
| Image pull | `python:3.12-slim` pulled after **one HTTP 429 (Docker Hub rate limit)**; `jaegertracing/jaeger:latest` pulled. | `docker pull` |
| `--network none` | Enforced: outbound HTTP from the container failed with `URLError`. | test container |
| `--memory 64m --memory-swap 64m` | Enforced: allocating 200 MB was OOM-killed (exit 137). | test container |
| `--pids-limit 16` | Enforced: `fork()` failed with `BlockingIOError` after 15 processes. | test container |
| `--read-only` + `--user 65534` + `--cap-drop ALL` + `no-new-privileges` | Enforced: root filesystem write failed; uid was 65534; container env contained only image defaults (no host variables). | test container |
| PyPI | Reachable. Installed pydantic 2.14.4, typer, opentelemetry-sdk, OTLP HTTP exporter, streamlit 1.68.0, pytest, anthropic 2.18.0, openai 3.66.0 into a throwaway venv. | `uv pip install` |
| LLM credentials | No `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`. Mock provider is the only usable provider until a key is supplied. | env var *names* only |
| Host secrets | Host env contains `GH_TOKEN`, `GITHUB_TOKEN`, and others. This is concrete evidence that the sandbox must **never** inherit the host environment. | env var names only |

**Consequences**

1. The Docker sandbox is feasible in this environment, but `dockerd` must be started each session (the cloud container is ephemeral). GitHub Actions `ubuntu-latest` runners provide Docker natively.
2. Docker Hub rate limits are real. Images should be built once, pinned by digest, and cached.
3. Test containers have no network, so each benchmark repository's dependencies must be **baked into its image at build time**. Building is a separate, human-reviewed, trusted step with network access. Agent-time execution never has network.
4. Python 3.12 must be selected explicitly (`uv venv -p 3.12`, `requires-python = ">=3.12,<3.13"`).

## 3. Proposed architecture

### 3.1 Component diagram

```mermaid
flowchart TB
    CLI[Typer CLI] --> Runner
    Dash[Streamlit dashboard] --> Store[(SQLite)]
    Dash --> Approval[Approval service]

    subgraph Evaluation
        Runner[Experiment runner] --> Dataset[Task loader + validator]
        Runner --> Baseline[Baseline runner]
        Runner --> AgentRun[Agent runner]
        Runner --> Grader[Hidden-test grader]
        Grader --> Metrics[Metrics + failure taxonomy]
    end

    AgentRun --> Agent[Agent orchestrator]
    Baseline --> LLM
    Agent --> LLM[LLM provider interface]
    LLM --> Anthropic[Hosted provider adapter]
    LLM --> Replay[Mock / replay provider]

    Agent --> Registry[Tool registry]
    Registry --> Tools[6 tools]
    Tools --> WS[Workspace + safe paths]
    Tools --> Exec[Executor interface]
    Exec --> Docker[Docker executor<br/>no network, limits]
    Grader --> Docker

    Approval --> Export[Patch export]
    Runner --> Store
    Agent -.spans.-> OTel[OpenTelemetry] -.OTLP.-> Jaeger
```

### 3.2 Layer responsibilities and key decisions

**Agent layer (`agent/`)**
- `AgentState`: immutable-ish record of messages, step count, test-run count, token usage, elapsed time, and edits made.
- `AgentDecision`: a Pydantic model returned each step, made up of a short `rationale` (a few sentences; we store a summary, not hidden chain-of-thought) and one `action`. `action` is a **discriminated union** of the six tool-argument models, keyed on `tool`. Pydantic validates it, and a malformed action never reaches a tool.
- Loop: `observe → decide (LLM) → validate → execute tool → record → check limits`. Limits are checked **before** every LLM call and every tool call. These are the limits: `max_steps`, `max_test_runs`, `max_wall_seconds`, `max_total_tokens`, and `max_consecutive_invalid_outputs`. The last one prevents a model that keeps emitting garbage from spinning forever.
- Loop protection also includes detecting repeated identical actions, such as reading the same file 3 times in a row with no edit in between. The agent gets a warning observation first and then a termination.
- The agent **cannot declare success**. `submit_patch` ends the agent phase. Resolution is decided later by the grader.

**LLM layer (`llm/`)**
- `LLMProvider` protocol: `complete(request: LLMRequest) -> LLMResponse`.
- `LLMResponse` contains the structured tool call (or raw text), `Usage(input_tokens: int | None, output_tokens: int | None)`, `model`, `latency_s`, and `provider_request_id`. `None` means *not reported*, never zero.
- Tool schemas are generated from the Pydantic models (`model_json_schema()`) and passed through the provider's **native tool-calling** API. This is more reliable than asking for JSON in prose. The adapter converts the provider's tool call back into `AgentDecision` and validates it.
- Errors are classified as `RetryableProviderError` (rate limit, 5xx, timeout) or `FatalProviderError` (auth, bad request). Retryable errors use bounded exponential backoff with jitter. When retries are exhausted, the run ends with `model_error`.
- `ReplayProvider` reads a scripted JSON/TOML file of responses, which can be valid calls, invalid calls, raw text, or injected errors. It is fully deterministic and needs no network. It also asserts the request sequence when a test asks it to.
- Cost is computed by `pricing.py` from a **user-maintained** `configs/pricing.toml` that records its source URL and date. An unknown model gives a cost of `None` ("unavailable"), never an invented price.

**Tools layer (`tools/`)**: exactly six tools, each a class with `Input` and `Output` Pydantic models plus `run(input, ctx) -> Output`.

| Tool | Input | Restrictions |
|---|---|---|
| `list_files` | `path` (dir, default root), `max_depth`, `max_entries` | Rooted at the workspace. Hides `.git` and protected paths. Caps output. |
| `read_file` | `path`, `start_line`, `end_line` | Regular files only, text/UTF-8 only, size cap. Symlinks are resolved and must stay inside the workspace. |
| `search_code` | `pattern`, `is_regex`, `path_glob`, `max_results` | Runs ripgrep with an **argv list** (no shell) and `--` before the pattern, so a pattern like `--pre=evil` can't be read as a flag. Uses `--no-follow` and a timeout. |
| `run_tests` | `targets: list[str]` (pytest node IDs, optional) | The **command is fixed by task config**. The LLM picks only targets, which are validated by regex and must resolve to files inside the workspace. Runs in the Docker executor. Results are parsed from pytest's JUnit XML, not from scraping text. |
| `apply_edit` | `path`, `old_text`, `new_text` | Exact, **unique** match replacement (0 or >1 matches is an error), or file creation when `old_text == ""` and the file doesn't exist. Rejects `.git/`, protected paths, binary files, and oversize results. |
| `submit_patch` | `summary` | Produces `git diff` against the baseline commit of the working copy and ends the agent phase. It does **not** mark the run resolved. |

Every tool error is returned as a structured `ToolError` observation, so the model can recover. Each error is counted in metrics as one of `validation_error`, `restricted`, `not_found`, or `execution_error`. Errors are never swallowed.

**Sandbox layer (`sandbox/`)**
- `workspace.py`: copies the task repository snapshot into a fresh temp directory and runs `git init` there with a baseline commit, so diffs are exact. The original repository is never written to. A test hashes the original tree before and after a run to check this.
- `paths.py`: one function, `resolve_inside(root, user_path) -> Path`. It rejects absolute paths, NUL bytes, and `..` escapes. It resolves symlinks with `Path.resolve(strict=…)` and checks `is_relative_to(root)` **after** resolution. TOCTOU limitation (documented): someone could swap a symlink between the check and the use. In this design only the agent writes to the workspace, through `apply_edit`, and that tool never creates symlinks.
- `executor.py`: an `Executor` protocol and a `DockerExecutor`. The Docker container runs with `--network none`, `--memory`/`--memory-swap`, `--cpus`, `--pids-limit`, `--read-only`, tmpfs `/tmp`, `--cap-drop ALL`, `--security-opt no-new-privileges`, and a non-root `--user`. Only the workspace is bind-mounted, and the environment is explicit (`env={}` plus a small allow-list). A wall-clock timeout is enforced by `docker kill`. Commands are argv lists built by PatchPilot code, never by the LLM.
- **There is deliberately no host subprocess executor** for repository tests. Repository code is untrusted and only runs in containers. ripgrep and git do run on the host, but they only read data or create diffs.
- `patch.py` / `export.py`: create the diff, and export it to a user-chosen path **only** if an approval record exists whose `diff_sha256` matches the current diff. This blocks a "change after approval" attack. Nothing ever pushes to GitHub or opens a pull request; the code has no GitHub write client at all.

**Evaluation layer (`evaluation/`)**
- `schema.py`: a `BenchmarkTask` model with id, repository URL, pinned commit SHA, license, split (`dev`/`heldout`), kind (`historical`/`synthetic_injected`), issue text, expected behaviour, test command, `fail_to_pass` tests, `pass_to_pass` tests, hidden test files path, reference fix path, provenance (source URLs: issue, PR, fix commit), and `verified_by`/`verified_on`.
- `validate.py`: checks each task's schema, that the files exist, and that hashes match. It also does **executable validation**: on the original snapshot the `fail_to_pass` tests must fail, and with the reference fix applied they must pass while `pass_to_pass` stays green. A task that fails validation cannot be run.
- `grader.py`: applies the agent's diff to a **fresh** copy of the snapshot (not the agent's workspace). Only then does it copy in the hidden tests, so the agent never sees them, and run the tests in Docker.
- **Resolved** = all `fail_to_pass` pass, **and** all `pass_to_pass` pass (no regression), **and** the patch applies cleanly. The terms come from SWE-bench, which defines resolution the same way. "Patch satisfies expected behaviour" is operationalised by the hidden tests. Any extra manual check gets recorded as a separate, human-labelled field rather than folded in silently.
- `baseline.py`: a single LLM call. Its context is the issue plus a deterministic retrieval: the file tree plus ripgrep hits for identifiers extracted from the issue, under a fixed token budget. It returns edits in the same `apply_edit` format, with no tool loop and no test feedback. It uses the same model and the same grader as the agent.
- `experiment.py`: an `ExperimentConfig` (model, temperature, prompt variant, enabled tools, test-feedback on/off, retry limit, runs per task = 3). Ablations are just different configs, which keeps experiments reproducible from a config file and a git SHA.
- `metrics.py`: per-run and aggregate metrics. Each aggregate reports `n_tasks`, `n_runs`, `n_missing`, counts and rates, the mean and standard deviation across repeated runs, and a 95% Wilson interval for proportions. With only 30–40 tasks, intervals will be wide, and the reports will say so.
- `failures.py`: the taxonomy as an enum. **Auto-labels** are only those mechanically determinable: tool error, invalid tool arguments, model output error, step limit, sandbox timeout, environment failure, regression (p2p failure), and wrong file (touched files ∩ reference-fix files = ∅). Semantic categories (hallucinated API, test misunderstanding, correct file but incorrect fix) are **human labels** entered in the dashboard. Every label stores `source = auto|human`.
- **Held-out discipline**: the split lives in the task manifest. Running `heldout` needs an explicit `--split heldout` flag and is logged with the git SHA and config hash, so prompt tuning on held-out data is visible in the audit trail.

**Observability (`observability/`)**
- An OTel `TracerProvider` with an OTLP/HTTP exporter (Jaeger all-in-one accepts OTLP on :4318). Spans are: `agent.run` › `agent.step` › `llm.call` / `tool.execute` › `sandbox.exec`, plus `patch.generate`, `eval.grade`, and `approval.decide`.
- Attributes follow the OTel GenAI semantic conventions where they exist (`gen_ai.request.model`, `gen_ai.usage.input_tokens`, …). Those conventions are still marked experimental, which is noted. Custom attributes use a `patchpilot.` prefix.
- Redaction: spans record sizes, hashes, paths, and exit codes. They do **not** record file contents, prompts, or env. Logging of full prompts is opt-in and local-only.
- Tests use `InMemorySpanExporter`. Jaeger is optional and started via `docker compose`.

**Storage (`storage/`)**: SQLite through the stdlib `sqlite3` module, with versioned SQL migrations and no ORM. Tables:
`experiments`, `runs`, `steps`, `llm_calls`, `tool_calls`, `evaluations`, `failure_labels`, `approvals` (append-only audit). Nullable metric columns keep "unavailable" distinct from 0.

**Dashboard (`dashboard/`)**: Streamlit, reading SQLite only. Pages: overview metrics (with n and missing counts), experiment comparison, failure analysis, and run detail (timeline, tool calls, diff, Jaeger trace link). The approve/reject form records reviewer name, reason, and diff hash. Limitation: it has no authentication, and it is intended for local single-user use.

### 3.3 Termination and outcome model (needs approval, see D3)

Two separate fields keep "agent stopped" apart from "task resolved":

- `termination_reason` (why the agent loop stopped): `patch_submitted`, `max_steps_reached`, `max_retries_reached`, `execution_timeout`, `token_budget_exceeded`, `tool_error`, `model_error`, `invalid_output`.
- `outcome` (after grading and review): `resolved`, `unresolved`, `not_evaluated`, `user_rejected`.

All the reasons you specified are present. `resolved` and `user_rejected` move to `outcome` because the agent loop itself can't know them, and `patch_submitted` and `token_budget_exceeded` are added.

## 4. Proposed directory structure

```
PatchPilot/
├── src/patchpilot/            # src-layout: tests import the installed package, not the CWD
│   ├── __init__.py
│   ├── cli.py                 # Typer entry point
│   ├── config.py              # Pydantic config models, TOML loading, env secrets
│   ├── logging.py
│   ├── agent/                 # state.py, decisions.py, loop.py, limits.py, prompts/
│   ├── llm/                   # base.py, errors.py, anthropic_provider.py, replay.py, pricing.py
│   ├── tools/                 # base.py, registry.py, list_files.py, read_file.py, search_code.py,
│   │                          # run_tests.py, apply_edit.py, submit_patch.py
│   ├── sandbox/               # paths.py, workspace.py, executor.py, patch.py, export.py
│   ├── evaluation/            # schema.py, dataset.py, validate.py, baseline.py, runner.py,
│   │                          # grader.py, metrics.py, failures.py, experiment.py
│   ├── observability/         # tracing.py, attributes.py, redaction.py
│   ├── storage/               # db.py, migrations/, repository.py
│   └── dashboard/             # app.py, pages/
├── evaluation_data/
│   ├── manifest.toml          # task list + split assignment
│   └── tasks/<task_id>/       # task.toml, issue.md, hidden_tests/, reference.patch, PROVENANCE.md
├── docker/                    # sandbox base Dockerfile, per-repo image Dockerfiles
├── configs/                   # default.toml, experiments/*.toml, pricing.toml
├── scripts/                   # build_images.sh, validate_dataset.py, run_experiment.py
├── tests/{unit,integration,e2e,fixtures}/
├── docs/                      # architecture.md, security.md, evaluation.md, results.md, design/
├── .github/workflows/ci.yml
├── docker-compose.jaeger.yml
├── pyproject.toml, uv.lock, README.md, PROJECT_STATUS.md
```

Deviations from the suggested structure, with reasons:
- **`src/` layout**: this prevents tests from passing by accidentally importing uncommitted modules from the working directory, and it forces the packaging to be correct.
- **`docker/`**: sandbox images are a first-class, reviewed artefact.
- **`config.py` at package root**: it is shared by every layer.

## 5. Dependencies (proposed)

Runtime: `pydantic`, `typer`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`, `streamlit`, and one hosted-provider SDK (see D1).
Dev: `pytest`, `pytest-cov`, `ruff`, `mypy`, `hypothesis` (property tests for path validation).
Deliberately **not** used: LangChain or other agent frameworks (they hide the loop we need to explain and measure), ORMs, PyYAML (TOML via stdlib `tomllib`), `pydantic-settings` (reading a few env vars is trivial), and the Docker SDK for Python (the `docker` CLI via argv lists is transparent and easy to test).
External binaries: `docker`, `rg`, `git`.

## 6. Phase plan

| Phase | Deliverables | Exit criteria (demonstrable) |
|---|---|---|
| 1 Foundation | pyproject/uv, package skeleton, config + domain models, env secrets, `LLMProvider` + `ReplayProvider`, logging, `patchpilot` CLI (`version`, `config show`, `llm smoke --provider replay`), unit tests, CI (ruff, mypy, pytest) | `patchpilot llm smoke --provider replay` works without any API key; CI green |
| 2 Agent + tools | `AgentState`, `AgentDecision`, loop + limits, 6 tools, registry, mock-driven agent tests, minimal `DockerExecutor` (see D4) | Scripted e2e run on a fixture repo: search → edit → tests fail → edit → tests pass → submit |
| 3 Sandbox + patch workflow | Hardened executor, workspace copies, path/symlink security tests, diff generation, approval-gated export | Security test suite green; original repo hash unchanged after run; export refused without matching approval |
| 4 Evaluation | Task schema, validator, small verified dataset (a handful of tasks first), grader, baseline, runner, metrics, taxonomy, repeated runs, SQLite persistence | `validate-dataset` passes; replay-driven evaluation produces stored metrics; real-model runs only if a key is provided |
| 5 Observability + dashboard | OTel instrumentation, Jaeger compose, Streamlit pages, approval UI | Trace visible in Jaeger; dashboard shows stored runs; approval stored and enforced |
| 6 Experiments + docs | Baseline vs agent, ablations, CI eval smoke test (replay), full docs, measured results only | `docs/results.md` generated from stored results; every number traceable to a run ID |

Dataset collection (toward 30–40 tasks) proceeds incrementally from Phase 4 onward and does not block Phases 4–6.

## 7. Main technical risks

1. **Docker availability and cost**: the daemon must be started manually in this environment, Docker Hub rate limits apply (observed once), and per-repo images are needed because containers have no network. *Mitigation:* pinned digests, a build script, CI layer caching, and few distinct repositories.
2. **Docker is not a perfect boundary**: shared kernel, a root daemon, no user namespaces or AppArmor here, and PatchPilot itself needs Docker socket access, which is root-equivalent on the host. *Mitigation:* the LLM never touches Docker directly; plus limits, dropped capabilities, no network, non-root user, and honest documentation. gVisor/rootless Docker are listed as future hardening.
3. **Prompt injection**: issue text and repository files are untrusted input to the model. They can steer the agent toward a malicious patch. *Mitigation:* no shell, no network, the allow-listed tools, hidden tests kept outside the workspace, and **mandatory human review**. The design cannot *prevent* a bad patch from being proposed, only from being exported unreviewed.
4. **Benchmark validity**: verified real historical issues take time to source, many repositories need heavy environments, and famous fixes may be in the models' training data (contamination). *Mitigation:* small pure-Python libraries, recorded provenance, a disclosed contamination risk, and synthetic tasks clearly labelled.
5. **Statistical power**: 30–40 tasks × 3 runs cannot detect small differences between configurations. Results will report counts, intervals, and paired per-task comparisons, and won't over-claim.
6. **LLM nondeterminism and cost**: outputs vary even at temperature 0, which is why there are 3 runs per task. Real runs cost money, so token budgets cap each run and experiments need an explicit opt-in flag.
7. **Phase ordering**: `run_tests` (Phase 2) needs an executor that is formally a Phase 3 deliverable (see D4).
8. **Hidden-test leakage**: if hidden tests sat in the workspace, the agent could read them and overfit. *Mitigation:* the grader injects them into a separate copy after the agent finishes, and a test asserts the agent's workspace never contains them.

## 8. Decisions requiring approval

- **D1 Hosted LLM provider.** Recommendation: **Anthropic** (official `anthropic` SDK, native tool use, token usage reported per response). The alternative is OpenAI. The interface stays provider-independent either way. A key is only needed for real experiments (Phase 4/6), never for CI. The stronger/cheaper model pair for ablations would come from the same provider.
- **D2 Structure deviations**: the `src/` layout, a `docker/` directory, and `config.py` at the package root.
- **D3 Termination/outcome split** as in §3.3, adding `patch_submitted` and `token_budget_exceeded`.
- **D4 Executor timing.** Recommendation: land a **minimal `DockerExecutor` in Phase 2**, so the Phase 2 end-to-end run executes real pytest in a network-less container, and harden it with security tests in Phase 3. The alternative is a fake executor only in Phase 2, which makes the demo less real. A host-subprocess executor is rejected in both options.
- **D5 Config format**: TOML via stdlib `tomllib`, with no `pydantic-settings` or PyYAML.
- **D6 Tooling**: `uv` + `uv.lock` for reproducible installs (pip also works from `pyproject.toml`). `ruff` + `mypy` in CI.
- **D7 Benchmark sources.** Recommendation: small, permissively licensed, pure-Python libraries. Historical tasks come from real issue → fix-commit pairs, and synthetic tasks are injected bugs in pinned real repositories, labelled `synthetic_injected`. No specific historical issues are proposed yet; each one will be verified with source URLs in Phase 4. You may have preferred repositories.
- **D8 Docker in this cloud environment**: should I add a session setup step that starts `dockerd` and pre-builds images, so future sessions don't repeat it manually?
