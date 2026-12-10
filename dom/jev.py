"""Client for OpenRouter's Decisions API."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from time import monotonic

import httpx

from dom import turn_log
from dom.config import Config
from dom.llm import fallback_worthy, openrouter_host
from dom.usage import UsageRecorder, check_model_allowed, request_kind

DEFAULT_BASE_URL = "https://openrouter.ai/api/alpha"  # [models.triage].base_url in the starter config
# The between-chats cut-off for a go-ahead from Jev (a follow-up fits, someone is asking for the owner, the owner's
# words answer an ask). Jev's right answers to these come back at about 0.67-0.82 (the follow-up canary live and
# Dominic Dev, Dec 2026), so 0.8 dropped real ones. Care has its own floor (dom.follow_ups.PLAIN_FLOOR).
CALIBRATED = 0.65
ENDPOINT_TIMEOUT = 8  # seconds for one endpoint's answer
DECIDE_DEADLINE = 11  # seconds for one decide() across the whole chain; past it triage fails open
COOLDOWN = 60  # seconds an endpoint that timed out or broke is passed over while a later one can answer
log = logging.getLogger("dom.jev")


class JevUnavailable(Exception):
    """The Decisions API did not return a usable response. `status` is the HTTP status of a refusal, None for a
    transport failure or an unusable answer."""

    def __init__(self, message: str = "", status: int | None = None, *, transport: bool = False):
        super().__init__(message)
        self.status = status
        self.transport = transport  # no answer at all: a timeout or a connection failure

    @property
    def broken(self) -> bool:
        """The endpoint itself is down (a timeout, a transport failure or a 5xx), so it cools down for a while."""
        return self.transport or (self.status is not None and self.status >= 500)

    @property
    def worth_fallback(self) -> bool:
        """Whether a backup endpoint may do better: not for a bad request (400), which it would refuse too."""
        return self.status is None or fallback_worthy(self.status)


def probability(answer: object, choice: str) -> float | None:
    """Jev's probability for `choice` in one answer: its per-choice probability when the answer gives one, else its
    confidence when `choice` is the pick and 0 when another is; None for a missing or malformed answer. Jev's
    confidence runs below the top probability (about 0.1 under it), so a bar meant for probabilities is stricter on
    the confidence a backup may give instead."""
    if not isinstance(answer, dict) or answer.get("type") != "choice":
        return None
    probabilities = answer.get("probabilities")
    if isinstance(probabilities, dict) and type(p := probabilities.get(choice)) in (int, float) and 0 <= p <= 1:
        return float(p)
    picked, confidence = answer.get("choice"), answer.get("confidence")
    if not isinstance(picked, str) or type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        return None
    return float(confidence) if picked == choice else 0.0


def confident(answer: object, choice: str, bar: float) -> bool:
    """Whether Jev chose `choice` with its confidence at `bar` or over: the gate automatic changes use (memory
    corrections, said reasons, pass_on, follow-ups), stricter than `probability`, so an unsure answer leaves the change
    to the owner."""
    if not isinstance(answer, dict) or answer.get("choice") != choice:
        return False
    value = answer.get("confidence")
    return type(value) in (int, float) and value >= bar


class JevClient:
    """One decisions endpoint, with the backups (triage's `[[models.triage.fallbacks]]`) asked in order when it is
    down or refuses its key. A backup's calls are recorded as fallback calls in usage and the turn log."""

    def __init__(
        self, http: httpx.AsyncClient, api_key: str, model: str, base_url: str = DEFAULT_BASE_URL,
        *, usage: UsageRecorder | None = None, fallback: bool = False, backups: Sequence[JevClient] = (),
    ):
        self.http, self.api_key, self.model = http, api_key, model
        self.usage = usage
        self.fallback = fallback
        self.backups = tuple(backups)
        self.host = httpx.URL(base_url).host
        self.url = f"{base_url.rstrip('/')}/decisions"
        self._cool_until = 0.0  # monotonic time until which decide() passes this endpoint over; 0 when it isn't

    @property
    def keys(self) -> tuple[str, ...]:
        """The key values of the whole chain, so a rotated key in .env is noticed."""
        return (self.api_key, *(backup.api_key for backup in self.backups))

    async def decide(self, state: str, questions: dict) -> dict[str, dict | None]:
        """Ask the chain in order within DECIDE_DEADLINE. An endpoint cooling down after a breakage is passed over
        while a later one remains; the last one is always asked, so a lone endpoint is never skipped."""
        chain = (self, *self.backups)
        endpoint = self
        try:
            async with asyncio.timeout(DECIDE_DEADLINE):
                for index, endpoint in enumerate(chain):
                    last = index == len(chain) - 1
                    if not last and endpoint._cooling():
                        continue
                    try:
                        return await endpoint._decide(state, questions)
                    except JevUnavailable as exc:
                        if exc.broken and not last:
                            endpoint._cool_down(exc.status or "no answer")
                        if last or not exc.worth_fallback:
                            raise
                        log.warning("decisions model %s on %s failed (%s); trying the next provider",
                                    endpoint.model, endpoint.host, exc.status or "no usable answer")
        except TimeoutError:
            if endpoint is not chain[-1]:
                endpoint._cool_down("the chain's deadline")
            log.warning("decisions chain gave no answer within %s s (last asked %s on %s); triage fails open",
                        DECIDE_DEADLINE, endpoint.model, endpoint.host)
            raise JevUnavailable("Decisions chain timed out", transport=True) from None
        raise AssertionError("unreachable: the last endpoint is always asked")

    def _cooling(self) -> bool:
        if not self._cool_until:
            return False
        if monotonic() < self._cool_until:
            return True
        self._cool_until = 0.0
        log.info("decisions model %s on %s is out of cooldown; asking it again", self.model, self.host)
        return False

    def _cool_down(self, reason: int | str) -> None:
        if not self._cool_until:
            log.warning("decisions model %s on %s cools down for %s s after %s; the next provider answers meanwhile",
                        self.model, self.host, COOLDOWN, reason)
        self._cool_until = monotonic() + COOLDOWN

    async def _decide(self, state: str, questions: dict) -> dict[str, dict | None]:
        await check_model_allowed()
        kind = request_kind("triage")
        messages = [{"role": "user", "content": {"state": state, "questions": questions}}]
        body: dict = {"model": self.model, "state": state, "questions": questions}
        if openrouter_host(self.host):
            body["provider"] = {"zdr": True}  # the account's zero-data-retention rule holds for the classifier too
        try:
            with turn_log.model_call(
                self.model, kind, messages, [], fallback=self.fallback, host=self.host, body=body, url=self.url, decision=True,
            ) as call:
                # httpx's timeout bounds each phase; this bounds the whole answer, a slow trickle included.
                async with asyncio.timeout(ENDPOINT_TIMEOUT):
                    response = await self.http.post(
                        self.url,
                        json=body,
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        timeout=ENDPOINT_TIMEOUT,
                    )
            if call is not None:
                call.received(response)
            if self.usage is not None:
                await self.usage.record_response(response, "triage", self.model, self.host, fallback=self.fallback)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise JevUnavailable("Decisions request failed", exc.response.status_code) from exc
        except (httpx.HTTPError, TimeoutError) as exc:
            raise JevUnavailable("Decisions request failed", transport=True) from exc
        except ValueError as exc:
            raise JevUnavailable("Decisions request failed") from exc

        answers = payload.get("answers") if isinstance(payload, dict) else None
        if not isinstance(answers, dict):
            raise JevUnavailable("Decisions response is missing answers")

        result = dict.fromkeys(questions)
        for key in questions:
            answer = answers.get(key)
            if isinstance(answer, dict) and answer.get("type") in ("choice", "score"):
                result[key] = answer
        return result


def decisions_client(config: Config, http: httpx.AsyncClient, usage: UsageRecorder | None = None) -> JevClient | None:
    """Triage's decisions client: `[models.triage]` and its fallbacks, in order, each whose key variable has a value.
    None when none has one: triage, and the leak checks that use it, stay off."""
    clients = []
    for index, endpoint in enumerate(config.providers("triage")):
        key = config.secret(endpoint.api_key_env) if endpoint.api_key_env else None
        if key:
            clients.append(JevClient(http, key, endpoint.model, endpoint.base_url, usage=usage, fallback=index > 0))
    if not clients:
        return None
    primary, *backups = clients
    primary.backups = tuple(backups)
    return primary
