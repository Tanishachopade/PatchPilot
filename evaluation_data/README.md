# PatchPilot benchmark data

Format, validation and how to add tasks: see [`docs/evaluation.md`](../docs/evaluation.md) §3.

## Current tasks: all synthetic

Every task here was **written for PatchPilot**. None is a real issue from any
project, and none claims to be. Each was made by writing a small Python module,
injecting a documented bug (the `method` field in `task.toml`), writing an issue
text, visible tests, hidden tests and a reference fix. All five were checked with
`patchpilot eval validate --verify`: the hidden `fail_to_pass` tests fail on the
snapshot, the `pass_to_pass` tests pass, and the reference fix makes all of them pass.

| Task | Split | Injected bug |
|---|---|---|
| `syn-textkit-slugify-001` | dev | slug regex replaces single characters instead of runs, separators not stripped |
| `syn-intervals-merge-003` | dev | `<` instead of `<=`: touching intervals are not merged |
| `syn-settings-parse-bool-004` | dev | input not normalised (case, whitespace) before lookup |
| `syn-textkit-truncate-002` | heldout | the ellipsis is added after `width` characters, exceeding the width |
| `syn-stats-median-005` | heldout | wrong median for even-length input |

**License:** original content written for this repository, licensed under the
MIT License (Copyright (c) 2026 PatchPilot contributors; see [`LICENSE`](../LICENSE)).
Every task's `license` field states this.

**Held-out tasks** (`split = "heldout"`) are for final measurements only; the
evaluation runner refuses them unless an experiment sets `allow_heldout = true`.

## Historical tasks

None yet. A historical task must record its repository URL, the exact commit
before the fix, the issue URL, the fix commit URL, the license (SPDX ID and URL),
who verified it and when (`HistoricalProvenance` in
`src/patchpilot/evaluation/task.py`). Only permissively licensed projects whose
license allows redistributing the snapshot (and is compatible with MIT) should
be used; such a snapshot keeps its upstream license, which its `license` field
must name, rather than MIT.
