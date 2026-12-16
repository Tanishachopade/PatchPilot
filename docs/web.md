# Web agent workspace (Stage 2 backend, Stage 3 browser UI)

PatchPilot runs from a browser with two processes: `patchpilot web` (the Streamlit
UI: Agent Workspace plus the six read-only observability pages) and
`patchpilot worker` (runs the queued jobs). Sections 1–7 describe the backend
(Stage 2, with the Stage 3a additions in 4a–4c); section 8 describes the UI
(Stage 3b–3f) and section 9 how it is tested (Stage 3g).

Stage 3 decisions: D1 access token; D2 no model reasoning or raw tool arguments in
the UI; D3 no browser download, export to a new local file only; D4 the worker is
started separately; D5 retention counted from the last review decision.

Approved decisions: W1 (approve/reject in the browser, only in the new Agent
Workspace section, through the existing fingerprint-checked gate), W2 (patch diff
only on that section's review page), W3 (separate worker process with a file-based
queue; only the worker holds the API key), W4 (public `https://github.com/<owner>/<repo>`
only, shallow clone), W5 (optional progress observer and cancel check in the agent
loop), W6 (test-result summaries in tool-call records), W7 (fixed, named model
profiles on the server).

## 1. Processes and data flow

```
browser ──> patchpilot web: UI process (token required, no API key)
              │  JobStore.submit / request_cancel / status / events   (files only)
              │  web.review: approve / reject / export (job lock, unchanged gate)
              ▼
         jobs directory  (queue/, jobs/<id>/, tmp/, worker.lock — all 0700)
              ▲
              │  claim_next / update / append_event
         patchpilot worker  (the only process with ANTHROPIC_API_KEY / OPENROUTER_API_KEY)
              │ 1 hardened shallow clone  ──> jobs/<id>/snapshot/
              │ 2 Workspace.create(snapshot) (unchanged; a separate working copy)
              │ 3 run_agent(...)  (the same service `patchpilot agent run` uses)
              │      └─ DockerTestRunner (unchanged isolation, plus a job label)
              │ 4 RunStore.save -> jobs/<id>/run/<run_id>/  (patch for review)
              ▼
         review gate (existing): approve / reject by fingerprint, export to a NEW file
```

Nothing in this path applies a patch to any repository, commits, pushes or opens a
pull request. A submitted patch ends up in an ordinary review directory; approval
and export work exactly as with `patchpilot review` (Phase 3), and export still
re-validates the patch, checks it applies to a fresh copy of the snapshot, and
writes a new file only.

## 2. What was added to the agent (W5, W6)

* `agent/service.py` — `run_agent(cfg, provider, task, workspace, test_runner=…,
  price_table=…, observer=None, should_cancel=None)`. `patchpilot agent run` now
  calls it; its output and exit codes are unchanged (the existing CLI tests pass
  unmodified).
* `AgentRunner(observer=…, should_cancel=…)`, both optional. Without them a run is
  identical to before (a test compares full run records with and without them).
  * The observer receives `ProgressEvent`s: `run_started`, `step_started`,
    `tool_finished` (registered tool name or `unknown`, status, fixed error code,
    test summary) and `run_finished` (termination reason). Events never contain the
    model's text, tool arguments, file contents or patches. An observer that raises
    is logged and ignored.
  * The cancel check runs before every LLM call and every tool call. When it
    returns true the runner raises `AgentCancelled`; no result is produced (a
    cancelled run is not one of the recorded termination reasons). A cancel check
    that raises ends the run with that exception instead of being read as "continue".
* `ToolCallRecord.test_summary` (successful `run_tests` calls only): status, exit
  code, counts, up to 50 failing test IDs, whether more failed than are listed, and
  duration. The output tail stays in the model's view only.

## 3. Repository fetching (W4)

`web/github.py`:

* Accepted: `https://github.com/<owner>/<repo>`, optionally ending in `.git` or `/`,
  with GitHub's owner and repository character rules. Refused: any other scheme or
  host (including `www.github.com` and look-alike hosts), user names, passwords or
  tokens in the URL, ports, query strings, fragments, extra path segments, `.`/`..`,
  percent-encoding, whitespace and non-ASCII characters. The check runs before git
  is involved.
* The clone is anonymous: git gets an allowlisted environment (PATH, a private
  temporary HOME, proxy and CA settings). `GH_TOKEN`, `GITHUB_TOKEN`, cloud
  credentials, `ANTHROPIC_API_KEY` and `OPENROUTER_API_KEY` are never passed to git.
* git runs with no system or global config, no credential helper, no prompts,
  `GIT_ALLOW_PROTOCOL=https` and `protocol.allow=never` except https, no HTTP
  redirects, an empty template directory and `core.hooksPath=/dev/null` (no hooks),
  no fsmonitor, no submodules, no tags, LFS downloads skipped, and
  `transfer.fsckObjects`. It is shallow (`--depth 1 --single-branch`).
* Limits (`[web.clone]`): wall-clock timeout, and a size watcher that kills git when
  the checkout grows past `max_bytes`. Afterwards the file count, total size and file
  types (regular files, directories and symlinks only) are checked again. A refused
  clone is deleted.
* Symlinks stay symlinks and are never followed. The existing workspace and tool
  path checks handle them exactly as for local repositories.

## 4. Job queue (`web/jobs.py`)

| Situation | Handling |
|---|---|
| Two workers | A single-worker lock (`flock` on `worker.lock`), released by the kernel if the worker dies. A second `patchpilot worker` exits with code 2. |
| A job claimed twice | Claiming unlinks the job's queue token; only one unlink can succeed (tested with 4 processes and 40 jobs). |
| Duplicate submissions | Same repository (case-insensitive), issue text and profile while an earlier job is queued or running: the earlier job id is returned. Check and creation happen under one lock (tested with 4 concurrent processes). |
| Too many jobs | `max_active_jobs` queued or running; further submissions are refused. |
| Cancel | A queued job is removed from the queue at once. A running job gets a `cancel` flag and stops at its next step or tool call. A test run already in progress finishes first (bounded by `sandbox.test_timeout_s`). Ctrl-C or SIGTERM to the worker cancels the job in progress and exits. |
| Worker crash | On start, the worker (holding the lock) marks every job left `preparing`/`running` as `failed` (`worker_lost`), deletes leftover working copies in `tmp/` and force-removes every container labelled `patchpilot.web-job`. While running, jobs with a dead worker PID, a heartbeat older than `stale_after_s`, or a claim by a different worker instance (PID reuse; see 4a) are failed the same way. |
| Containers | Every sandbox container of a web job carries `patchpilot.web-job=<job id>` (in addition to `patchpilot=test-run`). After each job, containers with that job's label are removed. Containers of CLI or evaluation runs are never touched. |
| Storage | See 4c. A submission is refused (`StorageLimitError`) and a job is failed (`storage_limit`) when free disk space is below `min_free_bytes` or all jobs exceed `max_total_bytes`. Approved patches that have not been exported are never deleted automatically. Events are capped at 2000 per job. |
| Tampered records | Record files are opened with `O_NOFOLLOW`, size-capped and schema-validated; job ids are 32 hex characters, so no path can be built from user input. |

Job states: `queued` → `preparing` (clone) → `running` → `finished` (the agent ended
for any recorded termination reason; `run_id` set if a patch was submitted),
`failed` (with a fixed `error_code`: `clone_failed`, `setup_failed`, `worker_lost`,
`storage_limit`, `internal_error`) or `cancelled`. A finished job never changes
state again. Status messages are written by PatchPilot; internal errors show a
generic message and the details go to the worker log only.

## 4a. Worker liveness (`web/liveness.py`)

A PID alone is never trusted. The worker writes `worker.json` (0600, replaced
atomically) when it starts and every `heartbeat_s` from its own thread, idle or
busy, and removes it when it stops cleanly. It records a random `instance_id`, the
`pid`, the process start time (field 22 of `/proc/<pid>/stat`, counted after the
last `)` because the command name may contain one), the kernel `boot_id`, and the
job in progress. `worker_liveness()` (read only, for the UI) reports:

| State | When |
|---|---|
| `running` | The heartbeat is fresh and the PID still belongs to the same process (same start time, same boot). |
| `stale` | The process exists but has not written a heartbeat for `stale_after_s` (hung or suspended). |
| `stopped` | No record (never started, or stopped cleanly); the PID is gone; the PID now belongs to another process (different start time); the record is from before a reboot. |
| `unknown` | The record cannot be read, is too large, is a symlink or is invalid. |

Every job also records the `worker_instance` that claimed it. The running worker
fails any `preparing`/`running` job claimed by a different instance, even when that
job's PID is alive and its heartbeat fresh (e.g. a restarted container where the new
worker got the old PID). Where `/proc` is unavailable (not Linux) the start-time and
boot checks cannot be made and the heartbeat age decides. The `flock` on
`worker.lock` stays the guarantee that only one worker runs; `worker.json` only
reports.

## 4b. Review service (`web/review.py`)

What the Agent Workspace review page uses (section 8). Every function takes the
job's lock (so the job cannot be pruned meanwhile) and re-reads the job under it.

* `load_review(store, job_id)`: the patch, its fingerprint computed from exactly the
  bytes returned, the files it touches, the gate's review state, and the structured
  test summaries (status, counts, failing test ids). It never contains the model's
  reasoning text or tool-call arguments (decision D2; a test checks both).
* `approve_job`, `reject_job`: call `review.gate.approve` / `reject` unchanged, so the
  exact fingerprint is required, a changed patch cannot be approved, and a rejection
  needs a reason.
* `export_job(store, job_id, exports_dir)`: calls `review.gate.export_patch`
  unchanged (latest decision must approve the current fingerprint, the patch is
  re-validated and must still apply to the snapshot). The file goes to `exports_dir`
  (created 0700; must not be a symlink, and must not be inside `jobs_dir` or contain
  it) under a name PatchPilot chooses:
  `patchpilot-<owner>-<repo>-<job12>-<sha12>.patch`, then `-2`, `-3`, ... if taken.
  The browser never sends a path (decision D3: no download button). An existing file
  or symlink is never overwritten. Nothing is applied, committed or pushed.

## 4c. Retention and storage limits

* A finished job's age is counted from its **last activity**: the later of its last
  status update and its last review decision (decision D5).
* Pruning (worker only) deletes finished jobs inactive for `retention_days`, then the
  least recently active ones while all jobs exceed `max_total_bytes`.
* **Never deleted automatically:** active jobs; a job whose lock is held (a review
  action is in progress: pruning does not wait, it skips the job and checks it again
  next time; tested with a second process); a job whose patch is **approved and not
  exported since that approval**, even above the size limit; a job whose review
  records cannot be read or whose patch no longer matches the submitted one
  (PatchPilot cannot tell what it is, so it keeps it). Rejected, pending and stale
  patches, and exported ones, follow normal retention.
* **Submissions at the limit:** `JobStore.submit` refuses a new job with
  `StorageLimitError` when storage exceeds `max_total_bytes` or free disk space is
  below `min_free_bytes`. The message says that approved, unexported patches are
  always kept and must be exported or rejected to free space. The worker's own check
  before each job is unchanged.
* Both processes open the store with `web.config.open_job_store(settings)`, which
  applies these limits.

## 5. Model profiles (W7)

`configs/web.toml` lists the profiles; each points to an ordinary PatchPilot config:

* `replay-demo` — the scripted `agent_demo` run, no API calls (it only fits the
  sample repository; on anything else its expect checks stop it with `model_error`).
* `claude-opus` — Anthropic, paid, `agent.max_cost_usd = 2.0`.
* `openrouter-free` — `z-ai/glm-5.3:free` through OpenRouter: real calls, no charge,
  rate-limited (`configs/web/openrouter-free.toml`; see `docs/providers.md` for how
  it was chosen and how to change it).

A submission must name a configured profile; there is no free-text model field. A
profile with `provider = "anthropic"` or `"openrouter"` and no `agent.max_cost_usd`
is refused when the worker starts, and so is a profile named `…-free` whose model
is not an OpenRouter `:free` model. The cost limit fails closed: a call whose cost cannot be computed
stops the run.

## 6. Running it

Two terminals, both in the repository (the UI needs `uv sync --extra dashboard`):

```bash
uv run patchpilot web                           # configs/web.toml; prints a sign-in link
uv run patchpilot worker                        # configs/web.toml; Ctrl-C to stop
```

Options: `patchpilot web --port` (default `ui_port`, 8502), `--db`, `--runs-dir`,
`--jaeger-url` and `--service` for the observability pages (as for
`patchpilot dashboard`). `patchpilot worker --until-idle` processes the queue and
exits; `--config configs/telemetry-otlp.toml` adds tracing. For `claude-opus`,
`ANTHROPIC_API_KEY`, and for `openrouter-free`, `OPENROUTER_API_KEY` must be in the
**worker's** environment only; the UI never needs them (and refuses to start with
one). Check the OpenRouter key and model first with
`uv run patchpilot llm check --config configs/web/openrouter-free.toml`. When a model
call fails (missing or rejected key, unavailable model, rate limit), the run
finishes without a patch and its **Message** says why.

Open the printed link (`http://127.0.0.1:8502/?token=...`) in a browser on the same
machine. Then:

1. **New run**: paste `https://github.com/<owner>/<repo>`, describe the issue,
   choose a profile, **Start run**. The `replay-demo` profile makes no API calls but
   only fits the sample repository; on other repositories it stops with
   `model_error`.
2. **Run details** opens and refreshes itself while the run is queued or running
   (state, current step, tool events, test results). **Cancel run** removes a queued
   run or stops a running one at its next step. When the run ends, refreshing stops.
3. If a patch was submitted, **Patch review** shows the diff, the files, the test
   runs and the fingerprint. Approve (your name, the confirmation box) or reject
   (with a reason).
4. **Export approved patch to a new file** writes it to `exports_dir`
   (`~/PatchPilot-exports` by default); the page shows the path. Apply it yourself
   after reading it, e.g. `git apply --check` then `git apply` in your clone.
5. **Runs** lists every run; **Run again** queues a finished, failed or cancelled run
   once more (an identical run that is still queued or running is shown instead).

The jobs directory defaults to `~/.local/state/patchpilot/web`. On WSL keep it on
the Linux filesystem, not below `/mnt/<drive>`: working copies are created there and
bind-mounted into Docker.

## 7. Security properties and limitations

* **API key:** only the worker's environment has it. It reaches the provider only;
  git, the sandbox containers and the job records never receive it (a test writes a
  sentinel key into the worker's environment and searches every job file for it).
  The UI process never has it (section 8).
* **Untrusted repositories:** a cloned repository is untrusted input exactly like a
  local one: its tests run only inside the existing Docker sandbox, unchanged. The
  sandbox's residual risks (shared kernel, Docker daemon privileges) apply in full;
  see `docs/security.md`.
* **Network:** the worker makes outbound HTTPS requests to github.com (clone) and,
  for paid profiles, to the Anthropic API. Test containers still have no network.
* **Not protected against:** another process running as the same OS user (it can
  read and write the jobs directory); a very large repository that fits under the
  size limit but exhausts memory during tests (bounded by the container's memory
  limit); cancellation in the middle of a test run (it waits for that test run).
* **Approved patches can fill the disk:** because they are never deleted
  automatically, a reviewer who approves patches and never exports them eventually
  blocks new submissions (with a clear error) until they export or reject them.
* **Liveness is advisory:** `worker.json` can be forged by any process running as
  the same user (as can every file in the jobs directory); it decides only what the
  UI displays, never whether a job runs. The UI and worker must share a PID namespace
  for the PID checks to mean anything (a UI in another container sees `stopped`).
* **Web UI:** see section 8 for its guarantees and limits.

## 8. Browser UI (`patchpilot web`; Stage 3b–3f)

Code: `web/launch.py` (command and environment), `web/auth.py` (token), `web/app.py`
(entry script: environment check, sign-in, navigation), `web/ui.py` (pages),
`web/ui_pages/*.py` (one small script per page), `web/views.py` (table rows), and
`dashboard/app.py` (`render_page`, the six pages, unchanged).

| Area | What it does |
|---|---|
| Server | `streamlit run` with `server.address=127.0.0.1`, `server.allowedHosts=[localhost, 127.0.0.1]` (Host check against DNS rebinding), CORS and XSRF protection on, headless, no file watcher, `client.showErrorDetails=none`, no usage statistics, `maxUploadSize=1` (there are no uploads). |
| Access token (D1) | `secrets.token_urlsafe(32)`, new for every start, printed once in the terminal as a sign-in link. The UI process receives only its SHA-256 (`PATCHPILOT_WEB_TOKEN_SHA256`, in its environment; never on the command line, which `ps` shows to every user). Hashes are compared in constant time. A session without the token sees only the sign-in form (no page, job or patch); the token is removed from the address bar after sign-in; ten failed attempts lock the session. |
| UI environment | Allow-list: `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LANGUAGE`, `LC_*`, `TZ`, `TMPDIR`, `TERM`, `VIRTUAL_ENV`, `SYSTEMROOT`, plus the token hash. On start the UI refuses to show anything if a non-empty variable whose name looks like a credential (`API_KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL`) is present, and names it (names only, never values). Streamlit itself sets `MAPBOX_API_KEY` to an empty string; empty variables are ignored. |
| Processes (D4) | The UI only submits, cancels, reads, and records review decisions and exports. It never clones, runs an agent or starts a container; the separately started worker does. The sidebar shows the worker's liveness (section 4a). |
| New run | Form: URL (≤200 characters, the strict GitHub pattern), issue (≤50,000 characters, not empty), profile (a fixed list from `configs/web.toml`). Refusals are shown with their reason: bad URL, empty issue, unknown profile, full queue, storage limit. A duplicate of a queued or running run opens that run instead of starting another. |
| Runs and progress | A table of all runs; run details show the request, state, steps, commit, termination, error code and message, the structured progress events and test summaries. While a run is active the progress part refreshes every `max(1 s, poll_s)` (`st.fragment(run_every=...)`); when it ends, the page reloads once and refreshing stops. A run that no running worker serves (worker stopped, hung, or a different worker instance) is flagged with the command to start the worker. **Cancel run** and **Run again** call `request_cancel` and `submit`. |
| Review (W1, W2) | Only in Run details. Diff (`st.code`, plain text), fingerprint, files, test summaries and the latest decision. **Approve** needs a name and the confirmation box; the button carries the fingerprint of the patch on screen, so if the file changed before the click the gate refuses. **Reject** needs a reason. Both go through `web.review` (job lock, unchanged gate). |
| Export (D3) | **Export approved patch to a new file** calls `export_job`: a server-chosen name in `exports_dir`, never a browser path, never an overwrite (section 4b). There is no download button. Nothing is applied, committed or pushed. |
| No reasoning or arguments (D2) | Pages show only `web.views` rows (structured fields), the patch, and PatchPilot's own messages. Tests check that the model's rationale texts and tool arguments of a real run never appear. |
| Safe rendering | Fixed PatchPilot strings may use Markdown; anything else (patch, test names, URLs, issue, error details) is shown with `st.code`, `st.text` or in tables only. |
| Observability | The six dashboard pages, rendered by the same `render_page` as `patchpilot dashboard`, under "Observability (read-only)". `patchpilot dashboard` still works on its own. |

Limitations of the UI:
* **Same-user processes** can read the UI's environment (the token hash) and the
  jobs directory; the token protects against other local web pages and programs,
  not against code running as you. Single user, one machine.
* The token is in the sign-in link, so it can end up in the terminal scroll-back
  and, until the page loads, in browser history (it is removed from the address bar
  on sign-in). Restarting `patchpilot web` invalidates it.
* Streamlit's table toolbar offers a CSV download of the table shown (run metadata,
  events and test summaries; never the patch).
* The patch code block has a copy-to-clipboard button (Streamlit's default).
* Progress refreshes by polling (every second at most); events have no timestamps.

## 9. How the web UI is tested (Stage 3g)

| Test file | What it covers |
|---|---|
| `tests/unit/test_web_app.py` (AppTest, headless) | No launcher → nothing shown; credentials in the environment → refusal naming them, never their values; sign-in by link, by pasted token, wrong tokens, lockout; new-run submission, duplicates, invalid URLs and issues, full queue, storage limit; runs list; unknown and invalid run links; cancel queued and running runs; refresh only while active; failed runs; run again; review with diff, files, tests, fingerprint and no download button; no rationale or tool arguments; approval needs confirmation and a name; approve → export (twice, no overwrite, origin unchanged); reject with reason; a patch changed after display is refused; no-patch runs; all six observability pages render without buttons. |
| `tests/unit/test_web_launch.py` | Token randomness and checks, server options, environment allow-list, the `patchpilot web` command (link printed, only the hash passed, token not in argv or env), bad settings, missing Streamlit. |
| `tests/unit/test_web_views.py` | Table rows (structured fields only) and stalled-run detection. |
| `tests/integration/test_web_browser.py` (opt-in: `PATCHPILOT_BROWSER_TESTS=1`) | Real `patchpilot web` and a real worker process (Docker sandbox; the clone reads a local origin because the demo script only fits the sample repository), driven in headless Chromium by `tests/browser/web_flow.cjs` (Node Playwright): strangers see only the sign-in form; sign in; invalid URL refused; submit; live progress observed without reload; review; approve; export; runs and observability pages. Then: the exported file equals the patch, decisions are recorded, the original repository is unchanged, the UI process's environment has neither the API key nor the GitHub token of its parent, and a clean worker stop leaves no liveness record or container. |
