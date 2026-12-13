# Evaluation methodology (Phase 4)

This document explains how PatchPilot is evaluated: what is compared, how a
patch is judged, what is measured, and what the numbers do and do not mean.

**No measured results exist yet.** Every evaluation run so far used the
*replay* provider: hand-written, scripted "model" responses. Those runs prove
the pipeline works (grading, metrics, storage, failure classification); they
say nothing about how well any model resolves issues. Real-model results will
be reported in `docs/results.md` (Phase 6) only after they are actually run.

## 1. What is compared

| | Single-pass baseline | PatchPilot agent |
|---|---|---|
| LLM calls | exactly one | up to the configured step limit |
| Tools | none | the six approved tools |
| Repository context | chosen by PatchPilot: the file tree, then whole files ranked by how many identifiers from the issue they contain, up to `baseline_context_chars` (default 60,000) | whatever the agent reads with `list_files`, `read_file`, `search_code` |
| Test feedback | none | `run_tests` on the visible tests (limited by `max_test_runs`) |
| Output | JSON edits in the `apply_edit` format | `apply_edit` calls, then `submit_patch` |
| Hidden tests | never | never |

**Fairness.** Both systems:
- get the same issue text (`issue.md`) and the same repository snapshot (`repo/`);
- produce a patch through the same `apply_edit` and `submit_patch` code, so the
  same path checks, edit rules and patch policy apply;
- are graded by the same grader with the same hidden tests;
- use the same model settings from the PatchPilot config (model, max output tokens, effort).

**Documented differences.** The baseline's context is retrieved by a fixed
heuristic, so it may miss a relevant file the agent would have found by
searching, or include files the agent would not have read. Long files (more than
30,000 characters) and binary files are listed in the tree but not included.
This is the point of the comparison: the baseline is "the model with a
reasonable one-shot context", the agent is "the model with tools and feedback".

## 2. Architecture and data flow

```
evaluation_data/tasks/<id>/            configs/eval/<experiment>.toml
  task.toml  issue.md  repo/                     │
  hidden_tests/  reference.patch                 ▼
          │                             EvaluationRunner (experiment.py)
          ▼                               for repeat, task, variant, system:
     load_task (task.py) ───────────────▶  1. store.start_run  (row = 'running')
     validates schema and files           2. Workspace.create(repo/)  ← no hidden tests
                                          3. baseline or agent runs on that copy
                                          4. copy deleted; patch kept
                                          5. grade (grader.py) on a NEW copy:
                                             validate → protected paths → git apply
                                             → restore listed test files
                                             → write hidden tests → Docker pytest
                                          6. check repo/ is byte-for-byte unchanged
                                          7. metrics + failure classification
                                          8. store.finish_run  (one transaction)
                                                 │
                                                 ▼
                                     results/evaluations.sqlite3 (append-only)
                                                 │
                                       patchpilot eval report
```

Modules (all in `src/patchpilot/evaluation/`):

| Module | Responsibility |
|---|---|
| `task.py` | Task schema (Pydantic), provenance, loading and static validation |
| `baseline.py` | Single-pass baseline: context retrieval, prompt, answer parsing |
| `grader.py` | Hidden-test grading and `verify_task` |
| `failures.py` | Failure taxonomy and the automatic classifier |
| `metrics.py` | Per-run metrics and aggregation (counts, rates, mean, SD) |
| `store.py` | SQLite result storage (stdlib `sqlite3`) |
| `experiment.py` | Experiment config, ablation variants, the evaluation runner |

The CLI is `src/patchpilot/eval_cli.py` (`patchpilot eval ...`).

## 3. Dataset format and how to add a task

```
evaluation_data/tasks/<task-id>/
  task.toml          metadata (schema below)
  issue.md           the issue text both systems receive
  repo/              the snapshot the systems work on (visible)
  hidden_tests/      evaluator-only test files, laid out relative to the repo root
  reference.patch    a known-good fix (optional, but needed for verification)
```

`task.toml`:

```toml
schema_version = 1
id = "syn-example-006"            # must equal the directory name
title = "..."
split = "dev"                     # "dev" (for development) or "heldout" (final runs only)
license = "..."                   # the license of this task's content (see below)

[provenance]                      # one of two kinds:
kind = "synthetic"                # written for PatchPilot; NOT a real issue
author = "..."
created = 2026-12-11
method = "how the bug was made"

# or, for a real historical issue (every field is required and must be checkable):
# kind = "historical"
# repository_url = "https://..."
# upstream_commit = "<40-hex commit before the fix>"
# issue_url = "https://..."
# fix_commit_url = "https://..."
# license_spdx = "MIT"
# license_url = "https://..."
# verified_by = "..."
# verified_on = 2026-12-11

[tests]
public = ["tests/test_example.py"]          # visible test files (documentation)
fail_to_pass = ["tests/test_hidden.py::test_bug"]   # fail before the fix, pass after
pass_to_pass = ["tests/test_example.py::test_ok"]   # pass before and after (regressions)

[expected]
behavior = "what correct code does"
```

**Licensing.** PatchPilot is released under the MIT License (`LICENSE` at the
repository root, Copyright (c) 2026 PatchPilot contributors).
- A **synthetic** task is original content written for this repository, so it is
  MIT-licensed like the rest of the repository. Its `license` field says so
  (`"MIT. Original synthetic content ..."`), and all current tasks use that text.
- A **historical** task's `repo/` snapshot (and any upstream test or fix code)
  stays under its **upstream** license, not MIT. Its `license` field and its
  `license_spdx`/`license_url` provenance fields must name that upstream license.
  Use only projects whose license is MIT-compatible and allows redistributing
  the snapshot, and keep the upstream copyright and license notice with it.

`load_task` rejects, with every problem listed at once:
- unknown or missing fields, a bad ID, an ID that differs from the directory;
- an empty, missing or over-long `issue.md`;
- a missing `repo/`, or `hidden_tests/` that is missing, empty, or contains
  symlinks, special files, unsafe paths, `.git` or files over 512 KB;
- a hidden test file that also exists in `repo/` (it would be visible);
- a test whose file is neither hidden nor in `repo/`;
- no `fail_to_pass` test coming from a hidden file;
- a `reference.patch` that fails the Phase 3 patch policy.

**Adding a task:**
1. Create the directory and files above. For a real issue, fill in every
   historical provenance field from the upstream project, check that its license
   allows redistribution and is compatible with MIT, and set `license` to the
   upstream license (not MIT). For a synthetic task, use the MIT text the existing
   tasks use. Never invent a URL, commit, license or issue.
2. Run the static check:
   ```bash
   uv run patchpilot eval validate
   ```
3. Run the real check, which needs Docker. It confirms every `fail_to_pass`
   test really fails on the snapshot, every `pass_to_pass` test passes, and the
   reference patch makes all of them pass:
   ```bash
   uv run patchpilot eval validate --verify
   ```

## 4. How hidden tests are protected (trust boundaries)

**Separation from the systems under test**
- Hidden tests live in `hidden_tests/`, outside `repo/`. The systems only ever
  see a copy of `repo/`; `load_task` refuses a task whose hidden file also exists
  in `repo/`.
- The baseline's context is built from that copy only.
- Hidden tests are written only into a *fresh* copy made after the system has
  finished, and that copy is deleted after grading.
- Grading output (per-test outcomes, output tail) is stored for analysis but is
  never sent to the system under test: the run is over before grading starts.
- Tests check this directly: no request to the model contains a hidden file
  name or hidden test code, and the agent's own test runs never see a hidden
  file (`tests/unit/test_eval_experiment.py`).

**The patch is untrusted**
- It must pass the Phase 3 patch policy (no deletions, renames, mode changes,
  symlinks, binaries, unsafe paths).
- It must not touch `conftest.py`, `pytest.ini`, `tox.ini`, `setup.cfg`,
  `pyproject.toml`, `sitecustomize.py` or `usercustomize.py`: these change how
  pytest or Python start, so a patch touching them is not graded.
- It must apply cleanly with `git apply`.
- Every test file named in the task is restored to its snapshot content, and
  hidden files are written last, so a patch cannot edit or pre-plant the tests
  that grade it.

**Test results are not taken from the repository's word**
- The tests run in the Phase 3 hardened Docker sandbox (no network, resource
  limits, read-only workspace, non-root, no host environment).
- The grader asks pytest for exactly the listed node IDs, with
  `--continue-on-collection-errors` (an allow-listed option), and reads the
  per-test outcomes from the JUnit report. Each listed test must be reported as
  passed; a test missing from the report counts as not passed. If a test is
  reported twice, the worse outcome is kept.
- A test-run timeout is never "resolved".

**Residual risks (not solved)**
- The patched code runs in the same Python process as pytest. A deliberately
  malicious patch could import-time patch pytest or write a fake JUnit report.
  Restoring test files and protecting configuration files raises the bar but
  does not make this impossible. The strongest practical separation available
  without a second sandbox design is the one above; every patch still needs
  human approval before export.
- The Docker limits documented in `docs/security.md` (root daemon, shared
  kernel) apply to grading too.
- The evaluator and the systems run in the same host process; separation is by
  file locations and by what is passed to each component, not by OS isolation.

## 5. Running evaluations

Prerequisites: Docker running and the sandbox image built (`scripts/ensure_docker.sh`,
`scripts/build_images.sh`).

Replay (scripted, no API key, real Docker grading), on the three dev tasks,
both systems, two repeats:
```bash
uv run patchpilot eval run configs/eval/replay-smoke.toml
```
```bash
uv run patchpilot eval report
```
```bash
uv run patchpilot eval report --json
```
```bash
uv run patchpilot eval list
```

Results go to `results/evaluations.sqlite3` (git-ignored) unless `--db PATH` is
given. Every `eval run` creates a new experiment; nothing is overwritten.

Real model (needs `ANTHROPIC_API_KEY`, makes paid calls; **not run yet**):
```bash
uv run patchpilot eval run configs/eval/anthropic-dev.toml
```

Add a human failure label to a run (the run ID is in `eval report --json`):
```bash
uv run patchpilot eval label <RUN_ID> --category incorrect_problem_understanding --evidence "..."
```

**Held-out tasks** are refused unless the experiment sets
`allow_heldout = true`. Use them only for final measurements, never while
changing prompts or settings, so that the held-out numbers are not tuned.

**Reproducibility.** Every experiment stores: the full experiment config and
the resolved PatchPilot config (JSON) with a SHA-256; a SHA-256 over every
selected task's files; the task IDs; the PatchPilot version and git commit
(with `+dirty` if the checkout has uncommitted changes). Every run stores its
own resolved configuration (provider, model, tools, limits or baseline context
size), timestamps, the patch and its SHA-256, the grade, and the full
trajectory. The run order is deterministic. Replay runs are fully
deterministic; real-model runs are not (sampling and provider-side changes), which
is why repeats exist.

## 6. Metrics

Per run (`metrics.py`, stored as columns of `runs`):

| Metric | Definition |
|---|---|
| resolved | grading ran the tests, there was no timeout, and every `fail_to_pass` and `pass_to_pass` test was reported as passed |
| hidden tests passed / total | listed tests reported as passed; `passed` is unavailable when the tests did not run |
| regression | some `pass_to_pass` test did not pass; unavailable when the tests did not run |
| patch submitted / patch valid | a patch was produced / it passed the patch policy (unavailable without a patch) |
| steps | LLM calls (the baseline always makes 1, or 0 if the call failed) |
| tool calls, valid, invalid | agent only; **not applicable** to the baseline (stored as NULL) |
| test runs | agent `run_tests` calls; not applicable to the baseline |
| input / output / total tokens | as reported by the provider; **unavailable** unless every LLM call in the run reported usage (a partial sum would undercount) |
| cost (USD) | estimated from the price table; unavailable if any call's cost is unknown |
| system wall time | time the system ran (seconds) |
| grading wall time | time grading took, when tests ran |
| mean LLM latency | mean measured wall time of the run's LLM calls, retries included |
| termination reason, primary failure | see §8 |

Aggregates (`patchpilot eval report`), per (variant, system):
- run counts: total, completed, **errored** (infrastructure problems) and
  **incomplete** (interrupted). Errored and incomplete runs are counted but never
  scored, so they cannot silently lower or raise a rate.
- rates as `numerator/denominator (percent)`: resolved; hidden tests passed;
  regression (over runs whose tests ran); patch validity (over submitted
  patches); tool-call validity (agent only).
- the resolution rate of each repeat, then the mean and sample standard
  deviation across repeats (the SD needs at least two repeats);
- for each numeric metric: mean, sample SD and **n = number of runs where it was
  available**. A metric with no available values is printed as
  `unavailable (0 of N runs)`, never as 0.
- counts of termination reasons, primary failures and all observations;
  resolution per task.

## 7. Ablations

An experiment lists *variants*. Each variant changes **at most one** factor
relative to the base configuration; the config is rejected otherwise.

| Factor | Variant field | Effect |
|---|---|---|
| Search on/off | `disabled_tools = ["search_code"]` | the tool is not offered; calls to it are invalid. Only `list_files`, `read_file`, `search_code` can be disabled |
| Test-feedback retries | `max_test_runs = 0 / 1 / 3` | `0` removes `run_tests` entirely; otherwise the agent's test-run limit |
| Model strength | `model = "..."` | only the model name changes (applies to both systems) |
| Prompt | `prompt_file = "path"` | replaces the agent's system prompt; the run records `file:<sha256 prefix>` as the prompt version |

Tool, test-feedback and prompt variants apply only to the agent (the baseline
has no tools or agent prompt); the base and model variants run both systems.
`configs/eval/ablation-replay.toml` runs the search and test-feedback variants
with a replay script. With a scripted "model" that demonstrates only that each
factor is applied (for example, the no-search run records one invalid tool call
and no `search_code` in its tool list); **it is not an ablation result**.

## 8. Failure taxonomy

Every unresolved run gets one or more observations. The **primary** category is
the first observed one in this order (earlier = more fundamental):

| # | Category | Assigned automatically when |
|---|---|---|
| 1 | `environment_failure` | a tool reported an environment error (e.g. Docker unavailable) or grading could not run tests. The run is stored with status `error`, not as a system failure |
| 2 | `model_provider_failure` | the run ended with `model_error` (provider error or refusal) |
| 3 | `timeout_or_resource_exhaustion` | the run hit a step, time, retry or token limit, or the hidden tests timed out |
| 4 | `invalid_model_output` | the baseline's answer was not valid JSON edits |
| 5 | `tool_call_failure` | the agent ended with `invalid_output` or `tool_error`, or made invalid tool calls (secondary) |
| 6 | `patch_validation_failure` | the patch failed the policy, touched protected files or did not apply, or the baseline's edits could not be applied |
| 7 | `no_patch_produced` | no patch was submitted |
| 8 | `test_execution_failure` | the hidden test run errored, collected nothing, or reported none of the listed tests |
| 9 | `regression` | a `pass_to_pass` test no longer passes |
| 10 | `relevant_code_not_found` | `fail_to_pass` tests still fail and the patch changed none of the files the reference fix changes |
| 11 | `incorrect_code_change` | `fail_to_pass` tests still fail and the patch changed at least one reference-fix file (or there is no reference fix) |
| 12 | `incorrect_problem_understanding` | **never automatic**: needs human judgement, added with `eval label` |
| 13 | `other_unknown` | no rule matched (a signal to inspect the run) |

The rules use only mechanical evidence (termination reason, recorded tool
errors, grading stage, per-test outcomes, files touched), so the same run is
always classified the same way. They are heuristics: for example, "relevant
code not found" assumes the reference fix's files are the only right place to
fix the bug, which is not always true. Human labels are stored alongside the
automatic ones with `source = human`; neither replaces the other.

## 9. Interpreting results without overstating them

- **Replay results measure nothing about models.** The report prints a NOTE
  when every run used the replay provider.
- **Small samples.** With 3 dev tasks, one task changes the resolution rate by
  33 percentage points. Report counts (`4/6`) next to percentages, and treat
  differences between systems as anecdotes until the dataset is larger.
- **Synthetic tasks.** All current tasks are small synthetic bugs written for
  this project. Results on them do not generalise to real repositories.
- **Repeats measure run-to-run variation, not uncertainty about the task
  population.** The SD across repeats says how stable a configuration is on
  these tasks; it is not a confidence interval for "all issues".
- **One factor at a time.** Attribute a difference only to the factor the
  variant changed, and only if it is larger than the variation across repeats.
- **Held-out discipline.** Numbers from held-out tasks are only meaningful if
  nothing was tuned after looking at them.

## 10. Limitations

- The dataset has 5 synthetic tasks (3 dev, 2 held-out); the schema supports
  30–40 and historical tasks, but none have been sourced and verified yet.
- No real-model evaluation has been run; the Anthropic adapter is still
  unverified against the live API.
- Grading shares a process with untrusted patched code (§4).
- `relevant_code_not_found` vs `incorrect_code_change` depends on the reference
  fix being the canonical location.
- Grading uses only the listed tests; behaviour not covered by them is not judged
  (the `expected.behavior` text is for humans).
- Runs are sequential; a large experiment with a real model will be slow.
