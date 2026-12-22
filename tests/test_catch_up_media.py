"""A description still being written when the catch-up wait ends: paid for once, kept on the message it was made from,
and never the start of another. Offline: the media route is a mock transport that holds each call until it is let go,
and the event loop's clock is moved past the wait, so nothing here depends on how fast the machine is."""

import asyncio
import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest

from dom import turn_log, video
from dom.config import ModelEndpoint
from dom.dispatch import MEDIA_WAIT_SECONDS
from dom.llm import ChatClient
from dom.media import MediaDescriber
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.telegram.handlers import handle_message
from test_media import photo_message
from test_w11_media import Scribe, fake_watch
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, no_sleep, tg, timing_out

SUPERGROUP = -1001009
PAST_THE_WAIT = MEDIA_WAIT_SECONDS + 1  # under a model call's own timeout, which goes on running


class HeldRoute:
    """The media route over a mock transport. A file named in `asked` has been sent, so it is paid for; its answer
    waits for `let_go`."""

    def __init__(self):
        self.asked, self.cancelled, self._gates, self._open = [], [], {}, False
        self.says = "A picture of {}."
        self.unavailable = False

    def let_go(self, *files):
        self._open = self._open or not files
        for name in files or list(self._gates):
            self._gates.setdefault(name, asyncio.Event()).set()

    async def __call__(self, request):
        url = json.loads(request.content)["messages"][0]["content"][1]["image_url"]["url"]
        name = base64.b64decode(url.partition(",")[2]).decode()
        self.asked.append(name)
        gate = self._gates.setdefault(name, asyncio.Event())
        if self._open:
            gate.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(name)
            raise
        if self.unavailable:
            return httpx.Response(503)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": self.says.format(name)}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 4, "cost": 0.001},
        })


@pytest.fixture
async def away(make_app):
    """An app whose chat model reads text only (unless told otherwise), with a held media route."""
    clients = []

    async def setup(chat=GROUP, sees=("text",)):
        app, route = make_app(), HeldRoute()
        await app.store.set_chat_auth_status(chat, "approved")
        app.client = ChatClient(
            ModelEndpoint(base_url="https://llm.test/v1", model="m", api_key_env=None, input=sees), None,
            app.client.http, sleep=no_sleep,
        )

        async def download(file_id):
            return io.BytesIO(file_id.encode())

        app.bot.download = download
        http = httpx.AsyncClient(transport=httpx.MockTransport(route))
        clients.append(http)
        endpoint = ModelEndpoint(
            base_url="https://media.example.org/v1", model="eyes", api_key_env=None, input=("text", "image"),
        )
        app.media_describer = MediaDescriber(
            ChatClient(endpoint, None, http, sleep=no_sleep, usage=app.dispatch.usage, kind="media"), app.bot,
        )
        return app, route

    yield setup
    for http in clients:
        await http.aclose()


async def unread(app, *ids, chat=GROUP, **media):
    for msg_id in ids:
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat), msg_id=msg_id, sender_user_id=FRIEND, sender_name="Fran", is_bot=False,
            visibility_scope=app.store.visibility_for(chat), text="", created_at="2026-01-01T12:00:00+00:00",
            media_json=json.dumps({"kind": "photo", "file_id": f"p{msg_id}", "file_size": 5, "description": None} | media),
        ))


def stored(app, msg_id=1, chat=GROUP):
    """The row's media as it is on disk, deleted or not."""
    [value] = app.store._conn.execute(
        "SELECT media_json FROM messages WHERE chat_id = ? AND msg_id = ?", (str(chat), msg_id),
    ).fetchone()
    return json.loads(value)


async def until(check):
    for _ in range(2000):
        if check():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("timed out waiting")


async def catch_up_too_slow(app, route, *asked, chat=GROUP):
    """A catch-up whose wait ends once the route holds `asked`."""
    await timing_out(
        app.dispatch._describe_unread_media(chat), lambda: route.asked == list(asked), seconds=PAST_THE_WAIT,
    )
    assert route.asked == list(asked)


# --- the wait ----------------------------------------------------------------------------------------------------------

async def test_a_saved_description_wins_over_an_earlier_read_that_returns_late(away, monkeypatch):
    app, route = await away()
    await unread(app, 1)
    photo = stored(app)
    route.let_go()
    read, release = asyncio.Event(), asyncio.Event()
    holds = app.store.holds_media

    async def delayed(*args, **kwargs):
        held = await holds(*args, **kwargs)
        if not read.is_set():
            read.set()
            await release.wait()
        return held

    monkeypatch.setattr(app.store, "holds_media", delayed)
    lagging = asyncio.create_task(app.dispatch._describe(GROUP, 1, photo))
    await asyncio.wait_for(read.wait(), 3)
    # Let the other caller either join the first job or (on the old code) finish
    # a whole description while the first caller still holds a stale read.
    describing = app.dispatch.native.describing

    def joining(*args):
        job = describing(*args)
        if job is not None:
            release.set()
        return job

    monkeypatch.setattr(app.dispatch.native, "describing", joining)
    try:
        await asyncio.wait_for(app.dispatch._describe(GROUP, 1, photo), 3)
    finally:
        release.set()
        await lagging
    assert route.asked == ["p1"]
    assert len(app.dispatch._media_times[GROUP]) == 1


async def test_replaced_before_a_queued_description_can_start_is_never_sent(away):
    app, route = await away()
    await unread(app, 1)
    photo = stored(app)
    route.let_go()
    fetching = asyncio.Event()
    download = app.bot.download

    async def replace(file_id):
        data = await download(file_id)
        await app.store.record_message_edit(GROUP, 1, "", media={**photo, "file_id": "new"})
        fetching.set()
        return data

    app.bot.download = replace
    await app.dispatch._describe(GROUP, 1, photo)
    assert fetching.is_set() and not route.asked
    assert stored(app)["file_id"] == "new" and stored(app)["description"] is None


async def test_the_photo_being_described_when_the_wait_ends_is_kept_and_no_other_is_started(away):
    app, route = await away()
    await unread(app, 1, 2, 3)
    route.let_go("p1")
    await catch_up_too_slow(app, route, "p1", "p2")
    assert not route.cancelled and stored(app, 2)["description"] is None  # the turn went ahead without it
    route.let_go()
    await drain_dispatch(app.dispatch)
    assert [stored(app, n)["description"] for n in (1, 2, 3)] == ["A picture of p1.", "A picture of p2.", None]
    assert route.asked == ["p1", "p2"]  # the third is not started by anything left behind


def joining_description(monkeypatch, app, count=1):
    """Wait until the other callers actually share the pending job."""
    joined = asyncio.Event()
    describing = app.dispatch.native.describing

    def observe(*args):
        nonlocal count
        job = describing(*args)
        if job is not None:
            count -= 1
            if not count:
                joined.set()
        return job

    monkeypatch.setattr(app.dispatch.native, "describing", observe)
    return joined


async def test_a_turn_cancelled_while_it_waits_leaves_only_the_photo_already_sent(away, monkeypatch):
    app, route = await away()
    await unread(app, 1, 2)
    turn = asyncio.create_task(app.dispatch._describe_unread_media(GROUP))
    await until(lambda: route.asked)
    turn.cancel()  # a newer message, or /sleep
    with pytest.raises(asyncio.CancelledError):
        await turn
    joined = joining_description(monkeypatch, app)
    restarted = asyncio.create_task(app.dispatch._describe_unread_media(GROUP))  # joins it, then goes on in its own wait
    await asyncio.wait_for(joined.wait(), 3)
    assert route.asked == ["p1"] and not route.cancelled
    route.let_go()
    await restarted
    assert route.asked == ["p1", "p2"]
    assert [stored(app, n)["description"] for n in (1, 2)] == ["A picture of p1.", "A picture of p2."]


async def test_stopping_dom_ends_a_description_left_running(away):
    app, route = await away()
    await unread(app, 1)
    await catch_up_too_slow(app, route, "p1")
    assert not route.cancelled
    await app.dispatch.close()
    assert route.cancelled == ["p1"] and not app.dispatch._tasks
    assert stored(app)["description"] is None


# --- one call per photo --------------------------------------------------------------------------------------------------

async def test_everyone_who_wants_a_photo_shares_the_one_call(away, monkeypatch):
    app, route = await away()
    dispatch = app.dispatch
    await dispatch.presence.go_online(GROUP, parse_habits(""))
    await unread(app, 1)
    msg = SimpleNamespace(chat_id=GROUP, msg_id=1, is_bot=False, media=stored(app))
    dispatch.describe_media(msg)  # it arrives...
    await until(lambda: route.asked)
    joined = joining_description(monkeypatch, app, count=4)
    others = [asyncio.create_task(work) for work in (
        dispatch._describe_for_triage(SimpleNamespace(trace=turn_log.TurnTrace()), msg),
        dispatch._describe_unread_media(GROUP), dispatch._describe_memory_media(GROUP),
        dispatch.native._describe_now(GROUP, 1, msg.media),
    )]
    await asyncio.wait_for(joined.wait(), 3)
    assert not any(task.done() for task in others)
    route.let_go()
    await asyncio.gather(*others)
    await drain_dispatch(dispatch)
    assert route.asked == ["p1"] and stored(app)["description"] == "A picture of p1."
    assert len(dispatch._media_times[GROUP]) == 1  # and one of the chat's descriptions was used, not five


async def test_the_pass_after_the_reply_does_not_pay_again_for_what_the_catch_up_left_running(away, monkeypatch):
    app, route = await away(sees=("text", "image"))
    await unread(app, 1, 2, 3)  # two fit the prompt as they are; the oldest needs words
    await catch_up_too_slow(app, route, "p1")
    window = await app.store.get_recent_chat_window(GROUP)
    joined = joining_description(monkeypatch, app)
    app.dispatch.native.describe_aged(GROUP, window)
    await asyncio.wait_for(joined.wait(), 3)
    route.let_go()
    await drain_dispatch(app.dispatch)
    assert route.asked == ["p1", "p2", "p3"]
    # A pass that read the window before the late answer landed finds it stored.
    await app.dispatch.native._describe_aged(GROUP, [(1, json.loads(window[0].media_json))])
    await drain_dispatch(app.dispatch)
    assert route.asked == ["p1", "p2", "p3"]


@pytest.mark.parametrize("unavailable", [False, True], ids=["empty-answer", "retry-refused"])
async def test_joining_a_failed_background_call_does_not_send_twice(away, monkeypatch, unavailable):
    app, route = await away(chat=OWNER)
    await unread(app, 1, chat=OWNER)
    route.says = ""
    if unavailable:
        route.unavailable = True
        # The cap closes after the first provider request, before its own retry.
        app.dispatch.background_allowed = lambda chat_id: asyncio.sleep(0, not route.asked)
    memory = asyncio.create_task(app.dispatch._describe_memory_media(OWNER))
    await until(lambda: route.asked)
    joined = joining_description(monkeypatch, app)
    catch_up = asyncio.create_task(app.dispatch._describe_unread_media(OWNER))
    try:
        await asyncio.wait_for(joined.wait(), 3)
    finally:
        route.let_go()
        await asyncio.gather(memory, catch_up)
    assert route.asked == ["p1"]
    assert len(app.dispatch._media_times[OWNER]) == 1
    assert stored(app, chat=OWNER)["description"] is None


async def test_a_caller_the_cap_spares_is_not_held_to_a_background_jobs_refusal(away, monkeypatch):
    app, route = await away(chat=OWNER)
    await unread(app, 1, chat=OWNER)
    route.let_go()
    ready, fetching, download = asyncio.Event(), [], app.bot.download

    async def slow(file_id):
        fetching.append(file_id)
        await ready.wait()
        return await download(file_id)

    async def over_the_monthly_cap(chat_id):
        return False

    app.bot.download, app.dispatch.background_allowed = slow, over_the_monthly_cap
    memory = asyncio.create_task(app.dispatch._describe_memory_media(OWNER))
    await until(lambda: fetching)
    joined = joining_description(monkeypatch, app)
    catch_up = asyncio.create_task(app.dispatch._describe_unread_media(OWNER))
    await asyncio.wait_for(joined.wait(), 3)
    assert fetching == ["p1"]  # joined, not doubled
    ready.set()
    await asyncio.gather(memory, catch_up)
    assert route.asked == ["p1"]  # the background pass was refused; the owner's own turn was not
    assert stored(app, chat=OWNER)["description"] == "A picture of p1."


async def test_a_background_pass_alone_is_still_refused_over_the_cap(away):
    app, route = await away(chat=OWNER)
    await unread(app, 1, chat=OWNER)
    app.dispatch.background_allowed = lambda chat_id: asyncio.sleep(0, False)
    await app.dispatch._describe_memory_media(OWNER)
    assert not route.asked and stored(app, chat=OWNER)["description"] is None


async def test_a_full_description_budget_stops_the_catch_up(away):
    app, route = await away()
    route.let_go()
    await unread(app, 1)
    app.dispatch._media_budget = lambda chat_id: False
    await app.dispatch._describe_unread_media(GROUP)
    assert not route.asked


# --- the right message, and the file it was made from --------------------------------------------------------------------

async def test_a_late_description_keeps_off_a_photo_that_replaced_it(away):
    app, route = await away()
    await unread(app, 1)
    await catch_up_too_slow(app, route, "p1")
    await app.store.record_message_edit(GROUP, 1, "", media={"kind": "photo", "file_id": "q1", "file_size": 5})
    route.let_go()
    await drain_dispatch(app.dispatch)
    assert stored(app) == {"description": None, "kind": "photo", "file_id": "q1", "file_size": 5}
    await app.dispatch._describe_unread_media(GROUP)
    assert route.asked == ["p1", "q1"] and stored(app)["description"] == "A picture of q1."


async def test_a_late_description_survives_a_new_caption(away):
    app, route = await away()
    await unread(app, 1)
    await catch_up_too_slow(app, route, "p1")
    await app.store.record_message_edit(GROUP, 1, "look", media={"kind": "photo", "file_id": "p1", "file_size": 5})
    route.let_go()
    await drain_dispatch(app.dispatch)
    assert stored(app)["description"] == "A picture of p1."
    assert (await app.store.get_message(GROUP, 1)).text == "look"


async def test_a_deleted_photo_is_left_alone(away):
    app, route = await away()
    await unread(app, 1, 2)
    held = stored(app, 2)
    await catch_up_too_slow(app, route, "p1")
    await app.store.record_message_delete(GROUP, [1, 2])
    route.let_go()
    await drain_dispatch(app.dispatch)
    assert stored(app)["description"] is None
    await app.dispatch._describe(GROUP, 2, held)  # picked before it went: nothing is paid for it
    assert route.asked == ["p1"]


async def test_a_group_upgrade_ends_it_and_leaves_the_old_groups_message_alone(away):
    app, route = await away()
    await unread(app, 1)
    before = stored(app)
    await catch_up_too_slow(app, route, "p1")
    assert not route.cancelled
    assert await app.dispatch.migrate_chat(GROUP, SUPERGROUP, "The Group") == "migrated"
    await until(lambda: route.cancelled)  # at once, not when the call's own timeout ends it
    await drain_dispatch(app.dispatch)
    assert route.cancelled == ["p1"] and stored(app) == before
    # An answer already on its way to the store when the group moved is not written either.
    await app.store.set_media_description(GROUP, 1, "too late", media=before)
    assert stored(app) == before
    await app.dispatch._describe(GROUP, 1, before)
    assert route.asked == ["p1"]


async def test_a_key_in_a_late_description_is_masked(away):
    key = "sk-or-v1-" + "9f8e7d6c" * 4  # made up, built in pieces so the public-data scan does not read it as real
    app, route = await away()
    route.says = f"{{}}: a settings page showing the API key {key}."
    await unread(app, 1)
    await catch_up_too_slow(app, route, "p1")
    route.let_go()
    await drain_dispatch(app.dispatch)
    assert stored(app)["description"] == "p1: a settings page showing the API key [redacted]."
    assert key not in "\n".join(app.store._conn.iterdump())


# --- the turn log ----------------------------------------------------------------------------------------------------

async def woken(app, route, monkeypatch):
    """A photo sent while Dom slept, then the owner's /wake. Returns the parts handed to the tracer."""
    parts = []
    monkeypatch.setattr(turn_log, "_sink", parts.append)
    app.dispatch.now.at = app.dispatch.now.at.replace(hour=2)
    await handle_message(app, photo_message())
    await drain_dispatch(app.dispatch)
    assert not route.asked
    return parts, handle_message(app, tg(chat_id=OWNER, sender=OWNER, text=f"/wake {GROUP}"))


async def test_a_description_in_time_belongs_to_its_turn(away, monkeypatch):
    app, route = await away()
    parts, wake = await woken(app, route, monkeypatch)
    route.let_go()
    await wake
    await drain_dispatch(app.dispatch)
    [row] = await app.store.recent_turns()
    assert [(call["kind"], call["status"]) for call in json.loads(row["model_calls"])] == [("media", 200), ("chat", 200)]
    assert row["calls"] == 2 and not [part for part in parts if part.label == "media description"]
    linked = app.store._conn.execute("SELECT kind, turn_id FROM usage WHERE kind = 'media'").fetchall()
    assert [tuple(item) for item in linked] == [("media", row["id"])]  # what it cost is part of what the reply cost


async def test_a_late_description_is_logged_as_its_own_part_after_the_turn(away, monkeypatch):
    app, route = await away()
    parts, wake = await woken(app, route, monkeypatch)
    await timing_out(wake, lambda: route.asked, seconds=PAST_THE_WAIT)
    await until(lambda: any(part.kind == "turn" for part in parts))
    [row] = await app.store.recent_turns()
    assert [call["kind"] for call in json.loads(row["model_calls"])] == ["chat"] and row["calls"] == 1  # no half-made call
    assert "A picture of" not in json.dumps(app.script.requests)
    assert route.asked == ["large"] and not route.cancelled
    route.let_go()
    await drain_dispatch(app.dispatch)
    [late] = [part for part in parts if part.label == "media description"]
    assert late.kind == "after" and late.parent.row_id == row["id"] and (late.chat_id, late.scope) == (GROUP, "group")
    assert [(call.kind, call.status, call.output_tokens) for call in late.model_calls] == [("media", 200, 4)]
    assert stored(app)["description"] == "A picture of large." and route.asked == ["large"]


# --- clips -------------------------------------------------------------------------------------------------------------

async def unread_clip(make_app, monkeypatch, scribe):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved")

    async def download(file_id):
        return io.BytesIO(file_id.encode())

    app.bot.download = download
    app.media_describer = MediaDescriber(scribe, app.bot)
    await unread(app, 1, kind="video", file_id="v1", mime="video/mp4", duration=6)
    return app


def other_clip():
    return {"kind": "video", "file_id": "w1", "file_size": 5, "mime": "video/mp4", "duration": 6}


async def test_an_old_prefetch_cannot_supply_a_replacement_photo(away):
    app, _ = await away()
    await unread(app, 1)
    native = app.dispatch.native
    old = stored(app)
    new = {**old, "file_id": "p2"}
    await app.store.record_message_edit(GROUP, 1, "", media=new)
    native.forget(GROUP, 1)
    await native.prefetch(GROUP, 1, old)  # the old download finished after the edit
    _, data = await native._incoming_bytes(GROUP, 1, new)
    assert data == b"p2"


async def test_a_description_does_not_cross_from_a_replacement_to_an_older_turn(away):
    app, _ = await away()
    await unread(app, 1)
    old = stored(app)
    await app.store.record_message_edit(GROUP, 1, "", media={**old, "file_id": "p2"})
    await app.store.set_media_description(GROUP, 1, "Replacement photo")
    assert await app.dispatch.native._describe_now(GROUP, 1, old) is None
    assert await app.dispatch.native._describe_one(GROUP, 1, old) is None


async def test_cached_strips_belong_only_to_the_clip_that_supplied_them(make_app, monkeypatch):
    app = await unread_clip(make_app, monkeypatch, Scribe())
    native = app.dispatch.native
    fake_watch(monkeypatch, audio=None)
    first = await native.watch(GROUP, 1, stored(app))
    assert await native._strip_images(GROUP, 1, first)
    assert await native._strip_images(GROUP, 1, other_clip()) == []
    native.forget_chat(GROUP)
    assert not native._strips


async def test_an_old_save_cannot_overwrite_a_replacement_clips_strips(make_app, monkeypatch):
    app = await unread_clip(make_app, monkeypatch, Scribe())
    files, native = app.media_files, app.dispatch.native
    fake_watch(monkeypatch, audio=None)
    old, new = stored(app), other_clip()
    paused, resume = asyncio.Event(), asyncio.Event()
    keep = files.keep_strips

    async def delayed(chat_id, msg_id, images, at):
        if not paused.is_set():
            paused.set()
            await resume.wait()
            images = [b"old"]
        else:
            images = [b"new"]
        return await keep(chat_id, msg_id, images, at)

    monkeypatch.setattr(files, "keep_strips", delayed)
    slow = asyncio.create_task(native.watch(GROUP, 1, old))
    await asyncio.wait_for(paused.wait(), 3)
    try:
        await app.store.record_message_edit(GROUP, 1, "", media=new)
        await native.watch(GROUP, 1, new)
    finally:
        resume.set()
        await slow
    native._strips.clear()
    assert await native._strip_images(GROUP, 1, stored(app)) == [b"new"]
    assert len(list(app.home.root.glob("media/**/*.jpg"))) == 1


async def test_a_clip_summarised_after_the_wait_keeps_what_was_paid_for(make_app, monkeypatch):
    scribe = Scribe(strip_reply="A man waves.", hold=asyncio.Event())
    app = await unread_clip(make_app, monkeypatch, scribe)
    fake_watch(monkeypatch, audio=None)
    await timing_out(app.dispatch._describe_unread_media(GROUP), scribe.strips, seconds=PAST_THE_WAIT)
    assert stored(app)["description"] is None
    scribe.hold.set()
    await drain_dispatch(app.dispatch)
    assert stored(app)["description"] == "A man waves. It has no sound." and len(scribe.strips()) == 1


async def test_a_clip_that_replaced_one_being_summarised_gets_its_own_description(make_app, monkeypatch):
    scribe = Scribe("The old clip.", "The new clip.", hold=asyncio.Event())
    app = await unread_clip(make_app, monkeypatch, scribe)
    fake_watch(monkeypatch, audio=None)
    await timing_out(app.dispatch._describe_unread_media(GROUP), scribe.strips, seconds=PAST_THE_WAIT)
    await app.store.record_message_edit(GROUP, 1, "", media=other_clip())
    again = asyncio.create_task(app.dispatch._describe_unread_media(GROUP))
    await until(lambda: len(scribe.strips()) == 2)
    scribe.hold.set()
    await again
    await drain_dispatch(app.dispatch)
    assert stored(app)["file_id"] == "w1" and stored(app)["description"] == "The new clip. It has no sound."


async def test_what_was_cut_from_a_replaced_clip_is_not_put_on_the_new_one(make_app, monkeypatch):
    app = await unread_clip(make_app, monkeypatch, Scribe())
    fake_watch(monkeypatch, audio=None)
    cut, gate, started = video.watch, asyncio.Event(), []

    async def slow(clip, known=None):
        started.append(clip)
        await gate.wait()
        return await cut(clip, known)

    monkeypatch.setattr(video, "watch", slow)
    catch_up = asyncio.create_task(app.dispatch._describe_unread_media(GROUP))
    await until(lambda: started)
    await app.store.record_message_edit(GROUP, 1, "", media=other_clip())
    gate.set()
    await catch_up
    await drain_dispatch(app.dispatch)
    assert stored(app) == {"description": None, **other_clip()}
    assert not list((app.home.root / "media").rglob("*strip*"))  # nor its frames where the new clip's will go
