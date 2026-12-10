# PatchPilot — Project Status

## Current phase
**Phase 1: Foundation.** Implementation complete; **awaiting review and explicit approval.**
Phase 2 has **not** started.

## Approval status
| Phase | Status |
|---|---|
| 0 Inspection & design | Approved (decisions D1–D8, see `docs/design/phase0-technical-design.md` §8) |
| 1 Foundation | Submitted for review, not yet approved |
| 2–6 | Not started |

## Implemented functionality (Phase 1)
- **Project setup:**
  - `src/` layout, `pyproject.toml` (hatchling), `uv.lock`, Python pinned to 3.12 (`>=3.12,<3.13`);
  - Ruff, strict mypy and pytest configured.
- **Configuration** (`config.py`):
  - Pydantic models: `LLMConfig`, `RetryConfig`, `AgentLimits`, `LoggingConfig`;
  - loaded from TOML;
  - unknown keys rejected, so `api_key` in a file is an error;
  - models are frozen (immutable).
- **Provider default:** `provider = "replay"`, so a paid call needs explicit opt-in.
- **Credentials:** `ANTHROPIC_API_KEY` is read only from the environment, as a masked `SecretStr`.
- **Domain vocabulary** (`domain.py`): `TerminationReason` and `Outcome` kept separate (D3).
- **Logging** (`log.py`): stderr handler with a redaction filter that removes known secrets and `sk-ant-…` strings, including those in exception tracebacks.
- **LLM layer** (`llm/`):
  - `types.py`: provider-independent messages and blocks (text, tool call, tool result, opaque provider block). Role rules are validated. `Usage` uses `None` for "not reported", and `LLMResponse` carries the attempt count.
  - `errors.py`: retryable versus fatal error hierarchy.
  - `base.py`: the `LLMProvider` protocol.
  - `retry.py`: `RetryingProvider`, using exponential backoff with full jitter. It honours `retry-after` up to the policy cap, has bounded attempts, and takes injectable sleep and RNG for deterministic tests.
  - `replay.py`: deterministic `ReplayProvider` driven by a JSON script. It can return responses, valid or invalid tool calls, scripted errors and missing usage, and can check the contents of each request. It also detects running past the end of the script.
  - `anthropic_provider.py`: Anthropic Messages API adapter. It maps requests and responses (thinking blocks are kept opaque and echoed back verbatim), normalises stop reasons, translates SDK errors, reads `retry-after`, and disables the SDK's own retries.
  - `pricing.py`: cost estimate from `configs/pricing.toml`. An unknown model or price gives `None`.
  - `factory.py`: builds the configured provider wrapped in `RetryingProvider`. The Anthropic provider requires the key.
- **CLI** (`cli.py`, Typer):
  - `patchpilot version`;
  - `patchpilot config show` (reports only whether the key is set or not set);
  - `patchpilot llm smoke --script …` (drives the replay provider through the retry wrapper and cost estimation).
- **CI** (`.github/workflows/ci.yml`): Ruff lint, Ruff format check, strict mypy, pytest, and the CLI smoke test, on Python 3.12 with `ANTHROPIC_API_KEY` empty.

## Files changed in Phase 1
Created:
- **Project files:** `pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`
- **Package:** `src/patchpilot/{__init__,__main__,cli,config,domain,log}.py`, `src/patchpilot/py.typed`
- **LLM layer:** `src/patchpilot/llm/{__init__,base,types,errors,retry,replay,anthropic_provider,pricing,factory}.py`
- **Configs:** `configs/default.toml`, `configs/pricing.toml`, `configs/replay/smoke.json`
- **Tests:** `tests/conftest.py`, `tests/unit/test_{config,domain_and_logging,llm_types,replay,retry,anthropic_provider,pricing_and_factory,cli}.py`
- **CI:** `.github/workflows/ci.yml`

Modified: `README.md` (rewritten for Phase 1), `PROJECT_STATUS.md` (this file).
Deleted: none.

## Tests executed (actual results, 2026-12-10)
| Command | Result |
|---|---|
| `uv run pytest` | **114 passed, 0 failed, 0 skipped** |
| `uv run ruff check` | All checks passed |
| `uv run ruff format --check` | 29 files already formatted |
| `uv run mypy` (strict, `src` + `tests`) | No issues in 26 source files |
| `uv run patchpilot llm smoke --script configs/replay/smoke.json` | Exit 0; 3 calls, 1 retried rate-limit, 1 call with usage unavailable |
| All of the above in a clean copy of the tracked files with `uv sync --locked` (CI simulation) | All passed |
| Mutation check: 4 bugs injected one at a time (retry bound, overloaded mapping, redaction, missing usage → 0) | Each made at least one test fail; restored code passes |

Tests per file:
| File | Tests |
|---|---|
| `test_anthropic_provider.py` | 29 |
| `test_replay.py` | 23 |
| `test_config.py` | 17 |
| `test_llm_types.py` | 14 |
| `test_pricing_and_factory.py` | 10 |
| `test_retry.py` | 9 |
| `test_cli.py` | 6 |
| `test_domain_and_logging.py` | 6 |

**The GitHub Actions workflow has not yet run on GitHub.** It was validated locally (YAML parse plus a step-by-step clean-copy simulation) only.

## Implementation decisions made within the approved design
- **PatchPilot owns retries; the SDK's retries are off (`max_retries=0`).** The Anthropic SDK reference recommends relying on the SDK's built-in retries. PatchPilot instead uses one provider-independent policy, so that:
  - every attempt is counted (an evaluation metric);
  - the replay provider can exercise retry behaviour deterministically.
- **No `tool_choice`, no default `temperature`.** Current Anthropic models reject forced tool choice and sampling parameters with HTTP 400. Both are optional and only sent when set. The agent (Phase 2) must handle responses with no tool call.
- **`strict: true` tool schemas are not sent yet.** PatchPilot validates tool arguments with Pydantic itself. Whether strict mode suits the six tools' schemas is to be checked in Phase 2.
- **Server-side refusal fallbacks are not enabled.** The SDK reference recommends them by default for this model family. For an evaluation they would silently substitute a different model and confound results, so a refusal is recorded as `stop_reason=refusal` instead. This is open for the owner to override.
- **Price entries** for `claude-opus-5-5` and `claude-sonnet-5-5` come from Anthropic's Claude API reference (model table cached 2026-11-03), with source and date recorded. Cache-write prices were not stated, so they are left out, and such calls report the cost as unavailable.

## Outstanding issues
- **Anthropic adapter not checked against the real API:** it has never made a real request (by instruction). Request shape, thinking-block echo and `_request_id` extraction are verified only against SDK types and fakes.
- **CI on GitHub:** the workflow is unverified on GitHub until the branch is pushed and a run completes.

## Known limitations
- No agent, tools, sandbox, evaluation, tracing, storage or dashboard yet (Phases 2–5).
- The `smoke` command answers scripted tool calls with a fixed "not implemented in Phase 1" tool result. It tests the provider stack, not an agent.
- **Redaction coverage:**
  - log redaction only covers the patchpilot logger, known secrets, and the `sk-ant-` key pattern;
  - it is defence in depth, not a guarantee.
- **Cost figures:**
  - every cost is an estimate from a manually maintained price table;
  - Anthropic prices can change.
- **Docker** limitations are listed in the design doc §9 (Docker is not used in Phase 1).

## Next phase
Phase 2, Agent and tools:
- agent state and loop;
- structured decisions;
- the six controlled tools and the tool registry;
- iteration limits and termination;
- a minimal Docker test runner (D4);
- `scripts/ensure_docker.sh` and `scripts/build_images.sh` (D8);
- replay-driven agent tests.

It **starts only after explicit approval of Phase 1.**
