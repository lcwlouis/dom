"""Layered memory's place in the running app: the move from notes on the first start with it on, and its export.

Each entry point here is one call from shared code (`dom/cli.py` at start-up, the export callers), so the shared
files carry no memory logic of their own (ordering plan §5).
"""

from __future__ import annotations

import asyncio
import json
import logging
from functools import partial
import sqlite3
from typing import TYPE_CHECKING, Any

from dom.memory import db, known, migrate
from dom.owner_time import owner_today

if TYPE_CHECKING:
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)


def layered(app: App) -> bool:
    return bool(app.config.memory.layered) and app.config.owner_id is not None


async def ready(app: App) -> bool:
    """Layered memory is on and the notes have moved: the prompt, recall and search read the tables."""
    if not layered(app):
        return False
    return bool(await app.store.pac_read(migrate.migrated))


async def start(app: App) -> None:
    """With `[memory] layered = true`, move the notes over once (backup first), and on every later start move the
    lines written to the notes since (`migrate.catch_up`). Note edits waiting from before the move are closed then
    (`Proposals.close_stale`): the memory doctor files its fixes on the facts instead. A failure leaves the notes as
    they were and Dom running on them: the error is logged, never raised."""
    if not layered(app):
        return
    owner_id = int(app.config.owner_id)  # type: ignore[arg-type]
    today = owner_today(app)
    budget = app.config.memory.always_in_mind_tokens

    def move() -> dict[str, Any]:
        return migrate.run(app.home.root, app.store, owner_id, today=today, hot_budget=budget)

    try:
        result = await app.store._run(move)
    except migrate.Blocked as blocked:
        log.warning("layered memory waits: %s", blocked)
        return
    except Exception:
        log.exception("could not move the notes to layered memory; nothing was changed")
        return
    if not result:
        try:
            if caught := await app.store.pac_tx(
                lambda conn: migrate.catch_up(app.home.root, conn, owner_id, today=today, hot_budget=budget)
            ):
                log.info("moved %d note line(s) written since the move to layered memory", caught)
        except Exception:
            log.exception("could not move the notes written since the move; they stay in the notes")
        try:
            if closed := await app.store.pac_tx(lambda conn: migrate.dismiss_front_matter(app.home.root, conn)):
                log.info("closed %d Inbox card(s) that were note header lines", closed)
        except Exception:
            log.exception("could not close the Inbox cards made from note header lines; they stay")
    if await ready(app):
        try:  # pages still named "Person <id>" or "Group <id>" take the name the people or chats table has by now
            if renamed := await app.store.pac_tx(migrate.relabel_pages):
                log.info("named %d memory page(s) that had only a number", renamed)
        except Exception:
            log.exception("could not name the memory pages that have only a number; they keep it")
        # The guards compare outgoing text with the private facts now, not the frozen private notes (`dom.memory.known`).
        app.home.layered.facts = known.Facts(app.store, owner_id)
        if getattr(app, "knowledge", None) is not None:
            app.knowledge.layered_owner = owner_id  # search indexes the facts, not the old note files
        from dom import reflection
        from dom.memory import demotion

        # Overnight, in the reflection window: dated plans age out and Always in mind is kept near its budget.
        app.dispatch.jobs.register("layered-memory", reflection.due, partial(demotion.run, app))
        try:  # once, on the first start with v0.11.0: Always in mind re-sorted by importance, with room to spare
            from dom.owner_time import owner_zone

            if (resorted := await app.store.pac_tx(
                demotion.resort_once, budget, app.dispatch.now(), owner_zone(app.config),
            )) is not None:
                log.info("re-sorted Always in mind: %(moved)d moved down, %(promoted)d moved up, %(asked)d asked",
                         resorted)
        except Exception:
            log.exception("could not re-sort Always in mind; nightly upkeep will tidy it")
        try:  # a note edit still waiting from before the move would change a copy Dom no longer reads: closed as moved
            await app.proposals.close_stale()
        except Exception:
            log.exception("could not close the note edits the move to layered memory overtook")
    if result:
        log.info(
            "moved the notes to layered memory: %s facts, %s not filed, %s lost; backup in %s and %s",
            result["facts"], result["not_filed"], result["lost"], result["backup"], result["private_backup"],
        )


async def forget(app: App, fact_id: int, *, exclude_messages: bool = False) -> tuple[int, list[str] | None]:
    """Forget the fact in the tables and scrub old notes. Return the unit id and the note cleanup result."""
    from dom.memory import engine

    def both(conn: sqlite3.Connection) -> tuple[int, set[str]]:
        wordings = migrate.wordings_for(conn, fact_id)
        return engine.forget_fact(conn, fact_id, exclude_messages=exclude_messages), wordings

    unit_id, wordings = await app.store.pac_tx(both)
    return unit_id, await scrub_notes(app, wordings)


async def forget_asked(app: App, item_id: int) -> tuple[int, list[str] | None]:
    """The owner chose Forget on the card someone's request made (`forget_request.answer`), everywhere as `forget`."""
    from dom.memory import forget_request

    owner_id = int(app.config.owner_id)  # type: ignore[arg-type]
    unit_id, wordings = await app.store.pac_tx(forget_request.answer, owner_id, item_id)
    failed_files = await scrub_notes(app, wordings)
    try:
        await app.proposals.close_stale()
    except Exception:
        log.exception("could not close the edit cards on a forgotten fact")
    return unit_id, failed_files


async def scrub_notes(app: App, wordings: set[str]) -> list[str] | None:
    """Return the paths where note cleanup failed, or None if it stopped unexpectedly."""
    try:
        _, failed_files = await asyncio.to_thread(migrate.scrub_notes, app.home.root, wordings, today=owner_today(app))
    except Exception:
        log.exception("forgot a fact but could not scrub the old notes; it is gone from memory")
        return None
    if failed_files:
        log.warning("forgot a fact but could not scrub %d old note or backup path(s)", len(failed_files))
    return failed_files


def export_pages(conn: sqlite3.Connection, owner_id: int) -> dict[str, bytes]:
    """Readable Markdown of every page and Always in mind, plus every fact as JSON, for the memory export zip
    (spec §3.3). Dom's feelings and the audit log are not in it; Dom's own files travel as they always have."""
    rows = db.facts(conn, layers=db.LAYERS, statuses=db.STATUSES)
    owner_chat = str(owner_id)
    pages: dict[int, list[dict[str, Any]]] = {}
    for fact in rows:
        pages.setdefault(fact["about_entity_id"], []).append(fact)
    out: dict[str, bytes] = {}
    hot = [f for f in rows if f["layer"] == "hot" and f["status"] == "current"]
    out["memory/pages/always-in-mind.md"] = _page("Always in mind", hot, owner_chat, with_page=True)
    folders = {"owner": "", "person": "people/", "group": "groups/"}
    used: set[str] = set()
    for entity_id, facts in pages.items():
        entity = db.entity_row(conn, entity_id)
        if entity is None:
            continue
        name = "you" if entity["kind"] == "owner" else migrate._slug(entity["label"])
        path = f"memory/pages/{folders.get(entity['kind'], 'topics/')}{name}.md"
        if path in used:
            path = path.removesuffix(".md") + f"-{entity_id}.md"
        used.add(path)
        out[path] = _page(entity["label"], facts, owner_chat)
    out["memory/facts.json"] = json.dumps([
        {key: fact[key] for key in (*db.FACT_COLUMNS, "entity_kind", "entity_label")}
        | {"audience": db.audience(fact, owner_chat)} for fact in rows
    ], ensure_ascii=False, indent=1).encode("utf-8")
    return out


def _page(title: str, facts: list[dict[str, Any]], owner_chat: str, *, with_page: bool = False) -> bytes:
    lines = [f"# {title}", ""]
    for label, layer in (("Always in mind", "hot"), ("Recalled when needed", "warm"), ("Archive only", "cold")):
        chosen = [f for f in facts if f["layer"] == layer]
        if not chosen:
            continue
        lines += [f"## {label}", ""]
        for fact in chosen:
            notes = [fact["status"]] if fact["status"] != "current" else []
            if fact["valid_until"]:
                notes.append(f"until {fact['valid_until']}")
            if with_page:
                notes.append(fact["entity_label"])
            notes.append({"owner_dm": "only your DM", "any": "anywhere"}.get(
                aud := db.audience(fact, owner_chat), aud.replace("chat:", "chat ")))
            lines.append(f"- {fact['text']} ({', '.join(notes)})")
        lines.append("")
    return "\n".join(lines).encode("utf-8")


async def export_extra(app: App) -> dict[str, bytes]:
    """The structured pages for the export zip, or nothing while layered memory is off."""
    if not layered(app):
        return {}
    owner_id = int(app.config.owner_id)  # type: ignore[arg-type]
    try:
        return await app.store.pac_read(export_pages, owner_id)
    except Exception:
        log.exception("could not add layered memory's pages to the export; the notes still travel")
        return {}
