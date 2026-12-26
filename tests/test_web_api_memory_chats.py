"""The Memory and Chats JSON APIs: auth, same-origin, validation and writes through to the store and the home."""

import asyncio
import base64
import hashlib
import io
import json
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest
from PIL import Image

from dom import traits
from dom.home import MAX_SOUL, limit_for
from dom.memory_import import MAX_DOCUMENT_BYTES
from dom.models import StoredMessage
from dom.stickers import (
    MAX_STICKERS, PREVIEW_CACHE_BYTES, PREVIEW_DIR, PREVIEW_SIDE, PREVIEW_SOURCE_BYTES,
    THUMBNAIL_CACHE_BYTES, THUMBNAIL_DIR, Stickers,
)

from test_stickers import SET, sticker_bot
from test_traits import put
from test_web_auth import ORIGIN
from tghelpers import FRIEND, GROUP, OWNER, ref, rev

JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}


def version(content):
    return hashlib.sha256(content.encode()).hexdigest()


def group(data):
    return next(chat for chat in data["chats"] if chat["id"] == GROUP)


def encoded(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


WRITES = [
    ("/api/memory/save", {"file": "SOUL.md", "version": "", "content": "x"}),
    ("/api/memory/soul", {"messages": [{"role": "owner", "text": "Be kinder"}]}),
    ("/api/memory/import", {"service": "claude", "filename": "a.md", "data": ""}),
    ("/api/memory/import-preview", {"filename": "a.md", "data": ""}),
    ("/api/memory/import-review", {"id": 1, "decision": "all"}),
    ("/api/memory/proposal", {"id": 1, "decision": "approve"}),
    ("/api/memory/index/confirm", {}),
    ("/api/memory/index/cancel", {}),
    ("/api/memory/organize-retry", {}),
    ("/api/memory/doctor-run", {}),
    ("/api/memory/organize-disputed", {"id": "abc", "decision": "there"}),
    (f"/api/chats/action", {"chat_id": GROUP, "action": "sleep"}),
    ("/api/chats/preset", {"chat_id": "all", "preset": ""}),
    ("/api/chats/traits", {"chat_id": GROUP, "traits": {"humor": 0.7}}),
    ("/api/chats/traits/reset", {"chat_id": GROUP}),
    ("/api/stickers", {"action": "add", "name": SET}),
    ("/api/stickers/refresh", {}),
    ("/api/presets/classic-moods", {}),
]


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_every_write_needs_auth_a_same_origin_json_request(make_app, browser, path, body):
    app = make_app()
    async with browser(app) as client:
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403  # no Origin
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org"})).status_code == 403
        assert (await client.post(path, content=json.dumps(body), headers={"Origin": ORIGIN})).status_code in (403, 415)
        assert (await client.post(path, content="{}", headers={"Origin": ORIGIN, "Content-Type": "text/plain"})).status_code == 403


@pytest.mark.parametrize("path", [
    "/api/memory", "/api/memory/badges", "/api/memory/file?file=SOUL.md", "/api/memory/index/estimate",
    "/api/memory/index/progress", "/api/memory/doctor", "/api/chats",
])
async def test_reads_need_the_dashboard_auth(make_app, browser, path):
    async with browser(make_app()) as client:
        assert (await client.get(path, headers={"Authorization": ""})).status_code == 403
        assert (await client.get(path)).status_code == 200


async def test_memory_lists_files_and_keeps_private_ones_in_their_own_section(make_app, browser):
    app = make_app()
    private = app.home.scoped(allow_private=True)
    private._write_regular("private/USER.md", "Owner only")
    app.home._write_regular(f"memory/chats/{FRIEND}.md", "Friend note")
    app.home._write_regular("memory/projects/dom.md", "- Release project {any} {entities project:dom}")
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Reader")
    (app.home.root / "memory" / "chats" / "alias.md").symlink_to(app.home.root / "private" / "USER.md")
    async with browser(app) as client:
        index = (await client.get("/api/memory")).json()
        sections = {section["heading"]: [(f["path"], f["label"]) for f in section["files"]] for section in index["sections"]}
        assert ("memory/MEMORY.md", "MEMORY.md") in sections["Shared memory"]
        assert ("memory/projects/dom.md", "Project · dom") in sections["Places, projects and goals"]
        assert any("Reader" in label for _, label in sections["Chats"])
        assert ("private/USER.md", "USER.md") in sections["Only in your DM"]
        assert all(not path.startswith("private/") for heading, files in sections.items() if heading != "Only in your DM" for path, _ in files)
        assert "Owner only" not in json.dumps(index)
        assert [service["id"] for service in index["services"]] == ["chatgpt", "claude", "muse", "other"]

        file = (await client.get("/api/memory/file", params={"file": "private/USER.md"})).json()
        assert file["content"] == "Owner only" and file["version"] == version("Owner only") and not file["readonly"]
        assert (await client.get("/api/memory/file", params={"file": "memory/HABITS.md"})).json()["readonly"] is True
        for bad in ("memory/chats/alias.md", "memory/../private/USER.md", "config.toml"):
            assert (await client.get("/api/memory/file", params={"file": bad})).status_code == 404
            response = await client.post("/api/memory/save", headers=JSON, json={"file": bad, "version": "", "content": "x"})
            assert response.status_code == 404
        assert private.read("private/USER.md") == "Owner only"


async def test_file_api_names_the_entities_a_line_links_and_keeps_the_raw_text(make_app, browser):
    app = make_app()
    text = (
        f"- Met up with a friend (as of 2026-11) {{any}} {{entities person:{FRIEND}|place:old-town|project:dom}}\n"
        "- No links on this line {any}\n- Bad link {entities person:abc}"
    )
    app.home._write_regular("memory/MEMORY.md", text)
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Reader")
    async with browser(app) as client:
        opened = (await client.get("/api/memory/file", params={"file": "memory/MEMORY.md"})).json()
        assert opened["content"] == text  # the editor still gets every group as typed
        assert opened["entities"] == {
            f"person:{FRIEND}": f"Person {FRIEND}", "place:old-town": "old town", "project:dom": "dom",
        }
        saved = (await client.post(
            "/api/memory/save", headers=JSON,
            json={"file": "memory/MEMORY.md", "version": opened["version"], "content": "- Plain {any}"},
        )).json()
        assert saved["entities"] == {}


async def test_save_checks_limits_versions_and_habits(make_app, browser):
    app = make_app()
    memory = "memory/MEMORY.md"
    async with browser(app) as client:
        save = lambda **body: client.post("/api/memory/save", headers=JSON, json=body)  # noqa: E731
        over = await save(file="SOUL.md", version=version(""), content="x" * (MAX_SOUL + 1))
        assert over.status_code == 422 and "over limit" in over.json()["detail"] and app.home.read("SOUL.md") == ""
        too_long = await save(file=memory, version=version(""), content="x" * (limit_for(memory) + 1))
        assert too_long.status_code == 422 and app.home.read(memory) == ""
        ok = await save(file=memory, version=version(""), content="- Likes tea\r\n")
        assert ok.status_code == 200 and ok.json()["message"] == "Saved MEMORY.md."
        saved = app.home.read(memory)  # a line the owner typed is pinned as their core memory
        assert saved == f"- Likes tea {{core owner {app.dispatch.now().date().isoformat()}}}\n" and ok.json()["version"] == version(saved)
        stale = await save(file=memory, version=version(""), content="late edit")
        assert stale.status_code == 409 and "changed since" in stale.json()["detail"]
        assert (await save(file="memory/HABITS.md", version="", content="x")).status_code == 403
        assert (await client.post("/api/memory/save", headers=JSON, json={"file": memory})).status_code == 422
        assert (await client.post("/api/memory/save", headers=JSON, json={"file": memory, "version": "", "content": "", "x": 1})).status_code == 422
        events = await app.store.get_recent_chat_window(OWNER)
        assert [e.text for e in events if e.role == "event"] == ["Saved memory/MEMORY.md in the dashboard"]
        private = await save(file="private/USER.md", version=version(""), content="Owner note")
        assert private.status_code == 200 and app.home.scoped(allow_private=True).read("private/USER.md") == "Owner note"


def said(*texts):
    """A soul conversation: the owner and Dom take turns, the owner first and last."""
    return {"messages": [{"role": "owner" if at % 2 == 0 else "dom", "text": text} for at, text in enumerate(texts)]}


def answer(reply, edit=None):
    return json.dumps({"reply": reply, "edit": edit})


async def test_soul_chat_files_an_edit_as_a_proposal_and_never_writes_soul(make_app, browser):
    app = make_app(contents=[answer("Sure, softer it is.", {"old": "An old line", "new": "A new line"})])
    app.home._write_regular("SOUL.md", "An old line")
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "Owner only")
    async with browser(app) as client:
        response = await client.post("/api/memory/soul", headers=JSON, json=said("Be gentler", "How so?", "Rewrite this line"))
        assert response.status_code == 200
        data = response.json()
        assert data["reply"] == "Sure, softer it is."
        assert data["proposal"]["diff"] == ["-An old line", "+A new line"]
        assert data["edits"][0]["id"] == data["proposal"]["id"]  # the Waiting cards come back with the reply
        sent = app.script.requests[0]["messages"]
        assert sent[0]["role"] == "system" and "An old line" in sent[0]["content"]
        assert [(m["role"], m["content"]) for m in sent[1:]] == [
            ("user", "Be gentler"), ("assistant", "How so?"), ("user", "Rewrite this line"),
        ]
        assert "Owner only" not in json.dumps(app.script.requests)
        assert app.home.read("SOUL.md") == "An old line"
        assert [row["kind"] for row in await app.proposals.pending()] == ["soul_edit"]
        events = await app.store.get_recent_chat_window(OWNER)
        assert [e.text for e in events if e.role == "event"] == [f"Dom proposed a soul edit (#{data['proposal']['id']}) from the dashboard"]


@pytest.mark.parametrize("edit", [None, {"old": "Not in the file", "new": "x"}, {"old": "An old line", "new": "x" * 5000}, "junk"])
async def test_soul_chat_replies_without_a_proposal(make_app, browser, edit):
    app = make_app(contents=[answer("Tell me more.", edit)])
    app.home._write_regular("SOUL.md", "An old line")
    async with browser(app) as client:
        response = await client.post("/api/memory/soul", headers=JSON, json=said("Thoughts on your soul?"))
        assert response.status_code == 200 and response.json()["proposal"] is None
        reply = response.json()["reply"]
        if isinstance(edit, dict):  # a concrete edit that can't apply is dropped, and Dom says so
            assert reply.startswith("Tell me more.") and "exact place in SOUL.md" in reply
        else:
            assert reply == "Tell me more."
    assert await app.proposals.pending() == [] and app.home.read("SOUL.md") == "An old line"


@pytest.mark.parametrize("body,sentence", [
    (said(), "Write a message"),
    (said("Hi", "Hello"), "Write a message"),  # must end with the owner
    (said("  "), "1 to 2,000"),
    (said("x" * 2001), "1 to 2,000"),
    (said(*["Hi"] * 21), "20 messages"),
    (said(*["x" * 2000] * 9), "16,000 characters"),
])
async def test_soul_chat_caps_the_conversation_with_a_sentence(make_app, browser, body, sentence):
    app = make_app()
    app.home._write_regular("SOUL.md", "An old line")
    async with browser(app) as client:
        response = await client.post("/api/memory/soul", headers=JSON, json=body)
        assert response.status_code == 422 and sentence in response.json()["detail"]
        for bad in ({"messages": [{"role": "friend", "text": "Hi"}]}, {"message": "Hi"}, {"messages": "Hi"}):
            assert (await client.post("/api/memory/soul", headers=JSON, json=bad)).status_code == 422
    assert app.script.requests == []


@pytest.mark.parametrize("content", ["not json", json.dumps({"reply": ""}), json.dumps(["Hi"])])
async def test_soul_chat_turns_a_bad_answer_into_a_sentence(make_app, browser, content):
    app = make_app(contents=[content])
    app.home._write_regular("SOUL.md", "An old line")
    async with browser(app) as client:
        response = await client.post("/api/memory/soul", headers=JSON, json=said("Hi"))
        assert response.status_code == 422 and response.json()["detail"].startswith("Dom didn")
    assert await app.proposals.pending() == []


async def test_soul_chat_model_failure_is_an_owner_sentence(make_app, browser):
    app = make_app()
    app.home._write_regular("SOUL.md", "An old line")

    async def broken(*args, **kwargs):
        raise RuntimeError("upstream 403")

    app.client.complete = broken
    async with browser(app) as client:
        response = await client.post("/api/memory/soul", headers=JSON, json=said("Hi"))
        assert response.status_code == 422 and response.json()["detail"] == "Couldn't get a reply from Dom. Try again."
    assert app.home.read("SOUL.md") == "An old line"


async def test_deciding_a_soul_edit_goes_through_the_proposals_store(make_app, browser):
    app = make_app()
    app.home._write_regular("SOUL.md", "An old line")
    edit = await app.proposals.create("soul_edit", "Tea", {"old": "An old line", "new": "Tea"}, "reflection", notify=False)
    async with browser(app) as client:
        assert (await client.post("/api/memory/proposal", headers=JSON, json={"id": 999, "decision": "approve"})).status_code == 404
        response = await client.post("/api/memory/proposal", headers=JSON, json={"id": ref(app, "p", edit), "decision": "approve", "revision": rev(app, edit)})
        assert response.status_code == 200 and response.json()["message"] == "Approved" and response.json()["edits"] == []
        assert app.home.read("SOUL.md") == "Tea"
        assert (await client.post("/api/memory/proposal", headers=JSON, json={"id": ref(app, "p", edit), "decision": "reject"})).status_code == 404


async def test_the_memory_decision_route_never_decides_other_kinds(make_app, browser):
    app = make_app()
    skill = {"name": "report", "description": "Summarise a web table", "body": "Open the page and summarise the table."}
    other = await app.proposals.create("skill", "Skill: report", skill, "chat", draft=False, notify=False)
    async with browser(app) as client:
        for decision in ("approve", "reject"):
            response = await client.post("/api/memory/proposal", headers=JSON, json={"id": ref(app, "p", other), "decision": decision})
            assert response.status_code == 404
    assert [row["id"] for row in await app.proposals.pending()] == [other]


async def test_import_uses_the_shared_pipeline_and_limits_then_review_decides_in_batches(make_app, browser):
    app = make_app()
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "- Prefers tea\n")
    async with browser(app) as client:
        send = lambda service, name, raw: client.post(  # noqa: E731
            "/api/memory/import", headers=JSON, json={"service": service, "filename": name, "data": encoded(raw)},
        )
        response = await send("claude", "export.md", b"\xef\xbb\xbf- Prefers tea\n- [home] Owns a kettle\n- Likes book clubs\n")
        assert response.status_code == 200
        body = response.json()
        assert body["message"].startswith("Imported 2 facts from claude. Skipped 1 duplicate.") and body["count"] == 2
        assert [fact["text"] for fact in body["imports"][0]["facts"]] == ["Owns a kettle", "Likes book clubs"]
        assert body["imports"][0]["service"] == "Claude"
        assert (await client.get("/api/memory/badges")).json() == {"review": 1, "inbox": 0}
        events = await app.store.get_recent_chat_window(OWNER)
        assert any(e.role == "event" and "Imported 2 facts from claude" in e.text for e in events)
        for service, name, raw, expected in (
            ("siri", "export.md", b"- Fact\n", "ChatGPT, Claude, Muse or another assistant"),
            ("muse", "export.json", b"- Fact\n", ".txt or .md"),
            ("muse", "export.txt", b"\xff\xfe- Fact\n", "UTF-8"),
            ("muse", "export.txt", b"x" * (MAX_DOCUMENT_BYTES + 1), "1 MB"),
        ):
            bad = await send(service, name, raw)
            assert bad.status_code == 422 and expected in bad.json()["detail"]
        assert (await client.post("/api/memory/import", headers=JSON, json={"service": "claude", "filename": "a.md", "data": "%%"})).status_code == 422
        too_big = await client.post(
            "/api/memory/import", headers=JSON, json={"service": "muse", "filename": "a.txt", "data": encoded(b"x" * (MAX_DOCUMENT_BYTES * 2))},
        )
        assert too_big.status_code == 413 or too_big.status_code == 422
        pending = await app.proposals.pending()
        assert len(pending) == 2

        first = body["imports"][0]
        chosen = first["facts"][0]["id"]
        shown = {fact["id"]: fact["revision"] for item in body["imports"] for fact in item["facts"]}
        part = await client.post("/api/memory/import-review", headers=JSON, json={
            "id": first["id"], "decision": "selected", "selected": [chosen], "revisions": shown,
        })
        assert part.json()["message"] == "Approved 1. Dom will organize them into your notes during his downtime." and part.json()["settled"] is False
        assert [fact["text"] for fact in part.json()["imports"][0]["facts"]] == ["Likes book clubs"]
        assert [item["text"] for item in await app.memory_import.staged()] == ["Owns a kettle"]
        rest = await client.post("/api/memory/import-review", headers=JSON, json={"id": part.json()["imports"][0]["id"], "decision": "reject", "revisions": shown})
        assert rest.json()["message"] == "Rejected 1." and rest.json()["settled"] is True and rest.json()["imports"] == []
        # "Other" covers any assistant that ran the export prompt, which the page serves for copying.
        other = await send("other", "notes.txt", b"- Walks on Sundays\n")
        assert other.status_code == 200 and other.json()["message"].startswith("Imported 1 fact from another assistant.")
        assert other.json()["imports"][0]["service"] == "Other assistant"
        index = (await client.get("/api/memory")).json()
        assert {"id": "other", "label": "Other assistant"} in index["services"]
        assert index["export_prompt"].startswith("Export everything you remember about me.")
        again = await client.post("/api/memory/import-review", headers=JSON, json={"id": first["id"], "decision": "all"})
        assert again.json()["message"] == "Already handled."
        assert (await client.post("/api/memory/import-review", headers=JSON, json={"id": 1, "decision": "bogus"})).status_code == 422


async def test_import_preview_files_nothing_and_the_import_reports_what_it_filed_and_skipped(make_app, browser):
    app = make_app()
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "- Prefers tea\n")
    raw = b"Here is what I remember:\n- Prefers tea\n- Owns a kettle\n- " + b"x" * 301 + b"\n"
    async with browser(app) as client:
        index = (await client.get("/api/memory")).json()
        assert index["import_limits"] == {"max_facts": 300, "max_fact_length": 300, "max_bytes": MAX_DOCUMENT_BYTES}
        assert index["organizing"] == 0
        preview = await client.post("/api/memory/import-preview", headers=JSON, json={"filename": "pasted.txt", "data": encoded(raw)})
        assert preview.status_code == 200
        assert preview.json() == {
            "facts": [{"text": "Owns a kettle"}], "duplicates": 1, "rejected": 0, "too_long": 1, "ignored": 1, "over_limit": 0,
        }
        assert await app.proposals.pending() == []
        # The preview meets the same document checks as the import.
        bad = await client.post("/api/memory/import-preview", headers=JSON, json={"filename": "a.json", "data": encoded(b"- Fact\n")})
        assert bad.status_code == 422 and ".txt or .md" in bad.json()["detail"]
        assert (await client.post("/api/memory/import-preview", headers=JSON, json={"filename": "a.md", "data": "%%"})).status_code == 422
        done = (await client.post(
            "/api/memory/import", headers=JSON, json={"service": "other", "filename": "pasted.txt", "data": encoded(raw)},
        )).json()
        assert done["result"] == preview.json() and done["count"] == 1
        assert [fact["text"] for fact in done["imports"][0]["facts"]] == ["Owns a kettle"]
        # Rejected in the review, the same answer previews (and imports) that fact as rejected before, not new.
        rejected = await client.post("/api/memory/import-review", headers=JSON, json={
            "id": done["imports"][0]["id"], "decision": "reject", "revisions": {fact["id"]: fact["revision"] for fact in done["imports"][0]["facts"]},
        })
        assert rejected.json()["message"] == "Rejected 1."
        again = (await client.post("/api/memory/import-preview", headers=JSON, json={"filename": "pasted.txt", "data": encoded(raw)})).json()
        assert (again["facts"], again["rejected"], again["duplicates"]) == ([], 1, 1)
        # Approved, a fact waits for the downtime organizer, and the page says how many do.
        await app.memory_import.stage("Owns a kettle", "import:other")
        assert (await client.get("/api/memory")).json()["organizing"] == 1
        # One waiting for room in a full note is named; one that failed too often waits for Try again, which frees both.
        await app.memory_import.stage("Walks on Sundays", "import:other")
        items = await app.memory_import.staged()
        items[0].update(held="private/NOTES.md", held_version=version(""), replanned="yes")  # re-planned, still full
        items[1].update(attempts=3)
        await app.store.kv_set("import:staged", json.dumps(items))
        index = (await client.get("/api/memory")).json()
        assert (index["organizing"], index["organizing_full"], index["organizing_stuck"]) == (
            2, [{"file": "private/NOTES.md", "count": 1}], 1,
        )
        retried = (await client.post("/api/memory/organize-retry", headers=JSON, json={})).json()
        assert (retried["organizing"], retried["organizing_full"], retried["organizing_stuck"]) == (2, [], 0)
        assert await app.memory_import.ready() == await app.memory_import.staged()
        # One Dom said is already in a note, when the line he named doesn't hold it, is listed for the owner's answer.
        items = await app.memory_import.staged()
        items[1].update(disputed="- Walks the dog", disputed_file="private/NOTES.md")
        await app.store.kv_set("import:staged", json.dumps(items))
        index = (await client.get("/api/memory")).json()
        (disputed,) = index["organizing_disputed"]
        assert (index["organizing"], disputed["text"], disputed["file"], disputed["line"]) == (
            2, "Walks on Sundays", "private/NOTES.md", "Walks the dog",
        )
        added = (await client.post("/api/memory/organize-disputed", headers=JSON, json={"id": disputed["id"], "decision": "add"})).json()
        assert added["message"] == "Dom will add it at his next downtime." and added["organizing_disputed"] == []
        assert [item.get("add") for item in await app.memory_import.staged()] == [None, "owner"]
        missing = await client.post("/api/memory/organize-disputed", headers=JSON, json={"id": disputed["id"], "decision": "there"})
        assert missing.status_code == 404
        bad = await client.post("/api/memory/organize-disputed", headers=JSON, json={"id": disputed["id"], "decision": "drop"})
        assert bad.status_code == 422


async def test_chats_list_has_state_presets_and_no_message_text(make_app, browser):
    app = make_app()
    app.home._write_regular("SOUL.md", "---\ntraits:\n  humor: 0.5\n---\n")
    app.home.write_preset("classic", "---\ntitle: Classic\ndescription: Easy and warm.\ntraits:\n  humor: 0.8\n---\n")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.store.set_chat_auth_status(FRIEND, "pending_approval", title="Stranger")
    await app.store.set_chat_preset(GROUP, "classic")
    async with browser(app) as client:
        data = (await client.get("/api/chats")).json()
    assert data["pending"] == 1 and [chat["title"] for chat in data["chats"]] == ["Your DM", "Book Club"]
    chat = group(data)
    assert chat["id"] == GROUP and chat["scope"] == "group" and chat["own_preset"] == "classic"
    assert chat["preset"] == {"name": "classic", "title": "Classic"} and chat["task"] is None
    assert [slider["name"] for slider in chat["sliders"]] == list(traits.NAMES)
    assert next(s for s in chat["sliders"] if s["name"] == "humor") == {"name": "humor", "value": 0.8, "custom": False}
    assert data["presets"] == [{"name": "classic", "title": "Classic", "description": "Easy and warm."}]
    assert set(chat) == {"id", "title", "scope", "state", "until", "unread", "preset", "own_preset", "task", "sliders", "check_back"}


async def test_a_chats_recent_messages_are_full_only_in_the_owners_dm(make_app, browser):
    """Your DM in full. Another chat: every message as one line, Dom's own too: a reply of his can quote a friend's
    private words, so it is capped like theirs."""
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.store.set_chat_auth_status(FRIEND, "pending_approval", title="Stranger")
    long = "Line one of a long story.\nLine two " + "goes on " * 40
    said = "Sounds good. As River told me in private: " + "SECRET-QUOTE " * 20
    at = app.dispatch.now().isoformat()
    for chat_id, role, text, msg_id in (
        (OWNER, "user", long, 1), (OWNER, "assistant", "Noted.", 2), (OWNER, "event", "Ran /import", None),
        (GROUP, "user", long, 3), (GROUP, "assistant", said, 4), (FRIEND, "user", "Hello?", 5),
    ):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat_id), role=role, text=text, msg_id=msg_id, is_bot=role == "assistant", sender_name="River",
            created_at=at, visibility_scope=app.store.visibility_for(chat_id),
        ))
    async with browser(app) as client:
        mine = (await client.get(f"/api/chats/{OWNER}/messages")).json()
        assert mine["full"] is True
        assert [(m["who"], m["text"]) for m in mine["messages"]] == [("Dom", "Noted."), ("You", long)]  # newest first, no owner events
        assert mine["has_more"] is False and mine["next_before"] is None
        theirs = (await client.get(f"/api/chats/{GROUP}/messages")).json()
        assert theirs["full"] is False
        reply, first = theirs["messages"]
        # Another chat: one line per message, no longer than Home's preview, and never the full text over the API.
        assert first["who"] == "River" and "\n" not in first["text"] and len(first["text"]) <= 120 and first["text"].endswith("…")
        assert "goes on " * 20 not in json.dumps(theirs) and set(reply) == {"id", "who", "mine", "text", "at"}
        assert reply["who"] == "Dom" and reply["mine"] is True and len(reply["text"]) <= 120 and reply["text"].endswith("…")
        assert "SECRET-QUOTE " * 10 not in json.dumps(theirs)  # Dom's quote of private words stays capped
        assert (await client.get(f"/api/chats/{FRIEND}/messages")).status_code == 404  # not approved
        assert (await client.get("/api/chats/12345/messages")).status_code == 404
        assert (await client.get(f"/api/chats/{GROUP}/messages", headers={"Authorization": ""})).status_code == 403


async def test_owner_dm_messages_carry_the_turn_that_sent_them(make_app, browser):
    """Your DM's bubbles: each of Dom's messages names the turn that was running when it was saved, with its model,
    tokens over the turn's own calls (not the work recorded after it), its cost from the usage rows linked to it,
    time taken and lane. A background call, an overlapping turn's call or another chat's never adds to it. A message
    no turn covers, the owner's own messages and every other chat carry none."""
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    start = app.dispatch.now()
    visit = "attention:" + json.dumps({
        "chat_id": OWNER, "at": start.isoformat(), "duration_ms": 4000, "lane": "fast", "wait_ms": 0,
        "reason": "reply", "behind": None, "depth": 0, "capped": None,
    })
    calls = [
        {"kind": "triage", "model": "example/triage", "input_tokens": 300, "output_tokens": 5, "cached_tokens": None},
        {"kind": "chat", "model": "example/chat", "input_tokens": 2000, "output_tokens": 80, "cached_tokens": 1500},
    ]
    turn = await app.store.record_turn(start, OWNER, "owner_dm", 2, [visit], "example/chat", False, 4000, "Replied",
                                       model_calls=calls, first_bubble_ms=2500, last_bubble_ms=3900)
    await app.store.extend_turn(turn, ["after_reply@900"], [{"kind": "triage", "input_tokens": 999, "output_tokens": 9}])
    # A turn in the main lane that overlaps it, and an old one long finished.
    other = await app.store.record_turn(start + timedelta(seconds=0.2), OWNER, "owner_dm", 1, [], "example/other", False, 100, "Stayed quiet")
    await app.store.record_turn(start - timedelta(hours=2), OWNER, "owner_dm", 0, ["garbled"], "old/model", False, 10, "Stayed quiet")
    at = lambda seconds: (start + timedelta(seconds=seconds)).astimezone(timezone.utc).isoformat()  # noqa: E731
    own = [
        await app.store.record_usage(at(1), "triage", "example/triage", "llm.example", OWNER, 300, 5, 0.0001, 0),
        await app.store.record_usage(at(3), "chat", "example/chat", "llm.example", OWNER, 2000, 80, 0.002, 0),
    ]
    await app.store.link_usage_to_turn(turn, own)
    overlapping = await app.store.record_usage(at(1), "chat", "example/other", "llm.example", OWNER, 10, 10, 0.3, 0)
    await app.store.link_usage_to_turn(other, [overlapping])
    await app.store.link_usage_to_turn(turn, [overlapping])  # already another turn's: it stays that turn's
    await app.store.record_usage(at(2), "memory", "example/chat", "llm.example", OWNER, 5000, 400, 0.7, 0)  # background
    await app.store.record_usage(at(3), "chat", "example/chat", "llm.example", GROUP, 2000, 80, 0.5, 0)  # another chat
    for chat_id, role, text, msg_id, seconds in (
        (OWNER, "user", "Board games Friday?", 1, 0), (OWNER, "assistant", "Yes!", 2, 3),
        (OWNER, "assistant", "A reminder, later.", 3, 3600), (GROUP, "assistant", "Sounds good.", 4, 3),
    ):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat_id), role=role, text=text, msg_id=msg_id, is_bot=role == "assistant", origin="dashboard" if msg_id == 1 else None,
            created_at=at(seconds), visibility_scope=app.store.visibility_for(chat_id),
        ))
    async with browser(app) as client:
        later, reply, mine = (await client.get(f"/api/chats/{OWNER}/messages")).json()["messages"]
        theirs = (await client.get(f"/api/chats/{GROUP}/messages")).json()["messages"]
    assert reply["turn"] == {
        "id": turn, "model": "example/chat", "fallback": False, "calls": 3,
        "input_tokens": 2300, "cached_tokens": 1500, "output_tokens": 85, "cost_usd": 0.0021, "cost_estimated": False,
        "duration_ms": 4000, "first_bubble_ms": 2500, "lane": "fast",
    }
    assert reply["iso"] == at(3) and reply["origin"] is None and reply["edited"] is False and reply["media"] is None
    assert later["turn"] is None  # no turn was running an hour on
    assert mine["turn"] is None and mine["origin"] == "dashboard"  # the owner's own message: no turn, its origin
    assert "turn" not in theirs[0] and "iso" not in theirs[0]  # another chat: one line, no turn details


async def test_owner_dm_messages_match_their_turn_however_many_turns_ran(make_app, browser):
    """Each message is matched on its own, so a busy stretch (more turns than any page-wide cap) can't drop the newest
    messages' turns; a turn from before usage was linked shows no cost rather than a guess."""
    app = make_app()
    start = app.dispatch.now() - timedelta(hours=1)
    store = app.store
    for index in range(700):  # 700 short turns, five seconds apart, in the hour before the messages
        store._conn.execute(
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome) "
            "VALUES (?, ?, 'owner_dm', 0, '[]', 'busy/model', 0, 1000, 'Stayed quiet')",
            ((start + timedelta(seconds=5 * index)).astimezone(timezone.utc).isoformat(), str(OWNER)),
        )
    last = start + timedelta(seconds=5 * 699)
    final = await store.record_turn(last + timedelta(seconds=2), OWNER, "owner_dm", 1, [], "last/model", False, 3000, "Replied")
    for msg_id, when, text in ((1, start + timedelta(seconds=0.5), "First."), (2, last + timedelta(seconds=4), "Last.")):
        await store.record_new_message(StoredMessage(
            chat_id=str(OWNER), role="assistant", text=text, msg_id=msg_id, is_bot=True,
            created_at=when.astimezone(timezone.utc).isoformat(), visibility_scope=store.visibility_for(OWNER),
        ))
    async with browser(app) as client:
        newest, oldest = (await client.get(f"/api/chats/{OWNER}/messages")).json()["messages"]
    assert newest["turn"]["id"] == final and newest["turn"]["model"] == "last/model"
    assert newest["turn"]["cost_usd"] is None  # no usage linked to it
    assert oldest["turn"]["model"] == "busy/model"


async def test_a_turns_own_usage_is_linked_to_it_and_background_work_is_not(make_app):
    """The usage rows a turn's own calls write are claimed by its row once saved; a background pass or work after the
    turn, under traces of their own, is not, even when it runs while the turn does."""
    from dom import turn_log
    from dom.usage import UsageRecorder

    app = make_app()
    recorder = UsageRecorder(app.store, app.dispatch.now)
    async with turn_log.capture(app.store, app.dispatch.now(), OWNER, "owner_dm"):
        turn_log.outcome("Replied")
        turn_log.current().steps.append("final")  # a turn with something to log, so its row is saved
        mine = await recorder.record("chat", "example/chat", "llm.example", {"cost": 0.01}, chat_id=OWNER)
        with turn_log.background("memory pass", OWNER, "owner_dm"):
            background = await recorder.record("memory", "example/chat", "llm.example", {"cost": 0.2}, chat_id=OWNER)
        with turn_log.follow_up("stay check", OWNER, "owner_dm"):
            after = await recorder.record("triage", "example/jev", "llm.example", {"cost": 0.03}, chat_id=OWNER)
    outside = await recorder.record("chat", "example/chat", "llm.example", {"cost": 0.5}, chat_id=OWNER)
    linked = dict(app.store._conn.execute("SELECT id, turn_id FROM usage").fetchall())
    [turn] = [row["id"] for row in await app.store.recent_turns()]
    assert linked[mine] == turn
    assert linked[background] is None and linked[after] is None and linked[outside] is None


async def test_owner_dm_messages_survive_a_turn_row_they_cannot_read(make_app, browser):
    """A turn with unreadable model calls or steps still matches, without tokens or a lane; a store failure while
    matching leaves the bubbles without turns rather than failing the page."""
    app = make_app()
    start = app.dispatch.now()
    turn = await app.store.record_turn(start, OWNER, "owner_dm", 1, [], "example/chat", True, 5000, "Replied")
    app.store._conn.execute("UPDATE turns SET model_calls = 'not json', trace = '{' WHERE id = ?", (turn,))
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), role="assistant", text="Hi.", msg_id=9, is_bot=True,
        created_at=start.astimezone(timezone.utc).isoformat(), visibility_scope=app.store.visibility_for(OWNER),
    ))
    async with browser(app) as client:
        (message,) = (await client.get(f"/api/chats/{OWNER}/messages")).json()["messages"]
        assert message["turn"]["fallback"] is True and message["turn"]["input_tokens"] is None
        assert message["turn"]["lane"] is None and message["turn"]["cost_usd"] is None

        async def broken(*_args, **_kwargs):
            raise RuntimeError("database is locked")

        app.store.turns_for_messages = broken
        response = await client.get(f"/api/chats/{OWNER}/messages")
        assert response.status_code == 200 and response.json()["messages"][0]["turn"] is None


async def test_chat_actions_run_the_owner_functions(make_app, browser):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    async with browser(app) as client:
        act = lambda chat_id, action: client.post("/api/chats/action", headers=JSON, json={"chat_id": chat_id, "action": action})  # noqa: E731
        woke = await act(GROUP, "wake")
        assert woke.status_code == 200 and woke.json()["message"] == "Dom is up in Book Club"
        assert group(woke.json())["state"] == "online"
        slept = await act(GROUP, "sleep")
        assert slept.json()["message"] == "Dom is asleep in Book Club" and group(slept.json())["state"] == "asleep"
        assert (await act(-999999, "wake")).status_code == 404
        assert (await act(OWNER, "leave")).status_code == 409  # only groups can be left
        assert (await client.post("/api/chats/action", headers=JSON, json={"chat_id": GROUP, "action": "preset"})).status_code == 422
        left = await act(GROUP, "leave")
        assert left.status_code == 200 and left.json()["message"] == "Dom left Book Club" and all(chat["id"] != GROUP for chat in left.json()["chats"])
        assert app.bot.of("leave", GROUP)
    events = [e.text for e in await app.store.get_recent_chat_window(OWNER) if e.role == "event"]
    assert any("woke Dom in Book Club" in text for text in events) and any("tapped Leave" in text for text in events)


async def test_presets_everywhere_and_per_chat(make_app, browser):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    app.home.write_preset("classic", "---\ntitle: Classic\n---\n")
    async with browser(app) as client:
        put = lambda chat_id, preset: client.post("/api/chats/preset", headers=JSON, json={"chat_id": chat_id, "preset": preset})  # noqa: E731
        everywhere = await put("all", "classic")
        assert everywhere.status_code == 200 and "everywhere to Classic" in everywhere.json()["message"]
        assert everywhere.json()["everywhere"] == "classic" and await app.store.kv_get("preset:global") == "classic"
        assert (await put("all", "nope")).status_code == 422 and await app.store.kv_get("preset:global") == "classic"
        own = await put(GROUP, "classic")
        assert group(own.json())["own_preset"] == "classic"
        assert (await app.store.list_chats("approved"))[0]["preset"] == "classic"
        assert group((await put(GROUP, "")).json())["own_preset"] == ""
        assert (await put(GROUP, "nope")).status_code == 422
        assert (await put(FRIEND, "classic")).status_code == 422  # not an approved chat
        assert (await put("all", "")).json()["everywhere"] == ""


async def test_sliders_validate_save_and_reset(make_app, browser):
    app = make_app()
    app.home._write_regular("SOUL.md", "---\ntraits:\n  humor: 0.5\n  empathy: 0.5\n---\n")
    app.home.write_preset("calm", "---\ntitle: Calm\ntraits:\n  humor: 0.3\n---\n")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    await app.store.set_chat_auth_status(FRIEND, "pending_approval", title="Stranger")
    async with browser(app) as client:
        put = lambda chat_id, values: client.post("/api/chats/traits", headers=JSON, json={"chat_id": chat_id, "traits": values})  # noqa: E731
        response = await put(GROUP, {"humor": 1.8, "sarcasm": -1})
        assert response.status_code == 200 and response.json()["message"].startswith("Traits for Book Club:")
        sliders = {s["name"]: s for s in group(response.json())["sliders"]}
        assert sliders["humor"] == {"name": "humor", "value": 0.95, "custom": True} and sliders["sarcasm"]["value"] == 0.05
        assert sliders["empathy"]["custom"] is False
        await put(GROUP, {"emoji": 0.8})
        await client.post("/api/chats/preset", headers=JSON, json={"chat_id": GROUP, "preset": "calm"})
        sliders, _ = await traits.for_chat(app.home, app.store, GROUP)
        assert sliders["humor"] == 0.95 and sliders["emoji"] == 0.8 and sliders["sarcasm"] == 0.05
        before = await app.store.get_chat_personality(GROUP)
        for bad in ({"unknown": 0.5}, {"humor": 0.7, "empathy": "bad"}, {}):
            assert (await put(GROUP, bad)).status_code == 422
        for other in (FRIEND, -999999):
            assert (await put(other, {"humor": 0.7})).status_code == 422
        assert await app.store.get_chat_personality(GROUP) == before
        reset = await client.post("/api/chats/traits/reset", headers=JSON, json={"chat_id": GROUP})
        assert reset.status_code == 200 and "reset to default" in reset.json()["message"]
        assert await app.store.get_chat_personality(GROUP) == ("calm", "{}")
        assert (await client.post("/api/chats/traits/reset", headers=JSON, json={"chat_id": FRIEND})).status_code == 422
    events = [e.text for e in await app.store.get_recent_chat_window(OWNER) if e.role == "event"]
    assert any("Traits for Book Club" in text for text in events)


async def test_sticker_sets_add_remove_and_refresh(make_app, browser):
    app = make_app()
    sticker_bot(app, {SET: [("📚", "file-a")]})
    async with browser(app) as client:
        send = lambda action, name: client.post("/api/stickers", headers=JSON, json={"action": action, "name": name})  # noqa: E731
        added = await send("add", "https://t" + ".me/addstickers/" + SET)
        assert added.json()["stickers"] == [SET] and added.json()["changed"] is True
        assert (await send("add", SET)).json()["changed"] is False
        assert (await send("add", "not a set!")).json()["changed"] is False
        assert (await client.post("/api/stickers", headers=JSON, json={"action": "drop", "name": SET})).status_code == 422
        assert (await client.post("/api/stickers", headers=JSON, json={"action": "add", "name": ""})).status_code == 422
        refreshed = await client.post("/api/stickers/refresh", headers=JSON, json={})
        assert refreshed.status_code == 200 and "unavailable" in refreshed.json()["message"]
        removed = await send("remove", SET)
        assert removed.json()["stickers"] == [] and removed.json()["changed"] is True


async def test_sticker_previews_use_background_thumbnails_and_stay_owner_only(make_app, browser):
    app = make_app()
    other = "example_cover_by_examplebot"
    missing = "example_unavailable_by_examplebot"
    sources = {
        SET: SimpleNamespace(stickers=[
            SimpleNamespace(emoji=None, file_id="static"),
            SimpleNamespace(emoji="📚", file_id="animated", is_animated=True,
                            thumbnail=SimpleNamespace(file_id="animated-thumb", file_size=0)),
            SimpleNamespace(emoji="📚", file_id="video-no-thumb", is_video=True),
            SimpleNamespace(emoji="📚", file_id="video", is_video=True,
                            thumbnail=SimpleNamespace(file_id="video-thumb", file_size=0)),
            SimpleNamespace(emoji="📚", file_id="over-count"),
        ]),
        other: SimpleNamespace(stickers=[SimpleNamespace(emoji=None, file_id="unused")],
                               thumbnail=SimpleNamespace(file_id="cover", file_size=0)),
        missing: SimpleNamespace(stickers=[SimpleNamespace(emoji=None, file_id="broken")]),
    }
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()
    image = io.BytesIO()
    Image.new("RGBA", (256, 192), (30, 70, 150, 170)).save(image, "WEBP")

    async def get_sticker_set(name):
        return sources[name]

    async def download(file_id):
        calls.append(file_id)
        started.set()
        await release.wait()
        return io.BytesIO(b"unreadable" if file_id == "broken" else image.getvalue())

    app.bot.get_sticker_set = get_sticker_set
    app.bot.download = download
    app.home.write_sticker_sets(list(sources))
    await app.stickers.refresh()
    assert not calls
    listing = "/api/stickers/previews"
    path = f"{listing}/{SET}"
    async with browser(app) as client:
        assert (await client.get(listing, headers={"Authorization": ""})).status_code == 403
        assert (await client.get(listing)).json() == {"previews": {}, "pending": True}
        await started.wait()
        assert (await client.get(path)).status_code == 404
        assert calls == ["static"]
        release.set()
        await app.stickers._preview_task
        assert (await client.get(listing)).json() == {
            "previews": {SET: path, other: f"{listing}/{other}"}, "pending": False,
        }
        assert calls == ["static", "animated-thumb", "video-thumb", "cover", "broken"]
        assert (await client.get(path, headers={"Authorization": ""})).status_code == 403
        assert (await client.get(path, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        kept = await client.get(path)
        assert kept.headers["content-type"] == "image/webp"
        assert kept.headers["cache-control"] == "no-store"
        assert len(kept.content) <= PREVIEW_CACHE_BYTES
        with Image.open(io.BytesIO(kept.content)) as preview:
            assert preview.size == (3 * PREVIEW_SIDE, PREVIEW_SIDE)
        restarted = Stickers(app.home, app.bot, app.dispatch.now)
        assert restarted.dashboard_previews() == ([SET, other], False)
        assert restarted.preview(SET) == kept.content

        cache = app.home.root / PREVIEW_DIR
        assert len(list(cache.iterdir())) == 2
        await client.post("/api/stickers", headers=JSON, json={"action": "remove", "name": SET})
        assert (await client.get(path)).status_code == 404
        assert len(list(cache.iterdir())) == 1


async def test_sticker_set_detail_is_owner_only_and_caches_bounded_thumbnails(make_app, browser):
    app = make_app()
    app.home.write_sticker_sets([SET])
    app.home.write_sticker_descriptions({"fourth-key": "Cat reading a book", "missing-thumb": ""})
    rows = [
        SimpleNamespace(emoji=None, file_id="static"),
        SimpleNamespace(emoji="📚", file_id="missing-thumb", is_video=True),
        SimpleNamespace(emoji="📚", file_id="over-limit", file_size=PREVIEW_SOURCE_BYTES + 1),
        SimpleNamespace(emoji="📚", file_id="animated", file_unique_id="fourth-key", is_animated=True,
                        thumbnail=SimpleNamespace(file_id="animated-still")),
        SimpleNamespace(emoji="📚", file_id="oversize-download"),
        *[SimpleNamespace(emoji=None, file_id=f"unpreviewable-{index}", is_animated=True)
          for index in range(MAX_STICKERS)],
    ]
    calls, sets = [], []
    started, release = asyncio.Event(), asyncio.Event()
    image = io.BytesIO()
    Image.new("RGBA", (256, 192), (30, 70, 150, 170)).save(image, "WEBP")

    async def get_set(name):
        sets.append(name)
        return SimpleNamespace(stickers=rows)

    async def download(file_id):
        calls.append(file_id)
        started.set()
        await release.wait()
        return io.BytesIO(b"?" * (PREVIEW_SOURCE_BYTES + 1) if file_id == "oversize-download" else image.getvalue())

    # The description pass and thumbnail downloads can finish in either order.
    release_descriptions = asyncio.Event()

    async def describe_sticker(media, *, context):
        await release_descriptions.wait()

    app.media_describer = SimpleNamespace(describe_sticker=describe_sticker)
    app.bot.get_sticker_set, app.bot.download = get_set, download
    path = f"/api/stickers/sets/{SET}"
    thumbnail = f"{path}/thumbnail/3"
    async with browser(app) as client:
        assert (await client.get(path, headers={"Authorization": ""})).status_code == 403
        assert (await client.get(path, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await client.get("/api/stickers/sets/Unlisted")).status_code == 404
        assert sets == calls == []
        assert (await client.get(path)).json() == {"title": None, "name": None, "stickers": None, "pending": True}
        await asyncio.wait_for(started.wait(), 2)
        pending = (await client.get(path)).json()
        assert pending["pending"] and len(pending["stickers"]) == MAX_STICKERS
        assert pending["stickers"][:4] == [
            {"emoji": None, "description": None, "name": None, "thumbnail": None},
            {"emoji": "📚", "description": None, "name": None, "thumbnail": None},
            {"emoji": "📚", "description": None, "name": None, "thumbnail": None},
            {"emoji": "📚", "description": "Cat reading a book", "name": None, "thumbnail": None},
        ]
        assert (await client.get(thumbnail)).status_code == 404
        release.set()
        await app.stickers._thumbnail_tasks[SET]
        describing = (await client.get(path)).json()
        assert describing["pending"] and describing["stickers"][3]["thumbnail"] == thumbnail
        release_descriptions.set()
        await app.stickers._describe_task
        result = (await client.get(path)).json()
        assert not result["pending"]
        assert result["stickers"][3]["thumbnail"] == thumbnail
        for index in (-1, 1, 2, 4, MAX_STICKERS):
            assert (await client.get(f"{path}/thumbnail/{index}")).status_code == 404
        assert (await client.get(thumbnail, headers={"Authorization": ""})).status_code == 403
        assert (await client.get(thumbnail, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        kept = await client.get(thumbnail)
        assert kept.headers["content-type"] == "image/webp" and kept.headers["cache-control"] == "no-store"
        assert len(kept.content) <= THUMBNAIL_CACHE_BYTES
        with Image.open(io.BytesIO(kept.content)) as preview:
            assert preview.size == (PREVIEW_SIDE, PREVIEW_SIDE)
        assert calls == ["static", "animated-still", "oversize-download"]
        assert sets == [SET]

        restarted = Stickers(app.home, app.bot, app.dispatch.now)
        await restarted.refresh()
        assert restarted.thumbnail(SET, 3) == kept.content
        assert len(list((app.home.root / THUMBNAIL_DIR).iterdir())) == 2
        await client.post("/api/stickers", headers=JSON, json={"action": "remove", "name": SET})
        assert (await client.get(path)).status_code == 404
        assert (await client.get(thumbnail)).status_code == 404
        assert list((app.home.root / THUMBNAIL_DIR).iterdir()) == []


async def add_with_gated_download(make_app):
    """A set being added whose file download waits for `release`; `started` says it has begun."""
    app = make_app()
    sticker_bot(app, {SET: [("📚", "file-a")]})
    started, release = asyncio.Event(), asyncio.Event()
    image = io.BytesIO()
    Image.new("RGBA", (48, 48), "red").save(image, "WEBP")

    async def download(_):
        started.set()
        await release.wait()
        return io.BytesIO(image.getvalue())

    app.bot.download = download
    await app.stickers.change("add", SET)
    return app, started, release


async def test_in_flight_thumbnail_cannot_recreate_removed_set(make_app):
    app, started, release = await add_with_gated_download(make_app)
    assert app.stickers.dashboard_set(SET)["pending"]
    await asyncio.wait_for(started.wait(), 2)
    job = app.stickers._thumbnail_tasks[SET]
    await app.stickers.change("remove", SET)
    release.set()
    await job
    assert app.stickers.dashboard_set(SET) is None
    assert app.stickers.thumbnail(SET, 0) is None
    assert not (app.home.root / THUMBNAIL_DIR).exists()


async def test_sticker_preview_download_cannot_recreate_a_removed_set(make_app):
    app, started, release = await add_with_gated_download(make_app)
    assert app.stickers.dashboard_previews() == ([], True)
    await started.wait()
    await app.stickers.change("remove", SET)
    release.set()
    await app.stickers._preview_task
    assert app.stickers.dashboard_previews() == ([], False)
    assert not (app.home.root / PREVIEW_DIR).exists()


async def test_every_chats_and_memory_write_is_in_json_posts(make_app, browser):
    from dom.web import api_chats, api_memory

    declared = {route.path for module in (api_chats, api_memory) for route in module.router.routes if "POST" in route.methods}
    assert declared == api_chats.JSON_POSTS | api_memory.JSON_POSTS


async def test_soul_chat_retries_once_when_the_edit_quote_is_loose(make_app, browser):
    app = make_app(contents=[
        answer("Chicken rice is dead to me.", {"old": "An old  line", "new": "x"}),
        answer("Chicken rice is dead to me.", {"old": "An old line", "new": "An old line\nHates chicken rice."}),
    ])
    app.home._write_regular("SOUL.md", "An old line")
    async with browser(app) as client:
        response = await client.post("/api/memory/soul", headers=JSON, json=said("He hates chicken rice"))
        assert response.status_code == 200
        assert response.json()["reply"] == "Chicken rice is dead to me."
        assert response.json()["proposal"]["diff"] == [{"words": [["=", "An old line"], ["+", "\nHates chicken rice."]]}]
        retry = app.script.requests[1]["messages"]
        assert retry[-2]["role"] == "assistant" and "exactly once" in retry[-1]["content"]
    assert app.home.read("SOUL.md") == "An old line"


async def test_soul_chat_keeps_the_reply_when_soul_goes_unreadable_mid_chat(make_app, browser, monkeypatch):
    app = make_app(contents=[answer("Noted.", {"old": "An old line", "new": "A new line"})])
    app.home._write_regular("SOUL.md", "An old line")

    def unreadable(*_):
        raise OSError("gone")

    monkeypatch.setattr("dom.web.shared.soul_edit_problem", unreadable)
    async with browser(app) as client:
        response = await client.post("/api/memory/soul", headers=JSON, json=said("He likes jazz"))
        assert response.status_code == 200 and response.json()["proposal"] is None
        assert response.json()["reply"].startswith("Noted.") and "exact place in SOUL.md" in response.json()["reply"]
    assert len(app.script.requests) == 1 and await app.proposals.pending() == []


async def test_memory_labels_people_by_name_and_lists_the_archive_read_only(make_app, browser):
    app = make_app()
    app.store._conn.execute(
        "INSERT INTO people_identities (person_key, telegram_user_id, current_handle, known_handles_json, display_name, "
        "preferred_name, profile_path, updated_at) VALUES ('uid_7', 7, 'robin_x', '[]', 'Robin Example', 'Robin', 'memory/people/7.md', 'now')",
    )
    app.home._write_regular("memory/people/7.md", "- Likes tea {any}")
    app.home._write_regular("memory/people/8.md", "- Someone new")
    app.home._write_regular("memory/people/handle_sky.md", "- Sky")
    app.home._write_regular("memory/people/7.former.md", "- Liked coffee [former 2026-01-01: replaced]")
    app.home._write_regular("memory/journal/2026-09.md", "## 2026-09-03\nA day")
    private = app.home.scoped(allow_private=True)
    private._write_regular("private/journal/2026-08.md", "## 2026-08-01\nPrivate day")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")
    async with browser(app) as client:
        index = (await client.get("/api/memory")).json()
        sections = {section["heading"]: section for section in index["sections"]}
        people = [(f["path"], f["label"]) for f in sections["People"]["files"]]
        assert people == [("memory/people/handle_sky.md", "@sky"), ("memory/people/8.md", "Person 8"), ("memory/people/7.md", "Robin")]
        assert not sections["People"]["archive"] and sections["Archive"]["archive"]
        archive = [(f["path"], f["label"]) for f in sections["Archive"]["files"]]
        assert archive == [
            ("memory/journal/2026-09.md", "Journal, September 2026"),
            ("private/journal/2026-08.md", "Private journal, August 2026"),
            ("memory/people/7.former.md", "Robin (former)"),
        ]
        assert index["chat_names"][str(GROUP)] == "Weekend crew"
        for path in ("memory/journal/2026-09.md", "private/journal/2026-08.md", "memory/people/7.former.md"):
            opened = (await client.get("/api/memory/file", params={"file": path})).json()
            assert opened["readonly"] is True
            refused = await client.post("/api/memory/save", headers=JSON, json={"file": path, "version": opened["version"], "content": "x"})
            assert refused.status_code == 403 and "read-only" in refused.json()["detail"]
            assert "X-Dom-Session" not in refused.headers  # a refusal, not an expired sign-in
        assert app.home.read("memory/people/7.former.md").startswith("- Liked coffee")


async def test_unpinning_a_core_memory_on_the_page_keeps_the_line_unpinned(make_app, browser):
    """The Core memories view deletes a pin by saving the file without its {core} group: a tag-only edit, so the
    save's own pinning of hand edits leaves it alone."""
    app = make_app()
    rel = f"memory/people/{FRIEND}.md"
    app.home._write_regular(rel, "- Allergic to peanuts {core owner 2026-11-21}\n- Plans a trip {chat -1} {core dom 2026-11-20: often}\n")
    async with browser(app) as client:
        core = (await client.get("/api/memory/core")).json()
        assert [(item["text"], item["by"]) for item in core["items"]] == [("- Allergic to peanuts", "owner"), ("- Plans a trip", "dom")]
        current = (await client.get("/api/memory/file", params={"file": rel})).json()
        content = current["content"].replace(" {core owner 2026-11-21}", "")
        saved = await client.post("/api/memory/save", headers=JSON, json={"file": rel, "version": current["version"], "content": content})
        assert saved.status_code == 200
        assert app.home.read(rel).splitlines()[0] == "- Allergic to peanuts"
        assert [item["by"] for item in (await client.get("/api/memory/core")).json()["items"]] == ["dom"]


async def test_memory_names_chat_notes_by_title_and_unknown_groups_as_groups(make_app, browser):
    app = make_app()
    app.home._write_regular(f"memory/chats/{GROUP}.md", "- Plans a hike {any}")
    app.home._write_regular("memory/chats/-100999.md", "- A note from a group this bot never saw {any}")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend crew")
    async with browser(app) as client:
        index = (await client.get("/api/memory")).json()
        chats = {f["path"]: f["label"] for s in index["sections"] if s["heading"] == "Chats" for f in s["files"]}
        assert chats[f"memory/chats/{GROUP}.md"] == "Weekend crew"
        assert chats["memory/chats/-100999.md"] == "Group -100999"


async def test_add_the_moods_writes_the_one_line_and_refuses_a_second_time(make_app, browser):
    app = make_app()
    text = "---\ntitle: Classic\noutfits: [classic]\ntraits:\n---\nBe kind.\n"
    put(app.home, "presets/classic.md", text)
    async with browser(app) as client:
        done = await client.post("/api/presets/classic-moods", headers=JSON, json={})
        assert done.status_code == 200
        saved = (app.home.root / "presets" / "classic.md").read_text()
        assert saved.replace("moods: [calm, content, relaxed, thoughtful]\n", "") == text
        assert set(traits.load_preset(app.home, "classic").moods) == {"calm", "content", "relaxed", "thoughtful"}
        again = await client.post("/api/presets/classic-moods", headers=JSON, json={})
        assert again.status_code == 409 and "already" in again.json()["detail"]
        assert (app.home.root / "presets" / "classic.md").read_text() == saved
        assert (await client.post("/api/presets/classic-moods", headers=JSON, json={"preset": "dry"})).status_code == 422


async def test_add_the_moods_leaves_an_unreadable_classic_alone(make_app, browser):
    app = make_app()
    put(app.home, "presets/classic.md", "no front matter\n")
    async with browser(app) as client:
        refused = await client.post("/api/presets/classic-moods", headers=JSON, json={})
    assert refused.status_code == 409 and "can't be read" in refused.json()["detail"]
    assert (app.home.root / "presets" / "classic.md").read_text() == "no front matter\n"


async def test_memory_health_reads_the_doctor_and_run_now_starts_it(make_app, browser):
    app = make_app()
    async with browser(app) as client:
        health = (await client.get("/api/memory")).json()["doctor"]
        assert (health["enabled"], health["last_run"], health["fixes"], health["full"]) == (False, None, 0, [])
        refused = await client.post("/api/memory/doctor-run", headers=JSON, json={})
        assert refused.status_code == 409 and "Let Dom edit his own memory" in refused.json()["detail"]
        app.config = app.config.model_copy(update={"memory_self_edit": True})
        app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- - Walks the dog\n")
        started = (await client.post("/api/memory/doctor-run", headers=JSON, json={})).json()
        assert started["message"] == "Dom is checking his notes." and started["doctor"]["running"] is True
        assert (await client.post("/api/memory/doctor-run", headers=JSON, json={"x": 1})).status_code == 422
        for _ in range(100):
            if not app.memory_doctor.running:
                break
            await asyncio.sleep(0.02)
        health = (await client.get("/api/memory/doctor")).json()
        assert (health["running"], health["fixes"], health["fix_notes"], health["status"]) == (False, 1, 1, "no-jev")


async def test_the_owner_names_a_sticker_set_and_a_sticker_on_the_dashboard(make_app, browser):
    app = make_app()
    sticker_bot(app, {SET: [("🐶", "file-a"), ("🐶", "file-b")]})
    await app.stickers.change("add", SET)
    name = "/api/stickers/name"
    async with browser(app) as client:
        assert (await client.post(name, headers={**JSON, "Authorization": ""},
                                  json={"set": SET, "name": "Biscuit"})).status_code == 403
        answer = await client.post(name, headers=JSON, json={"set": SET, "name": "Biscuit, my dog"})
        assert answer.status_code == 200
        assert answer.json()["name"] == "Biscuit, my dog" and "Named sticker set" in answer.json()["message"]
        answer = (await client.post(name, headers=JSON, json={"set": SET, "index": 1, "name": "Biscuit yawning"})).json()
        assert answer["stickers"][1]["name"] == "Biscuit yawning"
        assert (await client.get(f"/api/stickers/sets/{SET}")).json()["stickers"][1]["name"] == "Biscuit yawning"
        for bad in ({"set": SET, "index": 2, "name": "x"}, {"set": "Unlisted", "name": "x"},
                    {"set": SET, "name": "x" * 81}, {"set": SET, "index": "1", "name": "x"}):
            assert (await client.post(name, headers=JSON, json=bad)).status_code in (400, 422)
        cleared = (await client.post(name, headers=JSON, json={"set": SET, "index": 1, "name": " "})).json()
        assert cleared["stickers"][1]["name"] is None
    assert "🐶" in app.stickers.turn_note()
    texts = [e.text for e in await app.store.get_recent_chat_window(OWNER) if e.role == "event"]
    assert any("Named sticker set" in text for text in texts)
