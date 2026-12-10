# PatchPilot — Project Status

## Current phase
**Phase 2: Agent orchestration and tool system.** Implementation complete; **awaiting review and explicit approval.**
Phase 3 has **not** started.

## Approval status
| Phase | Status |
|---|---|
| 0 Inspection & design | Approved (decisions D1–D8, see `docs/design/phase0-technical-design.md` §8) |
| 1 Foundation | Approved (delivered as a git bundle; GitHub push from the cloud session is blocked with HTTP 403) |
| 2 Agent and tools | Submitted for review, not yet approved |
| 3–6 | Not started |

## Implemented functionality (Phase 2)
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

## Files changed in Phase 2
Created:
- **Agent:** `src/patchpilot/agent/{__init__,decision,loop,prompts,result}.py`
- **Tools:** `src/patchpilot/tools/{__init__,base,registry,list_files,read_file,search_code,run_tests,apply_edit,submit_patch}.py`
- **Sandbox:** `src/patchpilot/sandbox/{__init__,paths,workspace,docker_runner}.py`
- **Docker:** `docker/sandbox.Dockerfile`, `docker/sandbox-requirements.txt`
- **Scripts:** `scripts/ensure_docker.sh`, `scripts/build_images.sh`
- **Configs:** `configs/replay/agent_demo.json`
- **Fixture (synthetic):** `tests/fixtures/sample_repo/{calculator.py,test_calculator.py,ISSUE.md}`
- **Tests:** `tests/helpers.py`, `tests/unit/test_{paths,workspace,tools,registry,docker_runner,decision,agent_loop,cli_agent}.py`, `tests/integration/{__init__,test_docker_sandbox}.py`

Modified: `src/patchpilot/config.py` (new limits, `SandboxConfig`), `src/patchpilot/cli.py` (`agent run`), `configs/default.toml`, `pyproject.toml` (fixture exclusions, `docker` marker), `tests/conftest.py` (fixture collection ignore, shared fixtures), `.github/workflows/ci.yml`, `README.md`, `PROJECT_STATUS.md`.
Deleted: none. Phase 1 behaviour is unchanged (all 114 Phase 1 tests still pass unmodified).

## Tests executed (actual results, 2026-12-10)
| Command | Result |
|---|---|
| `uv run pytest` (with `PATCHPILOT_REQUIRE_DOCKER=1`) | **295 passed, 0 failed, 0 skipped** (114 from Phase 1 + 181 new; includes the 7 real-Docker integration tests) |
| `uv run ruff check` | All checks passed |
| `uv run ruff format --check` | 58 files already formatted |
| `uv run mypy` (strict, `src` + `tests`) | No issues in 55 source files |
| `uv run patchpilot llm smoke --script configs/replay/smoke.json` | Exit 0 |
| `uv run patchpilot agent run … --script configs/replay/agent_demo.json` | Exit 0; 7 steps, 7 valid tool calls, 2 real Docker test runs (failed, then passed), `patch_submitted`, `outcome: not_evaluated`, cost `unavailable` (no price for the replay model) |
| Clean copy of the files to be committed: build image, `uv sync --locked`, every CI step in order, `PATCHPILOT_REQUIRE_DOCKER=1` | All passed; fixture unchanged |
| Mutation check: 11 bugs injected one at a time (step limit, cost fail-closed, submit stop, tool-call limit, test-run limit, `--network none`, read-only mount, symlink write check, symlink escape check, `..` check, registry allow-list), plus removal of the `.git` search exclusion; after the `AgentDecision` refinement, 3 more (no tool-type check in `bind`, rejected actions treated as valid, only the first of several actions kept) | Each made at least one test fail; restored code passes |

Tests per file:
| File | Tests |
|---|---|
| `test_tools.py` | 64 |
| `test_anthropic_provider.py` | 29 |
| `test_agent_loop.py` | 30 |
| `test_docker_runner.py` | 24 |
| `test_replay.py` | 23 |
| `test_config.py` | 17 |
| `test_paths.py` | 16 |
| `test_registry.py` | 14 |
| `test_decision.py` | 11 |
| `test_llm_types.py` | 14 |
| `test_workspace.py` | 10 |
| `test_pricing_and_factory.py` | 10 |
| `test_retry.py` | 9 |
| `integration/test_docker_sandbox.py` (real Docker) | 7 |
| `test_cli.py` | 6 |
| `test_domain_and_logging.py` | 6 |
| `test_cli_agent.py` | 5 |

**The GitHub Actions workflow has never run on GitHub** (push blocked). It was validated locally only.

## Implementation decisions and deviations from the Phase 0 design (for review)
- **`AgentDecision` holds a list of actions, not one.** The design described one rationale and one action per step. After review, the owner asked for a top-level `AgentDecision` with a rationale and a **list** of actions, because the Anthropic API can return several tool calls in one response and requires a result for each. Implemented as requested; each action is validated against its own tool's strict schema rather than a single discriminated union, which gives the same strictness and keeps the six tools' schemas the single source of truth.
- **Workspace mounted read-only in test containers** (design §9.3 item 5 planned to *evaluate* this in Phase 3). Doing it now is stricter: test code cannot plant symlinks or files in the workspace, which also narrows the path TOCTOU risk. Bytecode and pytest cache writes are disabled to make this work.
- **`DockerTestRunner` instead of a general `DockerExecutor`.** It can run only pytest, which is narrower than the design's executor. The test command is fixed in code for now; per-task test commands arrive with the task schema in Phase 4.
- **`search_code` uses `--regexp PATTERN`** instead of `--` before the pattern; both stop a pattern being read as an option.
- **Repeated identical calls** are refused with an error result (a warning the model sees), and the refusals count toward the consecutive-tool-error limit that terminates the run.
- **Added error code `environment_error`** (fatal) for a missing Docker image or ripgrep, so infrastructure failures are not blamed on the model.
- **Patch SHA-256 recorded on submission**, ready for Phase 3's approval-matches-diff check.
- **`strict: true` tool schemas still not sent to Anthropic.** The registry's own validation is authoritative; whether strict mode fits these schemas needs a live API check.

## Outstanding issues
- **Never run with a real model.** The agent has only been driven by hand-written replay scripts. The Anthropic adapter has never made a real request (no key was authorised).
- **CI on GitHub** unverified until the branch is pushed.
- **No approval-gated export yet**: the CLI only prints the patch (Phase 3).

## Known limitations and security risks
- **Docker daemon** (see design §9): runs as root, no user-namespace remapping, no AppArmor/SELinux in this environment, shared kernel. Access to the Docker socket is root-equivalent and PatchPilot needs it. On Docker Desktop (macOS/Windows) bind-mount permissions and behaviour differ and have not been tested.
- **`--cpus` and `--cap-drop`/`no-new-privileges`** are applied but their effects are not separately tested. Network isolation, read-only workspace and root filesystem, memory limit, timeout kill, non-root user and absence of host environment variables **are** tested against real Docker.
- **Disk use is not capped** for the workspace or the output directory (only `/tmp` is size-limited).
- **Path TOCTOU**: checks happen before use. Within PatchPilot only `apply_edit` writes the workspace and test containers now mount it read-only, so nothing swaps paths concurrently; Phase 3 adds further hardening.
- **Host-side tools** (ripgrep, git) read the untrusted workspace on the host. They do not execute repository code (git hooks disabled, no global config, `--no-ext-diff --no-textconv`).
- **Test results can be spoofed** by repository code (e.g. a `conftest.py` that rewrites outcomes). Phase 2 only reports what pytest says; trustworthy grading with hidden tests in a fresh copy is Phase 4.
- **JUnit XML** is parsed with the standard library; protection against entity-expansion attacks relies on the bundled expat's built-in limits. The file is size-capped and opened without following symlinks.
- **Prompt injection**: issue text and repository files can steer the model. The system prompt tells the model to treat them as data, but this is not a guarantee; tool restrictions and human review are the real controls.
- **Wheel download platform**: `build_images.sh` downloads for `manylinux2014_x86_64`; all five pinned wheels are pure Python, so this also works on ARM hosts, but has only been tested on x86-64.
- **Cloud session specifics**: in this cloud container Docker must be started with `scripts/ensure_docker.sh --start-daemon`, and image builds cannot use the network through the agent proxy, which is why the build is offline from host-downloaded wheels. Neither is required elsewhere.
- **Cost figures** are estimates from a manually maintained price table; unknown prices are reported as unavailable.
- **Limits are initial defaults**, not tuned values.

## Phase 1 summary (approved)
Project setup (`src/` layout, uv, Ruff, strict mypy), Pydantic/TOML configuration with secrets only from `ANTHROPIC_API_KEY`, `TerminationReason`/`Outcome`, redacting logging, provider-independent LLM types, retry wrapper, deterministic replay provider, Anthropic adapter (unverified against the live API), pricing, CLI (`version`, `config show`, `llm smoke`), CI workflow.

## Next phase
Phase 3, Sandbox and patch workflow (not started; needs explicit approval of Phase 2):
- security test suite for the sandbox, including the effects of `--cap-drop ALL`/`no-new-privileges` and `--cpus`;
- further hardening of path handling (e.g. opening files relative to a directory descriptor with `O_NOFOLLOW` to close the TOCTOU gap);
- container output-size and disk-use controls where practical;
- approval records and **approval-gated patch export**: export only when an approval exists whose diff SHA-256 matches the current patch; never push or open pull requests;
- demonstration and test that the original repository is unchanged after a full run with export.
