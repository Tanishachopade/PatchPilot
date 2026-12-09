# PatchPilot — Project Status

## Current phase
**Phase 0: Repository inspection and technical design.** Complete; **awaiting approval**.
Phase 1 has **not** started.

## Approval status
| Phase | Status |
|---|---|
| 0 Inspection & design | Submitted for review, not yet approved |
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
| `docs/design/phase0-technical-design.md` | Created: full technical design proposal |

No application code was written.

## Tests executed
No project tests exist yet (no code). These environment verification commands were executed, and all passed:
- `docker run --network none ... python -c "urllib.request.urlopen(...)"` → URLError (network blocked)
- `docker run --memory 64m --memory-swap 64m ...` allocating 200 MB → exit 137 (OOM-killed)
- `docker run --pids-limit 16 ...` fork loop → BlockingIOError after 15 forks
- `docker run --read-only --user 65534:65534 --cap-drop ALL ...` → rootfs write blocked, uid 65534
- `uv pip install pydantic typer opentelemetry-sdk opentelemetry-exporter-otlp-proto-http streamlit pytest anthropic openai` → success

## Outstanding issues / decisions awaiting the owner
D1 LLM provider (recommended: Anthropic) · D2 `src/` layout · D3 termination/outcome split · D4 minimal Docker executor in Phase 2 · D5 TOML config · D6 uv + ruff + mypy · D7 benchmark repository sources · D8 cloud-session Docker startup. See design doc §8.

## Known limitations
- The Docker daemon must be started manually in this cloud environment, which is ephemeral.
- Docker Hub rate limits can interrupt image pulls.
- No LLM API key is available. Real-model experiments are blocked until one is provided; CI never needs one.
- The Docker daemon here runs as root without user namespaces or AppArmor, so isolation is weaker than with rootless Docker or gVisor.

## Next phase
Phase 1, Foundation: project skeleton, pyproject/uv, config and domain models, LLM interface, replay provider, logging, Typer CLI, unit tests, and the CI workflow. It **starts only after explicit approval.**
