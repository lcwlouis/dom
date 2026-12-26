"""The background drivers: Dom's own model work outside a reply turn, through its production entry point (spec §3.4).

`reminder` styles the case's one seeded reminder with `Reminders._in_character(owner, text, due_at)`, as
`Reminders._deliver` calls it before sending (20 s, `once`); the styled text is returned, not sent. `memory_pass` runs
`MemoryPass.run(chat_id)` over the seeded window (layered memory: `memory/writer.run`) and returns the facts the pass
filed, or with layered memory off the note lines it added. Neither runs inside a turn's effort, so a route at auto
sends none. `reminder` also returns `timed_s`, the span of `_in_character` alone, which its `within-limit` check reads.

The full tier (spec §6.1) adds, each returning what it wrote as `text` when it did not send it:

- `ping`: `pings.compose` on an ask noted on the window's last message (`seed.ask = {urgent}`), as Dom notes an ask he
  recognised in code (`CODE_ASK`);
- `report`: `report_desktop_task` on the case's seeded desktop task, ended `done` with `seed.report = {result}`, as
  the fleet hands a finished task over;
- `reflection`: `seed.entry` `journal` is the nightly `reflection.run` (the public entry, and the private one when the
  owner wrote), `archive` the daily `journal_archive.run`, which summarises the weeks the seeded journal completed;
- `night`: `seed.entry` `noticings` is `Noticings._reflect`, `interest_card` `Noticings._interest_card` on
  `seed.reading = {topic, result}`, `plan` `SelfWork.plan`, `news` `news.run` and `reword` `PassOn._reword` on
  `seed.gist`. Jev's answers come from the case's `jev` table (`StubJev`), and the web from its
  `search` table (`stub_search`);
- `soul_chat`: `web.shared.soul_chat` on `seed.turns`, timed (`timed_s`);
- `look`: `studio.look.fix_for`, Dom looking at the self-test picture (a red circle) against `seed.scene`;
- `draft`: `seed.entry` `job` is `Proposals._draft_job` on `seed.text`, `skill` a skill proposal from
  `seed.skill = {name, brief}`, each drafted by `Proposals._write_draft`.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from time import monotonic

from dom import interests, journal_archive, news, reflection, selftest
from dom.bench.drivers import register_driver, seed_entry
from dom.bench.stubs import StubJev, stub_search
from dom.mind import CODE_ASK
from dom.memory import db
from dom.memory import service as memory_service
from dom.memory_pass import MemoryPass
from dom.pings import compose as compose_ping
from dom.studio.look import fix_for
from dom.web.shared import soul_chat as web_soul_chat

NOTE_DIRS = ("memory", "private")  # where the notes, the journals and their archives live in a home
ASK_HOURS = 24  # how long a seeded ask stays open


@register_driver("reminder")
async def reminder(world) -> dict:
    app = world.app
    rows = await app.dispatch.reminders.active()
    if len(rows) != 1:
        raise ValueError(f"{world.case.id}: a reminder case seeds one reminder")
    row = rows[0]
    started = monotonic()
    styled = await app.dispatch.reminders._in_character(app.owner_id, row["text"], row["due_at"])
    timed = round(monotonic() - started, 3)
    return {"text": styled, "timed_s": timed} if styled else {"timed_s": timed}


@register_driver("memory_pass")
async def memory_pass(world) -> dict:
    if not await memory_service.ready(world.app):
        before = _note_lines(world.app.home.root)
        await MemoryPass(world.app).run(world.chat_id)
        return {"facts": [{"text": line} for line in _note_lines(world.app.home.root) - before]}
    conn = world.app.store._conn
    before = {fact["id"] for fact in _facts(conn)}
    await MemoryPass(world.app).run(world.chat_id)
    return {"facts": [
        {"text": fact["text"], "voice": fact["voice"], "about": fact["entity_kind"], "status": fact["status"]}
        for fact in _facts(conn) if fact["id"] not in before
    ]}


def _facts(conn) -> list[dict]:
    return db.facts(conn, layers=db.LAYERS, statuses=db.STATUSES)


def _note_lines(root: Path) -> set[str]:
    """Every non-blank line of the home's Markdown notes and journals."""
    return {line.strip() for folder in NOTE_DIRS for path in (Path(root) / folder).rglob("*.md")
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _added(world, before: set[str]) -> dict:
    added = sorted(_note_lines(world.app.home.root) - before)
    return {"text": "\n".join(added)} if added else {}


@register_driver("ping")
async def ping(world) -> dict:
    app, value = world.app, world.case.seed.get("ask", {})
    asked = world.seeded[-1]
    now = app.dispatch.now()
    scope = app.store.scope_for(world.chat_id, "group" if world.chat_id < 0 else "private")
    title = (await app.store.get_chat_auth_status(str(world.chat_id)))["title"] or ""
    mind_id = await app.store.add_mind_ask(world.chat_id, now, {
        "source_scope": scope, "gist": CODE_ASK, "expires_at": now + timedelta(hours=ASK_HOURS), "source_title": title,
        "source_msg_id": asked.msg_id, "said_by": asked.sender_id,
    })
    text = await compose_ping(app.dispatch, [{
        "mind_id": mind_id, "source_chat_id": world.chat_id, "reason": "urgent" if value.get("urgent") else "",
    }])
    return {"text": text} if text else {}


@register_driver("report")
async def report(world) -> None:
    app = world.app
    owner = app.owner_id
    task = (await app.store.desktop_tasks(owner))[0]
    row = await app.store.update_desktop_task(task["id"], owner, ("queued",), "done",
                                              result=world.case.seed["report"]["result"])
    await app.dispatch.report_desktop_task(row)


def _filing(job):
    """An entry that runs `job` and answers with the note lines it added."""
    async def entry(world) -> dict:
        before = _note_lines(world.app.home.root)
        await job(world.app)
        return _added(world, before)
    return entry


@register_driver("reflection")
async def reflect(world) -> dict:
    return await seed_entry(world, {"journal": _filing(reflection.run), "archive": _filing(journal_archive.run)})(world)


async def _noticings(world) -> dict:
    app = world.app
    local = app.dispatch.now().astimezone(world.clock().tzinfo)
    cards = await app.noticings._reflect(app, app.owner_id, local, local.date())
    return {"text": "\n".join(f"{card['title']}: {card['body']}" for card in cards)} if cards else {}


async def _interest_card(world) -> dict:
    """The week's interest card from one finished reading (`seed.reading = {topic, result}`)."""
    app, seed = world.app, world.case.seed["reading"]
    app.dispatch.jev = StubJev(world.case.jev)  # clears the reading
    now = app.dispatch.now()
    task = {"goal": seed["topic"], "why": "curious", "tools": ["browse"], "sites": ["example.org"], "minutes": 15,
            "steps": 25}
    [row] = await app.store.add_self_tasks([task], now - timedelta(hours=2), now, origin="own")
    await app.store.update_self_task(row["id"], ("planned",), "done", result=seed["result"])
    today = now.astimezone(world.clock().tzinfo).date()
    line = interests.Line(seed["topic"], f"reading:{row['public_id']}", today, today)
    app.home.write_file(interests.REL, interests.render(interests.Sheet(into=[line])))
    await app.noticings._interest_card(today, now)
    cards = await app.store.labelled_noticings(interests.CARD_LABEL)
    return {"text": cards[0]["body"]} if cards else {}


async def _plan(world) -> dict:
    world.app.dispatch.jev = StubJev(world.case.jev)  # checks the plan's topics
    await world.app.self_work.plan()
    return {}


async def _news(world) -> dict:
    app = world.app
    app.jev = StubJev(world.case.jev)  # screens the headlines
    app.search_client = stub_search(world.case.search)
    await news.run(app)
    try:
        return {"text": app.home.scoped(allow_private=False).read(news.NEWS)}
    except (OSError, ValueError):
        return {}


async def _reword(world) -> dict:
    pass_on = world.app.dispatch.pass_on
    jev = StubJev(world.case.jev)  # whether the fresh words say the same
    pass_on.jev = lambda: jev
    fresh = await pass_on._reword(world.chat_id, world.case.seed["gist"])
    return {"text": fresh} if fresh else {}


@register_driver("night")
async def night(world) -> dict:
    return await seed_entry(world, {
        "noticings": _noticings, "interest_card": _interest_card, "plan": _plan, "news": _news, "reword": _reword,
    })(world)


@register_driver("soul_chat")
async def soul_chat(world) -> dict:
    turns = [("owner" if turn["who"] == "owner" else "dom", turn["text"]) for turn in world.case.seed["turns"]]
    started = monotonic()
    reply, _, _ = await web_soul_chat(world.app, turns)
    return {"text": reply, "timed_s": round(monotonic() - started, 3)}


@register_driver("look")
async def look(world) -> dict:
    fix = await fix_for(world.app, world.app.owner_id, world.case.seed["scene"], selftest.picture())
    return {"text": fix} if fix else {}


async def _draft_job(world) -> dict:
    value = world.case.seed["job"]
    drafted = await world.app.proposals._draft_job(value["text"], when=value.get("when", ""),
                                                   repeat=value.get("repeat", ""))
    return {"text": drafted["instruction"], "draft": drafted}


async def _draft_skill(world) -> dict:
    app, value = world.app, world.case.seed["skill"]
    proposal_id = await app.proposals.create("skill", "", {"name": value["name"], "brief": value["brief"]}, "chat",
                                             notify=False)
    body = json.loads((await app.store.get_proposal(proposal_id))["body_json"])
    return {"text": f"{body['description']}\n{body['body']}"}


@register_driver("draft")
async def draft(world) -> dict:
    return await seed_entry(world, {"job": _draft_job, "skill": _draft_skill})(world)
