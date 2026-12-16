"""OpenRouter adapter: the OpenAI-compatible Chat Completions API.

OpenRouter (https://openrouter.ai/api/v1) serves many models, some of them free,
behind one OpenAI-compatible endpoint. This adapter translates PatchPilot's
provider-independent types to and from that format with a plain HTTP client, so
no extra SDK is needed.

Translation rules:
- `LLMRequest.system` becomes a leading `system` message.
- A user `Message` with tool results becomes one `tool` message per result, in
  order, followed by a `user` message for any text. OpenAI's format has no
  "is_error" flag, so an error result's content is prefixed with `ERROR: `.
- An assistant `Message` becomes one `assistant` message: text joined as
  `content`, tool calls as `tool_calls` with JSON-encoded arguments, and the
  model's `reasoning_details` (kept as an `OpaqueBlock`) sent back unchanged,
  which reasoning models need to continue a tool-calling turn.
- Tool arguments that are not a JSON object are not dropped: the call is kept
  with the raw text under `_unparsed_arguments`, so the strict tool schema
  rejects it and the model is told to correct itself.
- Hidden reasoning is never turned into text: the plain `reasoning` string is
  discarded and `reasoning_details` is only echoed back to OpenRouter.

Safety rules:
- The base URL is fixed; configuration cannot send the key anywhere else.
- No `models` fallback list or router is ever sent, so OpenRouter cannot switch
  to another (possibly paid) model.
- For a free model (ID ending in `:free`), a response that reports a charge
  stops the run with `UnexpectedChargeError`.
- Error messages carry the HTTP status and OpenRouter's message, never the key.
- Retries are left to `RetryingProvider`, so every attempt is counted.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx2

from patchpilot.config import LLMConfig
from patchpilot.llm import errors
from patchpilot.llm.types import (
    LLMRequest,
    LLMResponse,
    Message,
    OpaqueBlock,
    ResponseBlock,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
    Usage,
)

PROVIDER_NAME = "openrouter"
BASE_URL = "https://openrouter.ai/api/v1"
CHAT_PATH = "/chat/completions"
FREE_SUFFIX = ":free"
UNPARSED_ARGUMENTS = "_unparsed_arguments"
# A rate limit that resets later than this is a quota (for example the daily cap on
# free models): retrying within one run cannot help, so it is reported at once.
QUOTA_WAIT_S = 300.0
MAX_DETAIL_CHARS = 300

_STOP_REASONS = {
    "stop": StopReason.END_TURN,
    "tool_calls": StopReason.TOOL_USE,
    "length": StopReason.MAX_TOKENS,
    "content_filter": StopReason.REFUSAL,
}


def is_free_model(model: str) -> bool:
    return model.endswith(FREE_SUFFIX)


class OpenRouterProvider:
    def __init__(
        self,
        config: LLMConfig,
        client: httpx2.Client,
        *,
        secret: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._config = config
        self._client = client
        # Removed from any error text, in case a server ever echoes it.
        self._secret = secret
        self._clock = clock

    @classmethod
    def from_api_key(cls, config: LLMConfig, api_key: str) -> OpenRouterProvider:
        """Build a provider with a real HTTP client. Constructing it makes no request."""
        client = httpx2.Client(
            base_url=BASE_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=config.request_timeout_s,
            follow_redirects=False,
        )
        return cls(config, client, secret=api_key)

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    def build_params(self, request: LLMRequest) -> dict[str, Any]:
        """Translate a provider-independent request into Chat Completions parameters."""
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for message in request.messages:
            messages.extend(_message_to_params(message))
        params: dict[str, Any] = {
            "model": self._config.model,
            "max_tokens": self._config.max_output_tokens,
            "messages": messages,
            # Ask OpenRouter to report token counts and the charge for the call.
            "usage": {"include": True},
        }
        if request.tools:
            params["tools"] = [_tool_to_param(t) for t in request.tools]
        if self._config.temperature is not None:
            params["temperature"] = self._config.temperature
        if self._config.effort is not None:
            params["reasoning"] = {"effort": self._config.effort}
        return params

    def complete(self, request: LLMRequest) -> LLMResponse:
        params = self.build_params(request)
        try:
            response = self._client.post(CHAT_PATH, json=params)
        except httpx2.TimeoutException as exc:
            raise errors.LLMTimeoutError(
                f"OpenRouter request timed out ({type(exc).__name__})"
            ) from exc
        except httpx2.TransportError as exc:
            raise errors.LLMConnectionError(
                f"Could not reach OpenRouter ({type(exc).__name__}: {self._clean(str(exc))})"
            ) from exc
        if response.status_code >= 400:
            raise self._status_error(response.status_code, response.headers, _json(response))
        body = _json(response)
        if not isinstance(body, dict):
            raise errors.ServerError("OpenRouter returned a response that is not a JSON object")
        if isinstance(body.get("error"), dict):
            # OpenRouter can report an upstream failure inside an HTTP 200 response.
            raise self._status_error(_error_code(body["error"]), response.headers, body)
        parsed = parse_completion(body, self._config.model, response.headers)
        self._check_free(body)
        return parsed

    # -- helpers ------------------------------------------------------------------------

    def _check_free(self, body: dict[str, Any]) -> None:
        if not is_free_model(self._config.model):
            return
        usage = body.get("usage")
        cost = usage.get("cost") if isinstance(usage, dict) else None
        if isinstance(cost, int | float) and not isinstance(cost, bool) and cost > 0:
            raise errors.UnexpectedChargeError(
                f"OpenRouter reported a charge of ${cost} for the free model "
                f"'{self._config.model}'; stopping so that no further paid calls are made"
            )

    def _clean(self, text: str) -> str:
        if self._secret:
            text = text.replace(self._secret, "[REDACTED]")
        return text[:MAX_DETAIL_CHARS]

    def _status_error(self, status: int, headers: httpx2.Headers, body: object) -> errors.LLMError:
        message = self._clean(_error_message(body))
        detail = f"OpenRouter HTTP {status}: {message}" if message else f"OpenRouter HTTP {status}"
        model = self._config.model
        if status == 401:
            return errors.AuthenticationError(
                f"{detail} (check the OPENROUTER_API_KEY environment variable)"
            )
        if status == 402:
            return errors.PermissionDeniedError(
                f"{detail} (the account has insufficient credits for this request)"
            )
        if status == 403:
            return errors.PermissionDeniedError(detail)
        if status == 404:
            if "tool" in message.lower():
                return errors.NotFoundError(
                    f"{detail} (model '{model}' has no endpoint that supports tool calling, "
                    "which PatchPilot requires; choose another model)"
                )
            return errors.NotFoundError(f"{detail} (model '{model}' is not available)")
        if status == 408:
            return errors.LLMTimeoutError(detail)
        if status == 429:
            wait = _rate_limit_wait(headers, self._clock())
            if wait is not None and wait > QUOTA_WAIT_S:
                return errors.QuotaExceededError(
                    f"{detail} (rate limit or quota resets in about {wait / 60:.0f} minutes)"
                )
            return errors.RateLimitError(detail, retry_after_s=wait)
        if status in (502, 503):
            return errors.OverloadedError(detail, retry_after_s=_retry_after(headers))
        if status >= 500:
            return errors.ServerError(detail, retry_after_s=_retry_after(headers))
        return errors.BadRequestError(detail)


def _message_to_params(message: Message) -> list[dict[str, Any]]:
    if message.role == "user":
        out: list[dict[str, Any]] = []
        texts: list[str] = []
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                content = f"ERROR: {block.content}" if block.is_error else block.content
                out.append({"role": "tool", "tool_call_id": block.tool_call_id, "content": content})
            elif isinstance(block, TextBlock):
                texts.append(block.text)
        if texts:
            out.append({"role": "user", "content": "\n\n".join(texts)})
        return out

    texts = []
    tool_calls: list[dict[str, Any]] = []
    reasoning_details: list[Any] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            texts.append(block.text)
        elif isinstance(block, ToolCallBlock):
            tool_calls.append(
                {
                    "id": block.id,
                    "type": "function",
                    "function": {"name": block.name, "arguments": json.dumps(block.arguments)},
                }
            )
        elif isinstance(block, OpaqueBlock):
            if block.provider != PROVIDER_NAME:
                raise errors.BadRequestError(
                    f"Cannot send an opaque block from provider '{block.provider}' to OpenRouter"
                )
            reasoning_details.extend(block.data.get("reasoning_details", []))
    param: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
    if tool_calls:
        param["tool_calls"] = tool_calls
    if reasoning_details:
        param["reasoning_details"] = reasoning_details
    return [param]


def _tool_to_param(tool: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.input_schema,
        },
    }


def _parse_arguments(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return {UNPARSED_ARGUMENTS: raw}
        if isinstance(value, dict):
            return value
        return {UNPARSED_ARGUMENTS: raw}
    return {UNPARSED_ARGUMENTS: str(raw)}


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def parse_usage(raw: object) -> Usage:
    """OpenAI-style usage, converted to PatchPilot's (Anthropic-style) meaning.

    OpenAI counts cached prompt tokens inside `prompt_tokens`; PatchPilot counts
    them separately, so they are subtracted from `input_tokens` to avoid counting
    them twice in totals and cost estimates.
    """
    if not isinstance(raw, dict):
        return Usage()
    prompt = _int_or_none(raw.get("prompt_tokens"))
    completion = _int_or_none(raw.get("completion_tokens"))
    details = raw.get("prompt_tokens_details")
    cached = _int_or_none(details.get("cached_tokens")) if isinstance(details, dict) else None
    written = _int_or_none(details.get("cache_write_tokens")) if isinstance(details, dict) else None
    if prompt is not None:
        prompt = max(prompt - (cached or 0) - (written or 0), 0)
    return Usage(
        input_tokens=prompt,
        output_tokens=completion,
        cache_read_input_tokens=cached or None,
        cache_creation_input_tokens=written or None,
    )


def parse_completion(
    body: dict[str, Any], requested_model: str, headers: httpx2.Headers | None = None
) -> LLMResponse:
    """Translate a Chat Completions response body into an `LLMResponse`."""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise errors.ServerError("OpenRouter returned a response without choices")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise errors.ServerError("OpenRouter returned a choice without a message")
    raw_stop = choice.get("finish_reason")
    if raw_stop == "error":
        raise errors.ServerError("OpenRouter reported that the model failed mid-response")

    content: list[ResponseBlock] = []
    details = message.get("reasoning_details")
    if isinstance(details, list) and details:
        content.append(OpaqueBlock(provider=PROVIDER_NAME, data={"reasoning_details": details}))
    text = message.get("content")
    if isinstance(text, str) and text:
        content.append(TextBlock(text=text))
    raw_calls = message.get("tool_calls") or []
    if not isinstance(raw_calls, list):
        raise errors.ServerError("OpenRouter returned tool_calls that are not a list")
    for index, call in enumerate(raw_calls):
        function = call.get("function") if isinstance(call, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(name, str) or not name:
            raise errors.ServerError("OpenRouter returned a tool call without a function name")
        call_id = call.get("id") if isinstance(call, dict) else None
        content.append(
            ToolCallBlock(
                id=call_id if isinstance(call_id, str) and call_id else f"call_{index}",
                name=name,
                arguments=_parse_arguments(function.get("arguments")),  # type: ignore[union-attr]
            )
        )

    model = body.get("model")
    request_id = body.get("id")
    if not (isinstance(request_id, str) and request_id) and headers is not None:
        request_id = headers.get("x-request-id")
    return LLMResponse(
        content=content,
        stop_reason=_STOP_REASONS.get(
            raw_stop if isinstance(raw_stop, str) else "", StopReason.OTHER
        ),
        raw_stop_reason=raw_stop if isinstance(raw_stop, str) else None,
        model=model if isinstance(model, str) and model else requested_model,
        usage=parse_usage(body.get("usage")),
        request_id=request_id if isinstance(request_id, str) and request_id else None,
    )


def _json(response: httpx2.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


def _error_code(error: dict[str, Any]) -> int:
    code = error.get("code")
    if isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599:
        return code
    return 502  # an upstream failure without a usable status: treat as transient


def _error_message(body: object) -> str:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return " ".join(error["message"].split())
    return ""


def _retry_after(headers: httpx2.Headers) -> float | None:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _rate_limit_wait(headers: httpx2.Headers, now: float) -> float | None:
    """Seconds until the limit resets: `Retry-After`, else `X-RateLimit-Reset` (epoch ms)."""
    retry = _retry_after(headers)
    if retry is not None:
        return retry
    reset = headers.get("x-ratelimit-reset")
    if reset is None:
        return None
    try:
        reset_s = float(reset) / 1000.0
    except ValueError:
        return None
    return max(reset_s - now, 0.0)
