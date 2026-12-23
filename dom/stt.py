"""OpenAI-compatible speech-to-text client for a local STT server (whisper.cpp, mlx-whisper, faster-whisper)."""

from __future__ import annotations

import logging
import struct
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from dom.llm import CONNECT_TIMEOUT_SECONDS
from dom.studio.client import RENDER_REASONS, status_reason
from dom.studio.refusals import JobRun
from dom.usage import UsageRecorder, on_own_network

if TYPE_CHECKING:
    from dom.config import Config

log = logging.getLogger("dom.stt")

REST_SECONDS = 60.0  # a server that took a voice and never answered isn't asked first again for this long

_EXTENSIONS = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
}


def _silent_wav(seconds: float = 0.2, sample_rate: int = 16000) -> bytes:
    """A tiny valid 16 kHz mono 16-bit PCM WAV of silence, used only for the dashboard's Test button."""
    frames = max(1, int(seconds * sample_rate))
    data = b"\x00\x00" * frames
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(data), b"WAVE",
        b"fmt ", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16,
        b"data", len(data),
    )
    return header + data


def transcriptions_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/audio/transcriptions"):
        return clean
    return f"{clean}/audio/transcriptions"


def _refusal(response: httpx.Response) -> str:
    """Why a server said no, in the studio's words when it is one."""
    try:
        said = response.json()
    except ValueError:
        said = None
    return next((reason for error, reason in RENDER_REASONS.items() if said == {"error": error}), None) or status_reason(
        response.status_code)


class SttClient:
    """POST audio bytes to an OpenAI-compatible `/audio/transcriptions` endpoint."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        model: str = "whisper-1",
        api_key: str | None = None,
        language: str = "",
        *,
        usage: UsageRecorder | None = None,
        timeout: float = 60.0,
    ):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.url = transcriptions_url(self.base_url)
        self.host = (urlsplit(self.url).hostname or "").lower()
        self.model = model or "whisper-1"
        self.api_key = api_key or None
        self.language = language.strip()
        self.usage = usage
        self.timeout = timeout
        self._rests_until = 0.0  # time.monotonic()
        self.jobs = JobRun()  # what came of its jobs, should the studio be the server (dom.studio.refusals)

    @property
    def resting(self) -> bool:
        """It just took a voice and never answered, so a caller with a media model should ask that one straight away.
        Only a hint: `transcribe` still tries, for a caller with nothing else."""
        return time.monotonic() < self._rests_until

    async def transcribe(self, audio: bytes, *, mime: str = "audio/ogg", filename: str | None = None) -> str:
        """Transcribe `audio` and return the text (empty string when the server hears no speech).
        Raises on network, HTTP or unexpected payload errors so the caller can fall back to `[models.media]`."""
        clean_mime = mime.partition(";")[0].strip().lower() or "audio/ogg"
        ext = _EXTENSIONS.get(clean_mime, ".ogg")
        name = filename or f"audio{ext}"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data: dict[str, str] = {"model": self.model}
        if self.language:
            data["language"] = self.language
        try:
            response = await self.http.post(
                self.url,
                headers=headers,
                data=data,
                files={"file": (name, audio, clean_mime)},
                # A server that is off or asleep is given up on fast; one that answered keeps the time to transcribe.
                timeout=httpx.Timeout(self.timeout, connect=min(self.timeout, CONNECT_TIMEOUT_SECONDS)),
            )
        except (httpx.ReadTimeout, httpx.WriteTimeout):
            # The whole wait was spent. One that can't be reached fails in seconds, so it is simply asked again next time.
            self._rests_until = time.monotonic() + REST_SECONDS
            raise
        self._rests_until = 0.0  # it answers, even when it refuses this one
        if not response.is_success:
            self.jobs.refused(_refusal(response))
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").lower()
        if "json" in content_type or response.text.lstrip().startswith("{"):
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
                raise ValueError("STT server returned an unexpected JSON payload")
            text = payload["text"].strip()
        else:
            text = response.text.strip()
        self.jobs.done()
        if self.usage is not None and not on_own_network(self.host):
            try:
                await self.usage.record_response(response, "media", self.model, self.host)
            except Exception:
                log.debug("could not record STT usage", exc_info=True)
        return text

    async def probe(self) -> str:
        """Send a 0.2s silent WAV to verify the endpoint accepts transcription requests. Returns a short status note."""
        text = await self.transcribe(_silent_wav(), mime="audio/wav", filename="probe.wav")
        return f"Answered ({text[:40]!r})" if text else "Answered (silence)"


def stt_client(config: Config, http: httpx.AsyncClient, usage: UsageRecorder | None = None) -> SttClient | None:
    """The `[stt]` route's client, or None when it is not set up."""
    settings = config.stt
    if not settings.configured:
        return None
    key = config.secret(settings.api_key_env) if settings.api_key_env else None
    return SttClient(http, settings.base_url, settings.model, key, settings.language, usage=usage)
