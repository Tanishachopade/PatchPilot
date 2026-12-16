# LLM providers

PatchPilot talks to models through one provider-independent interface
(`llm/base.py`, `llm/types.py`). Three providers implement it:

| `llm.provider` | What it is | Credential (environment only) | Costs |
|---|---|---|---|
| `replay` (default) | Plays back a scripted conversation (`llm.replay_script`). Tests, CI and demos. | none | none, no network |
| `anthropic` | Anthropic Messages API through the official SDK. | `ANTHROPIC_API_KEY` | paid |
| `openrouter` | OpenRouter's OpenAI-compatible Chat Completions API (`https://openrouter.ai/api/v1`). | `OPENROUTER_API_KEY` | free for models ending in `:free`, otherwise paid |

`llm/factory.py` builds the configured provider and wraps it in `RetryingProvider`,
which owns all retries (bounded exponential backoff with jitter, honouring the
server's wait hint; fatal errors are never retried). Every provider maps its failures
onto the same error hierarchy (`llm/errors.py`), so the agent, the retry logic and
the web worker never depend on a provider.

Keys are read only from environment variables, held as masked `SecretStr` values,
and redacted from logs and traces (both by value and by shape: `sk-ant-…`,
`sk-or-…`). Configuration files cannot hold a key: an `api_key` (or `base_url`) entry
is rejected as an unknown setting.

## OpenRouter

### How the adapter works (`llm/openrouter_provider.py`)

One `POST /chat/completions` per agent step, over `httpx2` (the HTTP client the
Anthropic SDK already brings in; no new package), with `Authorization: Bearer
<key>` and the configured `llm.request_timeout_s`.

* **Request:** the system prompt becomes a `system` message. Tool specs become
  `{"type": "function", "function": {name, description, parameters}}`. An assistant
  turn becomes one `assistant` message with its text and `tool_calls` (arguments as a
  JSON string). Each tool result becomes a `tool` message (`tool_call_id`, content), in
  order; an error result's content starts with `ERROR: `, because the format has no
  error flag. `max_tokens`, optional `temperature`, optional `reasoning.effort`
  (`low`/`medium`/`high` only) and `usage: {"include": true}` are sent. Nothing else:
  no `models` fallback list and no router, so OpenRouter never switches to another
  (possibly paid) model.
* **Response:** text, every tool call (several per response are supported) and the
  stop reason (`stop` → end_turn, `tool_calls` → tool_use, `length` → max_tokens,
  `content_filter` → refusal, anything else → other). Tool arguments that are not a
  JSON object are kept under `_unparsed_arguments`, so the tool's strict schema
  rejects the call and the model is told to correct it; nothing malformed is
  executed. A missing tool-call ID gets a stable one (`call_0`, …).
* **Usage:** `prompt_tokens` and `completion_tokens`; cached prompt tokens
  (`prompt_tokens_details.cached_tokens`) are counted once, as cache reads. Usage
  that is missing or invalid stays "unreported", never zero. The request ID is the
  generation ID (`gen-…`).
* **Traces:** spans show `llm.provider = openrouter`, but the model ID is exported
  as `[filtered]`, because the tracing rules (unchanged) refuse any value containing
  a slash. The model name is kept in the run result and the evaluation database.
* **Reasoning models:** `reasoning_details` is kept as an opaque block and sent back
  unchanged on the next turn (needed to continue a tool-calling turn). The readable
  `reasoning` text is dropped. Neither becomes agent text, rationale, UI content or
  trace data.

### Errors

| OpenRouter says | PatchPilot error | Retried? |
|---|---|---|
| 400 | `bad_request` | no |
| 401 | `authentication` (message points to `OPENROUTER_API_KEY`) | no |
| 402 (no credits) | `permission_denied` | no |
| 403 (e.g. moderation) | `permission_denied` | no |
| 404, "no endpoints … support tool use" | `not_found`: the model cannot call tools | no |
| 404, other | `not_found`: the model is unavailable | no |
| 408 / client timeout | `timeout` | yes |
| connection failure | `connection` | yes |
| 429, resets within 5 minutes | `rate_limit` (waits for `Retry-After` / `X-RateLimit-Reset`) | yes |
| 429, resets later (e.g. the daily free-model cap) | `quota_exceeded` | no |
| 502, 503 | `overloaded` | yes |
| other 5xx, `finish_reason: "error"`, malformed body | `server` | yes |
| an `error` object inside an HTTP 200 body | mapped by its code as above | |
| a charge reported for a `:free` model | `unexpected_charge`: the run stops | no |

Error messages carry the HTTP status and OpenRouter's own short message (cut to 300
characters, the key removed if ever echoed), never the key.

### Set the key

Create a key at openrouter.ai (Settings → Keys). Put it in the environment of the
process that calls the model, and nowhere else:

```bash
export OPENROUTER_API_KEY='sk-or-v1-...'    # bash/zsh, for this terminal only
```

For the web application that is the **worker's** terminal only. `patchpilot web` (the
UI) must not have it: it starts the UI with an allow-listed environment, and the UI
refuses to run if a credential-like variable reaches it. Never commit the key and
never put it in a TOML file.

`uv run patchpilot config show` prints whether `OPENROUTER_API_KEY` is set, never its
value.

### Example configuration

`configs/web/openrouter-free.toml` (also usable on the command line with
`patchpilot agent run --config ...`):

```toml
[llm]
provider = "openrouter"
model = "z-ai/glm-5.3:free"     # exact OpenRouter model ID

[agent]
max_cost_usd = 0.05              # required for every OpenRouter profile
```

### Check the key, the model and tool calling

```bash
uv run patchpilot llm check --config configs/web/openrouter-free.toml
```

This makes **one** small real call that offers one tool. It prints `OK` only if the
model called the tool. Otherwise it names the failure: missing key, rejected key,
unavailable model, a model that answers without calling tools, rate limit or quota.
It refuses a paid model unless you pass `--allow-paid`.

### The bundled free model and how it was chosen

`z-ai/glm-5.3:free` (Z.ai GLM 5.3, free variant), checked on 2026-12-16 against
OpenRouter's public model list (`GET /api/v1/models` and the model's `/endpoints`):

* prompt and completion price `0`;
* `tools` and `tool_choice` in its supported parameters, also on its (single)
  endpoint, whose status was up (100% recent uptime);
* 1M-token context window; described by Z.ai as built for software-engineering and
  long-horizon agent tasks.

At that time 16 free models were listed. Several had no `tools` support, or
`tools` without `tool_choice`, or very small output limits. `openrouter/free` is a
router (it picks a model per request), which PatchPilot refuses because neither the
model nor its price would be known. This selection was made from the published
listing. **It has not been exercised with a live key in this environment** (no key
was available). Run `patchpilot llm check` (above) or the opt-in live test (below)
before relying on it.

### Change the free model

1. Find a model whose ID ends in `:free` and whose supported parameters include
   `tools` (openrouter.ai/models, filter by "Tools" and price "Free", or
   `GET https://openrouter.ai/api/v1/models`).
2. Set `llm.model` in `configs/web/openrouter-free.toml` to the exact ID.
3. Add the ID to `configs/pricing.toml` with its listed prices and source, for
   example:
   ```toml
   [models."vendor/model:free"]
   input_per_mtok = 0.0
   output_per_mtok = 0.0
   source = "OpenRouter models API, pricing prompt=0 completion=0"
   retrieved = 2027-01-15
   ```
   Without an entry the cost of each call is unknown. Unknown is never treated as
   zero, so the profile's cost limit stops the run after its first call.
4. Run `uv run patchpilot llm check --config configs/web/openrouter-free.toml`.

A profile whose name contains the word `free` must use an OpenRouter model ending
in `:free`; anything else is refused when the worker starts, so an edit cannot
silently turn it into a paid profile. PatchPilot never falls back to another model.

### Paid OpenRouter models

Any OpenRouter model ID works the same way. Add the model's prices to
`configs/pricing.toml`, keep `agent.max_cost_usd`, give the profile a name without
`free`, and use `patchpilot llm check --allow-paid` to test it.

### Limitations of free models

* **Availability changes.** Free variants are added and removed, and their
  endpoints go down. A removed model fails with `not_found`. Re-check the listing.
* **Rate limits.** OpenRouter limits free models per minute and per day. The
  daily allowance is higher once credits have been bought; see OpenRouter's
  documentation for current numbers. One agent run makes up to `agent.max_steps`
  (30) calls, so a daily cap can end a run (`quota_exceeded`).
* **Tool calling quality varies.** A model can list `tools` and still call them
  badly (wrong arguments, text instead of a call). PatchPilot rejects malformed
  calls and stops after `max_consecutive_invalid_outputs`. Expect lower success
  rates than with frontier paid models.
* **Data use.** Some free endpoints may log or train on prompts, which include
  your issue text and repository code. Check the model's provider terms and your
  OpenRouter privacy settings before using private code.
* **Prices and capabilities can change** without notice. The price table records
  the date its numbers were checked.

### Optional live test

```bash
PATCHPILOT_OPENROUTER_TESTS=1 OPENROUTER_API_KEY='sk-or-v1-...' uv run pytest -m openrouter
```

It makes two small requests to the free model (tool call, then tool result). It is
skipped unless both variables are set. Every other test removes
`OPENROUTER_API_KEY` and blocks the network.
