"""Chat client: retries, spend and budget handling around a provider adapter (dom.adapters)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
from typing import TYPE_CHECKING, Awaitable, Callable

import httpx

from dom import modalities, tuning, turn_log
from dom.acp import AcpError, acp_clients
from dom.adapters import ListedModel, WireRequest, WithheldTools, adapter_for, openrouter_host  # noqa: F401  (openrouter_host: other modules import it from here)
from dom.config import ACP_ROLES, AUTO_EFFORT, Config, ModelRole, ProviderEndpoint, TruncatedToolCallsError
from dom.plugins import draft_stream
from dom.usage import (
    Kind, UsageRecorder, check_model_allowed, count_attempt, is_local_url, provider_address, request_kind,
)

if TYPE_CHECKING:
    from dom.effort import TurnEffort

TIMEOUT_SECONDS = 90
CONNECT_TIMEOUT_SECONDS = 5  # an unreachable home lab should fail over fast
# Within one chat answer, a local server that kept a call waiting this long for a connection is not asked again for the
# recheck window. A refusal that comes back at once costs nothing, so that server is still asked on every call.
SLOW_CONNECT_SECONDS = 1
CONNECT_RECHECK_SECONDS = 10
# A streamed call (the home lab only) has three deadlines. The first token takes as long as the server needs to read
# the prompt: about 1.5 ms per uncached token measured on the home lab, so a fully cold 30k-token prompt needs about
# 60 s. Once tokens flow, a gap this long is a stall. The overall limit is the call's `timeout`.
FIRST_BYTE_BASE_SECONDS = 15
FIRST_BYTE_SECONDS_PER_TOKEN = 0.0015
FIRST_BYTE_RANGE = (20, 60)
CHUNK_GAP_SECONDS = 20
STREAM_TRAILER_SECONDS = 1  # after an explicit finish and usage, wait briefly for [DONE] or an error
# A model can finish its reply and then write one short pattern until the overall limit ("_**_**_**..."). Looked for
# once in this many pieces of text.
LOOP_CHECK_EVERY = 100
_LOOP = re.compile(r"(\S{1,12}?)\1{19,}\S{0,12}")
BYTES_PER_TOKEN = 4  # a rough estimate of the prompt size from the request body

log = logging.getLogger("dom.llm")
RETRY_BACKOFF = (1, 3)  # seconds before the 1st and 2nd retry
MEDIA_REFUSALS = (400, 413, 415, 422)  # a server turning down the request itself, as it does for a type it can't read


_turn_effort: ContextVar[TurnEffort | None] = ContextVar("turn_effort", default=None)
_response_metadata: ContextVar[dict | None] = ContextVar("response_metadata", default=None)


@dataclass
class _CompletionRoute:
    client: ChatClient | FallbackClient
    used_fallback: bool = False
    stalled: bool = False


_route: ContextVar[_CompletionRoute | None] = ContextVar("completion_route", default=None)


@contextmanager
def observe_route(client: ChatClient | FallbackClient):
    """Keep retry decisions local to this completion. The shared client's timestamps are for status only."""
    route = _CompletionRoute(client)
    token = _route.set(route)
    try:
        yield route
    finally:
        _route.reset(token)


@dataclass
class _AnswerRoute:
    """What one chat answer's own calls learned about its route. Only the task running the answer may use it: a tool or
    background task started inside copies the context, and must find out for itself."""
    task: asyncio.Task | None
    client: FallbackClient | None = None
    served: int | None = None  # the provider that gave the answer's latest reply, None after a failed call
    blocked_at: dict[int, float] = field(default_factory=dict)  # local servers that kept it waiting for a connection

    def failed(self, index: int, provider: ChatClient, exc: Exception) -> None:
        if is_local_url(provider.endpoint.base_url) and getattr(exc, "dom_connect_seconds", 0) >= SLOW_CONNECT_SECONDS:
            self.blocked_at[index] = monotonic()
        else:
            self.blocked_at.pop(index, None)

    def next_up(self, start: int) -> int | None:
        """Reuse a local reply route only if every preceding server blocked recently.
        Always try a recovered local server before sending any more context to a hosted provider."""
        if self.served is None or self.served <= start or self.client is None:
            return None
        provider = self.client.providers[self.served]
        if not isinstance(provider, ChatClient) or not is_local_url(provider.endpoint.base_url):
            return None
        now = monotonic()
        blocked = all(now - self.blocked_at.get(index, -math.inf) < CONNECT_RECHECK_SECONDS
                      for index in range(start, self.served))
        return self.served if blocked else None


_answer: ContextVar[_AnswerRoute | None] = ContextVar("answer_route", default=None)


def _answer_route(client: FallbackClient) -> _AnswerRoute | None:
    """The running answer's route, for its own observed chat calls (`observe_route` inside `turn_effort`) only."""
    route, answer = _route.get(), _answer.get()
    if (route is None or route.client is not client or answer is None or answer.task is not asyncio.current_task()
            or request_kind(client.primary.kind) != "chat"):
        return None
    if answer.client is not client:  # nothing learned on one route applies to another
        answer.client, answer.served = client, None
        answer.blocked_at.clear()
    return answer


def _stream_deadline(exc: Exception) -> str | None:
    if isinstance(exc, httpx.ReadTimeout):
        try:
            return exc.request.extensions.get("dom_stream_deadline")
        except RuntimeError:  # transport exception without a request
            pass
    return None


def stream_exhausted(client: ChatClient | FallbackClient, exc: Exception) -> bool:
    """A configured fallback or the bounded plain-response repair may have failed differently."""
    route = _route.get()
    return _stream_deadline(exc) is not None or (route is not None and route.client is client and route.stalled)


@contextmanager
def response_metadata():
    """Capture only safe lengths and the finish reason for a scoped model call."""
    metadata = {"finish_reason": "unknown", "content_length": 0, "reasoning_length": 0}
    token = _response_metadata.set(metadata)
    try:
        yield metadata
    finally:
        _response_metadata.reset(token)


def _capture_response_metadata(payload: dict) -> None:
    metadata = _response_metadata.get()
    if metadata is None:
        return
    try:
        if isinstance(payload.get("content"), list):  # native Anthropic Messages
            blocks = [block for block in payload["content"] if isinstance(block, dict)]
            texts = [block["text"] for block in blocks if block.get("type") == "text" and isinstance(block.get("text"), str)]
            thoughts = [block["thinking"] for block in blocks
                        if block.get("type") == "thinking" and isinstance(block.get("thinking"), str)]
            reason = {"max_tokens": "length", "end_turn": "stop", "tool_use": "tool_calls"}.get(payload.get("stop_reason"), "unknown")
            metadata.update(finish_reason=reason, content_length=len("\n".join(texts)),
                            reasoning_length=sum(map(len, thoughts)))
            return
        choice = payload["choices"][0]
        message = choice.get("message") or {}
        reason = choice.get("finish_reason")
        content = message.get("content")
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        metadata.update(finish_reason=reason if reason in ("stop", "length", "tool_calls", "content_filter") else "unknown",
                        content_length=len(content) if isinstance(content, str) else 0,
                        reasoning_length=len(reasoning) if isinstance(reasoning, str) else 0)
    except (KeyError, IndexError, TypeError, AttributeError):
        pass


def capture_message_lengths(message: dict) -> None:
    """Fill lengths when a client returned a message without transport metadata."""
    metadata = _response_metadata.get()
    if metadata is None:
        return
    content = message.get("content")
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if isinstance(content, str):
        metadata["content_length"] = len(content)
    if isinstance(reasoning, str):
        metadata["reasoning_length"] = len(reasoning)


@contextmanager
def turn_effort(effort: TurnEffort):
    """Hold a turn's level (dom.effort) for every chat call inside: tool rounds, put-backs, the repair round and
    fallbacks. A route set to auto outside one (background work, a probe) sends no effort, so the server keeps its own
    default, as before auto; so does a turn whose models are unknown (source `unknown_model`). The same span is one
    answer, so what its calls learn about the route (`_AnswerRoute`) starts and ends here too."""
    try:
        task = asyncio.current_task()
    except RuntimeError:  # synchronous effort selection outside the event loop
        task = None
    token = _turn_effort.set(effort)
    route = _AnswerRoute(task)
    answer = _answer.set(route)
    try:
        yield effort
    finally:
        route.task = route.client = None  # a tool can keep its copy of the context after the turn
        _answer.reset(answer)
        _turn_effort.reset(token)


def current_effort() -> TurnEffort | None:
    return _turn_effort.get()


# Mapped efforts a provider refused at auto, as (provider address, model, effort): later calls send none instead of
# being refused and retried each time. Kept in memory only, so a restart tries each one once more.
REFUSED_EFFORTS: set[tuple[str, str, str]] = set()


def _effort_refused(response: httpx.Response) -> bool:
    """A 400 whose error names the effort, thinking or reasoning field."""
    if response.status_code != 400:
        return False
    try:
        text = response.text.lower()
    except (httpx.ResponseNotRead, UnicodeDecodeError):
        return False
    return any(word in text for word in ("effort", "thinking", "reasoning"))


# Home servers, as (address, model), that refused `tool_choice: "none"` or called a tool in spite of it: their requests
# that must not call a tool leave the definitions out. Kept in memory only, like REFUSED_EFFORTS.
IGNORES_NO_TOOLS: set[tuple[str, str]] = set()


def _tools_refused(response: httpx.Response) -> bool:
    """A 400 or 422 whose error names the tools or `tool_choice`."""
    if response.status_code not in (400, 422):
        return False
    try:
        return "tool" in response.text.lower()
    except (httpx.ResponseNotRead, UnicodeDecodeError):
        return False


def first_byte_deadline(prompt_tokens: int) -> float:
    """How long a streamed call may stay silent before its first event, by the size of the prompt."""
    low, high = FIRST_BYTE_RANGE
    return min(max(FIRST_BYTE_BASE_SECONDS + FIRST_BYTE_SECONDS_PER_TOKEN * prompt_tokens, low), high)


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


def fallback_worthy(status: int) -> bool:
    """Worth asking the fallback model: a busy or broken primary, or one this key may not use (an expired key, no
    credit, a model withdrawn). A 400 is a bad request, which the fallback would refuse too."""
    return _retryable(status) or status in (401, 402, 403, 404)


class MissingProviderKey(RuntimeError):
    """The provider requires a key that has not been set."""


def refused_key_host(exc: BaseException | None) -> str | None:
    """The host that refused Dom's key (HTTP 401), from this error or the one it was raised from; None for any other
    failure. Only a new key helps, so the owner is told that instead of "send that again"."""
    while exc is not None:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401:
            return exc.response.request.url.host
        exc = exc.__cause__
    return None


@dataclass(frozen=True)
class BudgetRefusal:
    source: str
    scope: str | None
    limit_usd: float | None
    spend_usd: float | None
    resets_at: str | None


class ProviderBudgetError(httpx.HTTPStatusError):
    """One provider refused a chat completion on budget grounds."""

    def __init__(self, response: httpx.Response, refusal: BudgetRefusal):
        # Some callers include HTTP response text in diagnostics. Keep only the
        # status and validated facts, with no response body or auth headers.
        url = response.request.url.copy_with(path="/", query=None, fragment=None, username=None, password=None)
        request = httpx.Request("POST", url)
        super().__init__("The provider refused a chat completion on budget grounds.",
                         request=request, response=httpx.Response(response.status_code, request=request))
        self.refusal = refusal


class ChatBudgetExhausted(RuntimeError):
    """Every provider on the chat route refused on budget grounds."""

    def __init__(self, refusals: tuple[BudgetRefusal, ...]):
        super().__init__("Every chat provider refused on budget grounds.")
        self.refusals = refusals


_BUDGET_SOURCES = {
    "openrouter_workspace_budget", "openrouter_key_limit", "openrouter_credits",
    "openrouter_guardrail_budget", "openrouter_in_flight_budget",
}
_BUDGET_SCOPES = {
    "workspace", "workspace_default_member", "workspace_default_key", "member", "api_key", "key_limit",
}
_WORKSPACE_BUDGET = re.compile(r"^workspace (?:daily |weekly |monthly |lifetime )?budget (?:of .{1,48} )?exceeded\b")
_KEY_BUDGET = re.compile(r"^(?:your )?(?:this )?(?:api )?key (?:credit |usage |spend )?limit (?:of .{1,48} )?(?:exceeded|reached)\b")


def _budget_refusal(response: httpx.Response) -> BudgetRefusal | None:
    # OpenRouter documents 402 for credits and 429 for rate limiting. Ordinary
    # 403 permission and moderation refusals keep their existing behavior.
    if response.status_code not in (402, 403):
        return None
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    error = error if isinstance(error, dict) else {}
    metadata = error.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    source = metadata.get("limit_source")
    scope = metadata.get("scope")
    message = error.get("message")
    message = message[:256].lower() if isinstance(message, str) else ""
    if isinstance(source, str) and source in _BUDGET_SOURCES:
        pass
    elif _WORKSPACE_BUDGET.search(message):
        source = "openrouter_workspace_budget"
    elif _KEY_BUDGET.search(message):
        source = "openrouter_key_limit"
    elif isinstance(source, str) and source.strip():
        source = "openrouter_limit"
    elif response.status_code == 402:
        source = "openrouter_credits"
    else:
        return None
    if not isinstance(scope, str) or scope not in _BUDGET_SCOPES:
        scope = {"openrouter_workspace_budget": "workspace", "openrouter_key_limit": "key_limit"}.get(source)

    def amount(field: str) -> float | None:
        value = metadata.get(field)
        if type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value):
            return float(value)
        return None

    reset = metadata.get("resets_at")
    reset_at = None
    if isinstance(reset, str) and len(reset) <= 40:
        try:
            parsed = datetime.fromisoformat(reset)
            if parsed.tzinfo is not None:
                reset_at = parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            pass
    return BudgetRefusal(source, scope, amount("limit_usd"), amount("spend_usd"), reset_at)


def _event_text(event: object) -> str:
    """The reply text a stream event adds. Its shape was checked by the adapter before."""
    for choice in event.get("choices") or () if isinstance(event, dict) else ():
        if isinstance(choice, dict) and choice.get("index", 0) == 0 and isinstance(delta := choice.get("delta"), dict):
            return content if isinstance(content := delta.get("content"), str) else ""
    return ""


def before_loop(text: str) -> str | None:
    """The reply in `text` if it is a complete JSON object and all that follows it is one short pattern, over and over.
    Anything else gives None: a loop inside the reply leaves nothing whole to keep."""
    if not text.lstrip().startswith("{"):
        return None
    start = len(text) - len(text.lstrip())
    try:
        _, end = json.JSONDecoder().raw_decode(text, start)
    except ValueError:
        return None
    return text[start:end] if _LOOP.fullmatch(text[end:].strip()) else None


class ChatClient:
    def __init__(
        self,
        endpoint: ProviderEndpoint,
        api_key: str | None,
        http: httpx.AsyncClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        *,
        usage: UsageRecorder | None = None,
        kind: Kind = "chat",
        stream_draft_page: bool | None = None,
    ):
        self.endpoint = endpoint
        self.api_key = api_key
        self.http = http
        self._sleep = sleep
        self.usage = usage
        self.kind = kind
        # The input types (image, audio, video) this endpoint takes, set by the dispatcher before a turn. Attachments
        # of any other type are sent as their description, and unknown means text-only.
        self.inputs: frozenset[str] = frozenset()
        # The model's cached list entry or measured levels, which an auto effort is mapped through; set by the
        # dispatcher before a turn (dom.model_lists.lookup). None: nothing is known, so auto sends no effort.
        self.listed: ListedModel | None = None
        # Explicit opt-in/opt-out for the local Qwen/vLLM string-page workaround (None: infer from capability/model).
        self.stream_draft_page: bool | None = stream_draft_page
        url = httpx.URL(endpoint.base_url)
        self.host = url.host
        self.address = provider_address(url)
        self.adapter = adapter_for(endpoint.base_url)
        # Only a chat call to the home lab streams: hosted providers answer within the call's own limit, and some
        # refuse `stream_options`.
        self.streams = kind == "chat" and self.adapter.streams and is_local_url(endpoint.base_url)

    @property
    def streams_draft_page(self) -> bool:
        return self.streams and draft_stream.should_stream_page(
            self.endpoint,
            self.listed,
            override=self.stream_draft_page,
            capabilities=self.adapter.capabilities,
        )

    @property
    def available(self) -> bool:
        return bool(self.api_key) or not self.endpoint.api_key_env

    async def complete(
        self, messages: list[dict], tools: list[dict], *, fallback: bool = False, once: bool = False,
        max_tokens: int | None = None, timeout: float = TIMEOUT_SECONDS,
    ) -> dict:
        """POST /chat/completions and return the assistant message. A message may carry `attachments` (see
        dom.modalities): the ones this model takes go as content parts, the rest as their description. If the server
        refuses the request with media in it, it is sent once more with every attachment described."""
        if self.endpoint.tuning is not None:  # reading what the server serves is a request too: allowed calls only
            await check_model_allowed()
            if not self.available:
                raise MissingProviderKey("Set the provider's API key in .env.")
        messages = await tuning.tuned(self.http, self.endpoint, self.api_key, messages)  # this provider's own copy
        if not modalities.has_attachments(messages):
            return await self._post(messages, messages, tools, fallback, once, max_tokens, timeout)
        wire, native = await modalities.prepare(messages, self.inputs)
        deadline = monotonic() + timeout
        try:
            return await self._post(messages, wire, tools, fallback, once, max_tokens, timeout)
        except httpx.HTTPStatusError as exc:
            if not native or exc.response.status_code not in MEDIA_REFUSALS or isinstance(exc, ProviderBudgetError):
                raise
            wire, _ = await modalities.prepare(messages, frozenset())
            timeout = deadline - monotonic()
            if timeout <= 0:
                raise
        log.warning("model %s refused attached media; describing it instead", self.endpoint.model)
        turn_log.step("media refused")
        with turn_log.measure_phase("repair_retry"):
            return await self._post(messages, wire, tools, fallback, once, max_tokens, timeout)

    async def _post(
        self, messages: list[dict], wire: list[dict], tools: list[dict], fallback: bool, once: bool,
        max_tokens: int | None, timeout: float,
    ) -> dict:
        level, effort = None, self.endpoint.reasoning_effort
        if effort == AUTO_EFFORT:
            turn = _turn_effort.get()
            effort = None
            if turn is not None and turn.source != "unknown_model":
                level = turn.level
                effort = self.adapter.turn_effort(level, self.listed, self.endpoint.model)
        refusal = (self.address, self.endpoint.model, effort)
        if level is not None and effort is not None and refusal in REFUSED_EFFORTS:
            effort = None  # refused before: send without it rather than be refused and retried on every call
        deadline = monotonic() + timeout
        try:
            return await self._send(messages, wire, tools, fallback, once, max_tokens, timeout, level, effort)
        except httpx.HTTPStatusError as exc:
            if level is None or effort is None or isinstance(exc, ProviderBudgetError) or not _effort_refused(exc.response):
                raise
            timeout = deadline - monotonic()
            if timeout <= 0:
                raise
        # A mapped level the provider refused (adaptive effort §5): the same model once more without the field, before
        # any fallback. Remembered for the life of the process, so later calls skip the refused value without a retry.
        if refusal not in REFUSED_EFFORTS:
            REFUSED_EFFORTS.add(refusal)
            log.warning("model %s refused effort %r at %s; sending it without one", self.endpoint.model, effort, level)
        turn_log.step(f"effort {effort} refused")
        with turn_log.measure_phase("repair_retry"):
            return await self._send(messages, wire, tools, fallback, once, max_tokens, timeout, level, None)

    async def _send(
        self, messages: list[dict], wire: list[dict], tools: list[dict], fallback: bool, once: bool,
        max_tokens: int | None, timeout: float, level: str | None, effort: str | None,
    ) -> dict:
        wire_request = self.adapter.request(
            self.endpoint.base_url, self.endpoint.model, effort, wire, tools, self.api_key, max_tokens,
        )
        # A home server keeps the last prompt it read, and the tool definitions sit at its start: left out, the whole
        # prompt is read again. So a request that must not call one still sends them, with calling forbidden.
        forbidden = (self.streams and isinstance(tools, WithheldTools) and bool(tools)
                     and (self.address, self.endpoint.model) not in IGNORES_NO_TOOLS)
        if forbidden:
            wire_request.body.update(tools=list(tools), tool_choice="none")
        if self.streams:
            wire_request = self.adapter.streamed(wire_request)
        url, headers, body = wire_request.url, wire_request.headers, wire_request.body
        stream_draft = self.streams_draft_page and draft_stream.prepare(body)
        openrouter, deepseek = self.adapter.name == "openrouter", self.adapter.name == "deepseek"
        anthropic = self.adapter.name == "anthropic"
        kind = request_kind(self.kind)

        # One window per provider, including backoff. Preserve the last HTTP
        # refusal when a retry no longer fits. Fallback providers start fresh.
        deadline = monotonic() + timeout
        for attempt, delay in enumerate((None,) if once else (*RETRY_BACKOFF, None)):
            streamed_usage: dict = {}
            await check_model_allowed()
            if attempt:
                timeout = deadline - monotonic()
                if timeout <= 0:
                    break
            if not self.available:
                raise MissingProviderKey("Set the provider's API key in .env.")
            count_attempt()
            asked_at = monotonic()
            try:
                with (
                    turn_log.measure_phase("repair_retry") if attempt else nullcontext(),
                    turn_log.model_call(
                        self.endpoint.model, kind, messages, tools, fallback=fallback, host=self.address, body=body, url=url,
                        level=level, effort=effort,
                    ) as call,
                ):
                    started_at = self.usage.now() if deepseek and self.usage is not None else None
                    if self.streams:
                        response = await self._stream(wire_request, timeout, call, streamed_usage)
                    else:
                        # HTTPX limits each individual read. A slow trickle can
                        # otherwise hold a non-streaming request open forever.
                        try:
                            async with asyncio.timeout(timeout) as limit:
                                response = await self.http.post(
                                    url, json=body, headers=headers, follow_redirects=False,
                                    timeout=httpx.Timeout(timeout, connect=min(timeout, CONNECT_TIMEOUT_SECONDS)),
                                )
                        except TimeoutError:
                            if not limit.expired():
                                raise
                            if call is not None:
                                call.deadline = "overall"
                            request = httpx.Request("POST", url, extensions={"dom_stream_deadline": "overall"})
                            raise httpx.ReadTimeout("model response exceeded the overall deadline", request=request) from None
                    if call is not None:
                        call.received(response)
            except (httpx.TransportError, asyncio.CancelledError) as exc:
                if isinstance(exc, (httpx.ConnectTimeout, httpx.ConnectError)):
                    exc.dom_connect_seconds = monotonic() - asked_at  # this attempt only, without earlier retries
                if self.usage is not None and (kind == "escalation" or streamed_usage):
                    # a stream that failed after its usage chunk was still billed; an escalation is counted as a call
                    lost = httpx.Response(200, json={"usage": streamed_usage}) if streamed_usage else None
                    await self.usage.record_response(lost, self.kind, self.endpoint.model, self.address, fallback=fallback)
                raise
            if self.usage is not None:
                cost = await self.usage.record_response(
                    response, self.kind, self.endpoint.model, self.address, fallback=fallback, deepseek_started_at=started_at,
                    anthropic=anthropic,
                )
                if call is not None and cost is not None:
                    call.cost_usd = cost
            if delay is None or not _retryable(response.status_code) or monotonic() + delay >= deadline:
                break
            with (
                turn_log.measure_phase("repair_retry"),
                turn_log.timed("retry_backoff") if kind == "chat" else nullcontext(),
            ):
                await self._sleep(delay)
        if openrouter and (refusal := _budget_refusal(response)) is not None:
            raise ProviderBudgetError(response, refusal)
        if deepseek and response.status_code == 402:
            raise ProviderBudgetError(response, BudgetRefusal("deepseek_credits", None, None, None, None))
        refused = forbidden and _tools_refused(response)
        if not refused:
            response.raise_for_status()
            payload = response.json()
            _capture_response_metadata(payload)
            message = self.adapter.parse(payload, self.endpoint.model)
        if refused or (forbidden and message.get("tool_calls")):
            IGNORES_NO_TOOLS.add((self.address, self.endpoint.model))
            log.warning("model %s does not honour tool_choice none; leaving the tools out instead", self.endpoint.model)
            turn_log.step("tool_choice none refused")
            if (timeout := deadline - monotonic()) > 0:
                with turn_log.measure_phase("repair_retry"):
                    return await self._send(messages, wire, tools, fallback, once, max_tokens, timeout, level, effort)
            response.raise_for_status()
        if stream_draft:
            draft_stream.restore_pages(message)
        return message


    async def _stream(
        self, wire_request: WireRequest, timeout: float, call: turn_log.ModelCall | None, usage: dict,
    ) -> httpx.Response:
        """Send a streamed request and return the answer as one response, so everything after the call (usage, trace,
        status handling, `parse`) reads it as it reads any other. A server that answers with a plain body instead of an
        event stream, or with an error status, is read whole under the overall limit. Silence raises `httpx.ReadTimeout`
        at a deadline (see the constants), which fails over like any transport error; a stream that isn't a complete
        answer raises `httpx.RemoteProtocolError`, which does too. The usage chunk is copied into `usage` as it arrives,
        so a stream that fails after it is still recorded. The deadline that fired and the time to the first token go on
        the trace."""
        request = self.http.build_request(
            "POST", wire_request.url, json=wire_request.body, headers=wire_request.headers,
            timeout=httpx.Timeout(timeout, connect=min(timeout, CONNECT_TIMEOUT_SECONDS)),
        )
        first_byte = min(first_byte_deadline(len(request.content) // BYTES_PER_TOKEN), timeout)
        started = monotonic()
        first_token_at: float | None = None
        last_event_at = started  # only reply progress renews the gap, including the first finish marker
        finished = False
        trailer_at: float | None = None
        events: list[dict] = []
        phase = "headers"
        written: list[str] = []  # the reply's text so far, to notice one that loops
        kept: str | None = None

        def record_stall(deadline: str, seconds: float) -> None:
            # Workers usually have no chat turn trace. Never log prompts, partial output, identifiers or endpoints.
            if request_kind(self.kind) != "desktop":
                return
            now = monotonic()
            log.warning(
                "desktop stream timeout (%s, phase=%s, elapsed_ms=%d, first_token_ms=%s, "
                "events=%d, last_event_gap_ms=%s, request_bytes=%d, limit_ms=%d)",
                deadline, phase, round((now - started) * 1000),
                round((first_token_at - started) * 1000) if first_token_at is not None else "none",
                len(events), round((now - last_event_at) * 1000) if events else "none",
                len(request.content), round(seconds * 1000),
            )

        async def within(awaitable, *, whole: bool = False):
            """Await one step of the stream under whichever deadline applies to it now: the first token's, the gap's
            once tokens flow, or (for a plain body, which is not streamed) only the overall one."""
            elapsed = monotonic() - started
            if whole:
                limit, deadline = timeout - elapsed, "overall"
            else:
                if first_token_at is None:
                    limit, deadline = first_byte - elapsed, "first_byte"
                else:
                    limit, deadline = CHUNK_GAP_SECONDS - (monotonic() - last_event_at), "between_chunks"
                if timeout - elapsed <= limit:
                    limit, deadline = timeout - elapsed, "overall"
                if trailer_at is not None:
                    limit = min(limit, STREAM_TRAILER_SECONDS - (monotonic() - trailer_at))
            try:
                if limit <= 0:
                    getattr(awaitable, "close", lambda: None)()  # never awaited
                    raise TimeoutError
                return await asyncio.wait_for(awaitable, limit)
            except httpx.ReadTimeout:
                if trailer_at is not None:
                    return None  # same as EOF, including all the adapter's validation and truncation checks
                record_stall("transport", timeout)
                raise
            except TimeoutError:
                if trailer_at is not None:
                    return None
                if call is not None:
                    call.deadline = deadline
                record_stall(deadline, {"overall": timeout, "first_byte": first_byte, "between_chunks": CHUNK_GAP_SECONDS}[deadline])
                request.extensions["dom_stream_deadline"] = deadline
                raise httpx.ReadTimeout(f"no stream data within the {deadline.replace('_', ' ')} deadline", request=request) from None

        response = await within(self.http.send(request, stream=True, follow_redirects=False))
        try:
            if response.status_code != 200 or "text/event-stream" not in response.headers.get("content-type", ""):
                phase = "plain"
                await within(response.aread(), whole=True)
                if call is not None and response.status_code == 200:
                    call.first_byte_ms = round((monotonic() - started) * 1000)
                return response
            phase = "events"
            lines = response.aiter_lines()
            while (line := await within(anext(lines, None))) is not None:
                if not line.startswith("data:"):
                    continue  # blank separators, comments and other fields
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    events.append(event := json.loads(data))
                except ValueError:
                    raise httpx.RemoteProtocolError("malformed stream event", request=request) from None
                if isinstance(event, dict) and isinstance(event.get("usage"), dict):
                    usage.update(event["usage"])
                try:
                    carries_tokens = self.adapter.carries_tokens(event)
                    ending = not finished and self.adapter.finishes_reply(event)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    raise httpx.RemoteProtocolError(f"malformed stream event: {exc}", request=request) from None
                if carries_tokens or ending:
                    last_event_at = monotonic()
                if carries_tokens and first_token_at is None:
                    first_token_at = last_event_at
                    if call is not None:
                        call.first_byte_ms = round((first_token_at - started) * 1000)
                finished = finished or ending
                if text := _event_text(event):
                    written.append(text)
                    if len(written) % LOOP_CHECK_EVERY == 0 and (kept := before_loop("".join(written))) is not None:
                        log.warning("the model finished its reply and went on repeating itself; the rest was cut off")
                        turn_log.step("reply loop cut off")
                        events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                        break
                # A usage-only chunk cannot finish a reply. Some servers include partial usage on earlier deltas.
                if (finished and trailer_at is None and isinstance(event, dict)
                        and isinstance(event.get("usage"), dict) and event["usage"]):
                    trailer_at = monotonic()
            try:
                payload = self.adapter.assemble(events)
            except TruncatedToolCallsError as exc:
                raise TruncatedToolCallsError(str(exc), request=request) from None
            except (ValueError, KeyError, TypeError) as exc:
                raise httpx.RemoteProtocolError(f"incomplete stream: {exc}", request=request) from None
            if kept is not None:
                payload["choices"][0]["message"]["content"] = kept
            return httpx.Response(200, json=payload, request=request)
        finally:
            await response.aclose()


class FallbackClient:
    """Try the role's providers in order, keeping the current retry policy at each provider."""

    def __init__(self, primary: ChatClient, fallback: ChatClient | None, *additional: ChatClient):
        self.primary = primary
        self.fallback = fallback
        self.providers = (primary, fallback, *additional) if fallback is not None else (primary,)
        self.last_model: str | None = None
        self.last_fallback_at: datetime | None = None

    @property
    def available(self) -> bool:
        return any(provider.available for provider in self.providers)

    async def complete(
        self, messages: list[dict], tools: list[dict], *, once: bool = False, timeout: float = TIMEOUT_SECONDS,
    ) -> dict:
        started = monotonic()
        try:
            return await self._complete(messages, tools, start=0, once=once, timeout=timeout)
        except httpx.ReadTimeout as exc:
            # A local server can start streaming and then buffer a tool call. Never
            # act on partial output. Only recover an initial tool selection when
            # there is no failover route, keeping the original deadline and budget.
            if (once or self.fallback is not None or not tools or not self.primary.streams
                    or request_kind(self.primary.kind) != "chat"
                    or any(m.get("role") == "tool" or m.get("tool_calls") for m in messages)
                    or modalities.has_attachments(messages)):
                raise
            remaining = timeout - (monotonic() - started)
            if _stream_deadline(exc) != "between_chunks" or remaining <= 0:
                raise
            plain = copy(self.primary)  # the shared client continues streaming other turns
            plain.streams = False
            turn_log.step("Local stream stalled, requesting a complete response")
            try:
                with turn_log.measure_phase("repair_retry"):
                    async with asyncio.timeout(remaining):
                        reply = await plain.complete(messages, tools, timeout=remaining, once=True)
            except TimeoutError:
                raise exc from None
            self.last_model = plain.endpoint.model
            return reply

    async def complete_on_fallback(self, messages: list[dict], tools: list[dict], *, once: bool = False) -> dict:
        """Ask the fallback model directly, e.g. when the primary is up but keeps answering unusably."""
        if self.fallback is None:
            raise RuntimeError("no fallback model is configured")
        return await self._complete(messages, tools, start=1, once=once, timeout=TIMEOUT_SECONDS)

    async def _complete(
        self, messages: list[dict], tools: list[dict], *, start: int, once: bool, timeout: float,
    ) -> dict:
        refusals = []
        route = _route.get()
        order = [*range(start, len(self.providers))]
        # A local server that just kept this answer waiting for a connection would do so again on every tool round. Ask
        # the provider that gave the last reply first. If it fails, the configured order runs in full, with that failure
        # counted at its own place, so a provider is asked at most once and only a success changes the result.
        answer = _answer_route(self)
        first = answer.next_up(start) if answer is not None else None
        early: Exception | None = None
        if first is not None:
            order.insert(0, first)
            log.info("model %s on %s answers first: the route before it just timed out connecting",
                     self.providers[first].endpoint.model, self.providers[first].address)
        if answer is not None:
            answer.served = None
        for index in order:
            provider = self.providers[index]
            fallback = index > 0
            try:
                if index == first and early is not None:
                    raise early
                reply = await provider.complete(messages, tools, fallback=fallback, once=once, timeout=timeout)
            except (httpx.TransportError, httpx.HTTPStatusError, MissingProviderKey, AcpError) as exc:
                if answer is not None and exc is not early:
                    answer.failed(index, provider, exc)
                if index == first and early is None:
                    early = exc
                    continue
                if route is not None and route.client is self and _stream_deadline(exc) is not None:
                    route.stalled = True
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                if isinstance(exc, ProviderBudgetError):
                    refusals.append(exc.refusal)
                if index + 1 == len(self.providers):
                    if start == 0 and len(refusals) == len(self.providers):
                        raise ChatBudgetExhausted(tuple(refusals)) from None
                    raise
                if status is not None and not fallback_worthy(status):
                    raise
                log.warning("model %s on %s failed (%s); trying the next provider",
                            provider.endpoint.model, provider.address, status or type(exc).__name__)
                continue
            if answer is not None:
                answer.served = index
                answer.blocked_at.pop(index, None)
            if request_kind(provider.kind) == "chat":
                self.last_model = provider.endpoint.model
                if fallback:
                    if route is not None and route.client is self:
                        route.used_fallback = True
                    self.last_fallback_at = provider.usage.now() if provider.usage else datetime.now(timezone.utc)
            return reply


def routed_client(
    config: Config, role: ModelRole, http: httpx.AsyncClient, usage: UsageRecorder | None = None,
) -> FallbackClient:
    endpoints = config.providers(role)
    if role == "chat":  # auto is the chat route's default: only a fixed level in config.toml is sent as it is
        endpoints = tuple(
            endpoint.model_copy(update={"reasoning_effort": AUTO_EFFORT}) if endpoint.reasoning_effort is None else endpoint
            for endpoint in endpoints
        )
    if role == "drafting":  # drafts fall back to the chat route when no drafting provider can answer
        endpoints += config.providers("chat")
    elif role == "escalation":
        endpoints = endpoints or config.providers("drafting")
    if role != "chat":  # reply hints are the chat route's: a chat provider borrowed by another role stays stock
        endpoints = tuple(endpoint.model_copy(update={"tuning": None}) for endpoint in endpoints)
    kind: Kind = role if role in ("media", "escalation") else "chat"
    providers = [
        ChatClient(endpoint, config.secret(endpoint.api_key_env) if endpoint.api_key_env else None, http,
                   usage=usage, kind=kind)
        for endpoint in endpoints
    ]
    if role in ACP_ROLES:  # the owner's subscription agents, when switched on, are tried first (owner DM only)
        providers = [*acp_clients(config, role, usage), *providers]
    primary, *chain = providers
    return FallbackClient(primary, *chain) if chain else FallbackClient(primary, None)
