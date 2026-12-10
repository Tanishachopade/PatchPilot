# PatchPilot — Project Status

## Current phase
**Phase 0: Repository inspection and technical design.** Design decisions D1–D8 have been approved and recorded. **Phase 1 has not started** and will begin only after explicit approval.

## Approval status
| Phase | Status |
|---|---|
| 0 Inspection & design | Decisions D1–D8 approved 2026-12-10; awaiting explicit approval to begin Phase 1 |
| 1–6 | Not started |

## Completed work (Phase 0)
- Inspected the repository. Both the local repository and `github.com/Tanishachopade/PatchPilot` are empty (no commits, no files).
- Inspected the execution environment and verified the required tooling by running it, not by assuming (details in `docs/design/phase0-technical-design.md` §2):
  - Python 3.12.3 is available (the default `python3` is 3.13, so 3.12 must be selected explicitly). uv 0.11.32, ripgrep 14.1.0, git 2.43.0, and SQLite 3.45.1 are present.
  - Docker 29.9.3. The daemon is **not running by default**; it was started manually and works.
  - The following were verified in a test container: `--network none` blocks outbound traffic, the memory limit triggers an OOM kill (exit 137), the PID limit blocks fork, the read-only rootfs blocks writes, the non-root user is uid 65534, and the host env is not inherited.
  - Docker Hub returned one HTTP 429 rate-limit error. The retry succeeded.
  - All proposed Python dependencies installed successfully from PyPI. The Jaeger image pulls.
  - No LLM API key is present (expected). Host GitHub tokens are present in the environment, so the sandbox must not inherit host env.
- Wrote the architecture proposal, directory structure, phase plan, risks, and open decisions.

## Files changed
| File | Change |
|---|---|
| `PROJECT_STATUS.md` | Created (this file) |
| `docs/design/phase0-technical-design.md` | Created: full technical design. Updated 2026-12-10 with the approved decisions (§8), the D8 automation plan (§8.1), and the Docker isolation guarantees and limitations (§9) |

No application code was written.

## Tests executed
No project tests exist yet (no code). These environment verification commands were executed, and all passed:
- `docker run --network none ... python -c "urllib.request.urlopen(...)"` → URLError (network blocked)
- `docker run --memory 64m --memory-swap 64m ...` allocating 200 MB → exit 137 (OOM-killed)
- `docker run --pids-limit 16 ...` fork loop → BlockingIOError after 15 forks
- `docker run --read-only --user 65534:65534 --cap-drop ALL ...` → rootfs write blocked, uid 65534
- `uv pip install pydantic typer opentelemetry-sdk opentelemetry-exporter-otlp-proto-http streamlit pytest anthropic openai` → success

## Recorded decisions (approved 2026-12-10, details in design doc §8)
- D1: Anthropic, official SDK, is the only real provider. The provider-independent interface is kept, and the replay provider is used for tests and CI.
- D2: `src/` layout.
- D3: `termination_reason` is kept separate from `outcome`.
- D4: a minimal real Docker test runner in Phase 2, hardened in Phase 3.
- D5: TOML via `tomllib`.
- D6: uv, Ruff, mypy.
- D7: a small set of permissively licensed Python repositories. Dataset construction happens in Phase 4.
- D8: Docker startup and image preparation are automated where practical (scripts, plus an optional cloud hook). The project stays usable on any machine with a running Docker daemon.

Constraints: no features beyond the original scope. No LLM API key is requested in Phase 1. Docker restrictions are preserved, and host env/credentials are never exposed to containers.

## Outstanding issues
- **GitHub push is blocked (HTTP 403).** The Phase 0 commits exist only locally, on branch `claude/wizardly-goldberg-xxsdc5`. GitHub reports that Claude has no access to `Tanishachopade/PatchPilot` for the organization. Fix: reconnect GitHub at https://claude.ai/connect-github and install the Claude GitHub App on the repository. Last attempt: 2026-12-10, still blocked.
- The local commits live in an ephemeral cloud container. If the container is reclaimed before the push succeeds, they would be lost (they are small and can be recreated).

## Known limitations
- The Docker daemon must be started manually in this cloud environment, which is ephemeral.
- Docker Hub rate limits can interrupt image pulls.
- No LLM API key is available. Real-model experiments are blocked until one is provided; CI never needs one.
- The Docker daemon here runs as root, without user-namespace remapping and without AppArmor/SELinux (only the builtin seccomp profile). The Docker socket is root-equivalent. Containers share the host kernel. Disk writes to the bind-mounted workspace are not capped. CPU limits are not yet verified. The full list is in the design doc §9.

## Next phase
Phase 1, Foundation: project skeleton, pyproject/uv, config and domain models, LLM interface, replay provider, logging, Typer CLI, unit tests, and the CI workflow. It **starts only after explicit approval** and, per the owner's instruction, only once the Phase 0 documents are pushed, or the push blockage has been clearly reported.
