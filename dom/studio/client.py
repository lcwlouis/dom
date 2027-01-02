"""HTTP client for the owner's local media generation service."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Callable, Literal, NamedTuple

import httpx

from dom.config import StudioConfig
from dom.studio.refusals import JobRun

log = logging.getLogger(__name__)
HEALTH_TTL = 60
AWAY_START = HEALTH_TTL + 10  # the first wait once away; each probe that fails doubles it
AWAY_MAX = 30 * 60
EARLY_PROBE_GAP = 120  # a media request may probe an away studio early, this often at most
LOST_AFTER = 30 * 60  # away this long and the owner is told
MAX_MEDIA_BYTES = 25 * 1024 * 1024
RENDER_PAUSE = 15

# What the owner's diagnostics may say about a refusal: these words only, never the studio's own text.
RefusalReason = Literal["low_memory", "worker_failed", "busy", "unavailable", "timeout", "token", "not_allowed",
                        "invalid_request", "other"]
RequestKind = Literal["health", "portrait", "voice", "photo", "video_note", "special"]
VersionState = Literal["reported", "unreported", "waiting", "away"]
RENDER_REASONS: dict[str, RefusalReason] = {
    "low-memory": "low_memory", "worker-failed": "worker_failed", "busy": "busy"}
STATUS_REASONS: dict[int, RefusalReason] = {401: "token", 403: "not_allowed", 502: "unavailable", 503: "unavailable", 504: "timeout"}


def status_reason(status: int) -> RefusalReason:
    return STATUS_REASONS.get(status) or ("invalid_request" if 400 <= status < 500 else "other")


class Refusal(NamedTuple):
    """The studio answered a request with an error status: why, for what kind of request, and when."""
    reason: RefusalReason
    request: RequestKind
    at: datetime


KIND = re.compile(r"[a-z]{1,20}")
PROBLEM = re.compile(r"(?=.{1,40}\Z)[a-z]+(?:-[a-z]+)*")


def reported_problems(health: object) -> dict[str, str] | None:
    """The last failure of each kind of worker, as short fixed codes; anything else is dropped, never the studio's own
    text. None when the studio doesn't say (it is older, or hasn't answered): unknown, not broken."""
    problems = health.get("problems") if isinstance(health, dict) else None
    if not isinstance(problems, dict):
        return None
    return {kind: code for kind, code in problems.items()
            if KIND.fullmatch(str(kind)) and isinstance(code, str) and PROBLEM.fullmatch(code)}


PROBLEM_KINDS = {"voice": "voice notes", "video": "video notes", "image": "photos", "special": "special video notes",
                 "stt": "transcription"}


def describe_problems(problems: dict[str, str]) -> list[tuple[str, str]]:
    """Each problem in the owner's words: (what can't be made, why)."""
    return [(PROBLEM_KINDS.get(kind, kind), code.replace("-", " ")) for kind, code in sorted(problems.items())]


def reported_version(health: object) -> str | None:
    """Allow only plain release numbers. Never echo a four-part address from the service."""
    version = health.get("version") if isinstance(health, dict) else None
    # The first local transcription build used the only four-part VERSION in Studio's history.
    if isinstance(version, str) and re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2}|0\.8\.6\.1", version):
        return version
    return None


async def _refusal(response: httpx.Response) -> RefusalReason | None:
    """Only a small, explicit renderer response can distinguish one failed worker from a full queue."""
    if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        return None
    if response.headers.get("content-encoding", "identity") != "identity":
        return None
    try:
        async with asyncio.timeout(0.25):
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=513):
                if len(body) + len(chunk) > 512:
                    return None
                body.extend(chunk)
            data = json.loads(body)
            for error, reason in RENDER_REASONS.items():
                if data == {"error": error}:
                    return reason
    except (ValueError, TimeoutError, httpx.HTTPError):
        pass
    return None


class StudioClient:
    def __init__(self, config: StudioConfig, token: str, http: httpx.AsyncClient,
                 clock: Callable[[], float] = monotonic):
        self.config = config
        self._http = http
        self._headers = {"Authorization": f"Bearer {token}"}
        self._clock = clock
        self._health: dict | None = None
        self._health_until = 0.0
        self._probing = False
        self._health_failures = 0  # health probes failed in a row; the second one makes the studio away
        self._away_until = 0.0
        self._away_since: datetime | None = None
        self._away_at = 0.0  # `clock()` when it went away
        self._away_wait = AWAY_START  # how long the next away stretch lasts
        self._early_at = -EARLY_PROBE_GAP  # `clock()` of the last early probe
        self._busy_until = 0.0
        self._queue_full_until = 0.0
        self._paused_until: dict[str, float] = {}
        self.jobs = JobRun()  # what came of its jobs, for the owner's note (dom.studio.refusals)
        self.last_refusal: Refusal | None = None  # for the owner's diagnostics only: nothing is decided from it

    @property
    def health(self) -> dict | None:
        # A probe in flight keeps the last good health: it expires when a probe is due, not while one is running.
        return self._health if self._probing or self._clock() < self._health_until else None

    @property
    def ready(self) -> bool:
        return self.health is not None and self._clock() >= max(self._busy_until, self._away_until)

    def can(self, kind: str) -> bool:
        return self.ready and self._clock() >= self._paused_until.get(kind, 0.0)

    @property
    def away_since(self) -> datetime | None:
        return self._away_since

    @property
    def away_for(self) -> float:
        return self._clock() - self._away_at if self._away_since is not None else 0.0

    @property
    def status(self) -> str:
        if self._away_since is not None:
            next_check = datetime.now(timezone.utc) + timedelta(seconds=max(self._away_until - self._clock(), 0.0))
            return f"away since {self._away_since:%H:%M} UTC, next check {next_check:%H:%M} UTC"
        if self._clock() < self._busy_until:
            return "busy"
        return "on" if self.ready else "away"

    @property
    def version(self) -> str | None:
        """What the last good health check said, until the studio is away: a check that is merely due changes nothing."""
        return reported_version(self._health)

    @property
    def problems(self) -> dict[str, str] | None:
        return reported_problems(self._health)

    @property
    def version_state(self) -> VersionState:
        if self._away_since is not None:
            return "away"
        if self._health is None:
            return "waiting"
        return "reported" if self.version is not None else "unreported"

    def model_for(self, worker: str) -> str:
        """The model a studio worker ("voice", "image", "video" or "special") runs, when the studio's health says."""
        models = (self.health or {}).get("models")
        model = models.get(worker) if isinstance(models, dict) else None
        return model if isinstance(model, str) and model else "local-studio"

    async def _request(self, path: str, timeout: float, *, payload: dict | None = None,
                       mime: str = "application/json") -> bytes | None:
        name = path.split("/")[0]  # the request kind (a portrait's outfit is left out of the log)
        kind = {"image": "photo", "voice": "voice", "video_note": "video_note"}.get(name)
        if kind == "video_note" and payload and payload.get("special"):
            kind = "special"
        if name != "health" and self._clock() < self._away_until:  # a health probe is `_probe`'s to schedule
            return None
        # A legacy untyped 503 pauses new jobs via ready. An admitted video may still use its portrait after a
        # failed optional still. An explicit full queue stops even that continuation.
        if kind and self._clock() < max(self._queue_full_until, self._paused_until.get(kind, 0.0)):
            return None
        try:
            async with asyncio.timeout(timeout):
                async with self._http.stream(
                    "GET" if payload is None else "POST", self.config.base_url + "/v1/" + path,
                    json=payload, headers=self._headers, timeout=timeout, follow_redirects=False,
                ) as response:
                    reason = None
                    if response.status_code == 503 and kind:
                        # A voice note may still fit after a video refusal. A full queue affects every renderer.
                        reason = await _refusal(response)
                        if reason in ("low_memory", "worker_failed"):
                            self._paused_until[kind] = self._clock() + RENDER_PAUSE
                        else:
                            self._busy_until = self._clock() + RENDER_PAUSE
                            if reason == "busy":
                                self._queue_full_until = self._busy_until
                    if not response.is_success:
                        self._note_refusal(reason, response.status_code, kind or ("health" if name == "health" else "portrait"))
                        if kind:
                            self.jobs.refused(self.last_refusal.reason)
                    response.raise_for_status()
                    if response.headers.get("content-type", "").split(";")[0].strip().lower() != mime:
                        raise ValueError("unexpected content type")
                    maximum = 64 * 1024 if mime == "application/json" else MAX_MEDIA_BYTES
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > maximum:
                            raise ValueError("response too large")
                        data.extend(chunk)
                    if not data:
                        raise ValueError("empty response")
                    if kind:
                        self.jobs.done()
                    return bytes(data)
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            # A request that cannot reach the studio finds it away at once. Health is judged by `refresh`, which waits
            # for a second failed probe. A slow render (a special note can take minutes) or a dropped stream fails
            # this one request without pausing the others.
            self._log_failure(name, "could not connect", error)
            if name != "health":
                self._go_away()
        except (httpx.TransportError, TimeoutError) as error:
            self._log_failure(name, "timed out or broke off", error)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
            self._log_failure(name, "failed", error)
        return None

    def _note_refusal(self, reason: RefusalReason | None, status: int, request: RequestKind) -> None:
        reason = reason or status_reason(status)
        self.last_refusal = Refusal(reason, request, datetime.now(timezone.utc))

    def _log_failure(self, name: str, what: str, error: BaseException | str) -> None:
        """A request failing is a WARNING, except a health probe: the first is Wi-Fi noise (INFO), and later ones are
        already counted by `_go_away` (DEBUG), so a studio that is off logs one WARNING, not one per probe."""
        level = logging.WARNING if name != "health" else logging.INFO if self._health_failures == 0 else logging.DEBUG
        log.log(level, "studio %s request %s (%s)", name, what, error if isinstance(error, str) else type(error).__name__)

    def _go_away(self) -> None:
        """The studio cannot be reached: nothing is sent until the next check, which comes twice as late as the last one,
        up to AWAY_MAX. A good probe starts the wait again."""
        if self._away_since is None:
            self._away_since, self._away_at = datetime.now(timezone.utc), self._clock()
            log.warning("studio lost: not answering, next check in %d s", self._away_wait)
        self._away_until = self._clock() + self._away_wait
        self._away_wait = min(self._away_wait * 2, AWAY_MAX)
        self._health, self._health_failures = None, 2  # the next failed probe is another stretch away, not a first

    async def refresh(self) -> None:
        if not self._clock() < max(self._health_until, self._away_until):
            await self._probe()

    async def probe_early(self) -> None:
        """A media request meets an away studio: look once now instead of waiting out the backoff, at most once every
        EARLY_PROBE_GAP seconds. A probe that fails leaves the schedule as it was."""
        if self._away_since is None or self._probing or self._clock() - self._early_at < EARLY_PROBE_GAP:
            return
        self._early_at = self._clock()  # only a probe that runs uses up the slot
        await self._probe(early=True)

    async def _probe(self, early: bool = False) -> None:
        if self._probing:
            return
        self._probing = True
        try:
            data = await self._request("health", self.config.timeouts.health)
            health = None
            if data is not None:
                try:
                    health = json.loads(data)
                    if not isinstance(health, dict):
                        raise ValueError("expected an object")
                except ValueError:
                    health = None
                    self._log_failure("health", "returned invalid JSON", "ValueError")
            if health is not None:
                if self._away_since is not None:
                    log.info("studio back after %d s", self.away_for)
                self._health, self._health_failures, self._away_since, self._away_wait = health, 0, None, AWAY_START
                self._away_until = 0.0
                self._health_until = self._clock() + HEALTH_TTL
            elif not early:
                self._health_until = self._clock() + HEALTH_TTL
                # One failed probe keeps the last good health for one more interval; two in a row, of any kind, make
                # the studio away.
                self._health_failures += 1
                if self._health_failures >= 2:
                    self._go_away()
        finally:
            self._probing = False

    async def voice(self, text: str) -> bytes | None:
        return await self._request("voice", self.config.timeouts.voice, payload={"text": text}, mime="audio/ogg")

    @property
    def takes_still(self) -> bool:
        """The studio can film a note from a fresh still (0.8.4 on); an older one only animates the portrait."""
        return bool(self.health and self.health.get("video_still"))

    async def video(self, text: str, special: bool, outfit: str | None, still: bytes | None = None) -> bytes | None:
        payload = {"text": text, "special": special}
        if outfit is not None:
            payload["outfit"] = outfit
        if still is not None and self.takes_still:  # an older studio refuses the field, so it is never sent to one
            payload["still"] = base64.b64encode(still).decode("ascii")
        timeout = self.config.timeouts.special if special else self.config.timeouts.video_notes
        return await self._request("video_note", timeout, payload=payload, mime="video/mp4")

    async def image(self, scene: str, outfit: str | None) -> bytes | None:
        payload = {"scene": scene}
        if outfit is not None:
            payload["outfit"] = outfit
        return await self._request("image", self.config.timeouts.images, payload=payload, mime="image/png")

    async def portrait(self, outfit: str) -> bytes | None:
        return await self._request(f"portrait/{outfit}", self.config.timeouts.portrait, mime="image/png")
