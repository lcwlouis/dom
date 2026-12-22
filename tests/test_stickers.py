import asyncio
import io
import json
from datetime import timedelta
import re
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramNetworkError
from pydantic import ValidationError

from dom.actions import Actions, Bubble
from dom.media import MAX_BYTES, MediaDescriber, STICKER_CONTEXT_LEAD, STICKER_PREVIEW_PROMPT
from dom.stickers import (
    DESCRIPTIONS_FILE, MAX_DESCRIPTIONS_PER_PASS, MAX_EMOJI, NOTE_PICKS, PERMANENT_SKIP, Stickers, resolve_sticker,
)
from dom.telegram import executor, handlers
from test_owner_events import events
from test_traits import put
from test_usage import deliver, online
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg, turn_requests

SET = "example_set_by_examplebot"


def sticker_bot(app, sets):
    requested = []

    async def get_sticker_set(name):
        requested.append(name)
        return SimpleNamespace(stickers=[
            SimpleNamespace(emoji=emoji, file_id=file_id) for emoji, file_id in sets[name]
        ])

    async def send_sticker(chat_id, sticker, **kwargs):
        app.bot._next_id += 1
        app.bot.calls.append(("sticker", chat_id, sticker, kwargs))
        return SimpleNamespace(message_id=app.bot._next_id)

    app.bot.get_sticker_set = get_sticker_set
    app.bot.send_sticker = send_sticker
    return requested


async def test_load_sets_caches_each_emoji_and_refreshes_changes(make_app):
    app = make_app()
    other = "example_other_by_examplebot"
    requested = sticker_bot(app, {SET: [("📚", "file-a"), (None, "file-b")], other: [("📚", "file-c")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    await app.stickers.refresh()
    assert app.stickers.by_emoji == {"📚": ["file-a"]}
    assert requested == [SET]

    put(app.home, "stickers.toml", f"sets = [{json.dumps(other)}]")
    await app.stickers.refresh()
    assert requested == [SET, other]
    assert app.stickers.by_emoji == {"📚": ["file-c"]}


async def test_caps_sets_stickers_per_set_and_unique_emoji_in_turn_note(make_app):
    app = make_app()
    names = [f"example_{index}_by_examplebot" for index in range(11)]
    emoji = [chr(0x1F680 + i) for i in range(41)]  # none of them is an allowed reaction, so none is in the prompt prefix
    sets = {name: [(emoji[i % 41], f"file-{name}-{i}") for i in range(121)] for name in names}
    requested = sticker_bot(app, sets)
    put(app.home, "stickers.toml", f"sets = {json.dumps(names)}")
    await app.stickers.refresh()

    assert requested == names[:10]
    assert sum(map(len, app.stickers.by_emoji.values())) == 1200
    assert all(not file.endswith("-120") for ids in app.stickers.by_emoji.values() for file in ids)
    await online(app)
    await deliver(app, tg())
    prefix, context = [row["content"] for row in turn_requests(app)[0]["messages"]]
    assert all(key in context and key not in prefix for key in emoji[:40])
    assert emoji[-1] not in context


@pytest.mark.parametrize("value", [5, ["📚"]])
def test_action_rejects_invalid_sticker_values(value):
    with pytest.raises(ValidationError):
        Actions(sticker=value)
    assert Actions(sticker="📚").sticker == "📚"
    assert Actions().sticker is None
    assert Actions(sticker="").sticker is None  # blank is no sticker, never a repair round


async def test_executor_sends_a_matching_sticker_after_text(make_app):
    app = make_app(contents=('{"bubbles":[{"text":"A good book!"}],"sticker":"📚"}',))
    sticker_bot(app, {SET: [("📚", "file-a"), ("🍵", "file-b")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    await online(app)
    await deliver(app, tg())
    # The same indicator stays on through thinking and the typing pause.
    assert [call[0] for call in app.bot.calls] == ["action", "send", "sticker"]
    assert app.bot.of("sticker")[0][:3] == ("sticker", GROUP, "file-a")
    latest = await app.store.get_recent_chat_window(GROUP, 1)
    assert json.loads(latest[0].media_json)["emoji"] == "📚"


async def test_a_sticker_carries_its_known_description_when_dom_sends_it_and_when_he_gets_it(make_app):
    """Live LD14: the dashboard showed only "[sticker]" and the API description null, though the set was described."""
    from aiogram.types import Sticker

    from dom.web.api_talk import _message

    app = make_app(contents=('{"bubbles":[{"text":"A good book!"}],"sticker":"📚"}',))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    put(app.home, DESCRIPTIONS_FILE, json.dumps({"file-a": "A stack of books with a cat asleep on top"}))
    await app.stickers.refresh()
    await online(app, OWNER)
    await deliver(app, tg(OWNER, OWNER, "any good books?"))
    sent = (await app.store.get_recent_chat_window(OWNER, 1))[0]
    assert json.loads(sent.media_json)["description"] == "A stack of books with a cat asleep on top"
    assert _message(sent)["media"] == {
        "kind": "sticker", "url": None, "description": "A stack of books with a cat asleep on top", "emoji": "📚",
    }

    sticker = Sticker(file_id="file-a", file_unique_id="file-a", type="regular", width=10, height=10,
                      is_animated=False, is_video=False, emoji="📚")
    await deliver(app, tg(OWNER, OWNER, None, msg_id=50, sticker=sticker))
    received = await app.store.get_message(OWNER, 50)  # read from the set: no media model is set up here
    assert json.loads(received.media_json)["description"] == "A stack of books with a cat asleep on top"


async def test_here_you_go_with_no_sticker_for_one_asked_for_is_put_back_never_sent(make_app):
    """Live R2-4: on the third sticker request Dom said "here you go" and sent nothing."""
    app = make_app(contents=(
        '{"bubbles":[{"text":"here you go"}]}', '{"bubbles":[{"text":"no dog one in my stickers, sorry"}]}',
    ))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    await online(app, OWNER)
    await deliver(app, tg(OWNER, OWNER, "send me a dog sticker"))
    assert [call[2] for call in app.bot.of("send")] == ["no dog one in my stickers, sorry"] and not app.bot.of("sticker")
    put_back = app.script.requests[1]["messages"][-1]["content"]  # asked again without tools
    assert "promises media that it does not carry" in put_back and '"sticker"' in put_back


async def test_a_cat_sticker_he_has_none_of_is_never_sent_as_a_bare_emoji_line(make_app):
    """Live R4-5, through the dispatcher: the pick 🐱 with no sticker for it went out as a "🐱" text line and Dom never
    said he had none. It is put back, and he says so in his own words; no sticker and no emoji line is sent."""
    app = make_app(contents=(
        '{"bubbles":[],"sticker":"🐱"}', '{"bubbles":[{"text":"no cat one, sorry. i do have the books"}]}',
    ))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    await online(app, OWNER)
    await deliver(app, tg(OWNER, OWNER, "send me a cat sticker"))
    assert [call[2] for call in app.bot.of("send")] == ["no cat one, sorry. i do have the books"]
    assert not app.bot.of("sticker")
    assert '"🐱" is not one of your stickers' in app.script.requests[1]["messages"][-1]["content"]


async def test_a_numbered_pick_with_no_such_sticker_is_put_back_never_sent_as_another(make_app):
    """Integration P3-6: 📚9, when the set has no ninth 📚 sticker on offer, sent a random 📚 one. A number names one
    sticker: with no exact key the pick is unknown and takes the R4-5 put-back."""
    app = make_app(contents=(
        '{"bubbles":[],"sticker":"📚9"}', '{"bubbles":[{"text":"not that one, i only have the two book ones"}]}',
    ))
    sticker_bot(app, {SET: [("📚", "file-a"), ("📚", "file-b")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    put(app.home, DESCRIPTIONS_FILE, json.dumps({"file-b": "Owl on a book stack"}))
    await app.stickers.refresh()
    await online(app, OWNER)
    await deliver(app, tg(OWNER, OWNER, "send me the ninth book sticker"))
    assert not app.bot.of("sticker")
    assert [call[2] for call in app.bot.of("send")] == ["not that one, i only have the two book ones"]
    assert '"📚9" is not one of your stickers' in app.script.requests[1]["messages"][-1]["content"]


async def test_unknown_sticker_emoji_ignored_and_logged(make_app, caplog):
    app = make_app()
    await executor.perform(
        app.bot, app.store, GROUP, 1, Actions(sticker="🍵", bubbles=[Bubble(text="Tea?")]),
        stickers={"📚": ["file-a"]}, sleep=app.sleep,
    )
    assert app.bot.of("sticker") == []
    assert app.bot.of("send")[0][2] == "Tea?"
    assert "unknown sticker emoji" in caplog.text


async def test_only_owner_dm_sticker_commands_change_sets(make_app):
    app = make_app()
    requested = sticker_bot(app, {SET: [("📚", "file-a")]})
    for chat_id, sender in ((GROUP, OWNER), (FRIEND, FRIEND)):
        await handlers.handle_message(app, tg(chat_id, sender, f"/stickers add {SET}"))
    assert requested == []
    assert not app.home.read("stickers.toml")

    await handlers.handle_message(app, tg(OWNER, OWNER, f"/stickers add {SET}"))
    assert requested == [SET] and app.stickers.by_emoji == {"📚": ["file-a"]}
    assert SET in app.home.read("stickers.toml")
    await handlers.handle_message(app, tg(OWNER, OWNER, f"/stickers remove {SET}"))
    assert app.home.read("stickers.toml") == "sets = []\n"
    assert not app.stickers.by_emoji
    texts = [row["text"] for row in await events(app)]
    assert all(any(action in text for text in texts) for action in ("Added sticker set", "Removed sticker set"))


async def test_a_crashing_refresh_is_logged_and_never_raised(make_app, caplog):
    app = make_app()

    async def explode(name):
        raise RuntimeError("boom")

    app.bot.get_sticker_set = explode
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    assert app.stickers.by_emoji == {}
    assert "sticker" in caplog.text


async def test_a_failed_set_is_retried_only_after_an_hour(make_app):
    app = make_app()
    requested, failing = [], {"on": True}

    async def get_sticker_set(name):
        requested.append(name)
        if failing["on"]:
            raise TelegramNetworkError(method=None, message="down")
        return SimpleNamespace(stickers=[SimpleNamespace(emoji="📚", file_id="file-a")])

    app.bot.get_sticker_set = get_sticker_set
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    app.dispatch.now.advance(minutes=59)
    await app.stickers.refresh()
    assert requested == [SET]
    failing["on"] = False
    app.dispatch.now.advance(minutes=1)
    await app.stickers.refresh()
    assert requested == [SET, SET] and app.stickers.by_emoji == {"📚": ["file-a"]}
    await app.stickers.refresh()
    assert requested == [SET, SET]


async def test_a_failing_sticker_refresh_does_not_stop_jobs_or_openers_in_the_same_pass(make_app, monkeypatch):
    app = make_app()
    ran = []

    async def explode(name):
        raise RuntimeError("boom")

    async def job():
        ran.append("job")

    async def maybe(now):
        ran.append("opener")

    app.bot.get_sticker_set = explode
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    app.dispatch.jobs.register("probe", lambda local, habits: True, job)
    monkeypatch.setattr(app.dispatch.openers, "maybe", maybe)
    await app.dispatch._background_jobs()
    await drain_dispatch(app.dispatch)  # the daily jobs run on their own
    assert sorted(ran) == ["job", "opener"]


def texts(cached):
    """The descriptions in a cache file, without the context each was made with."""
    return {key: value["text"] if isinstance(value, dict) else value for key, value in cached.items()}


def make_describer(replies, *, error=None, on_download=None):
    downloads = []
    calls = []

    class FakeDownload:
        async def download(self, file_id):
            downloads.append(file_id)
            if on_download is not None:
                await on_download(file_id)
            return io.BytesIO(f"bytes:{file_id}".encode())

    class FakeClient:
        async def complete(self, messages, tools):
            calls.append(messages)
            if error is not None and error.get("on", True):
                raise RuntimeError("media model down")
            file_id = downloads[-1]
            text = replies(file_id) if callable(replies) else replies.get(file_id, "cozy sticker")
            return {"content": text}

    return MediaDescriber(FakeClient(), FakeDownload()), downloads, calls


async def test_adding_set_schedules_background_descriptions_and_keeps_prefix_stable(make_app):
    app = make_app(contents=(
        '{"bubbles":[{"text":"First!"}],"sticker":"📚"}',
        '{"bubbles":[{"text":"Second!"}]}',
    ))
    sticker_bot(app, {SET: [("📚", "file-a"), ("🍵", "file-b")]})
    describer, downloads, calls = make_describer({
        "file-a": "  \"Cozy cat reading a book, calm\"  \n",
        "file-b": "Steaming green tea cup, relaxed",
    })
    app.media_describer = describer

    await handlers.handle_message(app, tg(OWNER, OWNER, f"/stickers add {SET}"))
    assert any("describing 2 stickers in the background" in text for _, _, text, _ in app.bot.of("send"))
    await drain_dispatch(app.dispatch)

    assert downloads == ["file-a", "file-b"]
    assert calls[0][0]["content"][0]["text"].startswith(STICKER_PREVIEW_PROMPT)
    cached = texts(json.loads(app.home.read(DESCRIPTIONS_FILE)))
    assert cached == {
        "file-a": "Cozy cat reading a book, calm",
        "file-b": "Steaming green tea cup, relaxed",
    }

    await online(app)
    await deliver(app, tg(msg_id=1, text="hi"))
    prefix1, context1 = [row["content"] for row in turn_requests(app)[0]["messages"]]
    assert "Cozy cat reading a book, calm" not in prefix1
    assert "📚" not in prefix1
    assert "📚 (Cozy cat reading a book, calm)" in context1
    assert "🍵 (Steaming green tea cup, relaxed)" in context1

    note1 = app.stickers.turn_note()
    await deliver(app, tg(msg_id=2, text="again"))
    prefix2, _ = [row["content"] for row in turn_requests(app)[1]["messages"]]
    assert prefix2 == prefix1
    assert app.stickers.turn_note() == note1
    assert downloads == ["file-a", "file-b"]  # each sticker described once


async def test_reply_turn_never_runs_or_waits_for_media_descriptions(make_app):
    app = make_app(contents=('{"bubbles":[{"text":"Hey"}]}',))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    describer, downloads, calls = make_describer({"file-a": "Owl perched on stacked books, studious"})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    # Load the set without a media describer, then attach one right before the turn.
    app.media_describer = None
    await app.stickers.refresh()
    app.media_describer = describer

    await online(app)
    await deliver(app, tg())
    # The turn path must never invoke the media model; it falls back to the bare alias.
    assert downloads == [] and calls == []
    _, context = [row["content"] for row in turn_requests(app)[0]["messages"]]
    assert "📚" in context and "Owl perched" not in context

    # Background refresh populates the cache; a fresh Stickers instance reuses it across restarts.
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a"]

    restarted = Stickers(app.home, app.bot, lambda: app.dispatch.now(), describer=lambda: describer)
    await restarted.refresh()
    assert downloads == ["file-a"]
    assert "📚 (Owl perched on stacked books, studious)" in restarted.turn_note()


async def test_two_turns_complete_immediately_during_cold_background_pass(make_app):
    app = make_app(contents=(
        '{"bubbles":[{"text":"One"}]}',
        '{"bubbles":[{"text":"Two"}]}',
    ))
    sticker_bot(app, {SET: [("📚", "file-a"), ("🍵", "file-b")]})
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_download(file_id):
        started.set()
        await release.wait()

    describer, downloads, _ = make_describer(
        {"file-a": "Bookish cat", "file-b": "Warm tea"}, on_download=slow_download,
    )
    app.media_describer = describer
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")

    await app.stickers.refresh()
    await started.wait()  # cold pass is in-flight and blocked on download

    await online(app)
    await online(app, FRIEND)
    # Deliver two turns directly while the cold background pass is blocked.
    await handlers.handle_message(app, tg(GROUP, FRIEND, "first", msg_id=1))
    await handlers.handle_message(app, tg(FRIEND, FRIEND, "second", msg_id=2))
    # Both turns completed without waiting on the blocked sticker description pass. Wait for all the dispatch work but
    # that pass, not for the debounce timers: each leaves `_debounces` as its turn starts, so a turn already under way
    # would not be waited for.
    describing = app.stickers._describe_task

    async def all_but_describing():
        while pending := [task for task in app.dispatch._tasks if task is not describing and not task.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    await asyncio.wait_for(all_but_describing(), timeout=2.0)
    assert not describing.done()
    assert len(turn_requests(app)) == 2
    assert all("📚" in req["messages"][1]["content"] and "Bookish cat" not in req["messages"][1]["content"] for req in turn_requests(app))

    # Release the background pass and verify descriptions land.
    release.set()
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a", "file-b"]
    assert "📚 (Bookish cat)" in app.stickers.turn_note()


async def test_big_set_caps_a_pass_and_describes_every_emoji_before_second_variants(make_app):
    app = make_app()
    # 55 unique emoji, 2 stickers per emoji (110 stickers total); only the first MAX_EMOJI emoji are offered.
    emoji = [chr(0x1F680 + i) for i in range(55)]
    items = [(e, f"file-{idx}-first") for idx, e in enumerate(emoji)] + [
        (e, f"file-{idx}-second") for idx, e in enumerate(emoji)
    ]
    sticker_bot(app, {SET: items})
    describer, downloads, calls = make_describer(lambda fid: f"desc {fid}")
    app.media_describer = describer

    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)

    assert len(downloads) == len(calls) == MAX_DESCRIPTIONS_PER_PASS == MAX_EMOJI
    assert all(fid.endswith("-first") for fid in downloads)

    await app.stickers.refresh()  # the next pass describes the rest of the offered stickers
    await drain_dispatch(app.dispatch)
    assert len(downloads) == 2 * MAX_EMOJI and len(set(downloads)) == len(downloads)
    assert not any(fid.startswith(f"file-{MAX_EMOJI}-") for fid in downloads)

    await app.stickers.refresh()  # stickers Dom can't send aren't described until the owner opens the set
    await drain_dispatch(app.dispatch)
    assert len(downloads) == 2 * MAX_EMOJI and "file-40-first" not in downloads

    app.stickers.dashboard_set(SET)  # opening the set on the dashboard starts describing the rest of it
    await drain_dispatch(app.dispatch)
    assert len(downloads) == len(items) and "file-40-first" in downloads
    assert "desc file-40-first" not in app.stickers.turn_note()


async def test_every_variant_stays_sendable_and_each_one_is_described(make_app):
    app = make_app(contents=tuple('{"bubbles":[{"text":"Hi"}],"sticker":"📚2"}' for _ in range(3)))
    sticker_bot(app, {SET: [("📚", "file-rep"), ("📚", "file-alt-1"), ("📚", "file-alt-2"), ("🍵", "file-tea")]})
    describer, downloads, _ = make_describer({
        "file-rep": "Cat reading a big book, cozy", "file-alt-1": "Owl on a book stack", "file-alt-2": "Sleepy cat",
    })
    app.media_describer = describer

    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)
    assert sorted(downloads) == ["file-alt-1", "file-alt-2", "file-rep", "file-tea"]
    sendable = app.stickers.sendable()
    assert sendable["📚"] == ["file-rep", "file-alt-1", "file-alt-2"]  # none of them is lost once one is described
    assert (sendable["📚1"], sendable["📚2"], sendable["📚3"]) == (["file-rep"], ["file-alt-1"], ["file-alt-2"])
    note = app.stickers.turn_note()
    assert "📚 (📚1 Cat reading a big book, cozy; 📚2 Owl on a book stack; 📚3 Sleepy cat)" in note
    assert "🍵 (" in note and "with its number" in note

    await online(app)
    await deliver(app, tg(msg_id=1, text="msg 1"))  # Dom picks the described variant he wants
    assert [call[2] for call in app.bot.of("sticker")] == ["file-alt-1"]


async def test_animated_video_and_oversize_stickers_and_permanent_skip_cache(make_app):
    app = make_app()

    async def get_sticker_set(name):
        return SimpleNamespace(stickers=[
            SimpleNamespace(
                emoji="🎉", file_id="anim-file", file_unique_id="u-anim",
                is_animated=True, is_video=False, thumbnail=SimpleNamespace(file_id="thumb-anim"),
            ),
            SimpleNamespace(
                emoji="🎬", file_id="vid-file", file_unique_id="u-vid",
                is_animated=False, is_video=True, thumbnail=SimpleNamespace(file_id="thumb-vid"),
            ),
            SimpleNamespace(
                emoji="👻", file_id="nothumb-file", file_unique_id="u-nothumb",
                is_animated=True, is_video=False, thumbnail=None,
            ),
            SimpleNamespace(
                emoji="🐘", file_id="huge-file", file_unique_id="u-huge",
                is_animated=False, is_video=False, file_size=MAX_BYTES["sticker"] + 1,
            ),
        ])

    app.bot.get_sticker_set = get_sticker_set
    describer, downloads, calls = make_describer({
        "thumb-anim": "Confetti popping, celebratory",
        "thumb-vid": "Clapperboard snapping, playful",
    })
    app.media_describer = describer
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)

    assert downloads == ["thumb-anim", "thumb-vid"]
    assert all(call[0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,") for call in calls)
    cached = json.loads(app.home.read(DESCRIPTIONS_FILE))
    assert cached["u-nothumb"] == PERMANENT_SKIP
    assert cached["u-huge"] == PERMANENT_SKIP

    # Advancing clock past RETRY_AFTER must NOT retry permanently skipped stickers.
    app.dispatch.now.advance(hours=2)
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert downloads == ["thumb-anim", "thumb-vid"]

    note = app.stickers.turn_note()
    assert "🎉 (Confetti popping, celebratory)" in note
    assert "🎬 (Clapperboard snapping, playful)" in note
    assert "👻" in note and "🐘" in note


async def test_cancellation_mid_pass_keeps_earlier_descriptions_on_disk(make_app):
    app = make_app()
    sticker_bot(app, {SET: [("📚", "file-1"), ("🍵", "file-2"), ("🎉", "file-3")]})
    second_started = asyncio.Event()
    block_second = asyncio.Event()

    async def on_download(file_id):
        if file_id == "file-2":
            second_started.set()
            await block_second.wait()

    describer, downloads, _ = make_describer(
        {"file-1": "First saved", "file-2": "Second blocked", "file-3": "Third"},
        on_download=on_download,
    )
    app.media_describer = describer

    await app.stickers.change("add", SET)
    await second_started.wait()
    await app.dispatch.close()  # cancels background task mid-pass

    assert downloads == ["file-1", "file-2"]
    assert texts(json.loads(app.home.read(DESCRIPTIONS_FILE))) == {"file-1": "First saved"}


async def test_corrupt_cache_file_recovers_cleanly(make_app):
    app = make_app()
    sticker_bot(app, {SET: [("📚", "file-a")]})
    describer, downloads, _ = make_describer({"file-a": "Fresh description"})
    app.media_describer = describer
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    put(app.home, DESCRIPTIONS_FILE, "{corrupt json")

    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a"]
    assert texts(json.loads(app.home.read(DESCRIPTIONS_FILE))) == {"file-a": "Fresh description"}
    assert "📚 (Fresh description)" in app.stickers.turn_note()


async def test_spend_capped_describe_is_skipped_cleanly_and_retried_when_allowed(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"daily_spend_cap_usd": 1.0})
    sticker_bot(app, {SET: [("📚", "file-a")]})
    describer, downloads, calls = make_describer({"file-a": "Cozy book"})
    app.media_describer = describer

    # Record usage at the daily spend cap so the global budget check refuses calls.
    await app.store.record_usage(
        app.dispatch.now().isoformat(), "chat", "example-model", "example.org", GROUP, 10, 10, 1.0, 0,
    )
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)

    assert downloads == [] and calls == []
    assert app.home.read(DESCRIPTIONS_FILE) == ""
    assert "📚" in app.stickers.turn_note() and "Cozy book" not in app.stickers.turn_note()

    # Next day (under cap): refresh schedules and completes the description.
    app.dispatch.now.advance(days=1)
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a"]
    assert "📚 (Cozy book)" in app.stickers.turn_note()


async def test_media_failure_falls_back_to_alias_and_retries_after_backoff(make_app):
    app = make_app()
    sticker_bot(app, {SET: [(chr(0x1F680 + i), f"file-{i}") for i in range(6)]})
    failing = {"on": True}
    describer, downloads, _ = make_describer(lambda fid: f"preview for {fid}", error=failing)
    app.media_describer = describer

    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)
    # Circuit breaker stops after 3 consecutive failures instead of hammering a down endpoint.
    assert len(downloads) == 3
    note = app.stickers.turn_note()
    assert chr(0x1F680) in note and "preview for" not in note

    # Still backed off before RETRY_AFTER elapses.
    app.dispatch.now.advance(minutes=59)
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert len(downloads) == 3

    # Media model recovers and backoff expires: all 6 get described on retry.
    failing["on"] = False
    app.dispatch.now.advance(minutes=1)
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert len(downloads) == 9
    assert f"{chr(0x1F680)} (preview for file-0)" in app.stickers.turn_note()
    assert f"{chr(0x1F685)} (preview for file-5)" in app.stickers.turn_note()


async def test_removed_set_is_excluded_from_turn_note(make_app):
    app = make_app()
    other = "example_other_by_examplebot"
    sticker_bot(app, {SET: [("📚", "file-a")], other: [("🍵", "file-b")]})
    describer, _, _ = make_describer({"file-a": "Stack of books, cozy", "file-b": "Cup of tea, warm"})
    app.media_describer = describer

    await app.stickers.change("add", SET)
    await app.stickers.change("add", other)
    await drain_dispatch(app.dispatch)
    assert "Stack of books, cozy" in app.stickers.turn_note()
    assert "Cup of tea, warm" in app.stickers.turn_note()

    await app.stickers.change("remove", other)
    note = app.stickers.turn_note()
    assert "Stack of books, cozy" in note
    assert "Cup of tea, warm" not in note
    assert "🍵" not in note


async def test_dashboard_refresh_descriptions_is_owner_only_and_runs_in_background(make_app, monkeypatch):
    import httpx
    from dom.web.app import create_app
    from dom.web.auth import Auth
    from test_web_auth import ORIGIN, POST_HEADERS, TOKEN

    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    app = make_app()
    sticker_bot(app, {SET: [("📚", "file-a")]})
    version = {"n": 1}
    describer, downloads, _ = make_describer(lambda fid: f"Book cat v{version['n']}")
    app.media_describer = describer
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)
    assert "Book cat v1" in app.stickers.turn_note()

    config = app.config.model_copy(update={
        "web": app.config.web.model_copy(update={"dev_token_env": "DOM_TEST_TOKEN"}),
    })
    web_app = create_app(app, Auth(config))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web_app), base_url=ORIGIN) as anon:
        denied = await anon.post("/api/stickers/refresh", json={}, headers=POST_HEADERS)
        assert denied.status_code in (401, 403)

    version["n"] = 2
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web_app), base_url=ORIGIN,
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as client:
        assert (await client.get("/api/chats")).json()["stickers"]
        resp = await client.post("/api/stickers/refresh", json={}, headers=POST_HEADERS)
        assert resp.status_code == 200
        assert "Sticker descriptions: describing 1 sticker in the background." in resp.json()["message"]

    await drain_dispatch(app.dispatch)
    assert "Book cat v2" in app.stickers.turn_note()
    assert downloads == ["file-a", "file-a"]
    assert any("Sticker descriptions:" in row["text"] for row in await events(app))


async def test_a_reply_inside_the_sticker_cooldown_still_sends_its_text_without_the_sticker(make_app):
    """v0.8.13 crashed these turns (dataclasses.replace on the pydantic Actions): the reply was composed and never sent."""
    app = make_app(contents=('{"bubbles":[{"text":"A good book!"}],"sticker":"📚"}',))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    app.config = app.config.model_copy(update={"dispatch": app.config.dispatch.model_copy(update={"sticker_cooldown_seconds": 180})})
    await online(app)
    app.dispatch._last_sticker[GROUP] = app.dispatch.now()  # a sticker went out a moment ago
    await deliver(app, tg())
    assert [call[0] for call in app.bot.calls if call[0] != "action"] == ["send"]  # the text, and no sticker


@pytest.mark.parametrize("text,sender,sent", [
    ("send another sticker", OWNER, True),
    ("one more sticker pls", OWNER, True),
    # R4-3, live: asked by what it shows
    ("a fish sticker this time", OWNER, True),
    ("now a penguin sticker pls", OWNER, True),
    ("got a pizza sticker?", OWNER, True),
    ("another one, a dog sticker this time", OWNER, True),
    ("send another sticker", FRIEND, False),  # only the owner's request skips the cooldown
    ("that sticker was ugly lol", OWNER, False),
    ("don't send stickers", OWNER, False),  # asking for none is not asking for one
])
async def test_a_sticker_the_owner_asks_for_skips_the_cooldown(make_app, text, sender, sent):
    app = make_app(contents=('{"bubbles":[{"text":"sticker incoming"}],"sticker":"📚"}',))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    app.config = app.config.model_copy(update={"dispatch": app.config.dispatch.model_copy(update={"sticker_cooldown_seconds": 180})})
    await online(app)
    app.dispatch._last_sticker[GROUP] = app.dispatch.now()
    await deliver(app, tg(GROUP, sender, text))
    calls = [call[0] for call in app.bot.calls if call[0] != "action"]
    assert ("sticker" in calls) == sent and calls[0] == "send"


async def test_the_cooldown_never_takes_the_sticker_a_reply_hands_over(make_app):
    """R4-3, live: "here you go" went out and its sticker didn't: the cooldown took it. A sticker the reply's own words
    hand over always goes with them."""
    app = make_app(contents=('{"bubbles":[{"text":"here you go"}],"sticker":"📚"}',))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    app.config = app.config.model_copy(update={"dispatch": app.config.dispatch.model_copy(update={"sticker_cooldown_seconds": 180})})
    await online(app)
    app.dispatch._last_sticker[GROUP] = app.dispatch.now()
    await deliver(app, tg(GROUP, FRIEND, "send another sticker"))
    assert [call[0] for call in app.bot.calls if call[0] != "action"] == ["send", "sticker"]


async def sticker_only_turn(make_app, text, *, sender=FRIEND, ago=60, media=None, chat=GROUP):
    """A reply that is only a sticker, a sticker having gone out `ago` seconds before: what the owner sees."""
    app = make_app(contents=('{"bubbles":[],"sticker":"📚"}',))
    sticker_bot(app, {SET: [("📚", "file-a")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    await app.stickers.refresh()
    app.config = app.config.model_copy(update={"dispatch": app.config.dispatch.model_copy(update={"sticker_cooldown_seconds": 180})})
    if media is not None:
        async def directive(chat_id, kind):
            return media if kind == "media" else None
        app.active_context.directive = directive
    await online(app, chat)
    app.dispatch._last_sticker[chat] = app.dispatch.now() - timedelta(seconds=ago)
    await deliver(app, tg(chat, sender, text))
    return [call[0] for call in app.bot.calls if call[0] != "action"]


@pytest.mark.parametrize(("text", "sender", "sent"), [
    ("haha nice", FRIEND, False),  # a repeat nobody asked for waits out the cooldown, a sticker-only reply too
    ("haha nice", OWNER, False),
    ("a fish sticker this time", OWNER, True),  # the owner's own ask goes out
])
async def test_a_reply_that_is_only_a_sticker_keeps_the_cooldown(make_app, text, sender, sent):
    assert ("sticker" in await sticker_only_turn(make_app, text, sender=sender)) == sent


@pytest.mark.parametrize(("media", "sent"), [(None, True), ("less", False)])
async def test_a_sticker_only_reply_keeps_the_chats_media_setting(make_app, media, sent):
    """Five minutes after a sticker the cooldown (3 min) has passed, but "less" stickers here stretches it to 30 min."""
    assert ("sticker" in await sticker_only_turn(make_app, "haha nice", ago=300, media=media)) == sent


async def test_in_the_owners_dm_the_cooldown_never_leaves_a_reply_empty(make_app):
    """F-4, live: "any sticker you like" got only 👀. The reply was only a sticker, and the cooldown took it."""
    assert "sticker" in await sticker_only_turn(make_app, "any sticker you like", sender=OWNER, chat=OWNER)


async def test_with_media_off_a_sticker_only_reply_says_its_emoji_instead(make_app):
    """F-4: the chat's "no stickers" setting takes the sticker, and a reply that was only that sends its emoji."""
    calls = await sticker_only_turn(make_app, "haha nice", ago=3600, media="off")
    assert calls == ["send"]


async def test_the_turn_note_spells_out_a_few_stickers_of_a_big_collection(make_app):
    """A lopsided collection: 94 stickers under 7 emoji, 88 of them under one. Listing them all cost about 1,700 tokens."""
    app = make_app()
    others = [chr(0x1F680 + i) for i in range(6)]
    items = [("🫥", f"file-{i}") for i in range(88)] + [(emoji, f"file-{88 + i}") for i, emoji in enumerate(others)]
    sticker_bot(app, {SET: items})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    texts = {file_id: f"Orange cat number {i} in a green scarf, paws up, looking playful"
             for i, (_, file_id) in enumerate(items)}
    texts["file-40"] = "Sleepy penguin under a quilt"
    put(app.home, DESCRIPTIONS_FILE, json.dumps(texts))
    await app.stickers.refresh()

    def tokens(text):
        return (len(text) + 3) // 4

    before = tokens("; ".join(f"🫥{n} {texts[file_id]}" for n, (_, file_id) in enumerate(items, 1)))
    note = app.stickers.turn_note()
    assert before > 1500
    assert tokens(note) <= 200
    assert len(re.findall(r"Orange cat number|Sleepy penguin", note)) == NOTE_PICKS
    assert all(emoji in note for emoji in ("🫥", *others)) and "more)" in note
    assert app.stickers.turn_note() == note  # steady until the picks rotate

    # What the message is about comes first, and the number Dom reads sends that very sticker.
    about = app.stickers.turn_note("so sleepy, going under the quilt")
    assert "🫥41 Sleepy penguin under a quilt" in about
    assert resolve_sticker(app.stickers.sendable(), "🫥41") == (["file-40"], "🫥")

    seen = set()
    for _ in range(150):  # a day of rotations brings every sticker round, and any of them stays sendable
        app.dispatch.now.advance(minutes=10)
        seen |= set(re.findall(r"(?:number \d+|penguin)", app.stickers.turn_note()))
    assert len(seen) == len(items)
    assert all(f"🫥{n}" in app.stickers.sendable() for n in range(1, 89))
    assert tokens(app.stickers.turn_note()) <= 200


async def test_a_turn_ranks_the_picks_by_the_message_it_answers(make_app):
    app = make_app(contents=('{"bubbles":[{"text":"night"}]}',))
    items = [("📚", f"file-{i}") for i in range(30)]
    sticker_bot(app, {SET: items})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    put(app.home, DESCRIPTIONS_FILE, json.dumps(
        {file_id: "Sleepy penguin under a quilt" if file_id == "file-17" else f"Cat {file_id}" for _, file_id in items}))
    await app.stickers.refresh()
    await online(app)
    await deliver(app, tg(msg_id=1, text="penguin time"))
    assert "📚18 Sleepy penguin under a quilt" in turn_requests(app)[0]["messages"][1]["content"]


def titled_bot(app, title, rows):
    """A sticker set with a title, its stickers given as (emoji, file_id)."""
    async def get_sticker_set(name):
        return SimpleNamespace(title=title, stickers=[SimpleNamespace(emoji=e, file_id=f) for e, f in rows])

    app.bot.get_sticker_set = get_sticker_set


def prompt_of(call):
    return call[0]["content"][0]["text"]


async def test_the_describer_reads_the_set_title_emoji_and_only_matching_shared_notes(make_app):
    app = make_app()
    titled_bot(app, "Biscuit the dog", [("🐶", "file-a")])
    put(app.home, "memory/MEMORY.md", "- Biscuit is a black labrador\n- Likes jazz on Sundays\n")
    put(app.home, "memory/people/123.md",
        "- Biscuit naps by the heater {any}\n- Biscuit was at the vet {chat -100123}\n")
    put(app.home, "private/USER.md", "- Biscuit is my dog\n")
    describer, _, calls = make_describer({"file-a": "Biscuit asleep, peaceful"})
    app.media_describer = describer
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)

    prompt = prompt_of(calls[0])
    assert prompt.startswith(STICKER_PREVIEW_PROMPT)
    assert '"Biscuit the dog"' in prompt and "🐶" in prompt
    assert "Biscuit is a black labrador" in prompt
    assert "jazz" not in prompt  # not about this set
    # A person's note reaches only chats that person is in, and a description reaches every chat: none of it comes in.
    assert "heater" not in prompt and "vet" not in prompt
    assert "my dog" not in prompt  # the owner's private notes stay in the DM


async def test_the_describer_context_is_bounded(make_app):
    app = make_app()
    titled_bot(app, "Biscuit " + "x" * 300, [("🐶", "file-a")])
    put(app.home, "memory/MEMORY.md", "".join(f"- Biscuit fact {i} " + "y" * 300 + "\n" for i in range(40)))
    describer, _, calls = make_describer({"file-a": "Biscuit"})
    app.media_describer = describer
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)
    assert len(prompt_of(calls[0])) - len(STICKER_PREVIEW_PROMPT) <= 1200


async def test_descriptions_from_the_old_prompt_are_described_again_with_context(make_app):
    app = make_app()
    titled_bot(app, "Biscuit the dog", [("🐶", "file-a")])
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    put(app.home, DESCRIPTIONS_FILE, json.dumps({"file-a": "A black dog", "skip-me": PERMANENT_SKIP}))
    await app.stickers.refresh()
    assert "🐶 (A black dog)" in app.stickers.turn_note()  # still used until the new one lands

    describer, downloads, _ = make_describer({"file-a": "Biscuit asleep on the sofa"})
    app.media_describer = describer
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a"]
    assert "🐶 (Biscuit asleep on the sofa)" in app.stickers.turn_note()
    cached = json.loads(app.home.read(DESCRIPTIONS_FILE))
    assert cached["file-a"]["text"] == "Biscuit asleep on the sofa" and cached["skip-me"] == PERMANENT_SKIP

    restarted = Stickers(app.home, app.bot, app.dispatch.now, describer=lambda: describer, spawn=app.dispatch._spawn)
    await restarted.refresh()
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a"]  # described once with this context


async def test_an_owner_name_wins_over_the_model_and_naming_a_set_redescribes_it(make_app):
    app = make_app()
    titled_bot(app, "Pets", [("🐶", "file-a"), ("🐶", "file-b")])
    describer, downloads, calls = make_describer({"file-a": "A black dog", "file-b": "A black dog running"})
    app.media_describer = describer
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a", "file-b"]

    await app.stickers.label(SET, 0, "  Biscuit yawning ")
    assert "🐶1 Biscuit yawning" in app.stickers.turn_note("biscuit")
    assert resolve_sticker(app.stickers.sendable(), "🐶1") == (["file-a"], "🐶")
    assert app.stickers.dashboard_set(SET)["stickers"][0] == {
        "emoji": "🐶", "description": "A black dog", "name": "Biscuit yawning", "thumbnail": False,
    }

    await app.stickers.label(SET, None, "Biscuit, my dog")
    await drain_dispatch(app.dispatch)
    assert downloads == ["file-a", "file-b", "file-b"]  # the named sticker needs no model
    prompt = prompt_of(calls[-1])
    assert "Biscuit, my dog" in prompt and "Biscuit yawning" in prompt

    restarted = Stickers(app.home, app.bot, app.dispatch.now)
    await restarted.refresh()
    assert restarted.dashboard_set(SET)["name"] == "Biscuit, my dog"
    assert "🐶1 Biscuit yawning" in restarted.turn_note("biscuit")

    await app.stickers.label(SET, 0, "")
    assert app.stickers.dashboard_set(SET)["stickers"][0]["name"] is None
    for bad in ((SET, 2, "x"), (SET, -1, "x"), ("missing_set", None, "x"), (SET, 0, "x" * 81)):
        with pytest.raises(ValueError):
            await app.stickers.label(*bad)


async def test_under_layered_memory_the_describer_reads_no_note_files(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
    titled_bot(app, "Biscuit the dog", [("🐶", "file-a")])
    put(app.home, "memory/MEMORY.md", "- Biscuit is a black labrador\n")
    describer, _, calls = make_describer({"file-a": "Biscuit asleep"})
    app.media_describer = describer
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)
    assert '"Biscuit the dog"' in prompt_of(calls[0]) and "labrador" not in prompt_of(calls[0])


async def test_a_name_that_cannot_be_saved_changes_nothing(make_app, monkeypatch):
    app = make_app()
    titled_bot(app, "Pets", [("🐶", "file-a")])
    await app.stickers.change("add", SET)

    def full_disk(names):
        raise OSError("disk full")

    monkeypatch.setattr(app.stickers.home, "write_sticker_names", full_disk)
    for index in (None, 0):
        with pytest.raises(OSError):
            await app.stickers.label(SET, index, "Biscuit")
    assert app.stickers.dashboard_set(SET)["name"] is None
    assert app.stickers.dashboard_set(SET)["stickers"][0]["name"] is None
    assert "Biscuit" not in app.stickers.turn_note()


async def test_a_name_loses_control_characters(make_app):
    app = make_app()
    titled_bot(app, "Pets", [("🐶", "file-a")])
    await app.stickers.change("add", SET)
    await app.stickers.label(SET, 0, "Bis\u0000cuit\u200b \u202eyawn\x1b[31m\nnow")
    assert app.stickers.dashboard_set(SET)["stickers"][0]["name"] == "Biscuit yawn[31m now"
    with pytest.raises(ValueError):
        await app.stickers.label(SET, 0, "x" * 81)
    await app.stickers.label(SET, 0, "\u200b\u0007")  # nothing left: clears it
    assert app.stickers.dashboard_set(SET)["stickers"][0]["name"] is None


def test_a_description_keeps_the_quoted_text_printed_on_the_sticker():
    from dom.stickers import _clean_description

    assert _clean_description('"Nope" sign held by Mr. Krabs') == '"Nope" sign held by Mr. Krabs'
    assert _clean_description('SpongeBob shouting "I\'m ready!"') == 'SpongeBob shouting "I\'m ready!"'
    assert _clean_description('  "Owl perched on books"  ') == "Owl perched on books"  # a wrapped line is unwrapped
    assert _clean_description("- * Owl perched on books") == "Owl perched on books"


def test_the_sticker_prompt_asks_for_text_characters_and_the_telling_detail():
    assert "12 words" in STICKER_PREVIEW_PROMPT and "80 characters" in STICKER_PREVIEW_PROMPT
    assert "one short sentence" in STICKER_PREVIEW_PROMPT and "and stop there" in STICKER_PREVIEW_PROMPT
    assert "Quote any text printed on it" in STICKER_PREVIEW_PROMPT
    assert "tells it apart" in STICKER_PREVIEW_PROMPT
    assert "no quotes" not in STICKER_PREVIEW_PROMPT


def test_the_sticker_prompt_names_only_who_it_is_sure_of_and_lets_given_names_win():
    # A wrong name is worse than none: Dom picks stickers by these lines.
    assert "only when you are sure" in STICKER_PREVIEW_PROMPT and "a wrong name is worse than none" in STICKER_PREVIEW_PROMPT
    assert "name every character you know" in STICKER_PREVIEW_PROMPT  # a sidekick beside a named star too
    # Who it shows is asked for before the telling detail, and a name given beside the picture comes first.
    who, detail = STICKER_PREVIEW_PROMPT.index("Say who or what"), STICKER_PREVIEW_PROMPT.index("tells it apart")
    assert who < detail
    assert STICKER_PREVIEW_PROMPT.index("a name given for it below") < STICKER_PREVIEW_PROMPT.index("well-known")
    assert "These names win" in STICKER_CONTEXT_LEAD
    assert "every picture of that kind of animal or person in it is them" in STICKER_CONTEXT_LEAD
    assert "before any character you recognise" in STICKER_CONTEXT_LEAD


def test_a_description_over_the_cap_is_cut_at_a_whole_word():
    from dom.stickers import MAX_DESCRIPTION_CHARS, _clean_description

    text = "Maasyu the dog sits on the sofa while the rain pours down outside and the neighbours argue loudly"
    cut = _clean_description(text)
    assert len(cut) <= MAX_DESCRIPTION_CHARS and cut.endswith("…")
    assert text.startswith(cut[:-1]) and text[len(cut) - 1] == " "  # the cut falls between words
    assert cut == "Maasyu the dog sits on the sofa while the rain pours down outside and the…"
    # A sentence stop left at the cut goes: "button.…" reads as a typo.
    assert _clean_description("A man holds a very long sign above his head while he stands outside a big shop. He leaves.") == "A man holds a very long sign above his head while he stands outside a big shop…"
    # One word too long to fit has no space to cut at.
    assert _clean_description("x" * 200) == "x" * (MAX_DESCRIPTION_CHARS - 1) + "…"
    # A line that fits is left alone, even at exactly the cap.
    exact = "word " * 15 + "words"
    assert len(exact) == MAX_DESCRIPTION_CHARS and _clean_description(exact) == exact


def test_a_cut_never_leaves_a_quote_open():
    from dom.stickers import MAX_DESCRIPTION_CHARS, _clean_description

    text = 'Seated man captioned "Schrödinger\'s Immigrant" lazily collecting welfare yet taking the bus'
    assert _clean_description(text) == 'Seated man captioned "Schrödinger\'s Immigrant" lazily collecting welfare yet…'
    open_quote = 'Man points at a banner reading "this sentence is far too long to ever fit in one line of a description"'
    cut = _clean_description(open_quote)
    assert cut == "Man points at a banner reading…" and cut.count('"') % 2 == 0
    assert len(cut) <= MAX_DESCRIPTION_CHARS


async def test_text_printed_on_a_sticker_is_masked_when_cached_and_when_an_older_cache_is_read(make_app):
    """Integration P1-1: the describer quotes a sticker's printed text, and a credential in it reached friend and group
    prompts unmasked."""
    app = make_app()
    sticker_bot(app, {SET: [("📚", "file-a"), ("🍵", "file-b")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    # an entry cached before the masking is masked as it is read into a prompt
    put(app.home, DESCRIPTIONS_FILE, json.dumps({"file-b": 'Cat holding a sign "password: sample-review-987"'}))
    app.media_describer = None
    await app.stickers.refresh()
    older = app.stickers.known_description("file-b")
    assert "sample-review-987" not in older and "[redacted]" in older
    assert "sample-review-987" not in app.stickers.turn_note() and "[redacted]" in app.stickers.turn_note()

    describer, _, _ = make_describer({"file-a": 'Owl with a note "password: sample-review-987"'})
    app.media_describer = describer
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    cached = json.dumps(json.loads(app.home.read(DESCRIPTIONS_FILE)))
    assert "sample-review-987" not in cached and "[redacted]" in cached
    fresh = app.stickers.known_description("file-a")
    assert "sample-review-987" not in fresh and "[redacted]" in fresh


async def test_a_rate_limited_chat_model_is_rested_and_every_provider_attempt_counts_against_the_pass(make_app):
    """Integration P2-3: the new context version describes every sticker again, and a chat primary answering 429 was
    asked three times for each sticker before the media model answered, 120 requests in one pass of 40."""
    import httpx

    from dom.config import ModelEndpoint
    from dom.llm import ChatClient
    from tghelpers import no_sleep

    app = make_app()
    sticker_bot(app, {SET: [(chr(0x1F680 + i), f"file-{i}") for i in range(45)]})
    hits = {"chat": 0, "media": 0}

    def respond(request):
        route = "chat" if request.url.host == "chat.example.com" else "media"
        hits[route] += 1
        if route == "chat":
            return httpx.Response(429, headers={"Retry-After": "120"}, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "A cozy sticker"}}]})

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))

    def client(host):
        return ChatClient(ModelEndpoint(base_url=f"https://{host}/v1", model="m", api_key_env=None), None, http,
                          sleep=no_sleep, kind="media")

    chat = client("chat.example.com")

    async def reader(size=None):
        return chat

    describer = MediaDescriber(client("media.example.com"), make_describer({})[0].bot, image_reader=reader)
    app.media_describer = describer
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)

    assert hits["chat"] == 1  # asked once (never retried), then the chat model rests for the rest of the pass
    assert hits["chat"] + hits["media"] == MAX_DESCRIPTIONS_PER_PASS
    described = texts(json.loads(app.home.read(DESCRIPTIONS_FILE)))
    assert len(described) == MAX_DESCRIPTIONS_PER_PASS - 1


async def test_a_429_the_chat_model_would_have_answered_on_a_retry_still_rests_it(make_app):
    """Re-check of #420: a 429 followed by a good retry set no rest, so the pass kept asking a rate-limited model
    (about 41 requests). The chat model is asked once, so any 429 rests it."""
    import httpx

    from dom.config import ModelEndpoint
    from dom.llm import ChatClient
    from tghelpers import no_sleep

    app = make_app()
    sticker_bot(app, {SET: [(chr(0x1F680 + i), f"file-{i}") for i in range(45)]})
    hits = {"chat": 0, "media": 0}
    ok = {"choices": [{"message": {"role": "assistant", "content": "A cozy sticker"}}]}

    def respond(request):
        route = "chat" if request.url.host == "chat.example.com" else "media"
        hits[route] += 1
        if route == "chat" and hits["chat"] == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})  # the retry would have answered 200
        return httpx.Response(200, json=ok)

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))

    def client(host):
        return ChatClient(ModelEndpoint(base_url=f"https://{host}/v1", model="m", api_key_env=None), None, http,
                          sleep=no_sleep, kind="media")

    chat = client("chat.example.com")

    async def reader(size=None):
        return chat

    app.media_describer = MediaDescriber(client("media.example.com"), make_describer({})[0].bot, image_reader=reader)
    await app.stickers.change("add", SET)
    await drain_dispatch(app.dispatch)

    assert hits["chat"] == 1 and hits["media"] == MAX_DESCRIPTIONS_PER_PASS - 1  # no second try at the chat model
    assert len(texts(json.loads(app.home.read(DESCRIPTIONS_FILE)))) == MAX_DESCRIPTIONS_PER_PASS - 1  # the 429 counted as a try


@pytest.mark.parametrize("has_media_route", [True, False])
async def test_the_chat_model_is_asked_once_only_when_the_media_route_can_answer_a_failure(has_media_route):
    """Review of #438: without a media route the chat model is the only way to read a picture, so a passing 5xx or
    429 is still retried there; with one, it is asked once and the media route answers any failure."""
    asked = []

    class Reader:
        async def complete(self, messages, tools, *, once=False):
            asked.append(once)
            return {"content": "A cozy sticker"}

    async def reader(size=None):
        return Reader()

    media = make_describer({})[0]
    describer = MediaDescriber(media.client if has_media_route else None, media.bot, image_reader=reader)
    assert await describer._on_chat_model([{"role": "user", "content": "x"}], 10) == "A cozy sticker"
    assert asked == [has_media_route]


@pytest.mark.parametrize("value, seconds", [
    ("NaN", 600), ("nan", 600), ("inf", 600), ("-inf", 600), ("-30", 600), ("garbage", 600), ("", 600),
    ("0", 600), ("120", 600), ("900", 900), ("86400", 3600), ("Wed, 21 Oct 2099 07:28:00 GMT", 3600),
    ("Wed, 21 Oct 1999 07:28:00 GMT", 600),
])
def test_retry_after_that_is_not_a_sane_number_falls_back_to_the_default_rest(value, seconds):
    import httpx

    from dom.media import _rest_seconds

    assert _rest_seconds(httpx.Response(429, headers={"Retry-After": value})) == seconds


INSTANCE_SECRET = "hunter-maple-7"  # synthetic: a `.env` password with no credential shape of its own


def prompts_text(app):
    return "\n".join(
        part["text"] if isinstance(part, dict) else str(part)
        for request in turn_requests(app) for message in request["messages"]
        for part in (message["content"] if isinstance(message["content"], list) else [message["content"]])
    )


async def test_this_instances_own_secret_printed_on_a_sticker_never_reaches_a_friend_or_group_prompt(make_app):
    """Re-check of #420 (P1-1): a `.env` password printed on a sticker reached friend and group prompts, because only
    the credential shapes were masked. The instance's own secrets are masked too, on cache write and cache load."""
    app = make_app()
    (app.home.root / ".env").write_text(f"EXAMPLE_PASSWORD={INSTANCE_SECRET}\n")
    sticker_bot(app, {SET: [("📚", "file-a"), ("🍵", "file-b")]})
    put(app.home, "stickers.toml", f"sets = [{json.dumps(SET)}]")
    put(app.home, DESCRIPTIONS_FILE, json.dumps({"file-b": f'Cat holding a sign "{INSTANCE_SECRET}"'}))  # cached before
    app.media_describer = None
    await app.stickers.refresh()
    assert INSTANCE_SECRET not in (older := app.stickers.known_description("file-b")) and "[redacted]" in older
    await online(app)
    await online(app, FRIEND)
    await deliver(app, tg(GROUP, FRIEND, "any good stickers?", msg_id=1))
    await deliver(app, tg(FRIEND, FRIEND, "any good stickers?", msg_id=2))
    assert len(turn_requests(app)) == 2
    assert INSTANCE_SECRET not in prompts_text(app) and "[redacted]" in prompts_text(app)

    describer, _, _ = make_describer({"file-a": f'Owl with a note "{INSTANCE_SECRET}"'})
    app.media_describer = describer
    await app.stickers.refresh()
    await drain_dispatch(app.dispatch)
    assert INSTANCE_SECRET not in app.home.read(DESCRIPTIONS_FILE)
    assert INSTANCE_SECRET not in (fresh := app.stickers.known_description("file-a")) and "[redacted]" in fresh


@pytest.mark.parametrize("chat", [GROUP, FRIEND])
async def test_a_description_saved_in_history_before_masking_is_masked_in_the_prompt(make_app, chat):
    """Re-check of #420 (P1-1): a description already copied into a message's media_json skipped the cache cleanup,
    so the next turn showed the old unmasked text. History is masked where it is rendered into a prompt."""
    app = make_app()
    (app.home.root / ".env").write_text(f"EXAMPLE_PASSWORD={INSTANCE_SECRET}\n")
    await online(app, chat if chat == GROUP else FRIEND)
    await deliver(app, tg(chat, FRIEND, "look at this", msg_id=1))
    media = {"kind": "sticker", "emoji": "📚",
             "description": f'Owl with a note "{INSTANCE_SECRET}" and "password: sample-review-987"'}
    app.store._conn.execute(
        "UPDATE messages SET media_json = ? WHERE chat_id = ? AND msg_id = 1", (json.dumps(media), str(chat)),
    )
    await deliver(app, tg(chat, FRIEND, "what do you think?", msg_id=2))
    last = "\n".join(str(message["content"]) for message in turn_requests(app)[-1]["messages"])
    assert "Owl with a note" in last
    assert INSTANCE_SECRET not in last and "sample-review-987" not in last and "[redacted]" in last
