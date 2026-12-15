"""Provider usage and the owner's local-day spend limit."""

from __future__ import annotations

import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from math import isclose
from sys import float_info
from typing import TYPE_CHECKING, Literal

import httpx
from zoneinfo import ZoneInfo

from dom import provenance
from dom.anthropic_api import canonical_model
from dom.config import SPEND_AREAS, SpendArea
from dom.secrets import active_redactions, redact_secrets

if TYPE_CHECKING:
    import httpx

    from dom.config import Config
    from dom.store import Store

Kind = Literal["chat", "triage", "media", "memory", "search", "reflection", "guard", "desktop", "escalation",
               "studio_voice", "studio_image", "studio_video", "embedding", "assistant", "news", "subscription", "job"]
log = logging.getLogger("dom.usage")

# Which monthly area a kind of paid call is counted under. Everything counts toward the monthly cap whatever its area;
# an unlisted kind counts as chat. Embeddings and summaries belong to memory.
AREA_OF_KIND: dict[str, SpendArea] = {
    "chat": "chat", "triage": "chat", "guard": "chat", "escalation": "chat", "assistant": "chat", "job": "chat",
    "media": "media", "studio_voice": "media", "studio_image": "media", "studio_video": "media",
    "search": "search", "news": "search", "desktop": "desktop",
    "memory": "memory", "reflection": "memory", "embedding": "memory",
}


def area_of(kind: str) -> SpendArea:
    return AREA_OF_KIND.get(kind, "chat")


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address a host names literally, including forms the resolver accepts but ipaddress does not
    (decimal, hex or octal IPv4 forms), so they can't pass as single-label names."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            return None
    return getattr(address, "ipv4_mapped", None) or address


def unroutable_address(host: str) -> bool:
    """An IP literal that is never a provider: link-local (169.254.x, cloud metadata), unspecified or multicast."""
    address = _ip_literal(host)
    if address is None:
        return False
    return address.is_link_local or address.is_unspecified or address.is_multicast


_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def on_own_network(host: str) -> bool:
    """Loopback, a private or Tailscale IP address, or a clearly local name (single-label, .local, .lan, .internal, .home.arpa)."""
    host = host.rstrip(".").lower()
    address = _ip_literal(host)
    if address is None:
        return "." not in host or host.endswith((".local", ".lan", ".internal", ".home.arpa"))
    tailscale = (
        (address.version == 4 and address in _TAILSCALE_V4)
        or (address.version == 6 and address in _TAILSCALE_V6)
    )
    return (address.is_private or address.is_loopback or tailscale) and not unroutable_address(host)


def is_local_url(base_url: str) -> bool:
    """Whether an endpoint's URL points at the owner's own network (see `on_own_network`)."""
    try:
        host = httpx.URL(base_url).host
    except httpx.InvalidURL:
        return False
    return bool(host and on_own_network(host))


def provider_address(url: httpx.URL) -> str:
    """Identify the provider's host and optional port without credentials."""
    return url.netloc.decode("ascii")


def local_hosts(config: Config) -> tuple[str, ...]:
    """Hosts of the configured model endpoints on the owner's own network (a home-lab vLLM, say). Their calls cost
    nothing, so a desktop task's dollar ceiling must not price them from tokens."""
    hosts = set()
    for _, endpoint in config.model_endpoints():
        url = httpx.URL(endpoint.base_url)
        if url.host and on_own_network(url.host):
            hosts.update((url.host, provider_address(url)))  # includes the host-only form in older usage rows
    return tuple(sorted(hosts))


class ModelCallSkipped(Exception):
    """The chat lost approval or reached the spend cap before a model call."""


TASK_COST_CAP = "task cost cap"
COST_RESERVE = 0.1  # the share of a desktop task's cost cap kept back for its wrap-up call


def task_cost_pause(spent: float, cap: float, *, final: bool = False) -> str | None:
    """Why a desktop task's next model call is refused for its cost, or None. A task's own calls stop short of its cap
    by COST_RESERVE, so the wrap-up call (`final`) that reports how far it got still fits under it."""
    if cap and spent >= (cap if final else cap * (1 - COST_RESERVE)):
        return f"{TASK_COST_CAP} of ${cap:.2f} reached"
    return None


@dataclass(frozen=True)
class _Request:
    kind: Kind
    chat_id: int | None
    allowed: Callable[[], Awaitable[bool]]
    unprompted: bool = False  # a turn Dom starts himself (an opener, a noticing), not one a message asked for


_request: ContextVar[_Request | None] = ContextVar("model_request", default=None)


@contextmanager
def model_request(
    kind: Kind, chat_id: int | None, allowed: Callable[[], Awaitable[bool]], *, unprompted: bool = False,
) -> Iterator[None]:
    """Carry request attribution and approval through tool rounds, retries and fallback."""
    token = _request.set(_Request(kind, chat_id, allowed, unprompted))
    try:
        yield
    finally:
        _request.reset(token)


# The provider requests counted by `counted_attempts`, while one is open in this task.
_attempts: ContextVar[list[int] | None] = ContextVar("model_attempts", default=None)


@contextmanager
def counted_attempts() -> Iterator[Callable[[], int]]:
    """Count the provider requests made inside, every retry and fallback included, for a background pass held to a
    number of model calls: it spends them by request, not by item. Yields the count so far."""
    counter = [0]
    token = _attempts.set(counter)
    try:
        yield lambda: counter[0]
    finally:
        _attempts.reset(token)


def count_attempt() -> None:
    """One request is about to go to a provider (dom.llm)."""
    if (counter := _attempts.get()) is not None:
        counter[0] += 1


def request_chat_id() -> int | None:
    """The chat the model request in progress is for, or None outside a request."""
    request = _request.get()
    return request.chat_id if request is not None else None


def request_unprompted() -> bool:
    """Whether the model request in progress is for a turn Dom started himself."""
    request = _request.get()
    return request is not None and request.unprompted


def request_kind(default: Kind) -> Kind:
    request = _request.get()
    return request.kind if request is not None else default


async def check_model_allowed() -> None:
    request = _request.get()
    if request is not None and not await request.allowed():
        raise ModelCallSkipped


def _tokens(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def response_usage(payload: object) -> dict:
    data = payload.get("usage") if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else {}


ANTHROPIC_CACHE_KEYS = frozenset(("cache_read_input_tokens", "cache_creation_input_tokens"))


def token_counts(data: dict) -> tuple[int | None, int | None, int | None]:
    """Provider counts for a call (prompt tokens, completion tokens, prompt tokens read from cache), with missing or
    invalid values left unknown. The prompt count is the whole prompt: Anthropic's `input_tokens` leaves out what it read
    from or wrote to the cache, so those are added back to match what every other provider reports."""
    details = data.get("prompt_tokens_details") or data.get("input_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = data.get("cached_tokens", data.get("prompt_cache_hit_tokens", data.get("cache_read_input_tokens")))
    prompt = _tokens(data.get("prompt_tokens", data.get("input_tokens")))
    if prompt is not None and "prompt_tokens" not in data and ANTHROPIC_CACHE_KEYS.intersection(data):
        prompt += _tokens(data.get("cache_read_input_tokens")) or 0
        prompt += _tokens(data.get("cache_creation_input_tokens")) or 0
    return (prompt, _tokens(data.get("completion_tokens", data.get("output_tokens"))), _tokens(cached))


def _cost(value: object) -> float:
    if type(value) not in (int, float) or not 0 <= value <= float_info.max:
        return 0.0
    return float(value)


# Off-peak USD per million tokens (cache hits, cache misses, outputs).
# DeepSeek Models & Pricing, verified 2026-11-24: https://api-docs.deepseek.com/quick_start/pricing/
_DEEPSEEK_FLASH_PRICES = (0.003, 0.15, 0.60)
_DEEPSEEK_PRICES = {
    "deepseek-flash": _DEEPSEEK_FLASH_PRICES,
    "deepseek-v4-flash": _DEEPSEEK_FLASH_PRICES,
    "deepseek-v4-flash-vision-exp": _DEEPSEEK_FLASH_PRICES,
    "deepseek-v4-pro": (0.022, 0.66, 1.98),
}

# USD per million tokens: (input, cache write, cache read, output) of Claude models called on Anthropic's own API.
# Anthropic Pricing, read 2026-11-29: https://platform.claude.com/docs/en/about-claude/pricing
# A write is the 5-minute cache write Dom asks for; the cache read rate is 0.1 of input, except the newer models'.
_ANTHROPIC_PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-fable-5-2": (8.0, 10.0, 0.20, 40.0),
    "claude-mythos-5-2": (8.0, 10.0, 0.20, 40.0),
    "claude-fable-5-1": (10.0, 12.5, 0.25, 50.0),
    "claude-mythos-5-1": (10.0, 12.5, 0.25, 50.0),
    "claude-fable-5": (10.0, 12.5, 1.0, 50.0),
    "claude-mythos-5": (10.0, 12.5, 1.0, 50.0),
    "claude-opus-5-5": (4.0, 5.0, 0.20, 20.0),
    "claude-opus-5": (5.0, 6.25, 0.50, 25.0),
    "claude-opus-4-8": (5.0, 6.25, 0.50, 25.0),
    "claude-opus-4-7": (5.0, 6.25, 0.50, 25.0),
    "claude-opus-4-6": (5.0, 6.25, 0.50, 25.0),
    "claude-opus-4-5": (5.0, 6.25, 0.50, 25.0),
    "claude-sonnet-5-5": (2.0, 2.5, 0.10, 10.0),
    "claude-sonnet-5": (2.0, 2.5, 0.20, 10.0),
    "claude-sonnet-4-6": (3.0, 3.75, 0.30, 15.0),
    "claude-sonnet-4-5": (3.0, 3.75, 0.30, 15.0),
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),
    "claude-haiku-4-5": (1.0, 1.25, 0.10, 5.0),
}
# Haiku 5.5 charges these rates for a call whose whole prompt (cache reads and writes included) is over 100,000 tokens.
_ANTHROPIC_LONG_PROMPT = {"claude-haiku-5-5": (100_000, (0.50, 0.625, 0.05, 2.50))}
# A call with no price here is counted at the dearest rate in the table, in and out, until a price is added.
UNPRICED_INPUT_PER_MILLION = max(
    rate for prices in (*_ANTHROPIC_PRICES.values(), *(long for _, long in _ANTHROPIC_LONG_PROMPT.values()))
    for rate in prices[:2]
)
UNPRICED_OUTPUT_PER_MILLION = max(
    prices[3] for prices in (*_ANTHROPIC_PRICES.values(), *(long for _, long in _ANTHROPIC_LONG_PROMPT.values()))
)

# Inclusive month and day ranges from the State Council's published schedules.
# 2026: https://www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm
# 2027: https://www.gov.cn/zhengce/content/202611/content_7085101.htm
_CHINESE_PUBLIC_HOLIDAYS = {
    2026: ((1, 1, 3), (2, 15, 23), (4, 4, 6), (5, 1, 5), (6, 19, 21), (9, 25, 27), (10, 1, 7)),
    2027: ((1, 1, 3), (2, 5, 13), (4, 3, 5), (5, 1, 5), (6, 9, 9), (9, 15, 15), (10, 1, 7)),
}


@lru_cache(maxsize=128)
def _deepseek_prices(model: str) -> tuple[float, float, float] | None:
    prices = _DEEPSEEK_PRICES.get(model)
    if prices is None:
        log.warning("No USD price is configured for a direct DeepSeek chat model.")
    return prices


@lru_cache(maxsize=128)
def _anthropic_prices(model: str) -> tuple[float, float, float, float] | None:
    prices = _ANTHROPIC_PRICES.get(canonical_model(model))
    if prices is None:
        log.warning(
            "No USD price is configured for Anthropic model %s; its calls count at the dearest known rate "
            "($%g in, $%g out per million tokens) toward the spend caps until dom.usage prices it.",
            model, UNPRICED_INPUT_PER_MILLION, UNPRICED_OUTPUT_PER_MILLION,
        )
    return prices


def anthropic_cost(model: str, usage: dict) -> tuple[float, bool]:
    """What a call to Anthropic's API cost, from its usage block, and whether that is an estimate: a model with no price
    in the table is counted at the dearest known rate (every prompt token as input), a call that reported no tokens at
    all cost nothing whatever the model."""
    fresh, written, read, output = (
        _tokens(usage.get(key)) or 0
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    )
    if not (fresh or written or read or output):
        return 0.0, False
    prices = _anthropic_prices(model)
    if prices is None:
        return (
            (fresh + written + read) * UNPRICED_INPUT_PER_MILLION + output * UNPRICED_OUTPUT_PER_MILLION
        ) / 1e6, True
    threshold, long_prices = _ANTHROPIC_LONG_PROMPT.get(canonical_model(model), (None, None))
    if threshold is not None and fresh + written + read > threshold:
        prices = long_prices
    rate_in, rate_write, rate_read, rate_out = prices
    return (fresh * rate_in + written * rate_write + read * rate_read + output * rate_out) / 1e6, False


def _deepseek_cost(model: str, usage: dict, started_at: datetime) -> float:
    prices = _deepseek_prices(model)
    if prices is None:
        return 0.0
    hit = _tokens(usage.get("prompt_cache_hit_tokens"))
    miss = _tokens(usage.get("prompt_cache_miss_tokens"))
    output = _tokens(usage.get("completion_tokens"))
    utc = started_at.astimezone(timezone.utc)
    holiday = any(
        utc.month == month and first <= utc.day <= last
        for month, first, last in _CHINESE_PUBLIC_HOLIDAYS.get(utc.year, ())
    )
    peak = utc.weekday() < 5 and not holiday and (1 <= utc.hour < 4 or 6 <= utc.hour < 10)
    return ((hit or 0) * prices[0] + (miss or 0) * prices[1] + (output or 0) * prices[2]) * (2 if peak else 1) / 1e6


class UsageRecorder:
    def __init__(self, store: Store, now: Callable[[], datetime] | None = None):
        self.store = store
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._unpriced: set[str] = set()  # cloud hosts already reported as answering with tokens but no cost

    async def _warn_unpriced(self, host: str) -> None:
        """A cloud provider answered with token counts but no cost, and Dom has no price for it: its calls count as $0,
        so the spend caps can't see them. The owner hears it once per host (a home-lab host is free and never named)."""
        if host in self._unpriced or self.store.owner_id is None:
            return
        self._unpriced.add(host)
        try:
            name = httpx.URL(f"http://{host}").host
        except httpx.InvalidURL:
            name = ""
        if not name or on_own_network(name):
            return
        log.warning("%s reports no cost for its calls; the spend caps count them as $0", host)
        try:
            await self.store.record_owner_event_once(
                f"unpriced-provider:{host}",
                f"{host} reports no cost for its calls, so Usage and the spend caps count them as $0 and can't pause "
                "for them. Keep an eye on its spending on the provider's own site.",
            )
        except Exception:
            log.exception("could not record the unpriced provider note for %s", host)

    async def record(
        self, kind: Kind, model: str, host: str, usage: dict | None,
        chat_id: int | None = None, fallback: bool = False, estimated: bool = False,
    ) -> int | None:
        """Record one call; returns its usage row ID, or None when recording failed. `estimated` says the cost in
        `usage` is a guess (a model with no price), kept as such beside the estimate the spend caps count."""
        try:
            data = usage if isinstance(usage, dict) else {}
            input_tokens, output_tokens, _ = token_counts(data)
            if active_redactions():
                model = redact_secrets(model)
                host = redact_secrets(host)
            from dom import turn_log  # imported here: turn_log imports this module

            trace = turn_log.current()
            job_run_id = trace.job_run_id if trace is not None and not trace.sealed and kind in ("job", "search") else None
            row = await self.store.record_usage(
                self.now().astimezone(timezone.utc).isoformat(), kind, model, host, chat_id,
                input_tokens or 0, output_tokens or 0,
                _cost(data.get("cost")), int(fallback), estimated, job_run_id=job_run_id,
            )
            if kind.startswith("studio_"):  # a media job in progress links the row, so its cost can be read back
                provenance.note(kind, model, host, row)
            turn_log.usage_recorded(row)
            return row
        except Exception:
            log.exception("could not record %s usage; the model call is unaffected", kind)
            return None

    async def record_response(
        self, response: httpx.Response | None, kind: Kind, model: str, host: str, *, fallback: bool = False,
        default_cost: float = 0.0, deepseek_started_at: datetime | None = None, anthropic: bool = False,
    ) -> float | None:
        try:
            payload = response.json() if response is not None else None
        except ValueError:
            payload = None
        request = _request.get()
        usage = response_usage(payload)
        if deepseek_started_at is not None:
            usage = {**usage, "cost": _deepseek_cost(model, usage, deepseek_started_at) if usage else 0.0}
        elif default_cost and "cost" not in usage:
            usage = {**usage, "cost": default_cost}
        estimated = False
        if anthropic:  # Anthropic's reply carries tokens, never a cost
            cost, estimated = anthropic_cost(model, usage)
            usage = {**usage, "cost": cost}
        if "cost" not in usage and any(token_counts(usage)[:2]):
            await self._warn_unpriced(host)
        if kind == "chat" and usage:
            input_tokens, output_tokens, cached_tokens = token_counts(usage)
            log.info(
                "chat call chat=%s model=%s in=%s cached=%s out=%s", request.chat_id if request else None, model,
                input_tokens, cached_tokens, output_tokens,
            )
        await self.record(
            request_kind(kind), model, host,
            usage,
            chat_id=request.chat_id if request else None, fallback=fallback, estimated=estimated,
        )
        from dom.turn_log import known_cost

        if response is None or estimated:
            return None
        reported = response_usage(payload)
        if deepseek_started_at is not None and (
            _deepseek_prices(model) is None or not all(
                _tokens(reported.get(key)) is not None
                for key in ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens")
            )
        ):
            return None
        if anthropic and not all(_tokens(reported.get(key)) is not None for key in ("input_tokens", "output_tokens")):
            return None
        return known_cost(usage.get("cost"))


class Usage(UsageRecorder):
    def _day_bounds(self, tz: ZoneInfo) -> tuple[datetime, datetime]:
        day = self.now().astimezone(tz).date()
        return datetime.combine(day, time.min, tz), datetime.combine(day + timedelta(days=1), time.min, tz)

    async def today(self, tz: ZoneInfo) -> tuple[int, float]:
        start, end = self._day_bounds(tz)
        return await self.store.usage_totals(
            start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat(),
        )

    async def today_estimated(self, tz: ZoneInfo) -> bool:
        """Whether any of today's cost is an estimate. `today` stays a bare number for the caps."""
        start, end = self._day_bounds(tz)
        return bool(await self.store.usage_estimated_kinds(
            start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat(),
        ))

    async def last_30_days(self, tz: ZoneInfo) -> tuple[list[str], list[dict]]:
        today, _ = self._day_bounds(tz)
        dates = [today + timedelta(days=offset) for offset in range(-29, 2)]
        bounds = [
            (start.date().isoformat(), start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())
            for start, end in zip(dates, dates[1:])
        ]
        return [day for day, _, _ in bounds], await self.store.usage_by_day(bounds)

    def month_bounds(self, tz: ZoneInfo) -> tuple[datetime, datetime]:
        """The calendar month that contains now, in the owner's timezone."""
        today = self.now().astimezone(tz).date()
        first = today.replace(day=1)
        following = (first + timedelta(days=32)).replace(day=1)
        return datetime.combine(first, time.min, tz), datetime.combine(following, time.min, tz)

    async def month_by_kind(self, tz: ZoneInfo) -> dict[str, float]:
        """This month's spend per kind of call. Reads the live rows, so a cost reported late counts once it is set."""
        start, end = self.month_bounds(tz)
        return await self.store.usage_cost_by_kind(
            start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat(),
        )

    async def month_by_area(self, tz: ZoneInfo) -> dict[SpendArea, float]:
        areas: dict[SpendArea, float] = dict.fromkeys(SPEND_AREAS, 0.0)
        for kind, cost in (await self.month_by_kind(tz)).items():
            areas[area_of(kind)] += cost
        return areas

    async def month_estimated_areas(self, tz: ZoneInfo) -> set[SpendArea]:
        """The areas whose spend this month includes an estimate. `month_by_area` stays bare numbers for the caps."""
        start, end = self.month_bounds(tz)
        kinds = await self.store.usage_estimated_kinds(
            start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat(),
        )
        return {area_of(kind) for kind in kinds}

    async def one_off_room(self, config: Config, area: SpendArea | None = None) -> float | None:
        """What a one-off (an event day) may still spend: the month's unused budget under the monthly cap and, when
        given, the area's own monthly limit, whichever is less. None means no limit applies."""
        tz = ZoneInfo(config.timezone)
        by_area = await self.month_by_area(tz)
        rooms = []
        if config.monthly_spend_cap_usd:
            rooms.append(config.monthly_spend_cap_usd - sum(by_area.values()))
        if area is not None and (area_cap := config.area_spend_caps_usd.get(area)):
            rooms.append(area_cap - by_area[area])
        return max(0.0, min(rooms)) if rooms else None

    async def may_spend_one_off(self, config: Config, amount: float, *, area: SpendArea | None = None) -> bool:
        """May a one-off spend `amount` USD? It draws only on the month's unused budget and never passes the monthly cap."""
        if not 0 <= amount < float("inf"):
            return False
        room = await self.one_off_room(config, area)
        return room is None or amount <= room or isclose(amount, room, rel_tol=1e-12)

    async def over_cap(
        self, config: Config, bot, *, sleep=None, area: SpendArea | None = None,
        spawn_notice: Callable[[Coroutine[None, None, None]], object] | None = None, include_daily: bool = True,
        notify_owner: bool = True,
    ) -> bool:
        """True while the daily cap, the monthly cap or `area`'s monthly limit is reached. `area` defaults to the area
        of the model request in progress, if there is one. The first time each limit trips, the owner is told once."""
        request = _request.get()
        if area is None and request is not None:
            area = area_of(request.kind)
        area_cap = config.area_spend_caps_usd.get(area, 0) if area is not None else 0
        daily, monthly = (config.daily_spend_cap_usd if include_daily else 0), config.monthly_spend_cap_usd
        if not (daily or monthly or area_cap):
            return False
        tz = ZoneInfo(config.timezone)
        day_start, day_end = self._day_bounds(tz)
        tripped: list[tuple[str, str, str, list[str]]] = []  # (notice key, owner event, notice lead, notice lines)
        if daily:
            _, spent = await self.store.usage_totals(
                day_start.astimezone(timezone.utc).isoformat(), day_end.astimezone(timezone.utc).isoformat(),
            )
            if _reached(spent, daily):
                tripped.append((day_start.date().isoformat(), (
                    f"Daily spend cap of ${daily:.2f} reached (${spent:.2f} spent). Friends' chats are paused until "
                    "midnight. Change `daily_spend_cap_usd` in config.toml."
                ), f"Daily spend cap reached: ${spent:.2f} of ${daily:.2f}", [
                    "Friends' and groups' chats pause until midnight.",
                    "Change daily_spend_cap_usd in Settings or config.toml.",
                ]))
        if monthly or area_cap:
            by_area = await self.month_by_area(tz)
            month = day_start.strftime("%Y-%m")
            if monthly and _reached(total := sum(by_area.values()), monthly):
                tripped.append((f"month:{month}", (
                    f"Monthly spend cap of ${monthly:.2f} reached (${total:.2f} spent this month). Friends' chats are "
                    "paused until the 1st. Change `monthly_spend_cap_usd` in config.toml or in Settings."
                ), f"Monthly spend cap reached: ${total:.2f} of ${monthly:.2f}", [
                    "Friends' chats and background work pause until the 1st.",
                    "Change monthly_spend_cap_usd in Settings or config.toml.",
                ]))
            if area_cap and _reached(spent := by_area[area], area_cap):
                tripped.append((f"month:{month}:{area}", (
                    f"The monthly {area} limit of ${area_cap:.2f} is reached (${spent:.2f} spent this month). "
                    f"Work in that area is paused until the 1st. Change `area_spend_caps_usd` in config.toml or in Settings."
                ), f"Monthly {area} limit reached: ${spent:.2f} of ${area_cap:.2f}", [
                    f"{area.capitalize()} work pauses until the 1st.",
                    "Change area_spend_caps_usd in Settings or config.toml.",
                ]))
        if not tripped:
            return False

        owner_id = self.store.owner_id
        if notify_owner and owner_id is not None:
            for key, event, lead, lines in tripped:
                if not await self.store.claim_spend_cap_notice(key):
                    continue

                async def notify(event: str = event, lead: str = lead, lines: list[str] = lines) -> None:
                    try:
                        from dom.notice import send_notice_to

                        await self.store.record_owner_event(event)
                        kw = {"sleep": sleep} if sleep is not None else {}
                        await send_notice_to(bot, config, owner_id, lead, lines, path=SPEND_PAGE, **kw)
                    except Exception:
                        log.exception("could not send or record the owner's spend cap notice")

                if spawn_notice is None:
                    await notify()
                else:
                    spawn_notice(notify())
        return True


SPEND_PAGE = "/app/system/spend"  # where the dashboard shows the caps, for the notice's link


def _reached(spent: float, cap: float) -> bool:
    return spent >= cap or isclose(spent, cap, rel_tol=1e-12)
