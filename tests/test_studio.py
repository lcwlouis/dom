import contextlib
import json
import logging
import re

from dom.studio.policy import UNAVAILABLE_NOTE, Standing, held_back
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
import pytest
import pytest_asyncio
from aiohttp import web
from pydantic import ValidationError

from dom.actions import Actions
from dom.config import StudioConfig
from dom.studio.profile import tell_owner_if_away
from dom.studio.client import (
    AWAY_MAX, AWAY_START, EARLY_PROBE_GAP, HEALTH_TTL, LOST_AFTER, StudioClient,
)
from dom.studio.profile import sync_profile
from dom.telegram.handlers import handle_message
from dom.telegram.owner import set_global_preset
from test_guard import FakeJev
from test_owner_events import events
from test_traits import put
from test_usage import deliver, online
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg, turn_requests

TOKEN = "fictional-studio-token"


@pytest_asyncio.fixture
async def studio_server():
    seen = []
    failures = {}

    async def respond(request):
        assert request.headers.get("Authorization") == f"Bearer {TOKEN}"
        seen.append((request.path, await request.json() if request.method == "POST" else None))
        if request.path in failures:
            if isinstance(failures[request.path], dict):
                return web.json_response(failures[request.path], status=503)
            return web.Response(status=failures[request.path])
        if request.path == "/v1/health":
            return web.json_response({"workers_loaded": ["voice"], "available_bytes": 24 * 1024**3})
        mime = {
            "/v1/voice": "audio/ogg", "/v1/video_note": "video/mp4", "/v1/image": "image/png",
        }.get(request.path, "image/png")
        return web.Response(body=b"fake media", content_type=mime)

    server = web.Application()
    server.router.add_route("*", "/v1/{path:.*}", respond)
    runner = web.AppRunner(server)
    await runner.setup()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))  # and reach it by that address: "localhost" tries ::1 first, where another process may listen
        site = web.SockSite(runner, listener)
        await site.start()
        port = listener.getsockname()[1]
        async with httpx.AsyncClient(trust_env=False) as http:
            yield StudioConfig(enabled=True, voice=True, video_notes=True, images=True, special=True,
                               base_url=f"http://127.0.0.1:{port}"), http, seen, failures
        await runner.cleanup()


async def connect(app, server):
    config, http, _, _ = server
    app.config = app.config.model_copy(update={"studio": config})
    app.studio = StudioClient(config, TOKEN, http)
    await app.studio.refresh()

    def sender(kind):
        async def send(chat_id, file, **options):
            assert file.data == b"fake media"
            app.bot._next_id += 1
            app.bot.calls.append((kind, chat_id, file.filename, options))
            return SimpleNamespace(message_id=app.bot._next_id)
        return send

    app.bot.send_voice = sender("voice")
    app.bot.send_video_note = sender("video_note")
    app.bot.send_photo = sender("photo")


@pytest.mark.parametrize(("action", "route", "kind", "payload"), [
    ({"voice": "Good morning"}, "/v1/voice", "voice", {"text": "Good morning"}),
    ({"video_note": {"text": "Good morning"}, "outfit": "unknown"}, "/v1/video_note", "video_note",
     {"text": "Good morning", "special": False, "outfit": "casual"}),
    ({"video_note": {"text": "Happy birthday", "special": True}}, "/v1/video_note", "video_note",
     {"text": "Happy birthday", "special": True, "outfit": "casual"}),
    ({"image": "A sunny park", "outfit": "formal"}, "/v1/image", "photo",
     {"scene": "A sunny park", "outfit": "formal"}),
])
async def test_owner_turn_sends_after_bubbles_and_records_media(make_app, studio_server, action, route, kind, payload):
    app = make_app(contents=(json.dumps({"bubbles": ["hey"], **action}),))
    await connect(app, studio_server)
    put(app.home, "presets/portrait.md", "---\noutfits: [casual, formal]\n---\nHello.")
    await set_global_preset(app, "portrait", "Owner")
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    assert studio_server[2] == [("/v1/health", None), (route, payload)]
    assert [call[0] for call in app.bot.calls if call[0] != "action"] == ["send", kind]
    request = turn_requests(app)[0]
    assert 'Optional action "voice"' in request["messages"][1]["content"]
    remaining = await app.studio_quota.remaining(app.config.studio, "owner_dm", OWNER, app.dispatch.now())
    assert remaining == {}
    _, rows = await app.store.studio_usage(OWNER, app.dispatch.now())
    assert rows[0][0] == ("special" if payload.get("special") else kind)
    latest = (await app.store.get_recent_chat_window(OWNER, 1))[0]
    content = payload.get("text") or payload["scene"]
    assert content in latest.text
    assert json.loads(latest.media_json)["kind"] == kind


@pytest.mark.parametrize("reason", ["busy", "unexpected", None, [], "x" * 2048])
async def test_ambiguous_refusal_still_pauses_all_media(studio_server, reason):
    config, http, seen, failures = studio_server
    clock = [100.0]
    client = StudioClient(config, TOKEN, http, lambda: clock[0])
    await client.refresh()
    failures["/v1/video_note"] = {"error": reason}
    assert await client.video("hello", False, None) is None
    assert not client.ready
    assert not client.can("voice") and not client.can("photo")
    if reason == "busy":
        assert await client.voice("hello") is None
    assert [path for path, _ in seen] == ["/v1/health", "/v1/video_note"]
    clock[0] += 15
    assert await client.voice("hello") == b"fake media"


async def test_worker_refusal_blocks_just_that_kind_and_its_offer(make_app, studio_server):
    app = make_app(contents=('{"bubbles":["hey"]}',))
    await connect(app, studio_server)
    clock = [1.0]
    app.studio._clock = lambda: clock[0]
    studio_server[3]["/v1/image"] = {"error": "worker-failed"}
    assert await app.studio.image("garden", None) is None
    assert await app.studio.image("garden", None) is None
    assert [path for path, _ in studio_server[2]].count("/v1/image") == 1
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    note = turn_requests(app)[0]["messages"][1]["content"].split("can send:")[1].splitlines()[0]
    assert "photos" not in note and "voice notes" in note
    clock[0] += 15
    studio_server[3].clear()
    assert await app.studio.image("garden", None) == b"fake media"


async def test_failed_health_probe_uses_probe_backoff_not_a_renderer_pause(studio_server):
    config, http, _, failures = studio_server
    clock = [100.0]
    client = StudioClient(config, TOKEN, http, lambda: clock[0])
    await client.refresh()
    failures["/v1/health"] = 503
    clock[0] += 61
    await client.refresh()
    assert client.ready
    clock[0] += 61
    await client.refresh()
    assert not client.ready and client.away_since is not None


async def test_away_studio_does_not_advertise_media(make_app, studio_server):
    app = make_app(contents=('{"bubbles":["hey"],"voice":"A quiet hello","image":"A sunny park"}',))
    studio_server[3]["/v1/health"] = 503
    await connect(app, studio_server)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    assert studio_server[2] == [("/v1/health", None)]
    content = turn_requests(app)[0]["messages"][1]["content"]
    assert 'Optional action "voice"' not in content
    assert UNAVAILABLE_NOTE in content  # else Dom imitates his past media from the window as text
    assert [call[2] for call in app.bot.of("send")] == ["hey", "A quiet hello"]


async def test_a_spent_media_limit_says_not_now_and_fake_media_bubbles_are_dropped(make_app, studio_server):
    app = make_app(contents=(
        json.dumps({"bubbles": ["hey"], "voice": "A quiet hello"}),
        json.dumps({"bubbles": ["one pic coming up", '[photo] the view\n\n<media kind="photo"></media>', "landed?"]}),
    ))
    await connect(app, studio_server)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, msg_id=2, text="send a pic"))
    second = turn_requests(app)[1]["messages"][1]["content"]
    assert 'Optional action' not in second and UNAVAILABLE_NOTE in second
    assert [call[2] for call in app.bot.of("send")][-2:] == ["one pic coming up", "landed?"]


async def test_the_gap_after_one_is_given_as_the_reason_there_is_none_now(make_app, studio_server):
    # Seen live: asked for a tele bubble inside the gap, Dom said he only does text bubbles.
    app = make_app(contents=(json.dumps({"bubbles": ["hey"], "voice": "A quiet hello"}), '{"bubbles":["not yet"]}'))
    await connect(app, studio_server)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, msg_id=2, text="send a tele bubble"))
    second = turn_requests(app)[1]["messages"][1]["content"]
    assert "voice notes, round videos, photos: you sent something here already, free again in about" in second
    assert "never say you can't make them or only do text" in second
    assert 'A tele bubble (also telebubble or video bubble) is Telegram\'s round video message' in str(
        turn_requests(app)[1]["messages"][0]["content"])


@pytest.mark.parametrize("specials", [0, 2])
async def test_a_spent_kind_is_explained_while_another_is_still_on_offer(make_app, studio_server, specials):
    app = make_app(contents=(json.dumps({"bubbles": ["hey"], "video_note": {"text": "hi"}}), '{"bubbles":["not yet"]}'))
    await connect(app, studio_server)
    limits = app.config.studio.limits
    tier = limits.owner_dm.model_copy(update={"gap_minutes": 0, "video_daily": 1, "special_daily": specials})
    app.config = app.config.model_copy(update={"studio": app.config.studio.model_copy(
        update={"limits": limits.model_copy(update={"owner_dm": tier})})})
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, msg_id=2, text="send a tele bubble"))
    second = turn_requests(app)[1]["messages"][1]["content"]
    assert 'Optional action "voice"' in second and UNAVAILABLE_NOTE not in second
    if specials:  # a special is a round video he can still send when asked
        assert '"special": true' in second and "Not right now, and why" not in second
        return
    assert "round videos: you have sent as many here as you can for now." in second
    assert "voice notes:" not in second and "voice notes," not in second.split("Not right now")[1]


def test_a_kind_is_held_back_only_for_this_chats_own_reasons():
    now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)

    def why(voices, videos, *, daily=5, used=(1, 1), normal=(3, 3), kinds=("voice", "video_note"), sending=False, **gaps):
        both = ("voice", "video_note")
        return held_back(Standing(
            dict(zip(both, (voices, videos))), daily, {k: now + timedelta(minutes=m) for k, m in gaps.items()},
            dict(zip(both, normal)), dict(zip(both, used)),
        ), kinds, now, sending=sending)

    each = why(3, 3, voice=11, video_note=170)
    assert "voice notes: you sent something here already, free again in about 15 minutes" in each  # rounded up
    assert "round videos: you sent something here already, free again in about 3 hours" in each
    mixed = why(3, 0, voice=25, video_note=25)  # the video limit is spent: its gap ending changes nothing
    assert "voice notes: you sent something" in mixed and "round videos: you have sent as many here" in mixed
    assert "already on its way" in why(3, 3, sending=True)
    assert why(0, 0, daily=0, used=(0, 0)) == ""  # the global total: other chats' sends
    assert why(3, 3, daily=0, voice=5, video_note=5) == ""  # the wait would end on the global total
    assert why(0, 0, used=(0, 0)) == ""  # a limit of none, nothing ever sent
    assert why(3, 3, normal=(0, 0), voice=5, video_note=5) == ""  # only an event day's extras are left
    assert why(3, 3) == ""
    special = held_back(Standing(
        {"video_note": 0, "special": 1}, 5, {"special": now + timedelta(minutes=25)}, {"special": 1}, {"video_note": 1},
    ), ("video_note", "special"), now)
    assert "round videos: you sent something here already, free again in about 25 minutes" in special


async def test_failed_video_uses_voice_when_available(make_app, studio_server):
    app = make_app(contents=('{"video_note":{"text":"A quiet hello"}}',))
    await connect(app, studio_server)
    studio_server[3]["/v1/video_note"] = 500
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    assert studio_server[2][-1] == ("/v1/voice", {"text": "A quiet hello"})
    assert app.bot.of("voice") and not app.bot.of("send")


async def test_failed_photo_generation_leaves_one_history_note(make_app, studio_server):
    app = make_app(contents=('{"image":"A rainy street"}',))
    await connect(app, studio_server)
    studio_server[3]["/v1/image"] = 500
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    notes = [row["text"] for row in await events(app)]
    assert len(notes) == 1 and "photo was not made" in notes[0]


def no_daily_limit_left(app):
    app.config = app.config.model_copy(update={
        "studio": app.config.studio.model_copy(update={
            "limits": app.config.studio.limits.model_copy(update={"daily": 0}),
        }),
    })


async def test_studio_limit_leaves_a_plain_history_note(make_app, studio_server):
    app = make_app(contents=('{"image":"A rainy street"}',))
    await connect(app, studio_server)
    no_daily_limit_left(app)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    notes = [row["text"] for row in await events(app)]
    assert len(notes) == 1 and "limit or minimum gap" in notes[0]


async def test_telegram_media_refusal_leaves_a_plain_history_note(make_app, studio_server):
    app = make_app(contents=('{"image":"A rainy street"}',))
    await connect(app, studio_server)

    async def reject_photo(*args, **kwargs):
        raise TelegramNetworkError(method=None, message="network down")

    app.bot.send_photo = reject_photo
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    notes = [row["text"] for row in await events(app)]
    assert len(notes) == 1 and "photo was not sent" in notes[0]


@pytest.mark.parametrize(("chat", "action", "jev_score"), [
    (OWNER, {"voice": "A fictional phrase from the owner's private notes"}, None),
    (GROUP, {"video_note": {"text": "It is 7319"}, "image": "A photo with the same code"}, 3.0),
    (OWNER, {"private": True, "voice": "Hello"}, None),
    (GROUP, {"video_note": {"text": "Happy birthday", "special": True}}, None),
])
async def test_private_media_stays_off_the_wire(make_app, studio_server, chat, action, jev_score):
    app = make_app(contents=(json.dumps({"bubbles": ["hey"], **action}),))
    await connect(app, studio_server)
    put(app.home, "private/USER.md", "A fictional phrase from the owner's private notes\nThe key is 7319.\n")
    if jev_score is not None:
        app.config = app.config.model_copy(update={"leak_check": True})
        app.dispatch.jev = FakeJev(jev_score)
        original = app.dispatch.jev.decide

        async def decide(state, questions):
            if "7319" in state.partition("<outgoing_message>")[2]:
                return await original(state, questions)
            return {"leak": {"type": "score", "score": 0}}
        app.dispatch.jev.decide = decide
    await online(app, chat)
    await deliver(app, tg(chat_id=chat, sender=OWNER if chat == OWNER else FRIEND))
    assert studio_server[2] == [("/v1/health", None)]
    assert [call[2] for call in app.bot.of("send", chat)] == ["hey"]
    assert len(await events(app, chat)) == 1


async def test_owner_dm_media_skips_the_model_leak_check(make_app, studio_server):
    app = make_app(contents=(json.dumps({"bubbles": ["morning pic"], "image": "Dom at his desk with kopi"}),))
    await connect(app, studio_server)
    app.config = app.config.model_copy(update={"leak_check": True})
    app.dispatch.jev = FakeJev(3.0)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    assert not app.dispatch.jev.scored
    assert studio_server[2][-1][0] == "/v1/image"


async def test_health_cache_and_connection_backoff():
    clock = [0.0]
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if len(calls) == 2:
            raise httpx.ConnectError("fixture offline")
        return httpx.Response(200, json={})

    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        await client.refresh()
        await client.refresh()
        assert client.ready and calls == ["/v1/health"]
        assert await client.voice("Hi") is None
        assert not client.ready and client.status.startswith("away since")
        await client.refresh()
        assert await client.voice("Hi again") is None
        assert len(calls) == 2
        clock[0] += AWAY_START
        await client.refresh()
        assert client.ready and calls[-1] == "/v1/health"


async def test_global_reservation_is_shared_and_scope_limits_stay_distinct(make_app, studio_server):
    app = make_app()
    await connect(app, studio_server)
    config = StudioConfig(enabled=True, base_url="https://studio.example.org", voice=True, video_notes=True, images=True,
                          special=True, limits={"daily": 1})
    quota = app.studio_quota
    now = app.dispatch.now()
    assert "special" not in await quota.remaining(config, "friend_dm", FRIEND, now)
    async with quota.reserve(config, "owner_dm", OWNER, "voice", now) as accepted:
        assert accepted
        assert not await quota.remaining(config, "owner_dm", OWNER, now)
        assert not await quota.remaining(config, "group", GROUP, now)
    assert (await quota.remaining(config, "group", GROUP, now))["video_note"] == 1


async def test_profile_follows_everywhere_and_throttles_updates(make_app, studio_server):
    app = make_app()
    await connect(app, studio_server)
    config = app.config.studio.model_copy(update={"profile_photo_follows_preset": True})
    app.config = app.config.model_copy(update={"studio": config})
    put(app.home, "presets/one.md", "---\noutfits: [casual]\n---\nHello.")
    put(app.home, "presets/two.md", "---\noutfits: [formal]\n---\nHello.")
    photos = []

    async def set_photo(*, photo):
        photos.append(photo.photo.data)

    app.bot.set_my_profile_photo = set_photo
    await set_global_preset(app, "one", "Owner")
    await sync_profile(app)
    await set_global_preset(app, "two", "Owner")
    await sync_profile(app)
    assert photos == [b"fake media"]
    assert studio_server[2][-1] == ("/v1/portrait/casual", None)
    # The default interval is two weeks: a day later nothing changes, two weeks later the new outfit shows.
    await app.store.kv_set("studio:profile_at", (app.dispatch.now() - timedelta(days=1)).isoformat())
    await sync_profile(app)
    assert photos == [b"fake media"]
    await app.store.kv_set("studio:profile_at", (app.dispatch.now() - timedelta(days=14)).isoformat())
    await sync_profile(app)
    assert photos == [b"fake media", b"fake media"]
    assert studio_server[2][-1] == ("/v1/portrait/formal", None)


async def test_a_refused_profile_photo_is_retried_after_an_hour(make_app, studio_server):
    app = make_app()
    await connect(app, studio_server)
    config = app.config.studio.model_copy(update={"profile_photo_follows_preset": True})
    app.config = app.config.model_copy(update={"studio": config})
    put(app.home, "presets/one.md", "---\noutfits: [casual]\n---\nHello.")
    calls = []

    async def set_photo(*, photo):
        calls.append(photo.photo.data)
        if len(calls) == 1:
            raise TelegramAPIError(method=None, message="busy")

    app.bot.set_my_profile_photo = set_photo
    await set_global_preset(app, "one", "Owner")
    await sync_profile(app)
    assert len(calls) == 1
    await sync_profile(app)
    assert len(calls) == 1  # not straight away
    stamp = datetime.fromisoformat(await app.store.kv_get("studio:profile_at"))
    await app.store.kv_set("studio:profile_at", (stamp - timedelta(hours=1)).isoformat())
    await sync_profile(app)
    assert len(calls) == 2


def _health_says(answer):
    def respond(request):
        return httpx.Response(200, json=answer)
    return StudioClient(
        StudioConfig(enabled=True, base_url="http://studio.test"), TOKEN,
        httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )


@pytest.mark.parametrize(("answer", "problems"), [
    ({"problems": {}}, {}),
    ({"problems": {"video": "face-check-failed", "voice": "worker-failed"}},
     {"video": "face-check-failed", "voice": "worker-failed"}),
    # only short fixed codes are kept: never the studio's own text
    ({"problems": {"video": "Traceback: /home/x", "image": 3, "Bad Kind": "worker-failed", "voice": "x" * 41,
                   "special": "no-face-in-clip"}}, {"special": "no-face-in-clip"}),
    ({"problems": ["video"]}, None),
    ({}, None),  # an older studio: unknown, not broken
])
async def test_health_problems_are_read_as_short_codes(answer, problems):
    client = _health_says(answer)
    assert client.problems is None  # not asked yet
    await client.refresh()
    assert client.problems == problems


async def test_studio_command_is_owner_only(make_app, studio_server):
    app = make_app()
    await connect(app, studio_server)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/studio"))
    await online(app, FRIEND)
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, text="/studio"))
    await drain_dispatch(app.dispatch)
    assert not app.bot.of("send", FRIEND)
    reply = app.bot.of("send", OWNER)[0][2]
    assert "Voice notes: available" in reply and "Profile photo: off" in reply
    # E46: availability only; workers, memory and outage times stay on the dashboard.
    assert "memory" not in reply.lower() and "worker" not in reply.lower() and "since" not in reply


@pytest.mark.parametrize("bad", [
    {"voice": 1}, {"voice": "x" * 601}, {"image": "x" * 301},
    {"video_note": {"text": "x", "special": "true"}}, {"video_note": {"text": "x" * 601}},
    {"video_note": {"text": "x", "extra": 1}}, {"outfit": "x" * 65},
])
def test_studio_action_fields_are_strict_and_bounded(bad):
    with pytest.raises(ValidationError):
        Actions.model_validate(bad)


async def test_a_slow_render_fails_only_that_request_and_a_missing_portrait_pauses_nothing():
    clock = [0.0]

    def respond(request):
        if request.url.path == "/v1/voice":
            raise httpx.ReadTimeout("slow render")
        if request.url.path.startswith("/v1/portrait/"):
            return httpx.Response(503, json={"error": "portrait-unavailable"})
        return httpx.Response(200, json={})

    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        await client.refresh()
        assert await client.voice("Hi") is None
        assert client.ready and client.status == "on"
        assert await client.portrait("default") is None
        assert client.ready and client.status == "on"


def test_video_note_text_caps():
    from dom.actions import SPECIAL_TEXT_MAX, VIDEO_TEXT_MAX, VideoNote

    VideoNote(text="x" * VIDEO_TEXT_MAX)
    VideoNote(text="x" * SPECIAL_TEXT_MAX, special=True)
    for bad in ({"text": "x" * (VIDEO_TEXT_MAX + 1)}, {"text": "x" * (SPECIAL_TEXT_MAX + 1), "special": True}):
        with pytest.raises(ValidationError):
            VideoNote(**bad)


async def test_no_media_note_at_all_when_no_kind_is_switched_on(make_app, studio_server):
    app = make_app(contents=('{"bubbles":["hey"]}',))
    await connect(app, studio_server)
    off = app.config.studio.model_copy(update={"voice": False, "video_notes": False, "images": False, "special": False})
    app.config = app.config.model_copy(update={"studio": off})
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    content = turn_requests(app)[0]["messages"][1]["content"]
    assert UNAVAILABLE_NOTE not in content and "Optional action" not in content


async def test_a_photo_written_as_text_is_sent_as_the_real_photo(make_app, studio_server):
    # Live on Dominic Dev: offered "image", DeepSeek Flash wrote '[photo] a scene <media kind="photo"></media>' instead.
    app = make_app(contents=(json.dumps(
        {"bubbles": ["pic again ah", '[photo] A sunny park\n\n<media kind="photo"></media>', "landed?"]}),))
    await connect(app, studio_server)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    [(route, payload)] = [call for call in studio_server[2] if call[0] != "/v1/health"]
    assert route == "/v1/image" and payload["scene"] == "A sunny park"
    assert [call[2] for call in app.bot.of("send")] == ["pic again ah", "landed?"]
    assert app.bot.of("photo")


async def test_voice_written_as_text_is_never_resent_as_text_when_the_studio_is_away(make_app, studio_server):
    app = make_app(contents=(json.dumps({"bubbles": ["hey", "[voice] a quiet hello"]}),))
    studio_server[3]["/v1/health"] = 503
    await connect(app, studio_server)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    assert [call[2] for call in app.bot.of("send")] == ["hey"]


async def test_a_photo_written_as_text_is_not_made_when_photos_were_not_offered(make_app, studio_server):
    app = make_app(contents=(json.dumps({"bubbles": ["ok", "[photo] A sunny park"]}),))
    await connect(app, studio_server)
    app.config = app.config.model_copy(update={"studio": app.config.studio.model_copy(update={"images": False})})
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="send a pic"))
    assert "Optional action \"image\"" not in turn_requests(app)[0]["messages"][1]["content"]
    assert "/v1/image" not in [route for route, _ in studio_server[2]]
    assert [call[2] for call in app.bot.of("send")] == ["ok"]


@pytest.mark.parametrize("bubbles,image,texts", [
    (["[voice]", "[photo] a park", "hi"], "a park", ["hi"]),  # an empty marker doesn't stop the scan
    ([{"text": "[photo] a park", "delete_after": 2}, "ok"], None, ["ok"]),  # a vanishing bubble stays text, dropped
])
def test_media_written_as_text_edge_cases(bubbles, image, texts):
    actions = Actions.model_validate({"bubbles": bubbles})
    assert actions.image == image and [b.text for b in actions.bubbles] == texts



async def test_a_promised_photo_that_was_never_set_is_nudged_then_sent(make_app, studio_server):
    first = json.dumps({"bubbles": ["sending you a pic in a sec"]})
    second = json.dumps({"bubbles": ["here ya go"], "image": "A sunny park"})
    app = make_app(contents=(first, second))
    await connect(app, studio_server)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="show me"))
    [(route, payload)] = [call for call in studio_server[2] if call[0] != "/v1/health"]
    assert route == "/v1/image" and payload["scene"] == "A sunny park"
    assert [call[2] for call in app.bot.of("send")] == ["here ya go"]
    assert [r for r in app.script.requests if "promises media" in r["messages"][-1]["content"]]


async def test_a_promised_photo_is_dropped_when_photos_are_not_on_offer(make_app, studio_server):
    first = json.dumps({"bubbles": ["sending you a pic in a sec"]})
    second = json.dumps({"bubbles": ["no pics right now"]})
    app = make_app(contents=(first, second))
    await connect(app, studio_server)
    app.config = app.config.model_copy(update={"studio": app.config.studio.model_copy(update={"images": False})})
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="show me"))
    assert "/v1/image" not in [route for route, _ in studio_server[2]]
    assert [call[2] for call in app.bot.of("send")] == ["no pics right now"]
    assert [r for r in app.script.requests if "can't send a photo right now" in r["messages"][-1]["content"]]


def _flaky_health(script):
    """A studio whose health replies follow `script`: "ok", "slow" (a timeout) or "down" (a connect error)."""
    steps = iter(script)

    def respond(request):
        step = next(steps)
        if step == "slow":
            raise httpx.ReadTimeout("wifi spike")
        if step == "down":
            raise httpx.ConnectError("no route")
        return httpx.Response(200, json={"models": {}})

    return respond


def test_local_studio_exempt_from_daily_budget_still_obeys_per_chat_limits_and_gaps():
    from dom.config import StudioLimits
    from dom.studio.policy import standing

    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    limits = StudioLimits(daily=2)
    # Global daily total (2) is exhausted, but this chat has 0 items used.
    clamped = standing(limits, "group", total=2, rows=[], now=now, ignore_daily_budget=False)
    assert clamped.left["voice"] == 0 and clamped.daily_left == 0

    exempt = standing(limits, "group", total=2, rows=[], now=now, ignore_daily_budget=True)
    assert exempt.left["voice"] == 1 and exempt.daily_left >= 1
    # Per-chat frequency cap and cooldown gap still apply even when budget-exempt!
    rows = [("voice", now - timedelta(minutes=10))]
    used = standing(limits, "group", total=2, rows=rows, now=now, ignore_daily_budget=True)
    assert used.left["voice"] == 0 and "voice" in used.gaps


async def test_one_failed_health_probe_keeps_the_last_good_health_and_two_clear_it(caplog):
    caplog.set_level(logging.INFO, logger="dom.studio.client")
    clock = [0.0]
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_flaky_health(["ok", "slow", "slow", "ok"]))) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        await client.refresh()
        assert client.ready
        clock[0] += HEALTH_TTL
        await client.refresh()  # one failure: still on for another interval
        assert client.ready and client.status == "on"
        assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
            (logging.INFO, "studio health request timed out or broke off (ReadTimeout)"),
        ]
        clock[0] += HEALTH_TTL
        await client.refresh()  # two in a row: away until a probe works
        assert not client.ready and client.status.startswith("away since")
        assert caplog.records[-1].levelno == logging.WARNING
        assert caplog.records[-1].getMessage().startswith("studio lost")
        clock[0] += AWAY_START
        await client.refresh()
        assert client.ready


async def test_a_good_probe_between_failures_resets_the_count():
    clock = [0.0]
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_flaky_health(["ok", "slow", "ok", "slow"]))) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        for _ in range(4):
            await client.refresh()
            assert client.ready  # never two failures in a row
            clock[0] += HEALTH_TTL


async def test_two_connect_errors_in_a_row_mark_the_studio_away_and_warn_once(caplog):
    caplog.set_level(logging.DEBUG, logger="dom.studio.client")
    clock = [0.0]
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_flaky_health(["ok", "down", "down"]))) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        await client.refresh()
        clock[0] += HEALTH_TTL
        await client.refresh()
        assert client.ready  # one is Wi-Fi noise
        clock[0] += HEALTH_TTL
        await client.refresh()
        assert not client.ready and client.status.startswith("away since")
        assert [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "dom.studio.client"] == [
            (logging.INFO, "studio health request could not connect (ConnectError)"),
            (logging.DEBUG, "studio health request could not connect (ConnectError)"),
            (logging.WARNING, f"studio lost: not answering, next check in {AWAY_START} s"),
        ]


async def test_timeouts_of_other_requests_name_their_path_and_warn(caplog):
    caplog.set_level(logging.INFO, logger="dom.studio.client")
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")

    def respond(request):
        raise httpx.ReadTimeout("slow render")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = StudioClient(config, TOKEN, http, lambda: 0.0)
        assert await client.voice("Hi") is None
        assert await client.portrait("outfit-a") is None
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.WARNING, "studio voice request timed out or broke off (ReadTimeout)"),
        (logging.WARNING, "studio portrait request timed out or broke off (ReadTimeout)"),
    ]


async def test_the_last_good_health_stays_valid_while_the_next_probe_is_running():
    import asyncio

    release, started = asyncio.Event(), asyncio.Event()
    replies = iter(["ok", "slow", "slow"])

    async def respond(request):
        step = next(replies)
        if step == "slow":
            started.set()
            await release.wait()
            raise httpx.ReadTimeout("wifi spike")
        return httpx.Response(200, json={"models": {}})

    clock = [0.0]
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        await client.refresh()
        clock[0] += HEALTH_TTL  # the health is due for a new probe
        probe = asyncio.create_task(client.refresh())
        await started.wait()
        assert client.ready and client.health is not None  # the probe is still running: the studio is still on
        release.set()
        await probe
        assert client.ready  # one failed probe keeps the last good health for one more interval
        started.clear()
        release.clear()
        clock[0] += HEALTH_TTL
        probe = asyncio.create_task(client.refresh())
        await started.wait()
        assert client.ready  # and again while the second one runs
        release.set()
        await probe
        assert not client.ready  # two failures in a row clear it


async def _open(app):
    from test_openers import always_try
    openers, now = always_try(app)
    await openers.maybe(now())
    await drain_dispatch(app.dispatch)


async def test_a_media_only_opener_is_sent_through_the_studio_queue_not_dropped(make_app, studio_server):
    app = make_app(contents=('{"image":"A rainy street"}',))
    await connect(app, studio_server)
    await _open(app)
    assert not app.bot.of("send") and len(app.bot.of("photo")) == 1
    assert studio_server[2][-1] == ("/v1/image", {"scene": "A rainy street"})
    [(_, _, rated, _)] = app.bot.of("markup")  # Good and Not this under the photo: nothing else went out
    assert rated == (await app.store.latest_chat_message(OWNER))[0]
    _, rows = await app.store.studio_usage(OWNER, app.dispatch.now())
    assert [row[0] for row in rows] == ["photo"]
    # It counts as the day's opener and as Dom's last message, so nothing opens again over it.
    assert (await app.store.kv_get("opener:sent")).endswith("/1")
    assert await app.store.kv_get("opener:last_msg_id") is not None


async def test_an_opener_with_text_and_voice_sends_both(make_app, studio_server):
    app = make_app(contents=('{"bubbles":["morning"],"voice":"Good morning"}',))
    await connect(app, studio_server)
    await _open(app)
    # Good and Not this go under the words, once, not under the voice note that follows.
    assert [call[0] for call in app.bot.calls if call[0] != "action"] == ["send", "markup", "voice"]


async def test_opener_media_obeys_the_same_limits_as_a_reply(make_app, studio_server):
    app = make_app(contents=('{"bubbles":["morning"],"image":"A rainy street"}',))
    await connect(app, studio_server)
    no_daily_limit_left(app)
    await _open(app)
    assert len(app.bot.of("send")) == 1 and not app.bot.of("photo")
    notes = [row["text"] for row in await events(app)]
    assert len(notes) == 1 and "limit or minimum gap" in notes[0]


async def test_opener_media_of_a_kind_switched_off_is_screened_out(make_app, studio_server):
    app = make_app(contents=('{"image":"A rainy street"}',))
    await connect(app, studio_server)
    app.config = app.config.model_copy(update={
        "studio": app.config.studio.model_copy(update={"images": False}),
    })
    await _open(app)
    assert not app.bot.of("send") and not app.bot.of("photo")
    assert await app.store.kv_get("opener:last_msg_id") is None


async def test_a_media_only_opener_the_studio_refuses_checks_in_on_nothing(make_app, studio_server):
    """A goal check-in and the Turn log's "texted first" wait for something to reach the owner."""
    app = make_app(contents=('{"image":"A rainy street"}',))
    await connect(app, studio_server)
    no_daily_limit_left(app)
    recorded = []

    async def record_checkin(goal_id, at):
        recorded.append(goal_id)

    app.goals.record_checkin = record_checkin
    await _open(app)
    assert not app.bot.of("photo") and recorded == []
    assert await app.store.kv_get("opener:last_msg_id") is None


@pytest.mark.parametrize("wanted", [True, False])
async def test_media_is_sent_only_while_its_sender_still_wants_it(make_app, studio_server, wanted):
    """An opener in a group or a friend's DM passes `still_wanted`: media made after the chat moved on, Dom went away or
    openers were turned off is not sent."""
    from dom.telegram import executor
    app = make_app()
    await connect(app, studio_server)
    asked, sent = [], []

    async def still_wanted() -> bool:
        asked.append(True)
        return wanted

    async def on_sent(msg_id: int) -> None:
        sent.append(msg_id)

    await executor.deliver_studio(app, OWNER, "owner_dm", None, None, Actions(image="A rainy street"), on_sent, still_wanted)
    assert asked and (len(app.bot.of("photo")) == 1) is wanted and bool(sent) is wanted


# ---- v0.9.2 W6: an away studio is probed less and less often, and the owner hears once ------------------------------

def _studio_that(answers):
    """A studio whose health answers come from `answers()`: True is healthy, False a read timeout. Counts the probes."""
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if not answers():
            raise httpx.ReadTimeout("accepted and never answered")
        return httpx.Response(200, json={"models": {}})

    return respond, calls


async def test_read_timeouts_back_the_probes_off_to_the_cap_and_a_good_probe_resets_them(caplog):
    caplog.set_level(logging.DEBUG, logger="dom.studio.client")
    up, clock = [False], [0.0]
    respond, calls = _studio_that(lambda: up[0])
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        await client.refresh()
        clock[0] += HEALTH_TTL
        await client.refresh()  # two read timeouts in a row make it away
        assert client.away_since is not None and not client.ready
        assert client._away_until - clock[0] == AWAY_START  # the first wait is 70 s
        assert re.fullmatch(r"away since \d\d:\d\d UTC, next check \d\d:\d\d UTC", client.status)
        waits = []
        for _ in range(8):  # every later probe fails and the wait doubles, up to 30 minutes
            clock[0] = client._away_until
            before = len(calls)
            await client.refresh()
            assert len(calls) == before + 1
            waits.append(client._away_until - clock[0])
            await client.refresh()  # still waiting: no probe
            assert len(calls) == before + 1
        assert waits[:3] == [AWAY_START * 2, AWAY_START * 4, AWAY_START * 8] and waits[-1] == AWAY_MAX
        up[0] = True
        clock[0] = client._away_until
        await client.refresh()
        assert client.ready and client.away_since is None and client.status == "on"
        up[0] = False  # a studio that goes away again starts from the short wait
        for _ in range(2):
            clock[0] += HEALTH_TTL
            await client.refresh()
        assert client._away_until - clock[0] == AWAY_START
    records = [r for r in caplog.records if r.name == "dom.studio.client"]
    assert [r.getMessage().split(":")[0] for r in records if r.levelno >= logging.INFO and "lost" in r.getMessage()] == ["studio lost"] * 2
    assert sum("back after" in r.getMessage() and r.levelno == logging.INFO for r in records) == 1
    assert not [r for r in records if r.levelno == logging.WARNING and "request" in r.getMessage()]  # repeats are DEBUG


async def test_a_media_request_probes_an_away_studio_early_at_most_every_two_minutes():
    up, clock = [False], [0.0]
    respond, calls = _studio_that(lambda: up[0])
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        await client.probe_early()
        assert not calls  # a studio that is not away is not probed this way
        for _ in range(2):
            await client.refresh()
            clock[0] += HEALTH_TTL
        calls.clear()
        until = client._away_until
        await client.probe_early()
        assert len(calls) == 1 and client._away_until == until and not client.ready  # a failed early probe keeps the schedule
        await client.probe_early()
        clock[0] += EARLY_PROBE_GAP - 1
        await client.probe_early()
        assert len(calls) == 1
        clock[0] += 1
        up[0] = True
        await client.probe_early()
        assert len(calls) == 2 and client.ready and client.away_since is None


async def test_an_early_probe_that_is_skipped_for_one_in_flight_keeps_its_slot():
    clock = [0.0]
    respond, calls = _studio_that(lambda: False)
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = StudioClient(config, TOKEN, http, lambda: clock[0])
        for _ in range(2):
            await client.refresh()
            clock[0] += HEALTH_TTL
        calls.clear()
        client._probing = True  # a scheduled probe is already running
        await client.probe_early()
        assert not calls
        client._probing = False
        await client.probe_early()
        assert len(calls) == 1  # the skipped one did not use up the two minutes


async def test_the_owner_hears_once_that_the_studio_is_lost_and_once_that_it_is_back(make_app):
    app = make_app()
    up, clock = [True], [0.0]
    respond, calls = _studio_that(lambda: up[0])
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.studio = client = StudioClient(config, TOKEN, http, lambda: clock[0])
        app.config.studio.enabled = True
        app.config.studio.voice = app.config.studio.images = True
        await client.refresh()
        up[0] = False
        for _ in range(2):
            clock[0] += HEALTH_TTL
            await client.refresh()
        await tell_owner_if_away(app)
        assert not await _owner_events(app)  # away, but not for long enough
        clock[0] += LOST_AFTER
        await tell_owner_if_away(app)
        await tell_owner_if_away(app)
        events = await _owner_events(app)
        assert len(events) == 1 and "has not answered since" in events[0] and "voice notes and photos can't be made until it does" in events[0]
        assert "video" not in events[0]  # only what is on and has no cloud backup is named
        client._away_until = clock[0]
        up[0] = True
        await client.refresh()
        await tell_owner_if_away(app)
        await tell_owner_if_away(app)
        events = await _owner_events(app)
        assert len(events) == 2 and "answers again" in events[1]


async def _outage(app, up, clock, config, http, *, ready_first=False):
    """A fresh client for the same store, as a restart makes one."""
    app.studio = client = StudioClient(config, TOKEN, http, lambda: clock[0])
    return client


@contextlib.asynccontextmanager
async def told_of_an_outage(app):
    """The studio has been away long enough that the owner was told, once."""
    up, clock = [True], [0.0]
    respond, _ = _studio_that(lambda: up[0])
    config = StudioConfig(enabled=True, base_url="https://studio.example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.config.studio.enabled = True
        client = await _outage(app, up, clock, config, http)
        await client.refresh()
        up[0] = False
        for _ in range(2):
            clock[0] += HEALTH_TTL
            await client.refresh()
        clock[0] += LOST_AFTER
        await tell_owner_if_away(app)
        assert len(await _owner_events(app)) == 1
        yield up, clock, config, http


async def test_a_restart_mid_outage_then_recovery_still_tells_the_owner_it_is_back(make_app):
    app = make_app()
    async with told_of_an_outage(app) as (up, clock, config, http):
        client = await _outage(app, up, clock, config, http)  # Dom restarts while the studio is still down
        await client.refresh()
        await tell_owner_if_away(app)
        assert len(await _owner_events(app)) == 1  # a probe that has not failed twice is not "back"
        up[0] = True
        clock[0] += HEALTH_TTL
        await client.refresh()
        await tell_owner_if_away(app)
        await tell_owner_if_away(app)
        events = await _owner_events(app)
        assert len(events) == 2 and "answers again" in events[1]
        client = await _outage(app, up, clock, config, http)  # and a later restart does not repeat it
        await client.refresh()
        await tell_owner_if_away(app)
        assert len(await _owner_events(app)) == 2


async def test_a_restart_mid_outage_that_continues_never_tells_the_owner_it_is_lost_twice(make_app):
    app = make_app()
    async with told_of_an_outage(app) as (up, clock, config, http):
        client = await _outage(app, up, clock, config, http)
        for _ in range(2):  # the restarted client finds the studio away again, with a new start time
            await client.refresh()
            clock[0] += HEALTH_TTL
        assert client.away_since is not None
        client._away_since += timedelta(minutes=45)  # the real clock moved on, so this outage's key differs
        clock[0] += LOST_AFTER
        await tell_owner_if_away(app)
        await tell_owner_if_away(app)
        assert len(await _owner_events(app)) == 1


async def _owner_events(app):
    window = await app.store.get_recent_chat_window(app.owner_id, 20)
    return [row.text for row in window if row.role == "event" and "studio host" in row.text]


async def test_the_lost_event_names_only_what_the_outage_actually_stops(make_app, monkeypatch):
    """Cloud backups still serve a kind while the studio is away, so the event names the kinds with no backup, and says
    nothing is held up when every switch that is on has one."""
    from dom.config import StudioFallback

    app = make_app()
    up, clock = [True], [0.0]
    respond, _ = _studio_that(lambda: up[0])
    backup = StudioFallback(provider="openrouter_tts", model="a/b", api_key_env="BACKUP_KEY")
    monkeypatch.setattr(type(app.config), "media_secret", lambda self, name, **kwargs: "a-key", raising=False)

    async def lost(hours_ago, **switches):
        studio = StudioConfig(enabled=True, base_url="https://studio.example.test", **switches)
        app.config = app.config.model_copy(update={"studio": studio})
        await app.store.kv_delete("studio:lost_told")
        app.studio = client = StudioClient(studio, TOKEN, http, lambda: clock[0])
        up[0] = True
        await client.refresh()
        up[0] = False
        for _ in range(2):
            clock[0] += HEALTH_TTL
            await client.refresh()
        client._away_since -= timedelta(hours=hours_ago)  # each outage starts at its own minute, so it is its own event
        clock[0] += LOST_AFTER
        await tell_owner_if_away(app)
        return (await _owner_events(app))[-1]

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        text = await lost(1, voice=True, images=True, voice_fallbacks=(backup,))
        assert "photos can't be made until it does" in text and "voice" not in text  # the voice backup still serves
        text = await lost(2, voice=True, voice_fallbacks=(backup,))
        assert "nothing Dom sends is held up" in text and "voice notes" not in text
        # Review #155: a backup whose key is a chat key still running (before a restart after .env rotation) doesn't
        # serve, as dispatch decides, so the event names voice after all.
        monkeypatch.setattr(type(app.config), "media_secret",
                            lambda self, name, extra_chat_values=(), **kwargs: None if "a-key" in extra_chat_values else "a-key",
                            raising=False)
        monkeypatch.setattr(type(app), "running_chat_keys", lambda self: frozenset({"a-key"}), raising=False)
        text = await lost(3, voice=True, voice_fallbacks=(backup,))
        assert "voice" in text and "held up" not in text


async def test_an_away_studio_is_probed_in_the_background_when_a_turn_finds_media_unoffered(make_app, studio_server):
    """With the studio away and no cloud backup, media is not offered, so no request would ever reach the executor's
    early probe: the turn looks once itself, without making the reply wait."""
    app = make_app(contents=('{"bubbles":["hey"]}',))
    await connect(app, studio_server)
    app.studio._go_away()
    assert not app.studio.ready and studio_server[2] == [("/v1/health", None)]
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER))
    await drain_dispatch(app.dispatch)
    assert studio_server[2] == [("/v1/health", None), ("/v1/health", None)]
    assert app.studio.ready and app.studio.away_since is None  # the studio answered, so the next turn offers media


async def test_the_studio_command_names_a_problem_the_studio_reports(make_app, studio_server):
    app = make_app()
    await connect(app, studio_server)
    app.studio._health = {**app.studio._health, "problems": {"video": "face-check-failed"}}
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/studio"))
    await drain_dispatch(app.dispatch)
    assert "Last failed: video notes (face check failed)" in app.bot.of("send", OWNER)[0][2]
