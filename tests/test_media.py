import asyncio
import base64
import io
import json
import xml.etree.ElementTree as ET

import httpx
import pytest
from aiogram.types import PhotoSize, Sticker, User, Voice

import dom.dispatch
from dom.config import ModelEndpoint
from dom.llm import ChatClient
from dom.media import MediaDescriber
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.store.store import format_chat_window_xml
from dom.telegram.convert import to_incoming
from dom.telegram.handlers import handle_message
from tghelpers import GROUP, OWNER, drain_dispatch, tg


class FakeMediaClient:
    def __init__(self, error=None, content="A fox & a crescent moon."):
        self.calls = []
        self.error = error
        self.content = content

    async def complete(self, messages, tools, *, once=False):
        self.calls.append((messages, tools))
        if self.error:
            raise self.error
        return {"content": self.content}


class FakeDownload:
    def __init__(self, wait=None):
        self.downloads = []
        self.wait = wait
        self.started = asyncio.Event()

    async def download(self, file_id):
        self.downloads.append(file_id)
        self.started.set()
        if self.wait:
            await self.wait.wait()
        return io.BytesIO(b"fake attachment")


def photo_message(msg_id=1, **kwargs):
    large = PhotoSize(file_id="large", file_unique_id="large-unique", width=20, height=20, file_size=100)
    small = PhotoSize(file_id="small", file_unique_id="small-unique", width=10, height=10, file_size=50)
    return tg(msg_id=msg_id, text=None, photo=[large, small], **kwargs)


@pytest.fixture
def media_app(make_app):
    async def setup(error=None, wait=None, online=True, content="A fox & a crescent moon."):
        app = make_app()
        await app.store.set_chat_auth_status(GROUP, "approved")
        if online:
            await app.dispatch.presence.go_online(GROUP, parse_habits(""))
        bot, client = FakeDownload(wait), FakeMediaClient(error, content)
        app.media_describer = MediaDescriber(client, bot)
        return app, bot, client

    return setup


async def test_photo_described_and_stored(media_app):
    ready = asyncio.Event()
    app, bot, client = await media_app(wait=ready)
    message = photo_message(caption="look")
    await handle_message(app, message)
    await bot.started.wait()
    stored = (await app.store.get_recent_chat_window(GROUP))[0]
    assert json.loads(stored.media_json) == {
        "kind": "photo", "file_id": "large", "file_size": 100, "mime": "image/jpeg", "description": None,
    }
    assert not client.calls and not app.script.requests
    ready.set()
    await drain_dispatch(app.dispatch)
    stored = (await app.store.get_recent_chat_window(GROUP))[0]
    assert json.loads(stored.media_json)["description"] == "A fox & a crescent moon."
    assert bot.downloads == ["large"]
    part = client.calls[0][0][0]["content"][1]
    assert part == {"type": "image_url", "image_url": {
        "url": "data:image/jpeg;base64," + base64.b64encode(b"fake attachment").decode(),
    }}
    assert "<media kind=\"photo\">A fox &amp; a crescent moon.</media>" in (
        app.script.requests[0]["messages"][-1]["content"]
    )
    await handle_message(app, message)
    await drain_dispatch(app.dispatch)
    assert bot.downloads == ["large"]


async def test_a_key_in_a_screenshot_is_masked_before_its_description_is_kept_or_sent(media_app):
    key = "sk-or-v1-" + "9f8e7d6c" * 4  # made up, built in pieces so the public-data scan does not read it as real
    app, _, _ = await media_app(content=f"A settings page showing the API key {key} under Keys.")
    await handle_message(app, photo_message(caption="look"))
    await drain_dispatch(app.dispatch)
    stored = (await app.store.get_recent_chat_window(GROUP))[0]
    assert json.loads(stored.media_json)["description"] == "A settings page showing the API key [redacted] under Keys."
    assert key not in json.dumps(app.script.requests) and key not in "\n".join(app.store._conn.iterdump())


async def test_reply_records_media_wait_and_arrival_model_call(media_app, monkeypatch):
    ready = asyncio.Event()
    waiting = asyncio.Event()
    app, _, _ = await media_app(wait=ready)
    dispatch = app.dispatch
    clock = dispatch.now
    start = clock()
    monkeypatch.setattr("dom.dispatch.monotonic", lambda: (clock() - start).total_seconds())
    wait_media = dispatch._wait_media

    async def wait(chat_id):
        waiting.set()
        await wait_media(chat_id)

    monkeypatch.setattr(dispatch, "_wait_media", wait)

    def description(_):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "A crescent moon."}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 4},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(description)) as http:
        endpoint = ModelEndpoint(base_url="http://localhost/v1", model="test-media", api_key_env=None)
        app.media_describer.client = ChatClient(endpoint, None, http)
        await handle_message(app, photo_message().model_copy(update={"date": start}))
        await waiting.wait()
        clock.advance(seconds=3)
        ready.set()
        await drain_dispatch(dispatch)

    [row] = await app.store.recent_turns()
    assert "media_wait@3000" in json.loads(row["trace"])
    media, chat = json.loads(row["model_calls"])
    assert media["kind"] == "media" and media["model"] == "test-media" and media["output_tokens"] == 4
    assert chat["kind"] == "chat" and row["calls"] == 2
    assert row["first_bubble_ms"] == 3000


async def test_media_failure_records_without_description(media_app, caplog):
    app, _, client = await media_app(RuntimeError("fake provider failure"))
    await handle_message(app, photo_message())
    await drain_dispatch(app.dispatch)
    stored = (await app.store.get_recent_chat_window(GROUP))[0]
    media = json.loads(stored.media_json)
    assert media["kind"] == "photo" and media["description"] is None
    assert len(client.calls) == len(app.script.requests) == 1
    assert "media description failed" in caplog.text


async def test_oversize_skipped():
    bot, client = FakeDownload(), FakeMediaClient()
    describer = MediaDescriber(client, bot)
    media = {"kind": "photo", "file_id": "fake-photo", "file_size": 20_000_001, "mime": "image/jpeg"}
    assert await describer.describe(media) is None
    assert not bot.downloads and not client.calls


def test_window_renders_media():
    def message(msg_id, media):
        return StoredMessage(
            chat_id=str(GROUP), msg_id=msg_id, text="caption", visibility_scope=f"chat:{GROUP}",
            media_json=json.dumps(media), created_at="2026-01-01T12:00:00Z",
        )

    rendered = format_chat_window_xml(str(GROUP), [
        message(1, {"kind": "photo", "file_id": "hidden-file-id", "description": "Fox < moon & stars"}),
        message(2, {"type": "voice"}),
    ])
    photo, voice = ET.fromstring(rendered).findall("./msg/media")
    assert photo.attrib == {"kind": "photo"}
    assert photo.text == "Fox < moon & stars"
    assert voice.attrib == {"kind": "voice"} and voice.text is None
    assert "hidden-file-id" not in rendered


def test_media_dom_sent_says_so_and_a_users_is_told_by_its_sender():
    mine = StoredMessage(
        chat_id=str(GROUP), msg_id=2, role="assistant", is_bot=True, text="", visibility_scope=f"chat:{GROUP}",
        media_json=json.dumps({"kind": "photo", "scene": "my desk"}), created_at="2026-01-01T12:00:00Z",
    )
    theirs = StoredMessage(
        chat_id=str(GROUP), msg_id=1, role="user", sender_user_id=7, sender_name="Louis", sender_handle="@lou",
        text="", visibility_scope=f"chat:{GROUP}", media_json=json.dumps({"kind": "photo"}),
        created_at="2026-01-01T12:00:00Z",
    )
    first, second = ET.fromstring(format_chat_window_xml(str(GROUP), [theirs, mine])).findall("./msg")
    assert first.attrib["name"] == "Louis" and first.attrib["from"] == "@lou" and "by" not in first.find("media").attrib
    assert second.find("media").attrib == {"kind": "photo", "by": "you"}


async def test_voice_uses_input_audio_part():
    bot, client = FakeDownload(), FakeMediaClient()
    voice = Voice(file_id="fake-voice", file_unique_id="voice-unique", duration=2, mime_type="audio/ogg")
    media = to_incoming(tg(text=None, voice=voice)).media
    result = await MediaDescriber(client, bot).describe(media)
    assert result == "A fox & a crescent moon."
    text, audio = client.calls[0][0][0]["content"]
    assert text == {"type": "text", "text": (
        "Describe this for a friend reading a group chat: what it shows/says, any text, the vibe. "
        "Voice/audio: transcribe, then one line on tone. Max 80 words."
    )}
    assert audio == {"type": "input_audio", "input_audio": {
        "data": base64.b64encode(b"fake attachment").decode(), "format": "ogg",
    }}


async def test_media_does_not_reach_model_if_approval_changes_during_download(media_app):
    ready = asyncio.Event()
    app, bot, client = await media_app(wait=ready)
    await handle_message(app, photo_message())
    await bot.started.wait()
    await app.store.set_chat_auth_status(GROUP, "ignored")
    ready.set()
    await drain_dispatch(app.dispatch)
    assert not client.calls and not app.script.requests


async def test_turn_does_not_cancel_a_slow_media_description(media_app, monkeypatch):
    monkeypatch.setattr(dom.dispatch, "MEDIA_WAIT_SECONDS", 0)
    ready, sent = asyncio.Event(), asyncio.Event()
    app, bot, client = await media_app(wait=ready)
    send_message = app.bot.send_message

    async def send(*args, **kwargs):
        sent.set()
        return await send_message(*args, **kwargs)

    app.bot.send_message = send
    await handle_message(app, photo_message())
    await bot.started.wait()
    await asyncio.wait_for(sent.wait(), timeout=1)
    assert not client.calls
    ready.set()
    await drain_dispatch(app.dispatch)
    assert len(client.calls) == 1


def test_sticker_emoji_is_preserved():
    sticker = Sticker(
        file_id="fake-sticker", file_unique_id="sticker-unique", type="regular",
        width=10, height=10, is_animated=False, is_video=False, emoji="🦊",
    )
    assert to_incoming(tg(text=None, sticker=sticker)).media == {
        "kind": "sticker", "file_id": "fake-sticker", "file_size": None, "mime": "image/webp", "emoji": "🦊",
        "unique_id": "sticker-unique",
    }


async def test_animated_sticker_uses_image_preview():
    preview = PhotoSize(file_id="fake-preview", file_unique_id="preview-unique", width=10, height=10)
    sticker = Sticker(
        file_id="fake-animation", file_unique_id="animation-unique", type="regular",
        width=20, height=20, is_animated=True, is_video=False, emoji="🦊", thumbnail=preview,
    )
    media = to_incoming(tg(text=None, sticker=sticker)).media
    assert media["file_id"] == "fake-animation"
    assert media["emoji"] == "🦊"
    bot, client = FakeDownload(), FakeMediaClient()
    assert await MediaDescriber(client, bot).describe(media) == "A fox & a crescent moon."
    assert bot.downloads == ["fake-preview"]
    part = client.calls[0][0][0]["content"][1]
    assert part["image_url"]["url"].startswith("data:image/jpeg;base64,")


async def test_new_message_restarts_debounce_while_dispatch_waits_for_media(media_app):
    allow_media = asyncio.Event()
    app, bot, _ = await media_app(wait=allow_media)
    delays = asyncio.Queue()

    async def sleep(_):
        ready = asyncio.Event()
        delays.put_nowait(ready)
        await ready.wait()

    app.dispatch.sleep = sleep
    await handle_message(app, photo_message())
    await bot.started.wait()
    first_dispatch = app.dispatch._debounces[GROUP]
    (await asyncio.wait_for(delays.get(), timeout=2)).set()
    await asyncio.sleep(0)
    await handle_message(app, tg(msg_id=2, text="here's another message"))
    allow_media.set()
    await first_dispatch
    assert not app.script.requests
    (await asyncio.wait_for(delays.get(), timeout=2)).set()
    await drain_dispatch(app.dispatch)
    assert len(app.script.requests) == 1
    assert "here's another message" in app.script.requests[0]["messages"][-1]["content"]


# ---- cost and memory limits -------------------------------------------------------

def media_text(app):
    return app.script.requests[-1]["messages"][-1]["content"]


async def test_media_arriving_offline_is_not_described_on_arrival(media_app):
    app, bot, client = await media_app(online=False)
    await handle_message(app, photo_message())
    await drain_dispatch(app.dispatch)
    assert not bot.downloads and not client.calls
    assert json.loads((await app.store.get_recent_chat_window(GROUP))[0].media_json)["description"] is None


async def test_catch_up_describes_media_among_last_five_unread(media_app):
    app, bot, client = await media_app(online=False)
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)  # asleep: nothing is described on arrival
    for msg_id, make in enumerate([photo_message, *[tg] * 3, photo_message, *[tg] * 2], start=1):
        await handle_message(app, make(msg_id=msg_id))
    await drain_dispatch(app.dispatch)
    assert not bot.downloads
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text=f"/wake {GROUP}"))
    await drain_dispatch(app.dispatch)
    assert len(client.calls) == 1  # msg 1 is older than the last five unread (3-7); msg 5 is not
    assert media_text(app).count("<media kind=\"photo\">") == 2
    assert media_text(app).count("A fox &amp; a crescent moon.") == 1
    media = [json.loads(m.media_json)["description"] for m in await app.store.get_recent_chat_window(GROUP) if m.media_json]
    assert media == [None, "A fox & a crescent moon."]


async def test_catch_up_media_respects_approval(media_app):
    app, bot, client = await media_app(online=False)
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)
    await handle_message(app, photo_message())
    await drain_dispatch(app.dispatch)
    await app.store.set_chat_auth_status(GROUP, "ignored")
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text=f"/wake {GROUP}"))
    await drain_dispatch(app.dispatch)
    assert not bot.downloads and not client.calls and not app.script.requests


async def test_media_from_bots_is_never_described(media_app):
    app, bot, client = await media_app()
    sender = User(id=333, first_name="Test Bot", is_bot=True)
    await handle_message(app, photo_message().model_copy(update={"from_user": sender}))
    await drain_dispatch(app.dispatch)
    assert not bot.downloads and not client.calls


async def test_media_from_bots_is_described_when_bot_media_enabled(media_app):
    app, bot, client = await media_app()
    app.config = app.config.model_copy(update={
        "dispatch": app.config.dispatch.model_copy(update={"bot_media": True}),
    })
    sender = User(id=333, first_name="Test Bot", is_bot=True)
    await handle_message(app, photo_message().model_copy(update={"from_user": sender}))
    await drain_dispatch(app.dispatch)
    assert bot.downloads and client.calls


async def test_only_one_description_runs_at_a_time():
    ready = asyncio.Event()
    bot, client = FakeDownload(ready), FakeMediaClient()
    describer = MediaDescriber(client, bot)
    media = {"kind": "photo", "file_id": "fake-photo", "file_size": 10, "mime": "image/jpeg"}
    tasks = [asyncio.create_task(describer.describe(media)) for _ in range(3)]
    await bot.started.wait()
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(bot.downloads) == 1
    ready.set()
    assert await asyncio.gather(*tasks) == ["A fox & a crescent moon."] * 3
    assert len(bot.downloads) == 3


@pytest.mark.parametrize(("kind", "limit"), [
    ("photo", 10_000_000), ("sticker", 10_000_000), ("voice", 10_000_000), ("audio", 10_000_000),
    ("video", 8_000_000), ("animation", 8_000_000), ("video_note", 8_000_000),
])
async def test_size_limits_by_kind(kind, limit):
    bot, client = FakeDownload(), FakeMediaClient()
    describer = MediaDescriber(client, bot)
    media = {"kind": kind, "file_id": "fake-file", "file_size": limit + 1}
    assert await describer.describe(media) is None
    assert not bot.downloads and not client.calls
    assert await describer.describe({**media, "file_size": limit}) == "A fox & a crescent moon."


async def test_download_larger_than_limit_is_dropped_when_size_is_unknown():
    class Big(FakeDownload):
        async def download(self, file_id):
            await super().download(file_id)
            return io.BytesIO(b"x" * 8_000_001)

    bot, client = Big(), FakeMediaClient()
    media = {"kind": "video", "file_id": "fake-video", "file_size": None}
    assert await MediaDescriber(client, bot).describe(media) is None
    assert not client.calls


async def test_per_chat_cap_of_ten_descriptions_per_ten_minutes(media_app):
    app, bot, client = await media_app()
    for msg_id in range(1, 12):
        await handle_message(app, photo_message(msg_id))
        await drain_dispatch(app.dispatch)
    assert len(bot.downloads) == 10
    app.dispatch.now.advance(minutes=10)
    await handle_message(app, photo_message(12))
    await drain_dispatch(app.dispatch)
    assert len(bot.downloads) == 11


def test_an_incoming_sticker_keeps_its_set_name_for_the_turn():
    sticker = Sticker(
        file_id="fake-sticker", file_unique_id="sticker-unique", type="regular", width=10, height=10,
        is_animated=False, is_video=False, emoji="🦊", set_name="ExampleFoxes_by_examplebot",
    )
    assert to_incoming(tg(text=None, sticker=sticker)).media["set_name"] == "ExampleFoxes_by_examplebot"


def test_the_chat_window_shows_a_stickers_set():
    from dom.models import StoredMessage
    from dom.store.store import format_chat_window_xml

    message = StoredMessage(
        chat_id="-100", msg_id=1, text="", visibility_scope="chat:-100", sender_name="Alan",
        created_at="2026-11-18T10:00:00+00:00",
        media_json=json.dumps({"kind": "sticker", "emoji": "🦊", "set_name": "ExampleFoxes_by_examplebot"}),
    )
    assert '<media kind="sticker" emoji="🦊" set="ExampleFoxes_by_examplebot">' in format_chat_window_xml("-100", [message])


# --- pictures on Dom's own chat model first ---------------------------------------------------------------------------

class Reader:
    """Stands in for NativeMedia.image_reader: hands back `client` (the chat primary) or None."""

    def __init__(self, client=None):
        self.client, self.asked = client, 0

    async def __call__(self, size=None):
        self.asked += 1
        return self.client


def sticker_media():
    return {"kind": "sticker", "file_id": "s1", "file_size": 100, "mime": "image/webp"}


async def test_a_picture_is_described_by_the_chat_primary_when_it_takes_images():
    bot, media, chat = FakeDownload(), FakeMediaClient(), FakeMediaClient(content="  A cat on a keyboard. ")
    describer = MediaDescriber(media, bot, image_reader=Reader(chat))
    assert await describer.describe(to_incoming(photo_message()).media) == "A cat on a keyboard."
    assert await describer.describe_sticker(sticker_media()) == "A cat on a keyboard."
    assert await describer.describe_desktop(b"png bytes") == "A cat on a keyboard."
    assert not media.calls and len(chat.calls) == 3
    text, image = chat.calls[1][0][0]["content"]
    assert text["text"].startswith("Describe this Telegram sticker") and image["type"] == "image_url"
    assert image["image_url"]["url"] == f"data:image/webp;base64,{base64.b64encode(b'fake attachment').decode()}"


@pytest.mark.parametrize("chat", [
    FakeMediaClient(error=httpx.ConnectError("down")), FakeMediaClient(content="  "), FakeMediaClient(content=None),
])
async def test_a_picture_falls_back_to_the_media_model_when_the_chat_model_fails_or_says_nothing(chat):
    bot, media = FakeDownload(), FakeMediaClient()
    describer = MediaDescriber(media, bot, image_reader=Reader(chat))
    assert await describer.describe_sticker(sticker_media()) == "A fox & a crescent moon."
    assert await describer.describe_desktop(b"png bytes") == "A fox & a crescent moon."
    assert len(chat.calls) == 2 and len(media.calls) == 2


async def test_a_chat_model_that_takes_no_images_leaves_pictures_to_the_media_model():
    bot, media, reader = FakeDownload(), FakeMediaClient(), Reader(None)
    describer = MediaDescriber(media, bot, image_reader=reader)
    assert await describer.describe(to_incoming(photo_message()).media) == "A fox & a crescent moon."
    assert reader.asked == 1 and len(media.calls) == 1


async def test_voice_never_goes_to_the_chat_model():
    bot, media, chat = FakeDownload(), FakeMediaClient(), FakeMediaClient(content="chat")
    reader = Reader(chat)
    voice = Voice(file_id="fake-voice", file_unique_id="voice-unique", duration=2, mime_type="audio/ogg")
    describer = MediaDescriber(media, bot, image_reader=reader)
    assert await describer.describe(to_incoming(tg(text=None, voice=voice)).media) == "A fox & a crescent moon."
    assert reader.asked == 0 and not chat.calls and media.calls[0][0][0]["content"][1]["type"] == "input_audio"


async def test_without_a_media_model_a_picture_still_reaches_the_chat_model_but_voice_does_not():
    class FailingStt:
        resting = False

        async def transcribe(self, data, *, mime):
            raise httpx.ConnectError("down")

    bot, chat = FakeDownload(), FakeMediaClient(content="A dog.")
    describer = MediaDescriber(None, bot, stt=FailingStt(), image_reader=Reader(chat))
    assert await describer.describe(to_incoming(photo_message()).media) == "A dog."
    voice = Voice(file_id="fake-voice", file_unique_id="voice-unique", duration=2, mime_type="audio/ogg")
    assert await describer.describe(to_incoming(tg(text=None, voice=voice)).media) is None
    assert len(chat.calls) == 1


async def test_a_spend_refusal_on_the_chat_model_is_not_retried_on_the_media_model():
    from dom.usage import ModelCallSkipped

    bot, media = FakeDownload(), FakeMediaClient()
    describer = MediaDescriber(media, bot, image_reader=Reader(FakeMediaClient(error=ModelCallSkipped())))
    with pytest.raises(ModelCallSkipped):
        await describer.describe_sticker(sticker_media())
    assert await describer.describe(to_incoming(photo_message()).media) is None
    assert not media.calls
