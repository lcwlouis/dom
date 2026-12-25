"""Serve the dashboard with a fictional Dom, for the new app's Playwright screenshots (web/screens).

    uv run python tests/web_preview.py --port 8765

It runs the real create_app, so the real auth middleware and CSP apply. Every name and message here is made up;
it never reads a real Dom's home. The bearer token below is a fixed local test value.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
import struct
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import uvicorn

sys.path.insert(0, str(Path(__file__).parent))

import dom.lazy_telegram  # noqa: E402, F401  # first, as in dom/cli.py: before anything imports aiogram
from dom import allowances, artifacts, capabilities, side_threads, traits  # noqa: E402
from dom.active_context import control, db, learning  # noqa: E402
from dom.config import load_config  # noqa: E402
from dom.review import SERVER  # noqa: E402
from dom.briefs import write_brief  # noqa: E402
from dom.actions import SendFile  # noqa: E402
from dom.desktop import guest_files  # noqa: E402
from dom.desktop.fleet import DesktopFleet  # noqa: E402
from dom.dispatch import Dispatcher  # noqa: E402
from dom.home import Home  # noqa: E402
from dom.workspace import ensure_workspace  # noqa: E402
from dom.llm import ChatClient  # noqa: E402
from dom.models import StoredMessage  # noqa: E402
from dom.plugins.manifest import validate_plugin  # noqa: E402
from dom.presence import Presence, read_habits  # noqa: E402
from dom import public_id  # noqa: E402
from dom.selfwork import task_files  # noqa: E402
from dom import skills  # noqa: E402
from dom.skills import Skill, write_skill  # noqa: E402
from dom.store import Store  # noqa: E402
from dom.telegram import handlers, owner  # noqa: E402
from dom.web import api as web_api  # noqa: E402
from dom.web.app import create_app  # noqa: E402
from dom.web.auth import Auth  # noqa: E402
from dom.web.shared import SOUL_INSTRUCTIONS  # noqa: E402
from dom import tracer, turn_log  # noqa: E402
from tghelpers import BOT_USER, OWNER, Clock, FakeBot, FixedRandom, ModelScript, no_sleep  # noqa: E402

TOKEN = "preview-token-" + "p" * 32
TOKEN_ENV = "DOM_PREVIEW_TOKEN"
NOW = datetime(2026, 11, 22, 20, 30, tzinfo=timezone.utc)  # a Sunday evening
CREW, ALEX, SAM = -4001, 4002, 4003


# The Settings page reads and writes this file. Fictional hosts; the one key below is a made-up value.
CONFIG = """\
timezone = "UTC"
leak_check = false
memory_self_edit = true
desktop_mode = "local"
monthly_spend_cap_usd = 30.0

[area_spend_caps_usd]
media = 5.0

[models.chat]
base_url = "http://homelab:8000/v1"
model = "example/chat-model"

[[models.chat.fallbacks]]
base_url = "https://llm.example.org/v1"
model = "example/chat-large"
api_key_env = "EXAMPLE_LLM_KEY"

[models.media]
base_url = "https://llm.example.org/v1"
model = "example/vision-model"
api_key_env = "EXAMPLE_LLM_KEY"

[models.drafting]
base_url = "https://drafts.example.net/v1"
model = "example/draft-model"
api_key_env = "EXAMPLE_DRAFTS_KEY"
reasoning_effort = "low"

[[models.drafting.fallbacks]]
base_url = "https://llm.example.org/v1"
model = "example/chat-large"
api_key_env = "EXAMPLE_LLM_KEY"

[models.search]
provider = "searxng"
base_url = "http://searxng:8080"

[[models.search.fallbacks]]
provider = "tavily"
base_url = "https://api.tavily.com"
api_key_env = "TAVILY_API_KEY"

[models.triage]
base_url = "https://openrouter.ai/api/alpha"
model = "example/classifier"

[[studio.voice_fallbacks]]
provider = "openrouter_tts"
model = "example/voice-model"
api_key_env = "EXAMPLE_VOICE_KEY"

[[studio.voice_fallbacks]]
provider = "gemini_tts"
model = "example-speech"
api_key_env = "EXAMPLE_SPEECH_KEY"

[[studio.image_fallbacks]]
provider = "openrouter_image"
model = "example/image-model"
api_key_env = "EXAMPLE_VOICE_KEY"

[[studio.video_fallbacks]]
provider = "openrouter_video"
model = "heygen/heygen-avatar-6-turbo"
api_key_env = "EXAMPLE_VOICE_KEY"
data_policy = "no_training"

[stt]
base_url = "http://speechbox:8000/v1"
model = "example/whisper-turbo"

[providers."Spare box"]
kind = "openai"
base_url = "http://sparebox:8000/v1"

[openers]
enabled = true

[active_context]
mode = "on"
"""


class Computer:
    """A desktop that is always ready, so the Desk shows a live computer. It never runs anything."""

    error = None
    client = None

    def status(self) -> str:
        return "ready"

    def touch(self) -> None:
        pass


async def _memory_health(app, now: datetime) -> None:
    """The memory doctor's last run, two hours ago: nothing left to fix, one question asked in the DM, and NOTES.md
    almost full (dom/memory_doctor.py). It files no proposal here, so Waiting for you keeps its own fixtures."""
    from dom import memory_doctor

    at = (now - timedelta(hours=2)).astimezone(timezone.utc).isoformat()
    question = await app.store.add_doctor_finding({
        "key": "preview-question", "kind": "contradiction", "file": "private/USER.md", "line": "- Likes long walks",
        "other_file": "memory/MEMORY.md", "other_line": "- Check weekday times.", "reason": "Two lines disagree.",
        "status": "question", "created_at": at,
    })
    await app.store.update_doctor_finding(question, status="asked", asked_at=at)
    await app.store.kv_set(memory_doctor.STATE_KEY, json.dumps({
        "last_run": (now - timedelta(hours=2)).isoformat(), "status": "done",
        "counts": {"notes": 8, "lines": 22, "checked": 8, "filed": 0, "questions": 1, "decisions": 2},
        "full": [{"file": "private/NOTES.md", "used": 2010, "limit": 2200}],
    }))
    # The harbour cafe's note made room: two older lines in its archive. The bakery's waits for the owner's look.
    app.home._write_regular("memory/places/the-harbour-cafe.former.md", "\n".join([
        "- Serves oat milk flat whites {any} [former 2026-11-20: archived]",
        "- Closed on Mondays in winter {any} [former 2026-11-28: archived]",
    ]) + "\n")
    app.home._write_regular("memory/places/the-bakery.unsettled-20261128T101500000000Z.json", "{}")


def _fictional_photo() -> bytes:
    """A made-up picture of a place: sky above, water below, a blue chair. No real photo is ever in the preview."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (480, 360), (190, 215, 235))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 200, 480, 360), fill=(70, 120, 160))
    draw.rectangle((150, 150, 210, 230), fill=(30, 70, 180))
    draw.rectangle((270, 150, 330, 230), fill=(30, 70, 180))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


async def _sticker_previews(app) -> None:
    from PIL import Image, ImageDraw

    packs = {
        "PocketCats_by_examplebot": ["lavender", "peachpuff", "lightcyan"],
        "NightSky_by_examplebot": ["skyblue", "gold", "pink", "lightgreen", "plum"],
        "TinyPlants_by_examplebot": [],
    }
    files = {}

    async def get_set(name):
        stickers = []
        for index, color in enumerate(packs[name]):
            image = Image.new("RGBA", (96, 96))
            draw = ImageDraw.Draw(image)
            if name.startswith("Pocket"):
                draw.polygon([(17, 46), (20, 15), (40, 32), (57, 32), (77, 15), (80, 46)], fill=color)
                draw.ellipse((14, 30, 83, 81), fill=color)
                for x in (34, 60):
                    draw.ellipse((x, 49, x + 5, 55), fill="midnightblue")
                draw.arc((42, 54, 54, 66), 0, 180, fill="midnightblue", width=2)
            else:
                draw.polygon([(48, 10), (59, 34), (86, 38), (66, 57), (71, 84), (48, 71),
                              (25, 84), (30, 57), (10, 38), (37, 34)], fill=color)
                draw.ellipse((43, 43, 53, 53), fill="white")
            out = io.BytesIO()
            image.save(out, "WEBP")
            key = f"{name}-{index}"
            files[key] = out.getvalue()
            stickers.append(SimpleNamespace(emoji="✨", file_id=key, file_size=len(files[key])))
        if name == "NightSky_by_examplebot":
            stickers.append(SimpleNamespace(emoji="🌙", file_id="night-sky-animation", is_animated=True))
        return SimpleNamespace(stickers=stickers)

    async def download(file_id):
        return io.BytesIO(files[file_id])

    app.stickers.bot = SimpleNamespace(get_sticker_set=get_set, download=download)
    app.home.write_sticker_sets(list(packs))
    app.home.write_sticker_descriptions({
        "NightSky_by_examplebot-0": "A pale blue star with a white centre",
        "NightSky_by_examplebot-1": "A golden star",
        "NightSky_by_examplebot-2": "A pink star",
        "NightSky_by_examplebot-3": "A green star with a bright centre",
    })
    app.home.write_sticker_names({"sets": {}, "stickers": {"NightSky_by_examplebot-1": "Polaris"}})
    await app.stickers.refresh()
    app.stickers.dashboard_previews()
    await app.stickers._preview_task


def screenshot() -> bytes:
    """A small plain PNG standing in for a screenshot Dom took."""
    width, height = 320, 200
    rows = b"".join(b"\x00" + b"".join(bytes((18 + y // 12, 52 + x // 8 % 60, 66 + y // 6)) for x in range(width)) for y in range(height))
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))  # noqa: E731
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


# A fictional provider model list (OpenRouter's shape): which models reason, and one that names its own levels.
PREVIEW_MODELS = {"data": [
    {"id": "example/chat-model", "name": "Example: Chat", "supported_parameters": ["tools", "reasoning"]},
    {"id": "example/chat-large", "name": "Example: Chat Large", "supported_parameters": ["tools", "reasoning"],
     "reasoning": {"supported_efforts": ["xhigh", "high", "medium", "low"], "default_effort": "medium"}},
    {"id": "example/coder-pro", "name": "Example: Coder Pro", "supported_parameters": ["tools", "reasoning"]},
    {"id": "example/draft-model", "name": "Example: Draft", "supported_parameters": ["tools", "reasoning"]},
    {"id": "example/tiny", "name": "Example: Tiny", "supported_parameters": ["tools"]},
    {"id": "example/vision-model", "name": "Example: Vision", "supported_parameters": ["tools"]},
]}
PREVIEW_HOMELAB_MODELS = {"data": [{"id": "example/chat-model"}, {"id": "example/tiny"}]}
# OpenRouter's decision models (GET /api/v1/models?output_modalities=decisions), for the triage picker.
PREVIEW_DECISIONS = {"data": [
    {"id": "example/classifier", "name": "Example: Classifier", "architecture": {"input_modalities": ["text"]},
     "pricing": {"prompt": "0.0000001"}, "context_length": 32000},
    {"id": "example/decider-flash:free", "name": "Example: Decider Flash (free)",
     "architecture": {"input_modalities": ["text"]}, "pricing": {"prompt": "0"}, "context_length": 128000},
    {"id": "example/decider-pro", "name": "Example: Decider Pro", "architecture": {"input_modalities": ["text", "image"]},
     "pricing": {"prompt": "0.000001"}, "context_length": 128000},
]}
# OpenRouter lists each media kind's models on its own (/images/models, /audio/speech/models, /videos/models).
PREVIEW_MEDIA_MODELS = {"data": [
    {"id": "example/image-model", "name": "Example: Image"},
    {"id": "example/voice-model", "name": "Example: Voice"},
]}

PREVIEW_AVATAR_MODELS = {"data": [
    {"id": "heygen/heygen-avatar-6", "name": "Avatar 6", "supported_resolutions": ["1080p"],
     "pricing_skus": {"duration_seconds_1080p": "0.10"},
     "architecture": {"input_modalities": ["image", "audio"], "output_modalities": ["video"]}},
    {"id": "heygen/heygen-avatar-6-turbo", "name": "Avatar 6 Turbo", "supported_resolutions": ["1080p"],
     "pricing_skus": {"duration_seconds_1080p": "0.05"},
     "architecture": {"input_modalities": ["image", "audio"], "output_modalities": ["video"]}},
]}


SOUL = """---
name: Dom
traits:
  humor: 0.6
  warmth: 0.7
---
# Dom

Dom likes quiet evenings.

## How he talks

- Short replies, **warm** and a little dry.
- One question at a time, never a list of them.
- Plans in `plain words`, with a [map link](https://example.org/map) when it helps.

> Friends first, plans second.
"""
SOUL_REPLY = json.dumps({
    "reply": "I'd keep the quiet evenings, but I do light up over a **board game**. Want me to say so?",
    "edit": {"old": "Dom likes quiet evenings.", "new": "Dom likes quiet evenings and the odd board game."},
})


def preview_models(script: ModelScript):
    """The fake providers: a model list for GET /models, a yes for a decisions request, else the chat script."""
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and (
            request.url.path.endswith("/videos/models") or request.url.params.get("output_modalities") == "video"
        ):
            return httpx.Response(200, json=PREVIEW_AVATAR_MODELS)
        if request.method == "GET" and request.url.params.get("output_modalities") == "decisions":
            return httpx.Response(200, json=PREVIEW_DECISIONS)
        if request.method == "GET" and request.url.path.endswith(("/images/models", "/speech/models")):
            return httpx.Response(200, json=PREVIEW_MEDIA_MODELS)
        if request.method == "GET" and request.url.path.endswith("/models"):
            # The home lab's server lists IDs and nothing else, so it can't say whether a model reasons.
            return httpx.Response(200, json=PREVIEW_HOMELAB_MODELS if request.url.host == "homelab" else PREVIEW_MODELS)
        if request.method == "GET" and request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"label": "preview"}})
        if request.url.path.endswith("/decisions"):
            return httpx.Response(200, json={"answers": {"check": {"type": "choice", "choice": "yes"}}})
        if request.method == "POST" and SOUL_INSTRUCTIONS[:40] in request.content.decode(errors="replace"):
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": SOUL_REPLY}}]})
        return script(request)
    return handle


def build(home: Path, port: int) -> handlers.App:
    (home / "config.toml").write_text(CONFIG)
    (home / ".env").write_text("EXAMPLE_LLM_KEY=preview-made-up-value\nTAVILY_API_KEY=preview-made-up-value\n")
    config = load_config(home).model_copy(update={"owner_id": OWNER, "desktop_mode": "local"})
    endpoint = config.models["chat"]
    config = config.model_copy(update={
        "web": config.web.model_copy(update={"dev_token_env": TOKEN_ENV, "bind": "127.0.0.1", "port": port}),
    })
    client = ChatClient(endpoint, None, httpx.AsyncClient(transport=httpx.MockTransport(preview_models(ModelScript()))), sleep=no_sleep)
    app = handlers.App(
        config=config, home=Home(home), store=Store(home, owner_id=OWNER), client=client,
        bot=FakeBot(), bot_username="dombot", sleep=no_sleep, bot_id=BOT_USER.id,
    )
    app.desktop_worker = DesktopFleet(app, sandbox_factory=lambda host, name: Computer())
    clock = Clock(NOW)
    app.dispatch = Dispatcher(app, Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock), None, no_sleep, clock)
    return app


async def message(app, chat_id, role, text, msg_id, at, sender=None):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), role=role, text=text, msg_id=msg_id, is_bot=role == "assistant",
        sender_user_id=sender, created_at=at.isoformat(), visibility_scope=app.store.visibility_for(chat_id),
    ))



async def preview_provenance(store, kind, at, chat_id):
    """Where a fictional kept item came from: the studio's voice, a cloud photo that was redone, one still unpriced."""
    def step(part, usage_kind, model, host, row, redo=False):
        return {"part": part, "kind": usage_kind, "model": model, "host": host, "usage_id": row, **({"redo": True} if redo else {})}

    if kind == "voice":
        return {"steps": [step("item", "studio_voice", "Higgs TTS", "local", None)], "preset": "Cosy", "seconds": 6.4, "duration": 4.2}
    if kind == "video_note":  # the scene still: a cloud first try, then a local redo that was kept
        still = await store.record_usage(at.isoformat(), "studio_image", "bytedance-seed/seedream-5-5", "openrouter.ai", chat_id, 0, 0, 0.021, 1)
        return {"steps": [
            step("still", "studio_image", "bytedance-seed/seedream-5-5", "openrouter.ai", still),
            step("still", "studio_image", "FLUX.2 klein", "local", None, redo=True),
            step("item", "studio_video", "FlashHead", "local", None),
        ], "kept_redo": ["still"], "outfit": "balcony", "preset": "Cosy", "seconds": 40.0, "duration": 6.5}
    model = "bytedance-seed/seedream-5-5"
    first = await store.record_usage(at.isoformat(), "studio_image", model, "openrouter.ai", chat_id, 0, 0, 0.043 if chat_id == OWNER else 0.0, 1)
    steps = [step("item", "studio_image", model, "openrouter.ai", first)]
    if chat_id != OWNER:  # its cost has not been reported yet
        return {"steps": steps, "outfit": "harbour", "preset": "Wistful", "seconds": 11.0}
    second = await store.record_usage(at.isoformat(), "studio_image", model, "openrouter.ai", chat_id, 0, 0, 0.043, 1)
    steps.append(step("item", "studio_image", model, "openrouter.ai", second, redo=True))
    return {"steps": steps, "kept_redo": ["item"], "outfit": "casual", "preset": "Cosy", "seconds": 18.5}

async def seed(app: handlers.App) -> None:
    store, now = app.store, NOW
    app.home.write_habits_line(datetime(2026, 1, 1, 23, 30).time(), datetime(2026, 1, 1, 7, 30).time())
    app.home.write_preset("classic", (
        "---\ntitle: Classic\ndescription: Keeping it easy today. A little wit, a little warmth, and no unnecessary drama."
        "\nmoods: [calm, content, relaxed]\ntraits:\n  humor: 0.6\n---\n"
    ))
    app.home.write_preset("smooth", "---\ntitle: Smooth\ndescription: Calm and easy.\nmoods: [tired, sad]\ntraits:\n  humor: 0.4\n---\n")
    for days, (name, mood, source) in zip((5, 4, 3, 2, 1), (
        ("smooth", "tired", "reflection"), ("classic", "relaxed", "reflection"), ("classic", "content", "reflection"),
        ("smooth", "", "switch"), ("smooth", "sad", "reflection"),
    )):
        await traits.record_pick(store, traits.load_preset(app.home, name), f"you're feeling {mood} today" if mood else "a switch",
                                 source, since=now.replace(hour=8, minute=4) - timedelta(days=days), now=now, mood=mood)
    await traits.record_pick(store, traits.load_preset(app.home, "classic"), "A slow Sunday.", "reflection",
                             since=now.replace(hour=8, minute=4), now=now, mood="relaxed")
    await owner.set_global_preset(app, traits.AUTO, "The owner")
    for chat_id, title in ((OWNER, "Owner"), (CREW, "Weekend crew"), (ALEX, "Alex")):
        await store.set_chat_auth_status(chat_id, "approved", title=title)
    await store.note_pending_chat(str(-4009), "Book swap", "Riley")
    # Groups the current bot can no longer reach (E74): one listed with its history kept, one the owner hid.
    for chat_id, title in ((-4005, "Old book club"), (-4006, "Hiking 2025")):
        await store.set_chat_auth_status(chat_id, "approved", title=title)
        await store.set_chat_reachable(chat_id, False, "bot was kicked")
        store._conn.execute("UPDATE chats SET unreachable_at = ? WHERE chat_id = ?", ((now - timedelta(days=2)).isoformat(), str(chat_id)))
    await store.hide_chat(-4006, True)
    # Alex, by name: the Memory page labels a person's notes by who they are, not their ID.
    store._conn.execute(
        "INSERT OR IGNORE INTO people_identities (person_key, telegram_user_id, current_handle, known_handles_json, "
        "display_name, preferred_name, profile_path, updated_at) VALUES ('uid_4002', 4002, 'alex_example', '[]', 'Alex', 'Alex', "
        "'memory/people/4002.md', ?)", (now.isoformat(),),
    )

    msg_id = 1
    for day in range(1, 14):  # a fortnight of evenings for the hourly bars
        for hour, sender in ((9, ALEX), (12, SAM), (18, ALEX), (19, SAM), (20, ALEX), (21, SAM), (21, ALEX), (22, SAM)):
            if (day + hour) % 3 or hour >= 19:
                at = (now - timedelta(days=day)).replace(hour=hour, minute=10)
                await message(app, CREW, "user", "Fictional chatter", msg_id, at, sender)
                msg_id += 1
    # Studio media in the owner's DM: a voice note this morning and a photo a few minutes ago, inside the gap. Both
    # are kept on disk, so the Library lists them; a photo in the crew's chat was removed past the cap.
    for chat_id, kind, minutes, scene, keep in (
        (OWNER, "voice", 600, "Good morning, the train is at nine.", True),
        (CREW, "photo", 60 * 26, "Dom at the harbour at dusk.", False),
        (OWNER, "video_note", 60 * 3, "Dom waving from the balcony.", False),
        (OWNER, "photo", 14, "Dom on a park bench with a paper cup of tea.", True),
    ):
        at = now - timedelta(minutes=minutes)
        data = screenshot() if kind == "photo" else b"OggS" + bytes(60)
        media = {"kind": kind, "scene": scene, "file_id": f"preview-{msg_id}"}
        media["made"] = await preview_provenance(app.store, kind, at, chat_id)
        if keep:
            media.update(await app.media_files.keep(chat_id, msg_id, kind, data, at))
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat_id), role="assistant", text="", msg_id=msg_id, is_bot=True, media_json=json.dumps(media),
            created_at=at.isoformat(), visibility_scope=app.store.visibility_for(chat_id),
        ))
        msg_id += 1
    replies = (
        (OWNER, "I've got it. I'll remind you tomorrow morning.", 9),
        (CREW, "That plan sounds suspiciously organised for us.", 32),
        (ALEX, "No worries, take your time.", 254),
    )
    for chat_id, text, minutes in replies:
        await message(app, chat_id, "assistant", text, msg_id, now - timedelta(minutes=minutes))
        msg_id += 1
    for minutes, text in ((60 * 49, "See you all at the next meeting."), (60 * 50, "Has everyone finished the book?")):
        await message(app, -4005, "user", text, msg_id, now - timedelta(minutes=minutes), ALEX)
        msg_id += 1
    for thread_id, minutes, text in ((2, 60 * 30, "Which chapter is this week's?"), (2, 60 * 29, "Chapter six."), (5, 60 * 28, "Swap list is pinned.")):
        await store.record_new_message(StoredMessage(  # a forum group: the Context page shows a window for each topic
            chat_id=str(CREW), role="user", text=text, msg_id=msg_id, sender_user_id=ALEX, thread_id=thread_id,
            created_at=(now - timedelta(minutes=minutes)).isoformat(), visibility_scope=store.visibility_for(CREW),
        ))
        msg_id += 1

    app.home._write_regular("SOUL.md", SOUL)
    app.home._write_regular("memory/MEMORY.md", "# Travel notes\n\n- Check weekday times.\n- Use Central as the default station.\n")
    app.home._write_regular("memory/people/river.md", "River prefers the early train.")
    app.home._write_regular(f"memory/people/{ALEX}.md", (
        "# Alex\n\n- Works as a nurse (as of 2026-11) {chat -4001}\n- Prefers tea to coffee {any}\n"
        "- Plans a trip to the coast (until 2027-04-30) {chat -4001} {entities person:4002|place:the-coast} {core dom 2026-11-20: she talks about it all the time}\n"
        "- Allergic to peanuts {core owner 2026-11-21}\n"
    ))
    app.home._write_regular(f"memory/people/{ALEX}.former.md", "- Works at the bakery (as of 2025-06) {any} [former 2026-03-01: replaced]\n")
    app.home._write_regular("memory/JOURNAL.md", (
        "## 2026-11-21\nMood: easy, a little sleepy\nThe crew planned Saturday's trip and Alex finally booked the train.\n"
        "Nudge: ask Alex how the night shift went.\n\n## 2026-11-22\nMood: bright\nA slow Sunday with long walks in the owner's DM.\n"
    ))
    app.home._write_regular("memory/journal/2026-09.md", (
        "# Journal 2026-09\nWeek 2026-W36: The crew started planning trips again.\nMonth 2026-09: A quiet month of plans.\n\n"
        "## 2026-09-03\nMood: curious\nRiver asked about the early train.\n"
    ))
    app.home._write_regular(f"memory/chats/{CREW}.md", "The crew plans a trip on Saturdays.")
    app.home._write_regular("memory/WORLD.md", (
        "# Dom's world\n\n## Home and work\n- Lives in a small flat above a bakery {entities place:the-bakery}\n"
        "- Draws picture books from a desk by the window\n\n## Routine\n"
        "- Weekday lunch: noodles, a rice bowl or a sandwich at the harbour cafe {entities place:the-harbour-cafe}\n"
        "- Thursday evening: usually the climbing gym\n\n## Regular spots\n- Coffee: the corner kiosk {core owner 2026-11-20}\n"
    ))
    app.home.write_file("memory/WORLD.change.json", json.dumps({"day": "2026-11-18", "reason": "He took up climbing and wanted a weekly slot for it."}))
    app.home._write_regular("memory/places/the-harbour-cafe.md", "- A small cafe on the water with blue chairs {any} {entities place:the-harbour-cafe}\n")
    app.home._write_regular("memory/places/the-bakery.md", "- The bakery downstairs, open from six {any}\n")
    await app.place_photos.save("the-harbour-cafe", _fictional_photo())
    await _memory_health(app, now)
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "- Likes long walks\n")
    # The shared workspace (W3): a document Dom was sent, a note of his and a picture.
    workspace = ensure_workspace(app.home.root)
    (workspace / "inbox").mkdir(exist_ok=True)
    (workspace / "inbox" / "train-times.csv").write_text("station,first,last\nCentral,05:40,23:55\nHarbour,05:52,23:41\n")
    (workspace / "notes.md").write_text("# Saturday trip\n\n- Meet at Central at 9.\n- Bring the blue bag.\n")
    (workspace / "harbour.png").write_bytes(_fictional_photo())
    # The files' own time, so the list's dates (and how they wrap) don't follow the clock the screens run at.
    listed = (now - timedelta(hours=26)).timestamp()
    for path in (workspace / "inbox" / "train-times.csv", workspace / "inbox", workspace / "notes.md", workspace / "harbour.png"):
        os.utime(path, (listed, listed))
    await _sticker_previews(app)
    await app.proposals.create("memory_edit", "", dict(WEEKEND_EDIT), "chat", notify=False)
    # Two more edits to the same note, so Waiting for you shows them as one group with its own Approve all.
    for text, reason in (("- Harbour trains run every 20 minutes.", "River checked the timetable."), ("- Bring snacks for the long ride.", "The crew asked for it.")):
        await app.proposals.create("memory_edit", "", {"file": "memory/MEMORY.md", "op": "add", "text": text, "reason": reason}, "chat", notify=False)
    await app.proposals.create(
        "soul_edit", "Mention that Dom enjoys board games", {"old": "Dom likes quiet evenings.", "new": "Dom likes quiet evenings and board games."},
        "reflection",
    )
    # An earlier import's fact the owner rejected: importing it again leaves it out ("you rejected this before").
    await app.memory_import.run("claude", "- Plays the trumpet")
    for row in await app.proposals.pending():
        if row["title"] == "Plays the trumpet":
            await app.proposals.decide(row["id"], False, revision=SERVER)
    # The last fact is one long link, which must wrap in the review on a phone.
    await app.memory_import.run(
        "chatgpt",
        "- Prefers tea to coffee\n- Walks on Saturday mornings\n"
        "- Saves walks at https://maps.example.org/trails/coastal-loop/sections/north-headland-to-harbour-viewpoint?layers=elevation,water-stops",
    )

    for index in range(148):
        outcome = "Replied in 1 bubble" if index % 12 < 5 else "Stayed quiet"
        await store.record_turn(now - timedelta(minutes=4 * index), CREW, "group", 1, [], "example/chat-model", False, 900, outcome)
    await store.record_usage(now.isoformat(), "chat", "example/chat-model", "llm.example.org", CREW, 900, 300, 0.42, 0)
    await app.dispatch.reminders.create("2026-11-22T21:45:00", "Water the plants")
    await app.dispatch.reminders.create("2026-11-23T08:00:00", "Check train times for Saturday")
    await app.dispatch.reminders.create("2026-11-24T18:30:00", "Pack a charger")
    await app.dispatch.reminders.create(
        "2026-11-25T07:15:00", "Check https://trains.example.org/timetables/central-to-harbor/saturday-early-departures-and-platform-changes",
    )

    # Work: a desktop task waiting for a sign-in, one finished, Dom's own tasks, skills and a brief.
    waiting = await store.enqueue_desktop_task(OWNER, "Find a train from Central to Harbor after 6 pm.")
    await store.update_desktop_task(waiting, OWNER, ("queued",), "waiting_owner", error="Sign in to continue.")
    finished = await store.enqueue_desktop_task(OWNER, "Look up opening hours for the library.", "shop")
    await store.update_desktop_task(finished, OWNER, ("queued",), "done", result=(
        "The library opens at 9 am on weekdays. Source: https://library.example.org/opening-hours/central-branch/"
        "weekdays-and-weekends-including-public-holidays-and-the-summer-timetable?ref=dom-desktop-task-lookup\n"
        "    Mon–Fri  09:00–18:00\n    Sat      10:00–16:00\n    Sun      closed\n"
        "As data:\n```json\n{\"weekdays\": \"09:00-18:00\", \"saturday\": \"10:00-16:00\", \"sunday\": null}\n```"
    ))
    planned, ran = await store.add_self_tasks([
        {"goal": "Read about slow-travel itineraries", "why": "The owner plans a trip.", "tools": ["browse"], "sites": ["travel.example.org"], "minutes": 10, "steps": 20},
        {"goal": "Check the weather page for Saturday", "why": "To suggest a coat.", "tools": ["browse"], "sites": [], "minutes": 5, "steps": 10},
    ], now - timedelta(hours=30), now - timedelta(hours=6))
    await store.update_self_task(ran["id"], ("planned",), "done", result="Saturday looks clear, 14 degrees.", files=["weather.png"])
    ended = (now - timedelta(hours=3)).isoformat()  # the store stamps real time; the screenshots need a fixed day
    store._conn.execute("UPDATE desktop_tasks SET finished_at = ? WHERE id = ?", (ended, finished))
    # The store stamps real time on enqueue too: pin both tasks to the preview's clock, so the list's order and
    # relative times hold in every screenshot.
    store._conn.execute("UPDATE desktop_tasks SET created_at = ? WHERE id = ?", ((now - timedelta(minutes=20)).isoformat(), waiting))
    store._conn.execute("UPDATE desktop_tasks SET created_at = ? WHERE id = ?", ((now - timedelta(hours=3, minutes=40)).isoformat(), finished))
    # Budgets: the waiting task started with 30 steps; the finished one was extended once with Keep going.
    store._conn.execute("UPDATE desktop_tasks SET steps = 12, steps_budget = 30 WHERE id = ?", (waiting,))
    store._conn.execute("UPDATE desktop_tasks SET steps = 41, steps_budget = 30, extra_steps = 30 WHERE id = ?", (finished,))
    store._conn.execute("UPDATE self_tasks SET finished_at = ? WHERE id = ?", (ended, ran["id"]))
    shots = task_files(app.home.root, str(ran["id"]))  # a folder named by the old number: the seeded task stands for one from before v0.9.2
    shots.mkdir(parents=True)
    (shots / "weather.png").write_bytes(screenshot())
    write_skill(app.home, Skill("trip-notes", "Keep a short note for each trip the owner plans", "Open the trip note.\nAdd the dates and the stations.\nKeep it under ten lines."), "")
    write_skill(app.home, Skill("weekly-recap", "Summarise the week on Sunday evening", "List the chats that were busy.\nName one thing to follow up."), "")
    skills.retire_skill(app.home, "weekly-recap")
    write_brief(app.home, now.date(), title="Wake groups gently", problem="Dom wakes a group the moment anyone says his name, even at 3 am.",
                proposal="- Wait for a second message\n- Skip the wake between 1 and 6 am\n\n```python\n"
                "if 1 <= now.hour < 6 and not urgent:\n    return None  # wait for the morning\n```", acceptance="1. No wake at 3 am\n2. Still wakes at 9 am")
    # A task for a group (Guest desktop under Files): it sent two screenshots to its chat, and the owner can look at them.
    asked = await store.enqueue_desktop_task(
        OWNER, "Show me the harbour forecast page and the tide table for Saturday.", "guest", guest=(CREW, "Weekend crew", "Sam"),
    )
    await store.update_desktop_task(asked, OWNER, ("queued",), "done", result="Saturday is clear; high tide at 14:10.")
    store._conn.execute("UPDATE desktop_tasks SET created_at = ?, finished_at = ? WHERE id = ?", (
        (now - timedelta(hours=5, minutes=2)).isoformat(), (now - timedelta(hours=5)).isoformat(), asked,
    ))
    token = (await store.get_desktop_task(OWNER, asked))["artifact_token"]
    guest_files.save(
        app.home.root, token, [SendFile("harbour forecast.png", screenshot()), SendFile("tide table.png", _fictional_photo())], keep_days=14,
    )
    # The files' own time, so the view's date never changes. The dashboard ages them on Dom's clock (NOW), so the
    # default 14 days never runs out on the real one.
    stamp = (now - timedelta(hours=5)).timestamp()
    for path in (guest_files.root(app.home.root) / token).iterdir():
        os.utime(path, (stamp, stamp))
    await app.dispatch.presence.wake(OWNER, read_habits(app.home), minutes=180)


PLUGIN = """name = "trip_planner"
description = "Plan a day trip from two stations"
version = "1"
network = true

[[tools]]
name = "plan"
description = "Plan a trip"
parameters = {type = "object"}

[[commands]]
name = "trip"
description = "Plan a day trip"

[[panels]]
id = "week"
title = "Trips this week"
"""
CALENDAR = """name = "wall_calendar"
description = "Show what is on the wall calendar"
version = "1"

[[tools]]
name = "events"
description = "List calendar events"
parameters = {type = "object"}

[[panels]]
id = "today"
title = "On the calendar"
"""
TIDES = """name = "tide_times"
description = "Show today's tide times"
version = "1"

[[tools]]
name = "tides"
description = "List today's tides"
parameters = {type = "object"}
"""
PANEL = {
    "title": "Trips this week",
    "paragraphs": ["Two day trips are planned. The Saturday one has the most stops."],
    "items": [["Saturday", "Central to Harbor"], ["Sunday", "Harbor to Hillside"]],
    "table": {"columns": ["Day", "Stops", "Travel time"], "rows": [["Saturday", "4", "1 h 20 min"], ["Sunday", "2", "40 min"]]},
}


async def seed_system(app: handlers.App) -> None:
    """System and Waiting: plugins (one pending, one approved with a panel), more proposals, turns and spend."""
    store, now = app.store, NOW
    runner = app.plugin_runner  # the sandbox never runs in the preview: its answers are fixed
    runner.trial = lambda *_: {"output": "Planned 2 trips.", "self_test": True}
    runner.self_test = lambda: True
    runner.run_request = lambda folder, request, manifest, *, approved_hash: PANEL
    for name, description, manifest, source in (
        ("wall_calendar", "Show what is on the wall calendar", CALENDAR, "def events():\n    return ['Dentist on Tuesday']\n"),
        ("trip_planner", "Plan a day trip from two stations", PLUGIN, "def plan(a, b):\n    return f'{a} to {b}'\n"),
    ):
        body = {"name": name, "description": description, "files": {"main.py": source}, "manifest_toml": manifest}
        if name == "trip_planner":  # made by a build: its card shows the build, its receipt and the tests it passed
            digest = validate_plugin(name, {"plugin.toml": manifest.encode(), "main.py": source.encode()}).hash
            body |= {"test_run": {"label": "self-test", "elapsed_ms": 40, "output": "Planned 2 trips.", "error": None}, "build": {
                "task": "d12", "project": "plugin-trip-planner", "commit": "4f2a9c1e0b7d", "hash": digest,
                "lines": ["Built: plugin-trip-planner at 4f2a9c1e0b7d.", "Tests: passed.",
                          f"Plugin trip_planner: valid, trial passed (self-test, 40 ms, in the container runner), hash {digest[:12]}…."],
                "tests": {"tests/test_plan.py": "import domtest\n\n\ndef test_plan():\n    assert domtest.call('tool', 'plan', {'a': 'Central', 'b': 'Harbor'})\n"},
            }}
        await app.proposals.create("plugin", "", body, "build" if "build" in body else "chat", notify=False)
    calendar = next(row for row in await store.list_plugins() if row["name"] == "wall_calendar")
    await app.plugins.mark_reviewed("wall_calendar", calendar["hash"])
    await app.plugins.decide("wall_calendar", calendar["hash"], "approve")
    # A plugin the owner turned down: it shows as Rejected, with Review again.
    await app.proposals.create("plugin", "", {
        "name": "tide_times", "description": "Show today's tide times", "files": {"main.py": "def tides():\n    return []\n"},
        "manifest_toml": TIDES,
    }, "chat", notify=False)
    tides = next(row for row in await store.list_plugins() if row["name"] == "tide_times")
    await app.plugins.decide("tide_times", tides["hash"], "reject")

    await app.proposals.create(
        "skill", "Skill: packing-list", {"name": "packing-list", "description": "Keep a packing list for each trip", "body": "Open the trip note.\nList what to bring.\nTick items off."},
        "chat", notify=False,
    )
    await app.proposals.create("lan_address", "The printer moved", {"old": "192.0.2.10", "new": "192.0.2.20", "name": "printer", "places": ["config.toml"]}, "chat", notify=False)
    await store.create_proposal(
        "cross_chat", "Tell the crew about Saturday",
        {"text": "Heads up: the train on Saturday leaves at 9 am.", "reason": "The owner asked Dom to share the plan.", "leak_score": 0},
        "chat", now.isoformat(),
    )
    # Between chats: Sam asked for the owner in the crew's chat and Dom told him; Alex's ask was only logged, in shadow.
    await store.resolve_person(SAM, "@sam_example", "Sam")
    for said_by, gist, minutes, state, shadow, why in (
        (SAM, "Sam wants to know if you're still coming on Saturday.", 25, "waiting", 0, "Dom told the owner"),
        (ALEX, "asked for the owner", 190, "done", 1, "mentioned the owner; the owner wrote in the chat himself"),
    ):
        at = (now - timedelta(minutes=minutes)).isoformat()
        store._conn.execute(
            "INSERT INTO mind (kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, state, "
            "why, shadow, created_at, updated_at, expires_at) VALUES ('ask', ?, 'group', 'Weekend crew', 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (CREW, said_by, gist, state, why, shadow, at, at, (now + timedelta(hours=20)).isoformat()),
        )
    # A rule the owner gave in words: no pings about the crew's polls.
    await store.add_mind_rule(
        now, scope="chat", chat_id=CREW, kind="ask", effect="never", description="polls are never for me",
    )
    old = await app.proposals.create("soul_edit", "Mention tea", {"old": "Dom likes quiet evenings.", "new": "Dom likes quiet evenings and tea."}, "reflection", notify=False)
    await app.proposals.decide(old, False, revision=SERVER)

    # Goals and noticings (R6, R7): two goals under way, one paused, and two things Dom noticed overnight.
    walk = await app.goals.create("Walk 8,000 steps most days", category="health", check_in_rhythm="every_few_days")
    await app.goals.create("Book the coast trip with Alex", category="relationships", target_date="2026-12-20", check_in_rhythm="weekly")
    guitar = await app.goals.create("Practise guitar twice a week", category="interests", check_in_rhythm="weekly")
    await app.goals.set_status(guitar["id"], "paused")
    await app.goals.add_progress(walk["id"], "Three good days this week.")
    # Assistant mode (R15): what became of each message's last day, as the Settings card shows it.
    await store.kv_set_many({
        "assistant:morning:last": json.dumps({"day": "2026-11-21", "state": "sent", "at": "2026-11-21T00:06:00+00:00"}),
        "assistant:evening:last": json.dumps({"day": "2026-11-21", "state": "asleep", "at": "2026-11-21T13:40:00+00:00"}),
    })
    # An older night's card, still waiting: For you folds it under "1 older idea".
    earlier = now - timedelta(days=2)
    await store.create_noticings(earlier.date().isoformat(), [
        {"kind": "idea", "title": "Try the noodle bar by the station", "body": "You wanted somewhere new for lunch.",
         "action_kind": "chat", "action_payload_json": "{}", "source_kind": "goal", "source_chat_id": None,
         "source_msg_id": None, "source_label": "Goals"},
    ], earlier.isoformat())
    await store.create_noticings(now.date().isoformat(), [
        {"kind": "followup", "title": "Ask Alex how the night shift went", "body": "She mentioned a double shift on Friday.",
         "action_kind": "chat", "action_payload_json": "{}", "source_kind": "owner_dm", "source_chat_id": None,
         "source_msg_id": None, "source_label": "your DM"},
        {"kind": "deadline", "title": "Saturday's train needs booking", "body": "Fares go up on Thursday.",
         "action_kind": "reminder", "action_payload_json": "{}", "source_kind": "memory", "source_chat_id": None,
         "source_msg_id": None, "source_label": "Dom's notes"},
    ], now.isoformat())

    for day in range(1, 29):  # a month of spend, with the odd fallback
        at = (now - timedelta(days=day)).replace(hour=14).isoformat()
        await store.record_usage(at, "chat", "example/chat-model", "llm.example.org", CREW, 900, 300, 0.2 + day % 5 * 0.07, int(day % 9 == 0))
        if day % 2 == 0:
            await store.record_usage(at, "search", "example/classifier", "homelab", CREW, 300, 20, 0.04 + day % 3 * 0.01, 0)
        if day % 4 == 0:
            await store.record_usage(at, "reflection", "example/chat-large", "llm.example.org", None, 1500, 400, 0.18, 0)
    await store.record_usage(now.isoformat(), "search", "example/classifier", "homelab", CREW, 300, 20, 0.05, 0)
    await store.record_usage(now.isoformat(), "media", "example/vision-model", "llm.example.org", ALEX, 800, 60, 0.11, 0)
    # A call to a model Dom has no price for: counted at the dearest known rate, and shown as an estimate.
    await store.record_usage(now.isoformat(), "memory", "claude-example-9", "api.anthropic.com", CREW, 12_000, 300, 0.1, 0, True)

    call = {
        "kind": "chat", "model": "example/chat-model", "host": "homelab", "fallback": False, "status": 200, "duration_ms": 1900,
        "input_tokens": 2048, "output_tokens": 96, "cached_tokens": 1536, "system_hash": "9f3a2c", "tools_hash": "4be1d7",
        "user_hash": "c07a11", "user_prefix_hash": "1d5e90",
    }
    await store.record_turn(
        now - timedelta(minutes=2), CREW, "group", 2, ["final", "web_search", "lock_wait@900", "model@1900", "web_search@1100", "typing@1600", "send@120"],
        "example/chat-model", True, 5600, "Replied in 2 bubbles", model_calls=[call], first_bubble_ms=4200, last_bubble_ms=5600,
    )
    await store.record_turn(
        now - timedelta(minutes=3), OWNER, "owner_dm", 1, ["final", "model@1300", "typing@800"], "example/chat-model", False, 2100,
        "Held back: leak check", model_calls=[{**call, "duration_ms": 1300, "cached_tokens": 0}], first_bubble_ms=None, last_bubble_ms=None,
    )
    # A turn that searched twice and called the model twice: repeated steps and stages must still render.
    await store.record_turn(
        now - timedelta(minutes=5), OWNER, "owner_dm", 1, ["web_search", "web_search", "final", "model@700", "web_search@400", "model@900", "send@100"],
        "example/chat-model", False, 2100, "Replied in 1 bubble", model_calls=[call, {**call, "duration_ms": 900}], first_bubble_ms=2000, last_bubble_ms=2100,
    )

    # A turn whose reaction Telegram refused: it carries the chip, and it is the week's one rejected reaction.
    await store.record_turn(
        now - timedelta(minutes=7), CREW, "group", 1, ["reaction rejected: REACTION_INVALID", "typing@300"], "example/chat-model", False, 800,
        "Reaction failed", model_calls=[{**call, "duration_ms": 600}],
    )

    # Fictional saved logins, site permissions, and approvals history for System -> Access (deterministic fixed key).
    from dom.config import set_dotenv

    set_dotenv(app.home.root, "DOM_MASTER_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
    await app.desktop_permissions.save_login(
        site="library.example.org", label="City library", username="reader", password="preview-only-password",
    )
    await app.desktop_permissions.set_site_rule("library.example.org", "fill_login", "allow")
    await app.desktop_permissions.record_decision(
        action="fill_login", site="library.example.org", detail="City library (re***)",
        status="allowed_always", decided_via="telegram",
    )
    await app.desktop_permissions.record_decision(
        action="download", site="docs.example.org", detail="Files: itinerary.pdf",
        status="rejected", decided_via="dashboard",
    )
    await app.store.pac_tx(
        allowances.add, "calendar_invite", "", "sam@example.org", via="card", now=NOW - timedelta(days=3),
    )


TRACED_TURN = 900  # the owner-DM turn whose trace the Talk screens open (/app/talk?trace=1&turn=900)


async def seed_talk(app: handlers.App) -> None:
    """The owner DM on the Talk page, one message typed on the dashboard, and the full trace of Dom's answer."""
    store, now = app.store, NOW
    start = now - timedelta(minutes=6)
    lines = [
        ("user", "Are we still on for board games on Friday?", 70, 0, "dashboard"),
        ("assistant", "Yes! Alex is bringing the new one with the trains.", 71, 9, None),
        ("assistant", "Want me to remind you on Friday afternoon?", 72, 11, None),
    ]
    for role, text, msg_id, seconds, origin in lines:
        await store.record_new_message(StoredMessage(
            chat_id=str(OWNER), role=role, text=text, msg_id=msg_id, is_bot=role == "assistant",
            sender_user_id=None if role == "assistant" else OWNER, created_at=(start + timedelta(seconds=seconds)).isoformat(),
            visibility_scope=store.visibility_for(OWNER), origin=origin,
        ))
    # A side thread off the first message, settled, with the line it left for the main chat.
    side = await side_threads.create(store, OWNER, title=lines[0][1], origin="dashboard", anchor_msg_id=70)
    for role, text, msg_id, seconds in (
        ("user", "Should I bring snacks too?", 73, 30), ("assistant", "Chips and the good salsa. There'll be six of you.", 74, 38),
    ):
        await store.record_new_message(StoredMessage(
            chat_id=str(OWNER), role=role, text=text, msg_id=msg_id, is_bot=role == "assistant", thread_id=side.thread_id,
            reply_to_msg_id=70 if msg_id == 73 else 73, sender_user_id=None if role == "assistant" else OWNER,
            created_at=(start + timedelta(seconds=seconds)).isoformat(), visibility_scope=store.visibility_for(OWNER),
            origin="dashboard" if role == "user" else None,
        ))
    await side_threads.set_summary(store, OWNER, side.thread_id, "Bringing chips and salsa for six", start + timedelta(seconds=38))
    await store.mark_chat_read(OWNER, 72)  # answered already: the preview must not answer it again at start
    await store.mark_chat_read(OWNER, 74, thread_id=side.thread_id)
    calls = [{"kind": "chat", "model": "example/chat-model", "input_tokens": 2048, "output_tokens": 96, "cached_tokens": 1536}]
    row = await store.record_turn(start, OWNER, "owner_dm", 1, ["final"], "example/chat-model", False, 11000, "Replied",
                                  model_calls=calls, first_bubble_ms=9000, last_bubble_ms=11000)
    # What the turn cost, so Your DM's (i) on Dom's bubbles has a price.
    spent = await store.record_usage((start + timedelta(seconds=3)).isoformat(), "chat", "example/chat-model", "homelab", OWNER, 2048, 96, 0.00042, 0, True)
    store._conn.execute("UPDATE turns SET id = ? WHERE id = ?", (TRACED_TURN, row))
    await store.link_usage_to_turn(TRACED_TURN, [spent])

    writer = tracer.TraceWriter(tracer.TraceStore(app.home.root / "traces.db"), lambda: (7, 256_000_000), tracer.Secrets)
    app.traces = writer
    trace = turn_log.TurnTrace(chat_id=OWNER, scope="owner_dm", started=start.timestamp(), outcome="Replied",
                               model="example/chat-model", row_id=TRACED_TURN)
    at = start.timestamp()
    trace.timings = ["debounce@1500", "model@1300", "typing@2400", "send@120"]
    trace.events = [
        {"type": "arrival", "at": at + 0.1, "stage": "triage", "msg_id": 70, "state": "online", "scope": "owner_dm", "unread": 1, "skills": []},
        {"type": "triage", "at": at + 0.6, "mode": "online", "verdict": {"action": "reply", "confidence": 0.94, "done": "yes", "done_confidence": 0.81, "skill": None, "emoji": "👍"}},
        {"type": "arrival", "at": at + 1.6, "stage": "turn", "msg_id": 70, "state": "online", "unread": 1, "catch_up": False},
        {"type": "prompt", "at": at + 1.7, "fingerprint": "system=9f3a2c tools=4be1d7 window=1d5e90", "scope": "owner_dm", "messages": 2, "tools": ["web_search", "remind"]},
    ]
    call = turn_log.ModelCall("chat", "example/chat-model", False, "9f3a2c", "4be1d7", "c07a11", "1d5e90", duration_ms=1300,
                              status=200, input_tokens=2048, output_tokens=96, cached_tokens=1536, host="homelab")
    answer = json.dumps({"bubbles": [{"text": lines[1][1]}, {"text": lines[2][1]}]})
    call.raw = httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": answer}}],
                                         "usage": {"prompt_tokens": 2048, "completion_tokens": 96, "cost": 0.00042}})
    request = {"model": "example/chat-model", "messages": [
        {"role": "system", "content": "You are Dom. (The made-up system message of the preview.)"},
        {"role": "user", "content": "<notes>Board games on Fridays.</notes>\n<chat_window>…</chat_window>\n<turn_note>Sunday evening.</turn_note>"},
    ], "tools": [{"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}},
                 {"type": "function", "function": {"name": "remind", "parameters": {"type": "object"}}}]}
    trace.events += [
        {"type": "model_call", "at": at + 3.0, "call": call, "request": request, "url": "https://llm.example/v1/chat/completions", "error": None},
        {"type": "actions", "at": at + 3.0, "actions": json.loads(answer)},
        {"type": "delivery", "at": at + 9.0, "kind": "bubble", "chat_id": OWNER, "msg_id": 71, "text": lines[1][1]},
        {"type": "delivery", "at": at + 11.0, "kind": "bubble", "chat_id": OWNER, "msg_id": 72, "text": lines[2][1]},
    ]
    await writer.write(trace)


PAC_ENV = {"mode": "on", "owner_id": OWNER, "covers": False}


async def seed_activities(app: handlers.App) -> None:
    """What other chats may know (PAC): two chats turned on, a live pick with a pending Allow behind its note, a typed
    line and directives, a draft and a learning card waiting, and a few days of Carried history, through the real
    commit path (dom.active_context). Every predicate is a seed or a made-up one; no owner text is stored."""
    store = app.store
    # The leak guard needs a Jev the preview doesn't have: `on` is what this preview shows (§10).
    app.active_context.leak_guard_on = lambda: True
    seq = iter(range(1, 1000))

    def tx(fn, *args, **kwargs):
        with store._tx() as conn:
            return fn(conn, *args, **kwargs)

    def deliver(at):
        refs = [(c, p, item["token"]) for c, p, item in tx(db.unsent_pending)]
        return tx(db.deliver, refs, at, 30)

    def recompute(at, end=None):
        def apply(conn):
            db.purge(conn, at)
            db.recompute(conn, db.Ctx(at, end=end) if end else db.Ctx(at), mode="on", owner_id=OWNER)
        tx(apply)

    def entry(predicate):
        return store._conn.execute("SELECT id FROM pac_entries WHERE predicate = ?", (predicate,)).fetchone()[0]

    def pick(predicate, at):
        def apply(conn):
            chosen = db.entry(conn, entry(predicate))
            until = db.pick_until(conn, chosen["family"], at, None)
            event = db.write_pick(conn, at, entry_id=chosen["id"], cover=None, until=until, source_ids=sources,
                                  seq=next(seq), action="pick")
            db.recompute(conn, db.Ctx(at, event_id=event), mode="on", owner_id=OWNER)
        tx(apply)
        deliver(at + timedelta(seconds=5))
        recompute(at + timedelta(minutes=1))

    msg_id = iter(range(900, 1000))

    async def reply(chat_id, text, at):
        heard = tx(lambda c: db.heard_ids_for(db.effective(db.view_row(c, chat_id), at)))
        await store.record_new_message(StoredMessage(
            chat_id=str(chat_id), role="assistant", text=text, msg_id=next(msg_id), is_bot=True, created_at=at.isoformat(),
            visibility_scope=store.visibility_for(chat_id), pac_heard=tuple(heard),
        ))

    today = NOW.replace(hour=0, minute=0)
    friday, saturday = today - timedelta(days=2), today - timedelta(days=1)
    sources = [row[0] for row in store._conn.execute(
        "SELECT id FROM messages WHERE chat_id = ? AND role = 'user' ORDER BY id DESC LIMIT 1", (str(OWNER),))]
    turned_on = NOW - timedelta(days=4)
    tx(db.ensure_seeds, turned_on - timedelta(hours=1))
    tx(control.chat_on, CREW, 6, "dashboard", turned_on, PAC_ENV)
    # Alex's starting table: work never comes up there.
    tx(control.chat_on, ALEX, None, "dashboard", turned_on + timedelta(minutes=2), PAC_ENV, {"f:working": "nothing"})
    deliver(turned_on + timedelta(minutes=2))
    tx(db.set_level, f"e:{entry('is out to eat')}", f"chat:{ALEX}", "specific", "dashboard", turned_on + timedelta(minutes=5))

    # Friday: dinner out, which simply ran out. The leak screen stalled for a while that evening (a live gate).
    tx(db.event, "degraded", friday.replace(hour=19, minute=40), stage="screen")
    tx(db.event, "canary", friday.replace(hour=20, minute=10), stage="pass")
    pick("is out to eat", friday.replace(hour=19))
    await reply(CREW, "They're out tonight, I'll pass it on later.", friday.replace(hour=19, minute=20))
    await reply(CREW, "Saving you a seat for next time.", friday.replace(hour=19, minute=45))
    await reply(ALEX, "Enjoy dinner, no rush.", friday.replace(hour=19, minute=30))
    recompute(saturday.replace(hour=2), end="expired")

    # Saturday: the gym. Too much from the note for the crew; later the whole status was withdrawn from here.
    pick("is at the gym", saturday.replace(hour=14))
    await reply(CREW, "Out and about, back later.", saturday.replace(hour=14, minute=10))
    await reply(ALEX, "Sounds like a busy one.", saturday.replace(hour=14, minute=15))
    tx(control.too_much, [CREW], "note", saturday.replace(hour=14, minute=30), PAC_ENV)
    recompute(saturday.replace(hour=17), end="expired")
    ended = [row[0] for row in store._conn.execute(
        "SELECT id FROM pac_heard WHERE chat_id = ? AND (ended IS NULL OR ended != 'withdrawn') AND until_at IS NOT NULL", (ALEX,))]
    tx(control.withdraw, ended[-1:], "dashboard", saturday.replace(hour=18), PAC_ENV)

    # Tonight: working late, replaced by drinks; Alex was just allowed to hear "out for drinks" (still in its hold).
    pick("is working late", today.replace(hour=18))
    pick("is out for drinks", today.replace(hour=20, minute=5))
    await reply(CREW, "Out tonight, they'll catch up tomorrow.", today.replace(hour=20, minute=12))

    def slot(conn, at, name, target, value, until):
        event = db.write_slot(conn, at, name, target, value, until, seq=next(seq), action=name.partition(":")[0])
        db.recompute(conn, db.Ctx(at, event_id=event), mode="on", owner_id=OWNER)

    tx(slot, today.replace(hour=20, minute=6), "availability", "everywhere",
       {"state": "slow", "t": db.iso(today.replace(hour=22))}, today.replace(hour=22))
    deliver(today.replace(hour=20, minute=6, second=3))
    tx(slot, today.replace(hour=20, minute=7), "directive:media", f"chat:{CREW}", {"value": "off"}, today.replace(hour=23))
    tx(slot, today.replace(hour=20, minute=7), "directive:tone", "chat:-4005", {"value": "low_key"}, today.replace(hour=23))
    recompute(today.replace(hour=20, minute=8))
    tx(control.set_level, f"e:{entry('is out for drinks')}", f"chat:{ALEX}", "specific", "dashboard",
       NOW - timedelta(seconds=10), PAC_ENV)
    deliver(NOW - timedelta(seconds=8))

    # The list: how often each was used, an archived seed, a rejected draft, and a refused one in the History.
    for predicate, uses, at in (("is out to eat", 6, friday.replace(hour=19)), ("is at the gym", 3, saturday.replace(hour=14)),
                                ("is working late", 4, today.replace(hour=18)), ("is out for drinks", 2, today.replace(hour=20, minute=5)),
                                ("is in meetings", 9, today - timedelta(days=5))):
        store._conn.execute("UPDATE pac_entries SET uses = ?, last_used_at = ? WHERE id = ?", (uses, db.iso(at), entry(predicate)))
    store._conn.execute("UPDATE pac_entries SET status = 'archived', decided_at = ? WHERE id = ?",
                        (db.iso(today - timedelta(days=6)), entry("is on the road")))
    out = store._conn.execute("SELECT id FROM pac_entries WHERE family = 'out' AND level = 'general'").fetchone()[0]
    store._conn.execute(
        "INSERT INTO pac_entries (family, level, parent_id, predicate, slot, status, origin, created_at, decided_at) "
        "VALUES ('out', 'specific', ?, 'is at a book fair', 'part', 'rejected', 'drafted', ?, ?)",
        (out, db.iso(today - timedelta(days=9)), db.iso(today - timedelta(days=8))),
    )
    tx(db.event, "draft_refused", saturday.replace(hour=11), stage="V3")

    # Waiting: a draft under "out", and a learning card for the crew (two days of telling them about dinner).
    drafted = NOW - timedelta(minutes=40)
    concert = store._conn.execute(
        "INSERT INTO pac_entries (family, level, parent_id, predicate, slot, status, origin, created_at) "
        "VALUES ('out', 'specific', ?, 'is at a concert', 'part', 'pending', 'drafted', ?)", (out, db.iso(drafted)),
    ).lastrowid
    tx(db.event, "draft", drafted, stage="specific", entry_id=concert)
    proposal = await store.create_proposal(
        "activity_draft", 'New activity: "The owner is at a concert" (under "out")',
        {"entry_id": concert, "rev": 0, "family": "out", "predicate": "is at a concert", "new_family": False},
        f"pac:{concert}", drafted.isoformat())
    store._conn.execute("UPDATE pac_entries SET proposal_id = ? WHERE id = ?", (proposal, concert))
    eat = entry("is out to eat")
    store._conn.execute("INSERT INTO pac_evidence (entry_id, chat_id, days) VALUES (?, ?, ?)",
                        (eat, CREW, json.dumps(["2026-11-19", "2026-11-21"])))
    snapshot = tx(learning._snapshot, eat, CREW)
    card = await store.create_proposal(
        "activity_level", 'Let Weekend crew hear "is out to eat"?',
        {"entry_id": eat, "chat_id": CREW, "snapshot": snapshot, "predicate": "is out to eat"},
        f"pac:{eat}:{CREW}", (NOW - timedelta(hours=2)).isoformat())
    store._conn.execute("UPDATE pac_evidence SET proposal_id = ? WHERE entry_id = ? AND chat_id = ?", (card, eat, CREW))
    # What Dom has noticed besides: one day so far, one snoozed, one retired.
    store._conn.execute("INSERT INTO pac_evidence (entry_id, chat_id, days) VALUES (?, ?, ?)",
                        (entry("is in meetings"), CREW, json.dumps(["2026-11-20"])))
    store._conn.execute("INSERT INTO pac_card_state (entry_id, chat_id, snoozed_until, not_nows) VALUES (?, ?, ?, 1)",
                        (entry("is running errands"), CREW, db.iso(today + timedelta(days=49))))
    store._conn.execute("INSERT INTO pac_card_state (entry_id, chat_id, not_nows, retired) VALUES (?, ?, 2, 1)",
                        (entry("is taking a nap"), CREW))

    # Health: this morning's canary run and today's use of the caps.
    def health(conn):
        at = today.replace(hour=4)
        db.event(conn, "canary", at, stage="pass")
        st = db.state(conn)
        st["notices"]["canary"] = {"at": db.iso(at), "missed": [], "reached": 24, "reason": "daily"}
        st["notices"]["counts"] = {"day": today.date().isoformat(), "read": 14, "observe": 3, "draft": 1}
        db.set_notices(conn, st["notices"])
    tx(health)


async def seed_jobs(app: handlers.App) -> None:
    """Three fictional scheduled jobs: one active brief, one already run today and moved later, one paused with a held message."""
    store, now = app.store, NOW  # Sunday 2026-11-22 20:30 UTC
    created = (now - timedelta(days=5)).isoformat()
    brief = await store.create_job(
        {
            "title": "Morning tech brief",
            "instruction": "Send the top three tech headlines in two short sentences.",
            "queries": ["top tech headlines {today}"],
            "days": 31,  # Weekdays
            "at": "08:00",
        },
        "dm", created, "unlimited",
    )
    # An imported job exists only through its approved card, so the fixture approves one the way the owner would.
    fx_fields = {
        "title": "SGD/USD check",
        "instruction": "Check SGD/USD and message only if it moved more than 1% today.",
        "queries": ["SGD USD exchange rate {today}"],
        "days": 127,  # Daily
        "at": "22:00",  # moved later today after 09:00 slot ran -> waits for tomorrow
    }
    imported_card = await store.propose_import_job(
        "SGD/USD check", {**fx_fields, "source": "import:chatgpt", "key": "preview-fx", "outside_content": "imported"},
        "import:chatgpt", created,
    )
    assert imported_card == "proposed"
    card_id = store._conn.execute("SELECT id FROM proposals WHERE kind = 'job' AND status = 'pending'").fetchone()[0]
    fx = await store.approve_job_proposal(card_id, created, "unlimited", lambda body: (fx_fields, "daily"), revision=SERVER)
    assert fx is not None
    nudge = await store.create_job(
        {
            "title": "Sunday reading nudge",
            "instruction": "Send a short reminder to pick a chapter for tonight.",
            "queries": [],
            "days": 64,  # Sun
            "at": "09:00",
        },
        "dashboard", created, "unlimited",
    )

    # Morning tech brief: sent Friday morning.
    fri = now - timedelta(days=2)
    run_brief = await store.claim_job_run(brief, fri.date().isoformat(), fri.replace(hour=8, minute=1).isoformat())
    await store.record_usage(
        fri.replace(hour=8, minute=1).isoformat(), "job", "example/chat-model", "llm.example.org",
        OWNER, 820, 95, 0.03, 0, job_run_id=run_brief["id"],
    )
    await store.finish_job_run(
        run_brief, "sent", fri.replace(hour=8, minute=2).isoformat(),
        output="Three quick ones this morning: chip supply tightened again, a new open-source browser engine hit beta, and transit cards go tap-only next quarter.",
        job_stamp=brief["updated_at"],
    )

    # SGD/USD check: ran today at 09:00 (sent), then owner moved time to 22:00 today -> waits for tomorrow.
    run_fx = await store.claim_job_run(fx, now.date().isoformat(), now.replace(hour=9, minute=1).isoformat())
    await store.record_usage(
        now.replace(hour=9, minute=1).isoformat(), "job", "example/chat-model", "llm.example.org",
        OWNER, 760, 70, 0.04, 0, job_run_id=run_fx["id"],
    )
    await store.finish_job_run(
        run_fx, "sent", now.replace(hour=9, minute=2).isoformat(),
        output="SGD/USD moved 1.2% since yesterday morning (1.34 → 1.32).",
        job_stamp=fx["updated_at"],
    )

    # Sunday reading nudge: held today and paused after 3 failures.
    run_nudge = await store.claim_job_run(nudge, now.date().isoformat(), now.replace(hour=9, minute=3).isoformat())
    await store.record_usage(
        now.replace(hour=9, minute=3).isoformat(), "job", "example/chat-model", "llm.example.org",
        OWNER, 540, 60, 0.01, 0, job_run_id=run_nudge["id"],
    )
    await store.finish_job_run(
        run_nudge, "held", now.replace(hour=9, minute=4).isoformat(),
        detail="the output screen flagged the message",
        output="Tap the voucher link to claim a free ebook before tonight.",
        job_stamp=nudge["updated_at"],
    )
    fresh_nudge = await store.get_job(nudge["id"])
    await store.set_job_status(
        nudge["id"], fresh_nudge["updated_at"], "paused", "failures", now.replace(hour=9, minute=5).isoformat(),
    )
    store._conn.execute("UPDATE jobs SET public_id = 'j' || printf('%015x', id)")


WEEKEND_EDIT = {"file": "memory/MEMORY.md", "op": "add", "text": "- Check weekend times too.", "reason": "The next trip is on Saturday."}


async def seed_layered(app: handlers.App) -> None:
    """Layered memory (--layered): the seeded notes moved to pages, then a few made-up facts on each kind of page, an
    owner's correction and one overnight move in Recent changes, an Inbox card of every kind, Dom's feelings about
    Alex (his own page only) and his interests. Every stamp is fixed to the preview's clock, so the screens hold."""
    from dom.memory import db as mdb, engine, service

    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    for stale in (app.home.root / "memory/places").glob("*.unsettled-*.json"):
        stale.unlink()  # an unsettled edit holds the move back (migrate.settle); the preview's is only for the doctor
    await service.start(app)
    if not await service.ready(app):
        raise SystemExit("layered memory didn't start in the preview")
    # The move closed the note edits waiting from before it (they would change a copy Dom no longer reads): the same
    # edit, filed again, is a card on the facts, and waits in the Inbox like any memory edit.
    await app.proposals.create("memory_edit", "", dict(WEEKEND_EDIT), "chat", notify=False)
    app.home._write_regular("memory/INTERESTS.md", "# Interests\n- Picture books with no words\n- Bouldering\n- Night trains\n")
    with app.store._tx() as conn:
        me = mdb.owner_entity(conn, OWNER)
        alex = mdb.person_entity(conn, OWNER, ALEX, "Alex")
        crew = mdb.group_entity(conn, OWNER, CREW, "Weekend crew")
        unit = engine.open_unit(conn, "owner", "Added by you")
        ids = {
            "peanuts": unit.add(me, "Allergic to peanuts", voice="said", source_kind="owner", layer="hot", confirmed=True),
            "tea": unit.add(me, "Takes tea with no sugar", voice="said", source_kind="owner", layer="hot"),
            "sister": unit.add(me, "Has a sister called Noor in Lisbon", voice="said", source_kind="owner"),
            "night": unit.add(alex, "Works the night shift at the station", voice="said", source_kind="owner", layer="hot",
                              confirmed=True),
            "cat": unit.add(alex, "Has a grey cat called Pixel", voice="said", source_kind="owner", layer="hot"),
            "trip": unit.add(crew, "Plans a trip to the coast on 2026-12-12", voice="said", source_kind="owner", kind="plan",
                             override=f"chat:{CREW}", valid_until="2026-12-12"),
            "old": unit.add(alex, "Lived by the old harbour", voice="said", source_kind="owner", layer="cold", status="past"),
        }
        # Two pages for one climbing gym, as an import or the move can leave them: the page suggests merging them.
        barn = mdb.ensure_entity(conn, "place", "boulder-barn", "Boulder Barn", str(OWNER))
        the_barn = mdb.ensure_entity(conn, "place", "the-boulder-barn", "The boulder barn", str(OWNER))
        unit.add(barn, "Runs a bouldering league on Thursdays", voice="said", source_kind="owner")
        unit.add(the_barn, "Closes early on Mondays", voice="said", source_kind="owner")
        fix = engine.open_unit(conn, "owner", "Corrected by you", reason="Wording fixed in the dashboard")
        fix.correct(ids["sister"], "Has a sister called Noor who lives in Lisbon")
        night = engine.open_unit(conn, "auto_demote", "Overnight: kept Always in mind short",
                                 reason="Always in mind was over its budget")
        night.set_layer(ids["cat"], "warm", reason="Not mentioned in six weeks")
        cards = engine.open_unit(conn, "memory_pass", "Placed from the crew's chat")
        cards.inbox_create("disputed", "Works the day shift at the station now",
                           "Someone in Weekend crew said something different from what you confirmed",
                           target_fact_id=ids["night"], payload='{"op": "update"}')
        cards.inbox_create("unfiled", "Is learning the accordion", "Dom couldn't tell who this is about")
        cards.inbox_create("demote_ask", "Takes tea with no sugar", "Not mentioned in a month; move it to Recalled when needed?",
                           target_fact_id=ids["tea"])
        conn.execute("INSERT INTO dom_reflections (about_entity_id, text, journal_date, created_at) VALUES (?, ?, ?, ?)",
                     (alex, "I worry Alex doesn't sleep enough on night shifts.", "2026-11-21", NOW.isoformat()))
        stamp = (NOW - timedelta(hours=3)).isoformat()
        for table, columns in (("memory_entities", ("created_at", "updated_at")), ("memory_facts", ("created_at", "updated_at")),
                               ("memory_fact_sources", ("noted_at",)), ("memory_change_units", ("created_at",)),
                               ("memory_events", ("created_at",)), ("memory_inbox", ("created_at", "updated_at"))):
            conn.execute(f"UPDATE {table} SET " + ", ".join(f"{c} = ?" for c in columns), (stamp,) * len(columns))
        conn.execute("UPDATE memory_facts SET last_used_at = ? WHERE last_used_at IS NOT NULL", (stamp,))


async def main(port: int, layered: bool = False) -> None:
    os.environ[TOKEN_ENV] = TOKEN
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "dom-home"  # guest desktop pictures are kept beside the home: inside the temp folder, not beside it
        home.mkdir()
        app = build(home, port)
        await seed(app)
        await seed_system(app)
        await seed_talk(app)
        await seed_activities(app)
        await seed_jobs(app)
        # Real HTTP attachments for the browser's download path, including a superseded version.
        draft = await artifacts.create(app.store, OWNER, None, 424242, "Station picnic", "markdown", None,
                                       "# Picnic\n\nCafé at noon.\n", "picnic-create")
        await artifacts.revise(app.store, OWNER, draft["id"], 1, "# Picnic\n\nMuseum at two.\n", "picnic-edit", "owner")
        if layered:
            await seed_layered(app)
        # The seeded rows stand for rows that existed before v0.9.2, so the screens' `?task=2` style links also
        # exercise the plain-number form of an old link (the public-id form has its own test in app.spec.ts).
        # Their public ids are fixed too (a kind letter and the number in hex), so the screens that show one never change.
        for letter, table in public_id.KINDS.items():
            app.store._conn.execute(f"UPDATE id_cutover SET max_id = (SELECT COALESCE(MAX(id), 0) FROM {table}) WHERE tbl = ?", (table,))
            app.store._conn.execute(f"UPDATE {table} SET public_id = ? || printf('%015x', id)", (letter,))
        web_api.running_version = lambda: "v0.0.0 · preview"  # a fixed version, so the screens never change with each commit
        capabilities.VERSION = "v0.0.0"  # the capability sheet carries it, and so do its size and fingerprint on the Context page
        server = uvicorn.Server(uvicorn.Config(
            create_app(app, Auth(app.config)), host="127.0.0.1", port=port, log_level="warning", access_log=False,
        ))
        try:
            await server.serve()
        finally:
            await app.dispatch.close()
            if app.traces is not None:
                app.traces.store.close()
            app.store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--layered", action="store_true", help="move the notes to layered memory (the Memory screens)")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.port, arguments.layered))
