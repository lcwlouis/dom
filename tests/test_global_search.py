"""Memory export and the global search: the zip's contents, the search over every kind of item, the owner-DM tool and
its limits elsewhere, the dashboard routes (private drafts by title included) and the /export command."""

import io
import json
import os
from pathlib import Path
import zipfile

import pytest

from dom import artifacts, global_search, memory_export
from dom.models import StoredMessage
from dom.tools import SEARCH_TOOL, TurnCtx, enabled_tools
from test_tracer import JSON, SAME_SITE
from tghelpers import FRIEND, GROUP, OWNER, tg

WORD = "zephyrword"


def names(data: bytes) -> set[str]:
    return set(zipfile.ZipFile(io.BytesIO(data)).namelist())


def seed_home(root):
    for rel, text in {
        "SOUL.md": "soul", "memory/MEMORY.md": "m", "memory/HABITS.md": "h", "memory/JOURNAL.md": "j",
        "memory/people/222.md": "p", "memory/chats/-1009.md": "c", "private/USER.md": "u", "private/NOTES.md": "n",
        "skills/tea/SKILL.md": "---\nname: tea\ndescription: brew\n---\nsteep", "presets/classic.md": "preset",
        ".env": "SECRET=1", "state.db": "db", "state.db-wal": "wal", "backups/dom-1.tar.gz": "tar",
        "memory/MEMORY.md.bak": "bak", "transcripts/1.jsonl": "t",
    }.items():
        path = root / rel
        if path.exists():  # a live app's own state.db stays
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_export_holds_every_memory_file_and_nothing_secret(tmp_path):
    seed_home(tmp_path)
    (tmp_path / "memory" / "link.md").symlink_to(tmp_path / ".env")
    found = names(memory_export.build_export(tmp_path))
    assert found == {
        "SOUL.md", "memory/MEMORY.md", "memory/HABITS.md", "memory/JOURNAL.md", "memory/people/222.md",
        "memory/chats/-1009.md", "private/USER.md", "private/NOTES.md", "skills/tea/SKILL.md", "presets/classic.md",
    }


@pytest.mark.parametrize("folder", ["memory", "skills", "private"])
def test_export_leaves_secrets_databases_backups_and_links_out_wherever_they_sit(tmp_path, folder):
    seed_home(tmp_path)
    base = tmp_path / folder
    planted = [
        ".env", ".env.local", "state.db", "x.db-wal", "x.db-shm", "keep.md.bak", "keep.md.bak.1", "old.orig",
        "backups/dom.tar.gz", "sub/backups/inner.md", "sub/deep/.env", "sub/state.db",
        "state.db.copy", "snapshots/dom-old.tar.gz", "sub/notes.sqlite", "sub/key.pem", "sub/.hidden.md",
    ]
    for rel in planted:
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text("secret")
    (base / "sub" / "link.md").symlink_to(tmp_path / "SOUL.md")
    (base / "sub" / "linkdir").symlink_to(tmp_path / "private", target_is_directory=True)
    (base / "sub" / "keep.md").write_text("fine")
    os.mkfifo(base / "sub" / "pipe.md")
    found = names(memory_export.build_export(tmp_path))
    assert f"{folder}/sub/keep.md" in found
    assert not any(any(part in name for part in (".env", ".db", ".bak", ".orig", "backups", "link", "pipe")) for name in found
                   if name.startswith(folder + "/"))
    # Only text notes leave: anything else under the folder, however it is named, stays behind.
    assert all(name.endswith((".md", ".txt")) for name in found)
    assert not any(part in name for name in found for part in ("snapshots", "sqlite", ".pem", ".hidden"))


def test_export_reads_at_most_the_budget_left_plus_one_byte(tmp_path, monkeypatch):
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "big.md").write_bytes(b"x" * 1000)
    sizes = []
    real = Path.open

    def spy(self, *args, **kwargs):
        handle = real(self, *args, **kwargs)
        if self.name == "big.md":
            read = handle.read
            handle.read = lambda n=-1: sizes.append(n) or read(n)
        return handle

    monkeypatch.setattr(Path, "open", spy)
    with pytest.raises(memory_export.ExportTooLarge):
        memory_export.build_export(tmp_path, max_bytes=10)
    assert sizes == [11]


def test_export_stops_at_the_size_cap(tmp_path):
    seed_home(tmp_path)
    with pytest.raises(memory_export.ExportTooLarge):
        memory_export.build_export(tmp_path, max_bytes=5)


async def fill(app):
    owner_id = app.owner_id
    app.home._write_regular("memory/MEMORY.md", f"Dom likes {WORD} tea")
    private = app.home.scoped(allow_private=True)
    private._write_regular("private/USER.md", f"owner private {WORD}")
    app.home._write_regular("briefs/2026-11-01-a-brief.md", f"# A brief\n\n## Problem\n\n{WORD} problem\n")
    app.home._write_regular("skills/tea/SKILL.md", f"---\nname: tea\ndescription: brew\n---\nsteep with {WORD}")
    for chat_id, text in ((OWNER, f"owner said {WORD}"), (FRIEND, f"friend said {WORD}\nsecond line that is private"), (GROUP, f"group said {WORD}")):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat_id), msg_id=1, text=text, visibility_scope=app.store.visibility_for(chat_id),
            created_at="2026-11-18T10:00:00+00:00"))
    await app.store.create_reminder(owner_id, f"call about {WORD}", "2030-01-01T00:00:00+00:00", "normal", "", "2026-11-18T10:00:00+00:00", 50)
    await app.store.enqueue_desktop_task(owner_id, f"open the {WORD} page")
    app.store._conn.execute(
        "INSERT INTO plugins (name, status, hash, manifest_json, updated_at) VALUES ('tea', 'approved', 'h', ?, 'now')",
        (json.dumps({"description": f"brews {WORD}"}),),
    )


async def test_search_finds_a_word_in_each_kind_and_previews_other_chats(make_app):
    app = make_app()
    await fill(app)
    found = await global_search.search_all(app.store, app.home, WORD)
    for kind in global_search.KINDS:
        assert found[kind], kind
    assert {hit.ref for hit in found["memory"]} == {"memory/MEMORY.md", "private/USER.md"}
    chats = {hit.ref: hit for hit in found["chat"]}
    assert chats[str(OWNER)].full and WORD in chats[str(OWNER)].text
    for other in (FRIEND, GROUP):
        assert not chats[str(other)].full and "\n" not in chats[str(other)].text
    assert len(chats[str(FRIEND)].text) <= global_search.PREVIEW


async def test_keyword_search_merges_graph_hits_without_dropping_exact_hits(make_app):
    app = make_app()
    await fill(app)
    app.home._write_regular("memory/projects/release.md", f"- Project uses {WORD} {{any}}")
    await app.knowledge.refresh()

    found = await global_search.search_all(
        app.store, app.home, WORD, mode="keyword", knowledge=app.knowledge,
    )

    assert {hit.ref for hit in found["chat"]} == {str(OWNER), str(FRIEND), str(GROUP)}
    assert {hit.ref for hit in found["memory"]} == {
        "memory/MEMORY.md", "memory/projects/release.md", "private/USER.md",
    }


async def test_layered_memory_hides_the_notes_it_moved_but_keeps_doms_own_files(make_app):
    """With layered memory on, the notes the move read (MEMORY.md, your private notes, people, chats, places,
    projects, goals, and their former files) are frozen copies: search leaves them out. Dom's own files (his soul file,
    WORLD.md, INTERESTS.md, his journal) still show (owner decision E, 9 Dec)."""
    app = make_app()
    await fill(app)
    for rel in ("memory/people/4002.md", "memory/people/4002.former.md", "memory/places/bakery.md",
                "memory/WORLD.md", "SOUL.md"):
        app.home._write_regular(rel, f"- {WORD} line")
    found = await global_search.search_all(app.store, app.home, WORD, layered=True)
    assert {hit.ref for hit in found["memory"]} == {"memory/WORLD.md", "SOUL.md"}
    notes = await global_search.search_all(app.store, app.home, WORD)  # notes mode: every note, as before
    assert {"memory/MEMORY.md", "private/USER.md", "memory/people/4002.former.md"} <= {h.ref for h in notes["memory"]}


@pytest.mark.parametrize("kind", ["voice", "video_note", "photo"])
async def test_media_dom_made_in_another_chat_shows_only_its_kind(make_app, kind):
    app = make_app()
    for chat_id, text in ((GROUP, f"the script about {WORD} for the group"), (OWNER, f"the script about {WORD} for you")):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat_id), msg_id=None, role="assistant", text=text, media_json=json.dumps({"kind": kind}),
            visibility_scope=app.store.visibility_for(chat_id), created_at="2026-11-18T10:00:00+00:00"))
    await app.knowledge.refresh()

    for knowledge in (None, app.knowledge):  # the text search alone, and merged with the index's hits
        found = await global_search.search_all(app.store, app.home, WORD, mode="keyword", knowledge=knowledge)
        group = [hit.text for hit in found["chat"] if hit.ref == str(GROUP)]
        assert group == [f"[{kind}]"]  # never the script or scene, and the index adds no second copy
        mine = [hit.text for hit in found["chat"] if hit.ref == str(OWNER)]
        assert mine and all("the script" in text for text in mine)  # the owner's DM shows in full


async def test_a_blank_query_finds_nothing(make_app):
    app = make_app()
    await fill(app)
    assert not any((await global_search.search_all(app.store, app.home, "   ")).values())


def owner_ctx(app, scope="owner_dm", chat_id=OWNER, sender=OWNER):
    return TurnCtx(scope=scope, chat_id=chat_id, sender_id=sender, home=app.home, store=app.store, owner_id=OWNER)


async def test_the_search_tool_covers_every_kind_in_the_owner_dm(make_app):
    app = make_app()
    await fill(app)
    hits = json.loads(await SEARCH_TOOL.handler({"query": WORD}, owner_ctx(app)))
    assert {hit["kind"] for hit in hits} == set(global_search.KINDS)


@pytest.mark.parametrize(("scope", "chat_id", "sender"), [("group", GROUP, FRIEND), ("friend_dm", FRIEND, FRIEND), ("group", GROUP, OWNER)])
async def test_elsewhere_search_is_this_chats_history_only(make_app, scope, chat_id, sender):
    """Memory files, other chats and private notes never surface outside the owner DM, even for the owner in a group."""
    app = make_app()
    await fill(app)
    ctx = owner_ctx(app, scope, chat_id, sender)
    hits = json.loads(await SEARCH_TOOL.handler({"query": WORD}, ctx))
    assert [hit["chat_id"] for hit in hits] == [str(chat_id)] and all("kind" not in hit for hit in hits)
    text = json.dumps(hits)
    assert "owner said" not in text and "Dom likes" not in text and "owner private" not in text
    for query in ("owner private", "Dom likes", "brew", "call about", "open the"):
        assert await SEARCH_TOOL.handler({"query": query}, ctx) == "[]"


async def test_one_search_tool_is_offered_in_every_scope_with_the_same_schema(make_app):
    app = make_app()
    schemas = []
    for scope in ("owner_dm", "group", "friend_dm"):
        schemas.append(next(t for t in await enabled_tools(app, scope) if t.name == "search").openai_schema())
    assert schemas[0] == schemas[1] == schemas[2]


# ---- the dashboard ---------------------------------------------------------------------------

async def test_search_route_needs_auth_and_returns_grouped_hits_with_previews_only_for_other_chats(make_app, browser):
    app = make_app()
    await fill(app)
    await app.store.set_chat_auth_status(str(FRIEND), "approved", title="Fran")
    async with browser(app) as client:
        assert (await client.get("/api/search", params={"q": WORD}, headers={"Authorization": ""})).status_code == 403
        data = (await client.get("/api/search", params={"q": WORD})).json()
        groups = {group["kind"]: group for group in data["groups"]}
        assert {"chat", "memory", "brief", "skill"} <= set(groups)
        by_title = {hit["title"]: hit for hit in groups["chat"]["hits"]}
        friend = next(hit for title, hit in by_title.items() if "Fran" in title)
        assert by_title["Your DM"]["full"] and not friend["full"]
        assert "\n" not in friend["text"] and len(friend["text"]) <= global_search.PREVIEW
        assert any(hit["href"] == "/app/memory?file=private%2FUSER.md" for hit in groups["memory"]["hits"])
        # A task or reminder hit links to that one item, which its page opens.
        task = (await app.store.desktop_tasks(app.owner_id))[0]
        assert [hit["href"] for hit in groups["task"]["hits"]] == [f"/app/work?task={task['public_id']}"]
        reminder = (await app.store.list_reminders(app.owner_id))[0]
        assert [hit["href"] for hit in groups["reminder"]["hits"]] == [f"/app/work/reminders?id={reminder['public_id']}"]
        assert (await client.get("/api/search", params={"q": ""})).json()["groups"] == []
        assert (await client.get("/api/search", params={"q": "x" * 201})).status_code == 422


async def test_cross_site_browsers_cannot_reach_search_or_export(make_app, browser):
    app = make_app()
    seed_home(app.home.root)
    async with browser(app) as client:
        for path in ("/api/search?q=x", "/api/memory/export"):
            assert (await client.get(path, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
            assert (await client.get(path, headers={"Sec-Fetch-Site": "same-site"})).status_code == 403
            assert (await client.get(path, headers={"Sec-Fetch-Site": "none"})).status_code == 403
            assert (await client.get(path, headers={"Sec-Fetch-Site": "same-origin"})).status_code == 200
    events = [m.text for m in await app.store.get_recent_chat_window(OWNER, 10) if m.role == "event"]
    assert len(events) == 1  # only the same-origin download was logged


def test_an_access_session_must_send_same_origin_fetch_metadata():
    from starlette.requests import Request
    from dom.web.auth import fetch_site_ok

    def req(site):
        headers = [(b"sec-fetch-site", site.encode())] if site else []
        return Request({"type": "http", "headers": headers})

    assert fetch_site_ok(req("same-origin"), "access") and not fetch_site_ok(req(None), "access")
    assert fetch_site_ok(req(None), "local") and not fetch_site_ok(req("cross-site"), "local")


async def test_search_gives_the_owner_dm_text_whole(make_app, browser):
    app = make_app()
    long_text = f"{WORD} first line\n\nsecond   paragraph " + "word " * 80
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, text=long_text, visibility_scope=app.store.visibility_for(OWNER),
        created_at="2026-11-18T10:00:00+00:00"))
    async with browser(app) as client:
        data = (await client.get("/api/search", params={"q": WORD})).json()
    hit = next(g for g in data["groups"] if g["kind"] == "chat")["hits"][0]
    assert hit["full"] and hit["text"] == long_text


# ---- the owner's private drafts (artifacts) by title: the dashboard only ------------------------

async def draft(app, title, body="plain body", *, thread=None, kind="markdown", language=None):
    owner = app.store.owner_id
    return await artifacts.create(app.store, owner, thread, 1, title, kind, language, body, f"create-{owner}-{title}")


async def drafts_found(client, query, **params):
    response = await client.get("/api/search", params={"q": query, **params}, headers=SAME_SITE)
    assert response.status_code == 200, response.text
    return next((group["hits"] for group in response.json()["groups"] if group["kind"] == "artifact"), [])


async def test_the_dashboard_finds_a_private_draft_by_title_and_links_to_its_current_version(make_app, browser):
    app = make_app()
    made = await draft(app, "Weekend Itinerary", "firstbodyword")
    await artifacts.revise(app.store, OWNER, made["id"], 1, "secondbodyword", "revise-1", "owner")
    script = await draft(app, "Itinerary script", "print()", thread=75, kind="code", language="python")
    async with browser(app) as client:
        [hit] = await drafts_found(client, "itinerary WEEKEND")
        # No version in the link: it opens whichever version is current when the owner follows it.
        assert hit["href"] == f"/app/work/artifacts?id={made['id']}"
        assert hit["title"] == "Weekend Itinerary" and hit["text"] == "Markdown document" and hit["full"]
        assert hit["score"] is None and hit["match"] == ""
        assert (await client.get(f"/api/artifacts/{made['id']}", headers=SAME_SITE)).json()["version"] == 2
        both = await drafts_found(client, "itinerary")  # every thread's drafts, as in the Library, last saved first
        assert [(h["title"], h["text"]) for h in both] == [
            ("Itinerary script", "Code draft · python"), ("Weekend Itinerary", "Markdown document")]
        assert script["id"] in both[0]["href"]
        # Every word has to be in the title. Bodies, old or current, the kind and the language are not searched.
        for query in ("itinerary beach", "firstbodyword", "secondbodyword", "python", "markdown", made["id"], "  "):
            assert await drafts_found(client, query) == [], query


@pytest.mark.parametrize("mode", ["keyword", "meaning", "entity"])
async def test_drafts_match_by_words_in_every_mode_and_stay_out_of_the_index(make_app, browser, mode):
    app = make_app()
    await draft(app, f"Plan {WORD}")
    await app.knowledge.refresh()
    assert await app.knowledge.search(WORD, requester_chat_id=OWNER, owner=True, mode="keyword", limit=8) == []
    async with browser(app) as client:
        [hit] = await drafts_found(client, WORD, mode=mode)
    assert hit["title"] == f"Plan {WORD}" and hit["score"] is None


async def test_draft_search_follows_a_changed_title_and_forgets_a_deleted_draft(make_app, browser):
    app = make_app()
    made = await draft(app, "Harbour walk")
    async with browser(app) as client:
        [hit] = await drafts_found(client, "harbour")
        # No screen or tool renames a draft yet. The search reads the title as stored, so a rename needs nothing more.
        await app.store.pac_tx(
            lambda conn: conn.execute("UPDATE artifacts SET title = 'Garden walk' WHERE id = ?", (made["id"],)))
        assert await drafts_found(client, "harbour") == []
        assert [h["href"] for h in await drafts_found(client, "garden")] == [hit["href"]]
        gone = await client.post(f"/api/artifacts/{made['id']}/delete", json={"base_version": 1}, headers=JSON)
        assert gone.status_code == 200, gone.text
        assert await drafts_found(client, "garden") == []
        assert (await client.get(f"/api/artifacts/{made['id']}", headers=SAME_SITE)).status_code == 404  # the old link


async def test_draft_search_shows_only_the_current_owners_drafts(make_app, browser):
    app = make_app()
    await draft(app, "Shared word mine")
    app.store.owner_id = FRIEND  # Dom changed hands: the drafts of whoever owned him before stay in the database
    try:
        await draft(app, "Shared word theirs")
        async with browser(app) as client:
            assert [hit["title"] for hit in await drafts_found(client, "shared word")] == ["Shared word theirs"]
            assert await drafts_found(client, "mine") == []
        assert await global_search.search_artifacts(app.store, OWNER, "shared word") == []  # a stale owner id
    finally:
        app.store.owner_id = OWNER
    async with browser(app) as client:
        assert [hit["title"] for hit in await drafts_found(client, "shared word")] == ["Shared word mine"]
        assert await drafts_found(client, "theirs") == []
    for other in (FRIEND, GROUP, 0, None):
        assert await global_search.search_artifacts(app.store, other, "shared word") == []


async def test_a_refused_search_never_reads_the_drafts(make_app, browser, monkeypatch):
    app = make_app()
    await draft(app, "Quiet plan")
    reads = []
    listing = artifacts.listing

    async def spy(store, owner_id):
        reads.append(owner_id)
        return await listing(store, owner_id)

    monkeypatch.setattr(artifacts, "listing", spy)
    async with browser(app) as client:
        url = "/api/search?q=quiet"
        for headers in ({"Authorization": ""}, {"Authorization": "wrong"},
                        *({"Sec-Fetch-Site": site} for site in ("cross-site", "same-site", "none"))):
            refused = await client.get(url, headers=headers)
            assert refused.status_code == 403 and "Quiet plan" not in refused.text, headers
        assert (await client.post(url, json={}, headers=JSON)).status_code == 403
        assert (await client.get("/api/search", params={"q": "quiet " * 40}, headers=SAME_SITE)).status_code == 422
        assert await drafts_found(client, "   ") == [] and reads == []  # a blank search reads nothing either
        assert len(await drafts_found(client, "quiet")) == 1 and reads == [OWNER]


async def test_draft_search_is_bounded_and_newest_first(make_app, browser):
    app = make_app()
    for number in range(global_search.PER_KIND + 3):
        await draft(app, f"Report {number}")
    async with browser(app) as client:
        found = [hit["title"] for hit in await drafts_found(client, "report")]
    assert found == [f"Report {number}" for number in range(global_search.PER_KIND + 2, 2, -1)]


@pytest.mark.parametrize(("scope", "chat_id", "sender"), [
    ("owner_dm", OWNER, OWNER), ("friend_dm", FRIEND, FRIEND), ("group", GROUP, FRIEND), ("group", GROUP, OWNER)])
async def test_doms_own_search_never_finds_a_draft(make_app, scope, chat_id, sender):
    """His `artifact` tool reaches a draft only from its own chat or thread, on a fresh request from the owner. His
    search has neither limit, so drafts stay out of it, in the owner's DM too."""
    app = make_app()
    await draft(app, f"Side {WORD}", thread=75)
    await draft(app, f"Main {WORD}")
    assert await SEARCH_TOOL.handler({"query": WORD}, owner_ctx(app, scope, chat_id, sender)) == "[]"


async def test_export_route_is_owner_only_logs_an_event_and_returns_the_zip(make_app, browser):
    app = make_app()
    seed_home(app.home.root)
    async with browser(app) as client:
        assert (await client.get("/api/memory/export", headers={"Authorization": ""})).status_code == 403
        assert (await client.get("/api/memory/export/dom-memory.zip", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        response = await client.get("/api/memory/export/dom-memory.zip")
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert "attachment" in response.headers["content-disposition"]
    assert ".env" not in names(response.content) and "private/USER.md" in names(response.content)
    events = [m.text for m in await app.store.get_recent_chat_window(OWNER, 10) if m.role == "event"]
    assert "Downloaded a memory export from the dashboard" in events


# ---- /export ----------------------------------------------------------------------------------

async def test_export_command_sends_the_owner_a_zip_and_only_the_owner(make_app, monkeypatch):
    from dom.telegram.handlers import handle_message
    app = make_app()
    seed_home(app.home.root)
    sent = []

    async def send_document(chat_id, document, **kw):
        sent.append((chat_id, document.filename, names(document.data)))
        return type("Sent", (), {"message_id": 1})()

    monkeypatch.setattr(app.bot, "send_document", send_document)
    await handle_message(app, tg(FRIEND, FRIEND, "/export"))
    await handle_message(app, tg(GROUP, OWNER, "/export"))
    assert sent == []
    await handle_message(app, tg(OWNER, OWNER, "/export"))
    (chat_id, filename, found), = sent
    assert chat_id == OWNER and filename.startswith("dom-memory-") and ".env" not in found and "private/USER.md" in found


async def test_a_meaning_search_without_a_meaning_index_says_it_searched_by_words(make_app, browser):
    """No embedding model (or no usable index): the search runs by words, and says so, never as "closest in meaning"
    with match labels it doesn't have."""
    from dom.knowledge import KnowledgeIndex

    app = make_app()
    seed_home(app.home.root)
    app.knowledge = KnowledgeIndex(app.store, app.home)  # no embedding router
    await app.knowledge.refresh()
    async with browser(app) as client:
        data = (await client.get("/api/search", params={"q": WORD, "mode": "meaning"})).json()
        by_words = (await client.get("/api/search", params={"q": WORD})).json()
    assert data["mode"] == "keyword" and data["meaning_off"] is True
    assert data["groups"] == by_words["groups"] and by_words["meaning_off"] is False
    assert all(hit["match"] == "" and hit["score"] is None for group in data["groups"] for hit in group["hits"])
