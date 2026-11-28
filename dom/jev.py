"""Client for OpenRouter's Decisions API."""

from __future__ import annotations

import logging
from collections.abc import Sequence

import httpx

from dom import turn_log
from dom.config import Config
from dom.llm import fallback_worthy, openrouter_host
from dom.usage import UsageRecorder, check_model_allowed, request_kind

DEFAULT_BASE_URL = "https://openrouter.ai/api/alpha"  # [models.triage].base_url in the starter config
log = logging.getLogger("dom.jev")


class JevUnavailable(Exception):
    """The Decisions API did not return a usable response. `status` is the HTTP status of a refusal, None for a
    transport failure or an unusable answer."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def worth_fallback(self) -> bool:
        """Whether a backup endpoint may do better: not for a bad request (400), which it would refuse too."""
        return self.status is None or fallback_worthy(self.status)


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

    @property
    def keys(self) -> tuple[str, ...]:
        """The key values of the whole chain, so a rotated key in .env is noticed."""
        return (self.api_key, *(backup.api_key for backup in self.backups))

    async def decide(self, state: str, questions: dict) -> dict[str, dict | None]:
        try:
            return await self._decide(state, questions)
        except JevUnavailable as exc:
            failure = exc
        for backup in self.backups:
            if not failure.worth_fallback:
                break
            log.warning("decisions model %s on %s failed (%s); trying the next provider",
                        self.model, self.host, failure.status or "no usable answer")
            try:
                return await backup._decide(state, questions)
            except JevUnavailable as exc:
                failure = exc
        raise failure

    async def _decide(self, state: str, questions: dict) -> dict[str, dict | None]:
        await check_model_allowed()
        kind = request_kind("triage")
        messages = [{"role": "user", "content": {"state": state, "questions": questions}}]
        body: dict = {"model": self.model, "state": state, "questions": questions}
        if openrouter_host(self.host):
            body["provider"] = {"zdr": True}  # the account's zero-data-retention rule holds for the classifier too
        try:
            with turn_log.model_call(
                self.model, kind, messages, [], fallback=self.fallback, host=self.host, body=body, url=self.url,
            ) as call:
                response = await self.http.post(
                    self.url,
                    json=body,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=8,
                )
            if call is not None:
                call.received(response)
            if self.usage is not None:
                await self.usage.record_response(response, "triage", self.model, self.host, fallback=self.fallback)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise JevUnavailable("Decisions request failed", exc.response.status_code) from exc
        except (httpx.HTTPError, ValueError) as exc:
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
