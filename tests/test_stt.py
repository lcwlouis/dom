import asyncio
import base64
import io
import json
import tomllib
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from types import SimpleNamespace

import httpx
import pytest

from dom import video
from dom.config import ProviderEndpoint, load_config
from dom.llm import ChatClient
from dom.media import MediaDescriber
from dom.modalities import Modalities
from dom.stt import SttClient, transcriptions_url
from dom.usage import check_model_allowed, model_request


class FakeDownload:
    def __init__(self, payload: bytes = b"OggS-fake-audio"):
        self.payload = payload
        self.calls: list[str] = []

    async def download(self, file_id: str):
        self.calls.append(file_id)
        return io.BytesIO(self.payload)


class FakeMediaClient:
    available = True

    def __init__(self, reply: str = "fallback transcript"):
        self.reply = reply
        self.calls: list[list[dict]] = []

    async def complete(self, messages, tools=()):
        self.calls.append(messages)
        return {"content": self.reply}


def test_transcriptions_url_handles_base_and_full_path():
    assert transcriptions_url("http://192.0.2.24:8000/v1") == "http://192.0.2.24:8000/v1/audio/transcriptions"
    assert transcriptions_url("http://192.0.2.24:8000/v1/") == "http://192.0.2.24:8000/v1/audio/transcriptions"
    assert transcriptions_url("http://192.0.2.24:8000/v1/audio/transcriptions") == (
        "http://192.0.2.24:8000/v1/audio/transcriptions"
    )


def test_local_stt_url_accepts_tailscale_ip_and_rejects_public_and_funnel():
    from dom.config import validate_local_stt_url

    assert validate_local_stt_url("http://100.64.0.10:8080/v1") == "http://100.64.0.10:8080/v1"
    with pytest.raises(ValueError):
        validate_local_stt_url("https://node.tailnet." + "ts.net/v1")  # .ts.net can be public Tailscale Funnel
    with pytest.raises(ValueError):
        validate_local_stt_url("https://api.openai.com/v1")


async def test_stt_client_transcribe_and_probe():
    seen = []

    def handler(request: httpx.Request):
        seen.append((str(request.url), request.headers.get("authorization"), request.content))
        return httpx.Response(200, json={"text": "  hello lah  "})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SttClient(http, "http://127.0.0.1:8000/v1", "whisper-large-v3-turbo", "tok-123", "en")
        assert await client.transcribe(b"audio-bytes", mime="audio/ogg") == "hello lah"
        assert "Answered" in await client.probe()
    assert seen[0][0] == "http://127.0.0.1:8000/v1/audio/transcriptions"
    assert seen[0][1] == "Bearer tok-123"
    assert b"whisper-large-v3-turbo" in seen[0][2] and b'name="language"' in seen[0][2]


async def test_media_describer_prefers_local_stt_and_falls_back_on_error():
    def ok_handler(request):
        return httpx.Response(200, json={"text": "local voice transcript"})

    def fail_handler(request):
        return httpx.Response(503, text="offline")

    voice = {"kind": "voice", "file_id": "v1", "file_size": 100, "mime": "audio/ogg"}
    photo = {"kind": "photo", "file_id": "p1", "file_size": 100, "mime": "image/jpeg"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as http:
        fallback = FakeMediaClient("cloud transcript")
        describer = MediaDescriber(fallback, FakeDownload(), stt=SttClient(http, "http://127.0.0.1:8000/v1"))
        assert await describer.describe(voice) == "local voice transcript"
        assert not fallback.calls
        assert await describer.describe(photo) == "cloud transcript"
        assert len(fallback.calls) == 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as http:
        fallback = FakeMediaClient("cloud fallback")
        describer = MediaDescriber(fallback, FakeDownload(), stt=SttClient(http, "http://127.0.0.1:8000/v1"))
        assert await describer.describe(voice) == "cloud fallback"
        assert len(fallback.calls) == 1


async def test_video_note_hear_uses_local_stt_and_falls_back_to_media(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(-1001, "approved")
    cloud_calls = []

    def cloud_handler(request):
        cloud_calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "cloud clip transcript"}}]})

    media_ep = ProviderEndpoint(base_url="https://openrouter.ai/api/v1", model="media-audio", input=["audio"])

    def ok_handler(request):
        assert b"clip.m4a" in request.content
        return httpx.Response(200, json={"text": "video note speech"})

    def fail_handler(request):
        raise httpx.ConnectError("mac asleep", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(cloud_handler)) as cloud_http:
        app.media_describer = MediaDescriber(ChatClient(media_ep, "fake-key", cloud_http), FakeDownload())
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as http:
            app.stt = SttClient(http, "http://127.0.0.1:8000/v1")
            sound, text = await app.dispatch.native.hear(-1001, b"m4a-bytes", background=False)
            assert (sound, text) == ("heard", "video note speech")
            assert not cloud_calls

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as http:
            app.stt = SttClient(http, "http://127.0.0.1:8000/v1")
            sound, text = await app.dispatch.native.hear(-1001, b"m4a-bytes", background=False)
            assert (sound, text) == ("heard", "cloud clip transcript")
            assert len(cloud_calls) == 1


async def test_modality_probe_expires_after_probe_ttl(make_app):
    app = make_app()
    wall = [datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)]
    mono = [100.0]
    modalities = Modalities(app.store, now=lambda: mono[0], wall=lambda: wall[0])
    ep = ProviderEndpoint(base_url="http://192.0.2.24:8080/v1", model="default")

    await modalities.remember_probe(ep, False)
    assert await modalities.lookup(ep) == frozenset()

    # After PROBE_TTL + in-memory TTL, the cached probe expires so the home server gets re-probed.
    wall[0] += timedelta(seconds=Modalities.PROBE_TTL + 1)
    mono[0] += Modalities.TTL + 1
    assert await modalities.lookup(ep) is None


async def test_modality_in_memory_cache_never_outlives_probe_ttl(make_app):
    app = make_app()
    wall = [datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)]
    mono = [100.0]
    modalities = Modalities(app.store, now=lambda: mono[0], wall=lambda: wall[0])
    ep = ProviderEndpoint(base_url="http://192.0.2.24:8080/v1", model="default")

    await modalities.remember_probe(ep, False)
    # Advance to 10s before PROBE_TTL expires and warm the in-memory cache.
    wall[0] += timedelta(seconds=Modalities.PROBE_TTL - 10)
    mono[0] += Modalities.PROBE_TTL - 10
    assert await modalities.lookup(ep) == frozenset()
    # Advancing 11s (far less than Modalities.TTL=600) must expire the in-memory cache too.
    wall[0] += timedelta(seconds=11)
    mono[0] += 11
    assert await modalities.lookup(ep) is None


async def test_voice_fallback_works_with_real_single_use_media_request_context(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(-1001, "approved")

    def fail_handler(request):
        return httpx.Response(503, text="offline")

    voice = {"kind": "voice", "file_id": "v1", "file_size": 100, "mime": "audio/ogg"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as http:
        fallback = FakeMediaClient("cloud fallback ok")
        describer = MediaDescriber(fallback, FakeDownload(), stt=SttClient(http, "http://127.0.0.1:8000/v1"))
        # Pass the real single-use asynccontextmanager from Dispatcher._media_request
        result = await describer.describe(voice, request=app.dispatch._media_request(-1001))
        assert result == "cloud fallback ok"
        assert len(fallback.calls) == 1


async def test_stt_only_video_summary_preserves_transcript_without_media_client(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(-1001, "approved")
    app.media_describer = MediaDescriber(None, FakeDownload())
    app.dispatch.native._strips[(-1001, 42, None)] = [b"fake-strip-jpeg"]
    media = {
        "kind": "video_note",
        "watched": {
            "strips": 1, "spans": [[0.0, 5.0]], "seconds": 5.0, "total": 5.0,
            "cut": False, "missing": [], "sound": "heard", "transcript": "meet at seven",
        },
    }
    summary = await app.dispatch.native._summarise(-1001, 42, media, app.dispatch._media_request(-1001))
    assert summary is not None
    assert "meet at seven" in summary


async def test_unread_media_catch_up_respects_bot_media_and_excludes_bot_documents(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(-1001, "approved")
    from dom.models import StoredMessage

    await app.store.record_new_message(StoredMessage(
        chat_id="-1001", msg_id=10, sender_user_id=333, sender_name="Bot", is_bot=True,
        role="user", visibility_scope="chat:-1001", text="[voice]",
        media_json='{"kind":"voice","file_id":"v1"}', created_at="2026-11-28T00:00:00+00:00",
    ))
    await app.store.record_new_message(StoredMessage(
        chat_id="-1001", msg_id=11, sender_user_id=333, sender_name="Bot", is_bot=True,
        role="user", visibility_scope="chat:-1001", text="[document]",
        media_json='{"kind":"document","file_id":"d1"}', created_at="2026-11-28T00:00:01+00:00",
    ))
    assert await app.store.get_unread_media_to_describe(-1001, 10, include_bots=False) == []
    got = await app.store.get_unread_media_to_describe(-1001, 10, include_bots=True)
    assert [msg_id for msg_id, _ in got] == [10]


# --- a speech-to-text server that never answers ----------------------------------------------------------------------

VOICE = {"kind": "voice", "file_id": "v1", "file_size": 100, "mime": "audio/ogg"}
PHOTO = {"kind": "photo", "file_id": "p1", "file_size": 100, "mime": "image/jpeg"}


class HeldStt:
    """A server that says nothing until the test sets `answer`; with `error`, it fails then."""

    resting = False

    def __init__(self, error: Exception | None = None):
        self.error = error
        self.started, self.answer = asyncio.Event(), asyncio.Event()
        self.running = self.most = self.calls = 0

    async def transcribe(self, audio, *, mime):
        self.calls += 1
        self.running += 1
        self.most = max(self.most, self.running)
        self.started.set()
        try:
            await self.answer.wait()
        finally:
            self.running -= 1
        if self.error:
            raise self.error
        return "local transcript"


class HeldMediaClient(FakeMediaClient):
    """A media model that answers only once `answer` is set, and counts the calls it has open at once."""

    def __init__(self):
        super().__init__("cloud description")
        self.started, self.answer = asyncio.Event(), asyncio.Event()
        self.running = self.most = 0

    async def complete(self, messages, tools=()):
        self.running += 1
        self.most = max(self.most, self.running)
        self.started.set()
        try:
            await self.answer.wait()
            return await super().complete(messages, tools)
        finally:
            self.running -= 1


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def stop(*tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize(("total", "connect"), [(60.0, 5), (2.0, 2.0)])
async def test_stt_connection_wait_is_short_and_the_transcription_keeps_its_time(total, connect):
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={"text": "hello"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await SttClient(http, "http://127.0.0.1:8000/v1", timeout=total).transcribe(b"audio")
    assert seen == [{"connect": connect, "read": total, "write": total, "pool": total}]


async def test_an_unreachable_stt_server_is_asked_again_for_the_next_voice():
    tried = []

    def handler(request):
        tried.append(request)
        if len(tried) == 1:
            raise httpx.ConnectTimeout("no answer", request=request)
        return httpx.Response(200, json={"text": "local transcript"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        cloud = FakeMediaClient("cloud transcript")
        describer = MediaDescriber(cloud, FakeDownload(), stt=SttClient(http, "http://127.0.0.1:8000/v1"))
        assert await describer.describe(VOICE) == "cloud transcript"
        assert await describer.describe(VOICE) == "local transcript"
    assert len(tried) == 2 and len(cloud.calls) == 1


async def test_a_stt_server_that_never_answers_rests_a_minute_while_the_media_model_hears(monkeypatch):
    now, tried, silent = [1000.0], [], True
    monkeypatch.setattr("dom.stt.time", SimpleNamespace(monotonic=lambda: now[0]))

    def handler(request):
        tried.append(request)
        if silent:
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json={"text": "local transcript"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        stt, cloud = SttClient(http, "http://127.0.0.1:8000/v1"), FakeMediaClient("cloud transcript")
        describer = MediaDescriber(cloud, FakeDownload(), stt=stt)
        assert [await describer.describe(VOICE) for _ in range(3)] == ["cloud transcript"] * 3
        assert len(tried) == 1  # the next two voices waited for nothing
        # With no media model to hear it, the server is all there is: asked every time.
        assert await MediaDescriber(None, FakeDownload(), stt=stt).describe(VOICE) is None
        assert len(tried) == 2
        silent = False
        now[0] += 61
        assert await describer.describe(VOICE) == "local transcript"
        assert not stt.resting and len(cloud.calls) == 3


async def test_a_clip_skips_a_resting_stt_server_only_when_the_media_model_hears(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(-1001, "approved")
    tried = []

    def stt_handler(request):
        tried.append(request)
        raise httpx.ReadTimeout("no answer", request=request)

    def cloud_handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "cloud clip transcript"}}]})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(stt_handler)) as http,
        httpx.AsyncClient(transport=httpx.MockTransport(cloud_handler)) as cloud_http,
    ):
        app.stt = SttClient(http, "http://127.0.0.1:8000/v1")
        for takes, asked in (("audio", 1), ("audio", 1), ("image", 2)):
            endpoint = ProviderEndpoint(base_url="https://openrouter.ai/api/v1", model=f"media-{takes}", input=[takes])
            app.media_describer = MediaDescriber(ChatClient(endpoint, "fake-key", cloud_http), FakeDownload())
            heard = await app.dispatch.native.hear(-1001, b"m4a-bytes", background=False)
            assert heard == (("heard", "cloud clip transcript") if takes == "audio" else ("not transcribed", None))
            assert len(tried) == asked


@pytest.mark.parametrize("picture", ["photo", "sticker", "desktop"])
async def test_a_silent_stt_server_does_not_hold_up_pictures(picture):
    stt, media = HeldStt(), FakeMediaClient("a cat")
    describer = MediaDescriber(media, FakeDownload(), stt=stt)
    voice = asyncio.create_task(describer.describe(VOICE))
    await stt.started.wait()
    look = asyncio.create_task({
        "photo": lambda: describer.describe(PHOTO),
        "sticker": lambda: describer.describe_sticker({**PHOTO, "kind": "sticker", "mime": "image/webp"}),
        "desktop": lambda: describer.describe_desktop(b"png bytes"),
    }[picture]())
    try:
        await settle()
        assert look.done() and look.result() == "a cat"
        assert not voice.done()
        stt.answer.set()
        assert await voice == "local transcript"
        assert len(media.calls) == 1  # the voice never went to the cloud
    finally:
        await stop(voice, look)


async def test_voices_still_go_to_the_stt_server_one_at_a_time():
    stt, bot = HeldStt(), FakeDownload()
    describer = MediaDescriber(FakeMediaClient(), bot, stt=stt)
    voices = [asyncio.create_task(describer.describe(VOICE)) for _ in range(3)]
    await stt.started.wait()
    await settle()
    assert stt.calls == 1 and len(bot.calls) == 1  # the others are not even downloaded
    stt.answer.set()
    assert await asyncio.gather(*voices) == ["local transcript"] * 3
    assert stt.most == 1 and stt.calls == 3


async def test_a_voice_that_falls_back_waits_for_the_media_model_to_be_free():
    stt, media = HeldStt(httpx.ReadTimeout("silent")), HeldMediaClient()
    describer = MediaDescriber(media, FakeDownload(), stt=stt)
    voice = asyncio.create_task(describer.describe(VOICE))
    await stt.started.wait()
    photo = asyncio.create_task(describer.describe(PHOTO))
    try:
        await settle()
        assert media.running == 1  # the photo is with the media model
        stt.answer.set()
        await settle()
        assert not voice.done() and media.running == 1
        media.answer.set()
        assert await asyncio.gather(voice, photo) == ["cloud description"] * 2
        assert media.most == 1 and len(media.calls) == 2
    finally:
        await stop(voice, photo)


async def test_without_an_stt_server_one_file_is_held_at_a_time():
    media, bot = HeldMediaClient(), FakeDownload()
    describer = MediaDescriber(media, bot)
    tasks = [asyncio.create_task(describer.describe(item)) for item in (PHOTO, VOICE, PHOTO, VOICE)]
    await media.started.wait()
    await settle()
    assert len(bot.calls) == 1
    media.answer.set()
    assert await asyncio.gather(*tasks) == ["cloud description"] * 4
    assert media.most == 1


@pytest.mark.parametrize("when", ["transcribing", "queued", "falling back"])
async def test_cancelling_a_voice_frees_its_place(when):
    stt, media = HeldStt(httpx.ReadTimeout("silent") if when == "falling back" else None), HeldMediaClient()
    describer = MediaDescriber(media, FakeDownload(), stt=stt)
    first = asyncio.create_task(describer.describe(VOICE))
    await stt.started.wait()
    second = asyncio.create_task(describer.describe(VOICE))
    await settle()
    if when == "falling back":
        photo = asyncio.create_task(describer.describe(PHOTO))
        await settle()
        stt.answer.set()
        await settle()  # the first voice now waits for the photo's model call
        await stop(first, second)
        media.answer.set()
        assert await photo == "cloud description"
        stt.error = None
    else:
        await stop(*((first,) if when == "transcribing" else (second, first)))
        stt.answer.set()
        if when == "transcribing":
            assert await second == "local transcript"
    media.answer.set()
    assert await asyncio.wait_for(describer.describe(VOICE), 1) == "local transcript"
    assert await asyncio.wait_for(describer.describe(PHOTO), 1) == "cloud description"


@pytest.mark.parametrize("single_use", [True, False])
async def test_a_voice_withdrawn_while_it_waits_to_fall_back_is_not_sent_to_the_media_model(single_use):
    allowed, sent = [True], []

    async def may_send():
        return allowed[0]

    @asynccontextmanager
    async def request():
        with model_request("media", -1001, may_send):
            await check_model_allowed()
            yield

    def cloud(req):
        sent.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": "cloud transcript"}}]})

    stt = HeldStt(httpx.ReadTimeout("silent"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(cloud)) as http:
        endpoint = ProviderEndpoint(base_url="https://openrouter.ai/api/v1", model="media-audio", input=["audio"])
        hold = asyncio.Event()
        reading = asyncio.Event()

        class Reader:
            async def complete(self, messages, tools, *, once=False):
                reading.set()
                await hold.wait()
                return {"content": "a cat"}

        async def reader(size=None):
            return Reader()

        describer = MediaDescriber(ChatClient(endpoint, "fake-key", http), FakeDownload(), stt=stt, image_reader=reader)
        voice = asyncio.create_task(describer.describe(VOICE, request=request() if single_use else request))
        await stt.started.wait()
        photo = asyncio.create_task(describer.describe(PHOTO))
        try:
            await asyncio.wait_for(reading.wait(), 1)
            stt.answer.set()
            await settle()
            allowed[0] = False
            hold.set()
            assert await photo == "a cat"
            assert await voice is None and not sent
        finally:
            await stop(voice, photo)


# --- sound the media model can read ----------------------------------------------------------------------------------

CLIPS = files("dom")
needs_ffmpeg = pytest.mark.skipif(video.ffmpeg() is None, reason="ffmpeg is not installed")


def sent_audio(messages):
    [part] = [part["input_audio"] for part in messages[0]["content"] if part["type"] == "input_audio"]
    return part["format"], base64.b64decode(part["data"])


def is_mp3(data: bytes) -> bool:
    return data[:3] == b"ID3" or data[0] == 0xFF and data[1] & 0xE0 == 0xE0


@needs_ffmpeg
async def test_a_telegram_voice_note_reaches_the_media_model_as_mp3():
    """The production failure: speech-to-text refused, then the media model answered 400 to every Ogg voice note."""
    ogg = CLIPS.joinpath("selftest_clip.ogg").read_bytes()
    media = FakeMediaClient("cloud transcript")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503, json={}))) as http:
        describer = MediaDescriber(media, FakeDownload(ogg), stt=SttClient(http, "http://127.0.0.1:8000/v1"))
        assert await describer.describe(VOICE) == "cloud transcript"
        assert await describer.describe(VOICE, request=lambda: nullcontext()) == "cloud transcript"
    assert len(media.calls) == 2
    for call in media.calls:
        kind, data = sent_audio(call)
        assert kind == "mp3" and is_mp3(data)


@needs_ffmpeg
async def test_speech_to_text_still_gets_the_voice_note_as_it_came():
    ogg, bodies = CLIPS.joinpath("selftest_clip.ogg").read_bytes(), []

    def heard(request):
        bodies.append(request.content)
        return httpx.Response(200, json={"text": "testing"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(heard)) as http:
        describer = MediaDescriber(FakeMediaClient(), FakeDownload(ogg), stt=SttClient(http, "http://127.0.0.1:8000/v1"))
        assert await describer.describe(VOICE) == "testing"
    assert ogg in bodies[0]


@needs_ffmpeg
async def test_a_clips_sound_reaches_the_media_model_as_mp3(make_app, tmp_path):
    clip = tmp_path / "clip.m4a"
    wav = tmp_path / "clip.wav"
    wav.write_bytes(CLIPS.joinpath("selftest_clip.wav").read_bytes())
    assert (await video._run(video.ffmpeg(), "-i", str(wav), "-c:a", "aac", str(clip)))[0] == 0
    app = make_app()
    await app.store.set_chat_auth_status(-1001, "approved")
    seen = []

    def cloud(request):
        seen.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "testing one two three"}}]})

    endpoint = ProviderEndpoint(base_url="https://openrouter.ai/api/v1", model="media-audio", input=["audio"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(cloud)) as http:
        app.media_describer = MediaDescriber(ChatClient(endpoint, "fake-key", http), FakeDownload())
        assert await app.dispatch.native.hear(-1001, clip.read_bytes(), background=False) == ("heard", "testing one two three")
    kind, data = sent_audio(seen[0])
    assert kind == "mp3" and is_mp3(data)


async def test_sound_is_sent_as_it_came_when_it_cannot_be_converted(monkeypatch):
    assert await video.as_mp3("audio/ogg", b"not audio at all") == ("audio/ogg", b"not audio at all")
    ogg = CLIPS.joinpath("selftest_clip.ogg").read_bytes()
    monkeypatch.setattr(video, "ffmpeg", lambda: None)
    assert await video.as_mp3("audio/ogg", ogg) == ("audio/ogg", ogg)


async def test_sound_models_already_take_is_left_alone(monkeypatch):
    async def never(*args, **kwargs):
        raise AssertionError("ffmpeg must not run")

    monkeypatch.setattr(video, "_run", never)
    for mime in ("audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp3", "audio/flac", "audio/amr"):
        assert await video.as_mp3(mime, b"sound") == (mime, b"sound")


@needs_ffmpeg
async def test_a_playlist_sent_as_a_voice_note_is_not_followed(tmp_path):
    """The file's reader is fixed, so a stranger's playlist can't make ffmpeg open another file on this machine."""
    other = tmp_path / "private.wav"
    other.write_bytes(CLIPS.joinpath("selftest_clip.wav").read_bytes())
    for body in (f"ffconcat version 1.0\nfile '{other}'\n", f"#EXTM3U\n#EXTINF:1,\nfile://{other}\n#EXT-X-ENDLIST\n"):
        for mime in ("audio/ogg", "audio/mp4", "audio/webm"):
            assert await video.as_mp3(mime, body.encode()) == (mime, body.encode())
