# PatchPilot security model

This document describes what PatchPilot's sandbox and approval gate actually enforce, how each control is tested, and what they do **not** protect against. It reflects the code as of Phase 4 (Phase 4 added evaluation, not new sandbox controls; its trust boundaries are in `docs/evaluation.md` §4). Nothing here claims the sandbox is perfectly secure.

## 1. Threat model

**Trusted:** the person running PatchPilot, the PatchPilot code, the host operating system and kernel, the Docker daemon, git, ripgrep, and the pinned sandbox image.

**Untrusted:**
1. **The model's output.** Tool calls, arguments, file contents it writes, and the patch it submits. A model can be wrong, confused, or steered by prompt injection.
2. **The repository under test.** Its files, its `.gitattributes`, its file types (symlinks, FIFOs), and above all its **code**, which runs inside the test container (test files, `conftest.py`, imported modules).
3. **The issue text.** It reaches the model and can contain instructions.
4. **Files in a saved run directory** (`patch.diff`, `manifest.json`, `decisions.jsonl`) once they are on disk, since anything on disk can be edited.

**Assets to protect:** the original repository (never modified), the host filesystem outside the working copy, host credentials and environment variables (including `ANTHROPIC_API_KEY` and `OPENROUTER_API_KEY`), the network, and the integrity of what a human approves.

**Goals:**
- the model can act only through the six tools, never a shell;
- repository code runs only inside a restricted container;
- nothing escapes the working copy through paths, symlinks or special files;
- a patch is exported only after a human approves **that exact patch**.

## 2. Controls

### 2.1 No arbitrary commands
- The model can call only `list_files`, `read_file`, `search_code`, `run_tests`, `apply_edit` and `submit_patch`. The registry refuses any other name, and every argument is validated against a strict Pydantic schema (`extra="forbid"`).
- `run_tests` accepts only pytest node IDs matching a strict pattern (no leading `-`, no shell characters) whose file part exists inside the workspace.
- Host processes (`git`, `rg`, `docker`) are started with an argument list, never a shell, and with a minimal allow-listed environment.

### 2.2 Working copy and file access
- The agent works on a private (0700) temporary copy. The original repository is only ever read. Copying refuses FIFOs, sockets and device files in the source.
- **File modes are set, not copied.** Some filesystems report misleading permission bits (WSL's DrvFS shows every file as 0777). Files tracked by the source's git index as `100755` get 0755; all other files, including untracked files and every file of a non-git source, get 0644; directories get 0755. Setuid/setgid and write bits for others never survive. The baseline therefore matches the source's real modes, and genuine mode changes in the copy are still detected and refused. The source index is read without locks, hooks, fsmonitor or system/global config, so the source repository is not modified and its git config cannot run commands.
- Paths from the model are checked lexically (no absolute paths, `..`, backslashes, NUL, `.git`) and after resolving symlinks (`sandbox/paths.py`).
- **Race-free access (`sandbox/safe_fs.py`).** A check followed by a separate open is a TOCTOU race: a directory could be swapped for a symlink in between. So `read_file` and `apply_edit` open the file by walking from the workspace root one component at a time, each with `O_NOFOLLOW`, relative to the previous directory's descriptor. A symlink anywhere on the path is refused at open time, not just at check time.
- Reads refuse anything that is not a regular file, without blocking on FIFOs (`O_NONBLOCK`), and enforce a size cap.
- Writes go to a new temporary file (`O_CREAT|O_EXCL|O_NOFOLLOW`) and are renamed into place. A write therefore never goes through a symlink or a **hard link** to a file outside the workspace, and a crash never leaves a half-written file. Only permission bits are kept (no setuid).

### 2.3 Docker test container
The host builds the full `docker run` command. The model chooses only pytest targets.

| Control | Setting | Tested against real Docker |
|---|---|---|
| No network | `--network none` | yes |
| Memory (no swap) | `--memory` = `--memory-swap` | yes |
| CPU | `--cpus` (CFS quota) | yes (quota/period read from the cgroup) |
| Processes | `--pids-limit` | yes (`pids.max`; a fork bomb is contained) |
| Wall-clock timeout | container killed by the host | yes |
| No capabilities | `--cap-drop ALL` | yes (CapEff/CapPrm/CapBnd = 0) |
| No privilege escalation | `--security-opt no-new-privileges` | yes (NoNewPrivs = 1; `setuid(0)` fails) |
| Non-root | `--user 65534:65534` | yes |
| Seccomp | daemon default profile; PatchPilot **refuses to run** if the daemon reports seccomp disabled or `unconfined` | yes (Seccomp = 2 in the container) |
| Read-only root | `--read-only` | yes |
| Read-only workspace | bind mount `readonly` | yes |
| Writable places | only a 64 MB `/tmp` tmpfs (`nosuid,nodev,noexec`) and a private output directory for the JUnit report | yes (noexec and size limit tested) |
| Isolation of IPC and cgroups | `--ipc private`, `--cgroupns private` | yes (host cgroup paths hidden) |
| Core dumps, open files | `--ulimit core=0`, `--ulimit nofile=1024:1024` | unit-tested (command line) |
| No logs on the host | `--log-driver none` (output is streamed to PatchPilot instead) | yes |
| No host environment | only `PYTHONDONTWRITEBYTECODE=1` and `HOME=/tmp` are set | yes |
| Fixed image | `--pull never`; the image is resolved to its `sha256:` ID once and run by ID, so a re-tagged image cannot be swapped in | unit-tested |

The image (`docker/sandbox.Dockerfile`) is `python:3.12-slim` pinned by digest, with pytest installed from hash-pinned wheels in an offline build.

### 2.4 Patch generation and validation
- **Byte-exact patches.** The working copy has its own git repository. `.git/info/attributes` (which outranks a repository's own `.gitattributes`) disables line-ending conversion, filters, re-encoding and `-diff`, so a hostile `.gitattributes` cannot alter or hide a change. Git output is read as bytes, so CRLF files survive. Edits to gitignored files are included. Blob IDs are full length.
- **Deterministic fingerprint.** The fingerprint is the SHA-256 of the patch's exact UTF-8 bytes. The same edits to the same repository give the same patch and fingerprint in any working copy (tested).
- **Policy (`sandbox/patch.py`).** The patch is parsed against a strict grammar before `submit_patch` accepts it and again before approval and export. It may only modify existing regular files or add new mode-100644 files. It is refused if it:
  - deletes, renames or copies files, or changes a file mode;
  - adds a symlink, submodule or executable file, or contains binary data;
  - names a path that is absolute, contains `..` or `.git`, is quoted by git, or contains control characters;
  - has malformed headers or hunks (line counts are checked), duplicate files, no trailing newline, or exceeds 2 MiB / 200 files.
- `submit_patch` also checks that the files in the patch are exactly the changed files and that each is a regular file inside the workspace. Changes that no tool can make (for example a deletion) are refused.

### 2.5 Human approval gate
- `agent run --save-dir DIR` saves the run in a new private directory (0700, files 0600, created with `O_EXCL`). Nothing is exported.
- `review show` prints the patch, its fingerprint, the validation result and the decision history.
- `review approve` and `review reject` require the reviewer to type the fingerprint of the patch they read. A wrong fingerprint, or a `patch.diff` that no longer matches what the agent submitted, is refused. Rejection requires a reason.
- Decisions are appended to `decisions.jsonl`. Only the latest approve/reject verdict counts, and only if it names the current fingerprint. Any corrupt line makes the whole log unusable (fail closed).
- `review export` re-reads the patch once and then checks, in order:
  1. it matches the submitted fingerprint;
  2. the latest verdict is an approval of that fingerprint;
  3. it passes the patch policy;
  4. the destination is outside the original repository (after resolving symlinks);
  5. it still applies cleanly to a fresh copy of the original repository (`git apply --check`).
  The exact bytes are then written with `O_CREAT|O_EXCL|O_NOFOLLOW` (never overwriting, never through a symlink), and an `exported` record is appended.
- PatchPilot never applies the patch to the original repository, never pushes, and never opens pull requests. The person applies the exported file themselves.

### 2.6 Tracing, Jaeger and the dashboard (Phase 5)
- Tracing is off by default; off means no exporter and no network traffic. When on, spans carry identifiers, counts, durations, statuses and error types only: never prompts, issue text, tool arguments, file contents, test output, hidden test names, patch text (only the patch fingerprint), error messages, termination details or file paths. This is enforced in the tracing wrapper: after redaction every string must be a short identifier token, otherwise it is exported as `[filtered]`; exceptions are recorded by type name only.
- Trace context is not passed into the test container: the container still receives no host environment.
- An instrumentation or export failure is logged and ignored; it cannot change a run's result. A collector that is down or hangs cannot delay a command's exit by more than the configured timeouts (default 5 s). The OTLP endpoint may not contain credentials, a query or a fragment.
- The local Jaeger (`docker/observability.compose.yaml`) is pinned by digest, publishes its ports on 127.0.0.1 only, keeps traces in memory, and runs non-root with a read-only root filesystem, no capabilities and `no-new-privileges`. It has no authentication, so anyone with access to the machine's loopback interface can read the (non-sensitive) traces. It is separate from the sandbox: test containers still have no network.
- The dashboard opens the result database read-only (SQLite `mode=ro` and `query_only`), never creates it, shows allow-listed fields only (no patch text, trajectories, evidence, hidden-test details, error messages, paths or reviewer notes), has no controls that change anything, binds to 127.0.0.1, receives no API key, and sends no usage statistics. Approval and export stay in the CLI. Trace links are validated and URL-encoded.
- Details: `docs/observability.md`.

### 2.7 Web backend (web Stage 2)
Full description in `docs/web.md` §3–§7. In short:
- Only `https://github.com/<owner>/<repo>` URLs are accepted (strict pattern; no credentials, ports, other hosts, query strings or encodings), checked before git runs.
- The clone is anonymous and hardened: an allowlisted environment (no tokens, cloud credentials or API key), no system or global git config, https only, no redirects, no hooks, no submodules, no LFS downloads, object checks, and time, size and file-count limits.
- A cloned repository is treated like any untrusted local repository: the agent works on a separate working copy, and its tests run only in the unchanged Docker sandbox. Web-job containers carry an extra `patchpilot.web-job` label (no isolation setting changes) so a restarted worker can remove leftovers without touching other runs.
- Only the worker process holds the API keys (`ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`); the job records never contain them. The browser chooses a fixed, named model profile; every Anthropic or OpenRouter profile must set a cost limit, and a profile named `free` must use an OpenRouter `:free` model.
- OpenRouter (`docs/providers.md`): the base URL is fixed in code, no fallback model or router is ever requested, and a charge reported for a `:free` model stops the run. Model output from OpenRouter is as untrusted as any other model output.
- A submitted patch only reaches the existing review gate. Nothing is applied, committed or pushed.

### 2.8 Web UI (web Stage 3)
Full description in `docs/web.md` §8. In short:
- `patchpilot web` binds 127.0.0.1 only, accepts only the Host names `localhost` and `127.0.0.1` (DNS rebinding), keeps CORS and XSRF protection on, shows no exception details in the browser, and sends no usage statistics.
- Access token: random per start (256 bits), printed once in the terminal; the UI process receives only its SHA-256, in its environment (not on the command line). Without the token a browser session sees only the sign-in form; ten failures lock the session. The token is removed from the address bar after sign-in.
- The UI process starts with an allow-listed environment (no API key, GitHub token, cloud credentials, proxies or `PYTHONPATH`) and refuses to run if a non-empty credential-like variable is present. It never runs an agent or repository code; the separately started worker does.
- Approve, reject and export call the unchanged fingerprint-checked gate. The approve button is bound to the fingerprint of the patch on screen. Export writes a new file with a server-chosen name in the configured exports directory; no browser path, no overwrite, no download button, nothing applied, committed or pushed.
- Untrusted text (patch, test names, error details, the issue) is shown only as plain text (code blocks, tables), never as Markdown or HTML. Model reasoning and tool arguments are never shown.

## 3. How the controls are tested
- `tests/unit/test_safe_fs.py`: directory swapped for a symlink after the path check (read and write), symlinked parent on create, final symlink, FIFO, hard link to an outside file, atomic write, no setuid.
- `tests/unit/test_paths.py`, `tests/unit/test_tools.py`: traversal, `.git`, symlink escapes, FIFOs and hard links through the tools, unauthorized changes rejected by `submit_patch`.
- `tests/unit/test_workspace.py`: file modes taken from git rather than the filesystem (DrvFS emulation), real mode changes refused, untracked and non-git files never executable, hostile source fsmonitor not run; special files refused, CRLF round trip, gitignored edits, hostile `.gitattributes`, full blob IDs, stale-patch detection.
- `tests/unit/test_patch.py`: 43 tests of valid and malicious or malformed patches, including real git output for deletions, mode changes, symlinks, executables, binaries and quoted names; fingerprint determinism.
- `tests/unit/test_review.py`: export without approval, after rejection, after approve-then-reject; wrong fingerprints; patch modified after approval; forged manifest and approval for an unsafe patch; approvals for another patch; corrupt logs; symlinked records; export into the original repository (directly and through a symlink); overwrite and symlink targets; patches that no longer apply; the original repository unchanged; CLI flow.
- `tests/unit/test_docker_runner.py`: the exact command line, mounts, the seccomp check and image pinning.
- `tests/integration/test_docker_sandbox.py`: the table in §2.3, against a real daemon.
- `scripts/demo_review.sh` (run in CI): the full approval flow with the CLI.
- `tests/unit/test_tracing*.py`: only safe tokens exported; error messages, paths and details absent from spans and from the OTLP payload; bounded shutdown with a hanging collector; tracing failures isolated. `tests/integration/test_jaeger.py` (CI `jaeger` job): the same against a real Jaeger.
- `tests/unit/test_dashboard_*.py`: the database is never created or modified, writes are refused, sensitive columns never reach a view or the rendered page, unsafe link inputs give no link, the launcher binds to 127.0.0.1 and passes no API key.

Mutation checks were used to confirm the security tests detect the bugs they target (see `PROJECT_STATUS.md`).

## 4. Known limitations and residual risks
- **The Docker daemon runs as root.** Access to the Docker socket is equivalent to root on the host, and PatchPilot needs it. Anyone who can run PatchPilot can already control the host through Docker.
- **Shared kernel.** Containers share the host kernel. A kernel vulnerability reachable through the seccomp-filtered syscall surface could allow an escape. Stronger isolation (gVisor, Kata, a VM) is not used.
- **No user-namespace remapping, AppArmor or SELinux** in the tested environment. Root inside a container would map to root on the host; the container user is non-root and cannot gain privileges, but this is one layer, not several.
- **Seccomp profile not inspected.** PatchPilot refuses a daemon with seccomp disabled, but trusts that the daemon's default profile is the standard one.
- **Disk use is not capped** for the output directory (the workspace is read-only in the container and `/tmp` is 64 MB). Container output captured by PatchPilot is capped.
- **Test results can be faked by repository code.** A `conftest.py` can rewrite pytest outcomes. The agent's own `run_tests` reports what pytest says. Phase 4 grading reduces this (hidden tests in a fresh copy, protected config files, restored test files, per-test verdicts) but does not eliminate it: patched code still runs in the same process as pytest. See `docs/evaluation.md` §4.
- **Approval records are not authenticated.** They are local files protected by file permissions. A local user with access to the run directory can forge a decision. The gate still re-validates the patch and refuses unsafe patches even with a forged approval, but it cannot prove *who* approved. Signed approvals are out of scope.
- **The run directory can be raced by its owner.** Files are opened without following symlinks and checked as regular files, but the gate does not defend against a process running as the same user that rewrites files between checks; that user can already write any file PatchPilot can.
- **Host tools read untrusted data.** git and ripgrep process the working copy on the host (git hooks, external diff and text conversion disabled; no global or system git config). A vulnerability in git or ripgrep is outside PatchPilot's control.
- **`git apply --check` at export** depends on the installed git version.
- **Prompt injection.** Issue text and repository content can steer the model. The tool restrictions and human review are the real controls; the system prompt's instruction to treat them as data is not a guarantee.
- **A human can approve a harmful patch.** The gate ensures the approved bytes are exactly the exported bytes, not that they are correct or safe to run.
- **POSIX only.** `safe_fs` relies on `O_NOFOLLOW`, `O_DIRECTORY` and `dir_fd`. Tested on Linux; macOS should work but is untested; native Windows is not supported (use WSL).
- **Docker Desktop** (macOS/Windows) has different bind-mount and cgroup behaviour and is untested.
- **Web backend.** The worker clones from github.com over the network and, for paid profiles, calls the Anthropic API. Anyone who can run code as the worker's OS user can read the jobs directory and the worker's environment. A cancel request waits for a test run already in progress. The web UI's token protects against other local pages and programs, not against processes running as the same OS user (they can read the UI's environment and the jobs directory).
