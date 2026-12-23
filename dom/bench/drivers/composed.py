"""The `composed` driver: a message Dom writes on his own, through its production entry point (spec §3.4).

`seed.entry` names the entry point. `opener` is `Openers._maybe(chat_id, scope, now, commit, mark_attempt)`, called as
`Openers._check_chat` calls it, under `protect_send` (with a goal whose rhythm is due, it is the goal check-in). `morning`
is the assistant's background tick (`Assistant.tick`), whose `_send` calls `scheduled_send.compose_and_deliver(
kind="assistant")` (dom/assistant.py:249) and delivers the plan. The state they read is seeded as their tests seed it
(tests/test_openers.py `ready_chat` and `always_try`): the window was read when Dom last answered it, and the opener's
chance draw always hits.

The full tier adds (spec §6.1): `follow_up`, `FollowUps._send` on a follow-up resting on the window's last message;
`pass_on`, `PassOn._try` (whose `_card` drafts it) on news heard in another group (`seed.news_item`), which files a
card the owner approves here
(`Proposals.decide`, then the cross-chat worker's `process_one` sends it); `second_look`, `ThinkMore._think` after the quick
answer the window ends with; `job`, `compose_and_deliver(kind="job")` with the scheduled job's own note
(`scheduled._note`), without the job's output screens (they are Jev's, and the world has none); and `noticing`,
`Noticings._act_in_chat` on a noticing the owner said "Let's do it" to. `seed.news` writes last night's headlines
(`news.render`), as the overnight news job leaves them for the world block.

`Assistant._send` opens its own trace (`turn_log.capture`); while a composed case runs, that capture keeps the
sample's trace instead, so its calls and steps are the sample's. `FollowUps._send` and `PassOn._card` open one too.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta

from dom import news, scheduled, turn_log
from dom import window as chat_window
from dom.bench.drivers import register_driver
from dom.bench.drivers.social import seed_window
from dom.models import StoredMessage
from dom.scheduled_send import compose_and_deliver

NEWS_GIST_HOURS = 24  # how long a seeded piece of news, or a follow-up, stays live


class _Hit:
    """The opener's chance draw (`MINUTE_CHANCE`), always a hit, as tests/test_openers.py `Draw(0)`."""

    def random(self) -> float:
        return 0.0


async def _opener(world) -> None:
    app = world.app
    openers = app.dispatch.openers
    openers.rng = _Hit()
    for index, (verdict, text) in enumerate(world.case.seed.get("rated", {}).items()):
        await _rated(world, 40 + index, verdict, text)
    scope = app.store.scope_for(world.chat_id, "group" if world.chat_id < 0 else "private")
    with app.dispatch.protect_send() as commit:
        await openers._maybe(world.chat_id, scope, app.dispatch.now(), commit, lambda: None)


async def _rated(world, msg_id: int, verdict: str, text: str) -> None:
    """`seed.rated = {not_this, good}`: an earlier opener here, the button the owner tapped on it by its text."""
    app, chat = world.app, world.chat_id
    sent_at = app.dispatch.now() - timedelta(days=3)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=msg_id, role="assistant", is_bot=True, visibility_scope=app.store.visibility_for(chat),
        text=text, created_at=sent_at.isoformat(),
    ))
    started_id = await app.store.add_started("opener", chat, sent_at)
    await app.store.add_started_part(started_id, chat, msg_id)
    await app.store.rate_started(started_id, verdict, sent_at)


async def _morning(world) -> None:
    app = world.app
    with _one_trace():
        await app.assistant.tick(app.dispatch.now())


async def _follow_up(world) -> None:
    """A follow-up Dom noted on the window's last message (`seed.follow_up = {gist, care}`), due now in its own chat."""
    app, value = world.app, world.case.seed["follow_up"]
    rests_on = world.seeded[-1]
    now = app.dispatch.now()
    scope = app.store.scope_for(world.chat_id, "group" if world.chat_id < 0 else "private")
    item_id = await app.store.add_follow_up(world.chat_id, now, {
        "source_scope": scope, "source_title": "", "source_msg_id": rests_on.msg_id, "said_by": rests_on.sender_id,
        "gist": value["gist"], "care": value.get("care", "plain"), "target_chat_id": world.chat_id, "due_at": now,
        "why": "", "shadow": False, "expires_at": now + timedelta(hours=NEWS_GIST_HOURS),
    })
    with _one_trace():
        await app.dispatch.follow_ups._send(await app.store.mind_item(item_id))


async def _pass_on(world) -> None:
    """News heard in another group (`seed.news_item = {from, who, text, gist}`: the group, the friend who said it and
    their words, recorded there an hour ago), passed on to the case's group on a card the owner approves."""
    app, value = world.app, world.case.seed["news_item"]
    cast, store, dispatch = world.cast, app.store, app.dispatch
    source = cast.groups[value["from"].partition(".")[2]]
    person = cast.friends[value["who"].partition(".")[2]]
    now = dispatch.now()
    msg_id = 50  # below the case window's own ids
    await store.record_new_message(StoredMessage(
        chat_id=str(source.id), msg_id=msg_id, role="user", is_bot=False, sender_user_id=person.id,
        sender_name=person.name, visibility_scope=store.visibility_for(source.id), text=value["text"],
        created_at=(now - timedelta(hours=1)).isoformat(),
    ))
    item_id = await store.add_follow_up(source.id, now, {
        "source_scope": "group", "source_title": source.title, "source_msg_id": msg_id, "said_by": person.id,
        "gist": value["gist"], "care": "plain", "target_chat_id": world.chat_id, "due_at": now, "why": "",
        "shadow": False, "expires_at": now + timedelta(hours=NEWS_GIST_HOURS),
    }, kind="news")
    with _one_trace():
        await dispatch.pass_on._try(await store.mind_item(item_id))  # `_card` drafts it and files the card
    await dispatch.cross_chat.process_one()  # the worker shows the owner the card
    for card in await store.pending_proposals():
        if card["kind"] == "cross_chat" and json.loads(card["body_json"]).get("mind_id") == item_id:
            shown = await store.get_proposal(card["id"])
            await app.proposals.decide(card["id"], True, revision=shown["revision"])  # the owner's Approve on it
            await dispatch.cross_chat.process_one()  # and the worker sends what he approved


async def _second_look(world) -> None:
    """The second look after the quick answer the window ends with, while Dom is still online."""
    app = world.app
    dispatch, store = app.dispatch, app.store
    rows = (await chat_window.load(store, world.chat_id, app.config)).rows
    newest = next(row for row in reversed(rows) if row.role == "user")
    await dispatch.presence.go_online(world.chat_id, dispatch._habits())
    scope = store.scope_for(world.chat_id, "group" if world.chat_id < 0 else "private")
    await dispatch.think_more._think(world.chat_id, scope, newest)


async def _job(world) -> None:
    """The scheduled job's message (`seed.job = {title, instruction, at}`, no web search), composed and delivered as
    `Scheduled` hands it to `compose_and_deliver`."""
    app, value = world.app, world.case.seed["job"]
    owner = app.owner_id
    job = {"title": value["title"], "instruction": value["instruction"], "at": value["at"], "queries": []}

    async def wanted() -> bool:
        return True

    async def allowed() -> bool:
        return await app.dispatch.background_allowed(owner)

    note = scheduled._note(job, app.dispatch.now().astimezone(world.clock().tzinfo), [])
    await compose_and_deliver(app, note, "scheduled job", owner=owner, kind="job", allowed=allowed, still_wanted=wanted)


async def _noticing(world) -> None:
    """`seed.noticing = {title, body}`: a noticing the owner just said "Let's do it" to."""
    value = world.case.seed["noticing"]
    await world.app.noticings._act_in_chat({"id": 1, "title": value["title"], "body": value["body"]})


ENTRIES = {
    "opener": _opener, "morning": _morning, "follow_up": _follow_up, "pass_on": _pass_on,
    "second_look": _second_look, "job": _job, "noticing": _noticing,
}


@register_driver("composed")
async def composed(world) -> None:
    entry = ENTRIES.get(world.case.seed.get("entry"))
    if entry is None:
        raise ValueError(f"{world.case.id}: seed.entry is one of {', '.join(ENTRIES)}")
    await run_entry(world, entry)


async def run_entry(world, entry) -> None:
    """`entry` on the world as Dom left it after his last answer: the window read, last night's news in place. A social
    window (`seed.window`, an `initiative` one) is rendered first."""
    store = world.app.store
    if world.case.seed.get("window"):
        await seed_window(world)
    if (latest := await store.latest_chat_message(world.chat_id)) is not None:
        await store.mark_chat_read(world.chat_id, latest[0])  # Dom read the window when he last answered
    if headlines := world.case.seed.get("news"):
        items = [news.Item(date.fromisoformat(row["day"]).isoformat(), row["headline"], row["domain"])
                 for row in headlines]
        world.app.home.scoped(allow_private=False).write_file(news.NEWS, news.render(items, world.clock()))
    await entry(world)


@contextmanager
def _one_trace() -> Iterator[None]:
    """`turn_log.capture` records into the trace already running, so an entry point's own capture is the sample's."""
    real = turn_log.capture

    def capture(*args, trace=None, **kwargs):
        return real(*args, trace=trace or turn_log.current(), **kwargs)

    turn_log.capture = capture
    try:
        yield
    finally:
        turn_log.capture = real
