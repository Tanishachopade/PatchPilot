# PatchPilot — Project Status

## Current phase
**Phase 3: Sandbox hardening, patch validation and human approval.** Implementation complete; **awaiting review and explicit approval.**
Phase 4 has **not** started.

## Approval status
| Phase | Status |
|---|---|
| 0 Inspection & design | Approved (decisions D1–D8, see `docs/design/phase0-technical-design.md` §8) |
| 1 Foundation | Approved |
| 2 Agent and tools | Approved (pushed; CI green on GitHub at `ee48723`) |
| 3 Sandbox and approval | Submitted for review, not yet approved |
| 4–6 | Not started |

## Implemented functionality (Phase 3)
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

## Files changed in Phase 3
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

## Tests executed (actual results, 2026-12-11, rerun after the file-mode correction)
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

## Implementation decisions and deviations from the Phase 0 design (for review)
- **Approval interface is the CLI for now.** The master prompt puts approval controls in the Streamlit dashboard (Phase 5). Phase 3 implements the gate itself in `review/gate.py` with a CLI front end; the dashboard will call the same functions.
- **Approval records are JSON files, not SQLite.** Run storage in SQLite belongs to Phase 4. The run directory format is versioned (`format_version: 1`) so Phase 4 can import or replace it.
- **Patch policy is stricter than git.** Deletions, renames and mode changes are refused because no PatchPilot tool can make them; seeing one means something other than the tools changed the workspace.
- **Image pinned by ID at preflight** rather than by digest in config: locally built images have no registry digest.
- **Seccomp: fail closed on the daemon's report** rather than shipping a custom profile; a custom profile would be more brittle across Docker versions.

## Outstanding issues
- **Never run with a real model.** The agent has only been driven by hand-written replay scripts; the Anthropic adapter has never made a real request (no key authorised).
- **The Phase 3 CI step has not run on GitHub yet** (it runs on the next push).

## Known limitations and security risks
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

## Next phase
Phase 4, Evaluation framework (not started; needs explicit approval of Phase 3):
- benchmark task schema and dataset validation, with recorded provenance and synthetic tasks clearly marked;
- a small verified initial dataset from permissively licensed Python repositories (D7);
- hidden-test evaluation in a fresh copy (so a patch cannot grade itself), regression checks, metrics, failure taxonomy;
- baseline (single-pass) and agent runners, repeated runs, and SQLite result storage.
Nothing from Phase 3 has to be fixed first.
