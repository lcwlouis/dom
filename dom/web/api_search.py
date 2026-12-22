"""JSON API for the dashboard's search box: one query over chats, memory files, briefs, private drafts (by title),
reminders, desktop tasks, skills and plugins (dom/global_search.py). Another chat's messages arrive as one-line previews
only."""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Query, Request

from dom import global_search
from dom.web.shared import _title, owner_app

router = APIRouter()
GUARDED_GETS = {"/api/search"}  # same-site browsers only

PAGES = {
    "chat": "/app", "memory": "/app/memory", "brief": "/app/work/briefs", "reminder": "/app/work/reminders",
    "task": "/app/work", "skill": "/app/work/own-work", "plugin": "/app/system/plugins", "artifact": "/app/work/artifacts",
}


def _href(hit: global_search.Hit) -> str:
    if hit.kind == "memory" and hit.ref.startswith(global_search.FACT_REF):  # a layered fact: its page, opened on it
        page, _, fact = hit.ref.removeprefix(global_search.FACT_REF).partition(":")
        return f"{PAGES['memory']}?page={page}&fact={fact}"
    if hit.kind == "memory":
        return f"{PAGES['memory']}?file={quote(hit.ref, safe='')}"
    if hit.kind == "task":  # the Work page opens the task's details
        return f"{PAGES['task']}?task={quote(hit.ref, safe='')}"
    if hit.kind == "artifact":  # no version: the reader opens whichever one is current by then
        return f"{PAGES['artifact']}?id={quote(hit.ref, safe='')}"
    if hit.kind == "reminder":
        return f"{PAGES['reminder']}?id={quote(hit.ref, safe='')}"
    if hit.kind == "chat":  # the conversation itself, opened on that chat in Chat
        return f"{PAGES['chat']}?chat={quote(hit.ref, safe='')}" if hit.ref else PAGES["chat"]
    return PAGES[hit.kind]


@router.get("/api/search")
async def search(
    request: Request,
    q: str = Query("", max_length=global_search.MAX_QUERY),
    mode: Literal["keyword", "meaning", "entity"] = "keyword",
) -> dict:
    app = owner_app(request)
    titles = {row["chat_id"]: _title(row, app.owner_id) for row in await app.store.list_chats()}
    from dom.memory import service

    layered = await service.ready(app)
    # A meaning search with no embedding index to answer would only match words: say it ran by words instead.
    meaning_off = mode == "meaning" and not (app.knowledge is not None and await app.knowledge.meaning_ready())
    mode = "keyword" if meaning_off else mode
    found = await global_search.search_all(
        app.store, app.home, q, titles, mode=mode, knowledge=app.knowledge, layered=layered,
    )
    found["artifact"] = await global_search.search_artifacts(app.store, app.owner_id, q)
    groups = {
        kind: [
            {
                "title": hit.title, "text": hit.text, "href": _href(hit), "at": hit.at, "full": hit.full,
                "score": hit.score, "match": hit.match,
            }
            for hit in hits
        ]
        for kind, hits in found.items()
    }
    if layered:  # its pages and facts first; an index hit on the same fact shows once
        first = await _layered_hits(app, q)
        opened = {hit["href"] for hit in first}
        groups["memory"] = first + [hit for hit in groups["memory"] if hit["href"] not in opened]
    return {
        "query": " ".join(q.split()),
        "mode": mode,  # the mode the search ran in
        "meaning_off": meaning_off,  # a meaning search was asked for, but no meaning index is set up
        "groups": [
            {"kind": kind, "label": label, "hits": groups[kind]}
            for kind, label in global_search.LABELS.items() if groups[kind]
        ],
    }


async def _layered_hits(app, query: str) -> list[dict]:
    """With layered memory on, its pages and facts come first under Memory, each opening where it lives."""
    from dom.memory import dashboard

    tokens = global_search._tokens(" ".join(query.split())[: global_search.MAX_QUERY])
    if not tokens:
        return []
    hits = await app.store.pac_read(dashboard.search, tokens)
    return [
        {
            "title": hit["title"], "text": hit["text"], "at": hit["at"], "full": True, "score": None, "match": "",
            "href": f"{PAGES['memory']}?page={hit['page_id']}" + (f"&fact={hit['fact_id']}" if hit["fact_id"] else ""),
        }
        for hit in hits
    ]
