"""The Waiting and System JSON APIs: auth, same-origin, validation and writes through to the store and the registry."""

import json
from types import SimpleNamespace
from datetime import timedelta

import pytest

from dom.review import SERVER

from test_plugin_surfaces import SURFACES, fake_runner
from test_plugin_tools import draft, status
from test_web_api_memory_chats import JSON
from tghelpers import GROUP, OWNER, ref, rev

HASH = "a" * 64
WRITES = [
    ("/api/waiting/decide", {"id": 1, "decision": "approve"}),
    ("/api/waiting/approve-all", {"ids": [1]}),
    ("/api/waiting/chat", {"chat_id": 5, "decision": "approve"}),
    ("/api/waiting/import", {"id": 1, "decision": "all"}),
    ("/api/waiting/delete", {"id": 1, "expected": "x"}),
    ("/api/waiting/job/edit", {"id": 1, "title": "t", "instruction": "i", "queries": [], "days": 1, "at": "08:00"}),
    ("/api/waiting/job/preview", {"id": 1}),
    ("/api/waiting/reminder/to-job", {"id": 1}),
    ("/api/system/plugins/reviewed", {"name": "convert", "digest": HASH}),
    ("/api/system/plugins/decide", {"name": "convert", "digest": HASH, "decision": "approve"}),
    ("/api/system/plugins/review-again", {"name": "convert", "digest": HASH}),
    ("/api/system/plugins/delete", {"name": "convert", "expected": HASH}),
    ("/api/system/plugins/page-link", {"name": "convert", "share_id": "a" * 22}),
    ("/api/system/plugins/panel", {"name": "convert", "panel_id": "summary"}),
]
READS = ["/api/waiting", "/api/system/plugins", "/api/system/usage", "/api/system/turns", "/api/system/context"]


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_every_write_needs_auth_a_same_origin_json_request(make_app, browser, path, body):
    async with browser(make_app()) as client:
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403  # no Origin
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org"})).status_code == 403
        assert (await client.post(path, content="{}", headers={"Origin": JSON["Origin"], "Content-Type": "text/plain"})).status_code == 403


@pytest.mark.parametrize("path", READS)
async def test_reads_need_the_dashboard_auth(make_app, browser, path):
    async with browser(make_app()) as client:
        assert (await client.get(path, headers={"Authorization": ""})).status_code == 403
        assert (await client.get(path)).status_code == 200


# --- waiting for you ----------------------------------------------------------------------------------------------


async def test_waiting_lists_every_kind_with_only_what_the_old_page_showed(make_app, browser):
    app = make_app()
    app.home._write_regular("SOUL.md", "One old line")
    await app.store.note_pending_chat(str(-4009), "Book swap", "Riley")
    soul = await app.proposals.create("soul_edit", "A change", {"old": "One old line", "new": "<b>A new line</b>"}, "reflection")
    await app.store.create_proposal(
        "cross_chat", "Tell the crew", {"text": "Hi crew", "reason": "Owner asked", "leak_score": None}, "chat", app.dispatch.now().isoformat(),
    )
    await app.proposals.create("lan_address", "Printer moved", {"old": "192.0.2.5", "new": "192.0.2.9", "name": "printer"}, "chat", notify=False)
    await app.proposals.create("memory_fact", "Likes tea", {"file": "USER.md", "text": "Likes tea"}, "import:chatgpt", notify=False)
    async with browser(app) as client:
        data = (await client.get("/api/waiting")).json()
        assert data["count"] == 5 and [chat["id"] for chat in data["chats"]] == [-4009]
        assert data["chats"][0]["label"] == "Group approval" and data["chats"][0]["title"] == "Book swap"
        by_kind = {card["kind"] if card["type"] == "proposal" else "import": card for card in data["cards"]}
        assert by_kind["soul_edit"]["diff"] == ["-One old line", "+<b>A new line</b>"]  # data, never markup
        assert by_kind["cross_chat"]["leak_score"] is None and by_kind["cross_chat"]["text"] == "Hi crew"
        assert by_kind["lan_address"]["old"] == "192.0.2.5" and by_kind["lan_address"]["address_name"] == "printer"
        assert by_kind["import"]["facts"][0]["text"] == "Likes tea" and by_kind["import"]["service"] == "ChatGPT"
        assert "body" not in by_kind["soul_edit"] and "body_json" not in by_kind["soul_edit"]
        only = (await client.get("/api/waiting", params={"kind": "soul_edit"})).json()
        assert [card["id"] for card in only["cards"]] == [ref(app, "p", soul)] and only["chats"] == []


async def test_deciding_a_proposal_writes_through_and_keeps_the_filter(make_app, browser):
    app = make_app()
    app.home._write_regular("SOUL.md", "One old line")
    first = await app.proposals.create("soul_edit", "A change", {"old": "One old line", "new": "New line"}, "reflection")
    await app.proposals.create("lan_address", "Printer", {"old": "192.0.2.1", "new": "192.0.2.2"}, "chat", notify=False)
    async with browser(app) as client:
        for bad in ({"id": 0, "decision": "approve"}, {"id": 2**63, "decision": "approve"}, {"id": 1, "decision": "maybe"}, {"id": 1, "decision": "approve", "x": 1}):
            assert (await client.post("/api/waiting/decide", headers=JSON, json=bad)).status_code == 422
        done = (await client.post("/api/waiting/decide", headers=JSON, json={
            "id": ref(app, "p", first), "decision": "approve", "kind": "lan_address", "revision": rev(app, first),
        })).json()
        assert done["ok"] is True and done["message"] == "Approved" and done["kind"] == "lan_address"
        assert [card["kind"] for card in done["cards"]] == ["lan_address"]
        assert [row["id"] for row in await app.proposals.pending()] != [first]
        assert app.home.read_memory_file("SOUL.md") == "New line"
        again = (await client.post("/api/waiting/decide", headers=JSON, json={"id": ref(app, "p", first), "decision": "approve", "revision": "x"})).json()
        assert again["ok"] is False and again["message"] == "already handled"


async def test_a_stranger_chat_is_approved_or_ignored_like_the_old_page(make_app, browser):
    app = make_app()
    await app.store.note_pending_chat(str(-4009), "Book swap", "Riley")
    await app.store.note_pending_chat(str(-4010), "Hiking", "Sam")
    async with browser(app) as client:
        approved = (await client.post("/api/waiting/chat", headers=JSON, json={"chat_id": -4009, "decision": "approve"})).json()
        assert approved["ok"] is True and "Book swap" in approved["message"]
        assert [chat["id"] for chat in approved["chats"]] == [-4010]
        assert any(chat["chat_id"] == "-4009" for chat in await app.store.list_approved_chats())
        ignored = (await client.post("/api/waiting/chat", headers=JSON, json={"chat_id": -4010, "decision": "ignore"})).json()
        assert ignored["ok"] is True and ignored["chats"] == []
        gone = (await client.post("/api/waiting/chat", headers=JSON, json={"chat_id": -4010, "decision": "ignore"})).json()
        assert gone["ok"] is False and gone["message"] == "Already handled."
        assert (await client.post("/api/waiting/chat", headers=JSON, json={"chat_id": 1, "decision": "later"})).status_code == 422


async def test_an_import_is_approved_by_selection_or_rejected_whole(make_app, browser):
    app = make_app()
    for text in ("Likes tea", "Walks on Saturdays", "Reads on trains"):
        await app.proposals.create("memory_fact", text, {"file": "USER.md", "text": text}, "import:chatgpt", notify=False)
    async with browser(app) as client:
        card, = (await client.get("/api/waiting")).json()["cards"]
        first, second, third = (fact["id"] for fact in card["facts"])
        shown = {fact["id"]: fact["revision"] for fact in card["facts"]}
        part = (await client.post("/api/waiting/import", headers=JSON, json={
            "id": card["id"], "decision": "selected", "selected": [first], "revisions": shown,
        })).json()
        assert part["ok"] is True and part["message"] == "Approved 1." and len(part["cards"][0]["facts"]) == 2
        rejected = (await client.post("/api/waiting/import", headers=JSON, json={"id": part["cards"][0]["id"], "decision": "reject", "revisions": shown})).json()
        assert rejected["ok"] is True and rejected["message"] == "Rejected 2." and rejected["cards"] == []
        gone = (await client.post("/api/waiting/import", headers=JSON, json={"id": card["id"], "decision": "all"})).json()
        assert gone["ok"] is False and gone["message"] == "Already handled."
        assert (await client.post("/api/waiting/import", headers=JSON, json={"id": 1, "decision": "some"})).status_code == 422
        assert second != third and not await app.proposals.pending()


async def test_a_settled_proposal_is_deleted_only_with_its_stamp(make_app, browser):
    app = make_app()
    app.home._write_regular("SOUL.md", "One old line")
    proposal = await app.proposals.create("soul_edit", "A change", {"old": "One old line", "new": "New"}, "reflection")
    await app.proposals.decide(proposal, False, revision=SERVER)
    async with browser(app) as client:
        settled, = (await client.get("/api/waiting")).json()["settled"]
        assert settled["status"] == "rejected" and settled["label"].startswith("Soul edit")
        wrong = await client.post("/api/waiting/delete", headers=JSON, json={"id": ref(app, "p", proposal), "expected": "not the stamp"})
        assert wrong.status_code == 409
        missing = await client.post("/api/waiting/delete", headers=JSON, json={"id": "p" + "f" * 15, "expected": settled["created_at"]})
        assert missing.status_code == 404
        done = (await client.post("/api/waiting/delete", headers=JSON, json={"id": ref(app, "p", proposal), "expected": settled["created_at"]})).json()
        assert done["ok"] is True and done["settled"] == []



async def test_a_link_brings_an_older_settled_proposal_beyond_the_latest(make_app, browser):
    app = make_app()
    old = await app.proposals.create("memory_fact", "Old fact", {"file": "NOTES.md", "text": "old"}, "reflection")
    await app.proposals.decide(old, False, revision=SERVER)
    for number in range(51):
        later = await app.proposals.create("memory_fact", f"Fact {number}", {"file": "NOTES.md", "text": str(number)}, "reflection")
        await app.proposals.decide(later, False, revision=SERVER)
    pending = await app.proposals.create("memory_fact", "Still open", {"file": "NOTES.md", "text": "open"}, "reflection")
    async with browser(app) as client:
        latest = (await client.get("/api/waiting")).json()["settled"]
        assert len(latest) == 50 and ref(app, "p", old) not in {row["id"] for row in latest}
        linked = (await client.get(f"/api/waiting?id={ref(app, 'p', old)}")).json()["settled"]
        assert len(linked) == 51 and linked[-1]["id"] == ref(app, "p", old)
        assert {row["id"] for row in (await client.get(f"/api/waiting?id={ref(app, 'p', pending)}")).json()["settled"]} == {row["id"] for row in latest}
        assert len((await client.get("/api/waiting?id=999999")).json()["settled"]) == 50
        for bad in ("0", "-1", str(2**63), "x"):
            assert (await client.get(f"/api/waiting?id={bad}")).status_code == 422

# --- plugins ------------------------------------------------------------------------------------------------------


async def test_the_plugin_list_and_review_show_the_files_hashes_notices_and_test_run(make_app, browser, monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_: {"output": "sample passed", "self_test": True})
    network = SURFACES.replace('version = "1"', 'version = "1"\nnetwork = true')
    await draft(app, manifest=network, source="print('<script>alert(1)</script>')\n")
    row = await status(app)
    async with browser(app) as client:
        listing = (await client.get("/api/system/plugins")).json()
        plugin, = listing["plugins"]
        assert (plugin["name"], plugin["status"], plugin["hash"], plugin["network"], plugin["available"]) == ("convert", "pending", row["hash"], True, True)
        assert plugin["test_run"]["failed"] is False and "sample passed" in plugin["test_run"]["detail"]
        assert "internet" in listing["notices"]["network"] and listing["panels"] == []  # pending panels are not shown
        review = (await client.get(f"/api/system/plugins/convert/{row['hash']}")).json()
        assert review["hash"] == row["hash"] and review["reviewed"] is False and review["network"] is True
        assert [d["path"] for d in review["documents"]] == ["main.py", "plugin.toml"]
        assert review["documents"][0]["text"] == "print('<script>alert(1)</script>')\n"  # text for the page to print
        assert [tool["name"] for tool in review["tools"]] and review["commands"][0]["name"] == "weather"
        assert review["panels"] == [{"id": "summary", "title": "Weekly summary"}]
        assert (await client.get(f"/api/system/plugins/convert/{'b' * 64}")).status_code == 404  # a different digest
        assert (await client.get(f"/api/system/plugins/convert/{row['hash']}x")).status_code == 404
        assert (await client.get(f"/api/system/plugins/Bad!/{row['hash']}")).status_code == 404


async def test_a_plugin_is_approved_only_after_the_read_button_and_its_digest_still_matches(make_app, browser, monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_: {"output": "ok", "self_test": True})
    await draft(app, manifest=SURFACES)
    row = await status(app)
    body = {"name": "convert", "digest": row["hash"]}
    async with browser(app) as client:
        assert (await client.get(f"/api/system/plugins/convert/{row['hash']}")).json()["reviewed"] is False
        early = await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "approve"})
        assert early.status_code == 409 and "review" in early.json()["detail"]
        assert (await app.store.list_plugins())[0]["status"] == "pending"
        stale = await client.post("/api/system/plugins/reviewed", headers=JSON, json={**body, "digest": "c" * 64})
        assert stale.status_code == 404
        read = (await client.post("/api/system/plugins/reviewed", headers=JSON, json=body)).json()
        assert read["ok"] is True and read["review"]["reviewed"] is True
        wrong = await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "digest": "c" * 64, "decision": "approve"})
        assert wrong.status_code == 409 and "changed" in wrong.json()["detail"]
        approved = (await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "approve"})).json()
        assert approved["ok"] is True and approved["message"] == "Approved" and approved["plugins"][0]["status"] == "approved"
        assert approved["panels"] == [{"plugin": "convert", "id": "summary", "title": "Weekly summary"}]
        for bad in ({**body, "decision": "retire"}, {**body, "decision": "approve", "extra": 1}, {"name": "convert"}):
            assert (await client.post("/api/system/plugins/decide", headers=JSON, json=bad)).status_code == 422
        retired = (await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "disable"})).json()
        assert retired["message"] == "Disabled" and retired["plugins"][0]["status"] == "disabled" and retired["panels"] == []


async def test_a_rejected_or_retired_plugin_says_so_and_goes_back_to_review_only_as_unreviewed(make_app, browser, monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_: {"output": "ok", "self_test": True})
    await draft(app, manifest=SURFACES)
    row = await status(app)
    body = {"name": "convert", "digest": row["hash"]}
    again = lambda: client.post("/api/system/plugins/review-again", headers=JSON, json=body)  # noqa: E731
    async with browser(app) as client:
        assert (await client.get("/api/system/plugins")).json()["plugins"][0]["ended"] is None
        assert (await again()).status_code == 409  # pending: it is already waiting
        rejected = (await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "reject"})).json()
        assert rejected["plugins"][0]["status"] == "disabled" and rejected["plugins"][0]["ended"] == "rejected"
        assert (await client.post("/api/system/plugins/review-again", headers=JSON, json={**body, "digest": "c" * 64})).status_code == 409

        back = await again()
        assert back.status_code == 200 and back.json()["ok"] is True and back.json()["plugins"][0]["status"] == "pending"
        waiting = [proposal for proposal in await app.proposals.pending() if proposal["kind"] == "plugin"]
        assert [json.loads(proposal["body_json"])["hash"] for proposal in waiting] == [row["hash"]]
        # Back in review means unread: approving needs "I've read this code" again, then this exact hash.
        early = await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "approve"})
        assert early.status_code == 409 and "review" in early.json()["detail"]
        assert await app.plugins.approved() == []
        await client.post("/api/system/plugins/reviewed", headers=JSON, json=body)
        assert (await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "approve"})).json()["message"] == "Approved"

        retired = (await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "disable"})).json()
        assert retired["plugins"][0]["ended"] == "retired"
        assert (await again()).json()["plugins"][0]["status"] == "pending"
        assert (await client.get(f"/api/system/plugins/convert/{row['hash']}")).json()["reviewed"] is False
        assert (await client.post("/api/system/plugins/review-again", headers=JSON, json={"name": "Bad!", "digest": row["hash"]})).status_code == 404


async def test_a_plugin_is_deleted_only_with_its_hash(make_app, browser, monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_: {"output": "ok", "self_test": True})
    await draft(app, manifest=SURFACES)
    row = await status(app)
    async with browser(app) as client:
        assert (await client.post("/api/system/plugins/delete", headers=JSON, json={"name": "nothere", "expected": row["hash"]})).status_code == 404
        assert (await client.post("/api/system/plugins/delete", headers=JSON, json={"name": "Bad!", "expected": row["hash"]})).status_code == 404
        stale = await client.post("/api/system/plugins/delete", headers=JSON, json={"name": "convert", "expected": "c" * 64})
        assert stale.status_code == 409
        assert await app.store.list_plugins()
        done = (await client.post("/api/system/plugins/delete", headers=JSON, json={"name": "convert", "expected": row["hash"]})).json()
        assert done["ok"] is True and done["message"] == "Deleted" and done["plugins"] == []
        assert not await app.store.list_plugins()


async def test_a_panel_runs_only_when_approved_and_comes_back_as_data(make_app, browser, monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_: {"output": "ok", "self_test": True})
    await draft(app, manifest=SURFACES)
    row = await status(app)
    body = {"name": "convert", "digest": row["hash"]}
    panel = {"title": "Week <b>1</b>", "paragraphs": ["All <i>quiet</i>"], "items": [["Rain", "2 mm"]], "table": {"columns": ["Day"], "rows": [["Mon"]]}}
    calls = fake_runner(app, monkeypatch, panel)
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: True)
    async with browser(app) as client:
        assert (await client.post("/api/system/plugins/panel", headers=JSON, json={"name": "convert", "panel_id": "summary"})).status_code == 404
        assert calls == []
        await client.post("/api/system/plugins/reviewed", headers=JSON, json=body)
        await client.post("/api/system/plugins/decide", headers=JSON, json={**body, "decision": "approve"})
        shown = (await client.post("/api/system/plugins/panel", headers=JSON, json={"name": "convert", "panel_id": "summary"})).json()
        assert shown["error"] is None and shown["title"] == "Week <b>1</b>" and shown["paragraphs"] == ["All <i>quiet</i>"]
        assert shown["pairs"] == [["Rain", "2 mm"]] and shown["columns"] == ["Day"] and shown["rows"] == [["Mon"]]
        assert calls == [{"panel": "summary"}]
        assert (await client.post("/api/system/plugins/panel", headers=JSON, json={"name": "convert", "panel_id": "nope"})).status_code == 404
        fake_runner(app, monkeypatch, {"html": "<b>x</b>"})  # anything off-schema is refused, not cleaned
        refused = (await client.post("/api/system/plugins/panel", headers=JSON, json={"name": "convert", "panel_id": "summary"})).json()
        assert refused["error"] and refused["paragraphs"] == [] and refused["title"] == "Weekly summary"


# --- usage and turns ----------------------------------------------------------------------------------------------


async def test_usage_reports_spend_by_kind_and_model(make_app, browser):
    app = make_app()
    now = app.dispatch.now()
    await app.store.record_usage(now.isoformat(), "chat", "example-model", "example.org", GROUP, 2, 3, 0.8, 1)
    await app.store.record_usage((now - timedelta(days=2)).isoformat(), "search", "search-model", "example.org", GROUP, 2, 3, 0.1, 0)
    async with browser(app) as client:
        data = (await client.get("/api/system/usage")).json()
        assert data["spent"] == pytest.approx(0.8) and data["cap"] == app.config.daily_spend_cap_usd and data["fallbacks"] == 1
        assert data["today_kinds"] == [{"name": "chat", "calls": 1, "spend": pytest.approx(0.8), "estimated": False}]
        assert data["estimated"] is False and data["bars"][-1]["estimated"] is False
        assert {row["name"] for row in data["month_models"]} == {"example-model", "search-model"}
        assert len(data["bars"]) == 30 and data["bars"][-1]["fallbacks"] == 1 and data["bars"][-1]["parts"][0]["kind"] == "chat"
        assert data["kinds"]["chat"] == "Replies"
        # A bar segment carries what a tap on it shows: that kind's calls, spend and tokens, by model.
        part = data["bars"][-1]["parts"][0]
        assert (part["calls"], part["spend"], part["input_tokens"], part["output_tokens"]) == (1, pytest.approx(0.8), 2, 3)
        assert part["models"] == [{"model": "example-model", "calls": 1, "spend": pytest.approx(0.8), "estimated": False, "input_tokens": 2, "output_tokens": 3}]
        # A call priced by guess is flagged on the figures it is part of, and only those.
        await app.store.record_usage(now.isoformat(), "memory", "unpriced-model", "api.anthropic.com", GROUP, 2, 3, 0.3, 0, True)
        data = (await client.get("/api/system/usage")).json()
        assert data["estimated"] is True and data["bars"][-1]["estimated"] is True and data["bars"][-2]["estimated"] is False
        assert {row["name"]: row["estimated"] for row in data["today_kinds"]} == {"chat": False, "memory": True}
        assert {row["name"]: row["estimated"] for row in data["today_models"]} == {"example-model": False, "unpriced-model": True}


async def test_the_turn_log_filters_by_chat_and_keeps_to_what_the_old_page_showed(make_app, browser):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    now = app.dispatch.now()
    await app.store.record_turn(
        now, GROUP, "group", 1, ["web_search", "model@1200", "typing@4200"], "example-model", True, 5000, "Replied in 1 bubble",
    )
    await app.store.record_turn(now, OWNER, "owner_dm", 0, [], "", False, 0, "Stayed quiet")
    async with browser(app) as client:
        everything = (await client.get("/api/system/turns")).json()
        assert [turn["outcome"] for turn in everything["turns"]] == ["Replied in 1 bubble", "Stayed quiet"] or {turn["outcome"] for turn in everything["turns"]} == {"Replied in 1 bubble", "Stayed quiet"}
        assert {choice["id"] for choice in everything["choices"]} >= {str(GROUP), str(OWNER)}
        shown = (await client.get("/api/system/turns", params={"chat": str(GROUP)})).json()
        turn, = shown["turns"]
        assert turn["title"] == "Book Club" and turn["fallback"] is True and turn["steps"] == ["web_search"]
        assert {"label": "Model", "ms": 1200} in turn["timing"] and {"label": "Typing", "ms": 4200} in turn["timing"]
        assert [segment["stage"] for segment in turn["segments"]] == ["model", "typing"] and shown["chat"] == str(GROUP)
        assert "trace" not in turn and "model_calls" in turn


# --- context -------------------------------------------------------------------------------------------------------


async def test_the_context_page_shows_each_scopes_sheet_and_each_chats_real_window(make_app, browser):
    from test_usage import deliver, online
    from tghelpers import tg

    app = make_app(contents=tuple('{"no_response": false, "react": null, "bubbles": [{"text": "ok"}]}' for _ in range(3)))
    await online(app)
    for n in (1, 2, 3):
        # dated by the app's clock, as Dom's replies are, so the window runs from the first message to the last
        await deliver(app, tg(text=f"message {n}", msg_id=n).model_copy(update={"date": app.dispatch.now()}))
        app.dispatch.now.advance(minutes=11)  # past the yield after his last line
        await online(app)
    async with browser(app) as client:
        data = (await client.get("/api/system/context")).json()
    assert [sheet["scope"] for sheet in data["capabilities"]] == ["owner_dm", "friend_dm", "group"]
    assert all(sheet["text"].startswith("<capabilities>") for sheet in data["capabilities"])
    assert "propose_memory_edit" not in data["capabilities"][2]["text"] and "tell_owner" in data["capabilities"][2]["text"]
    assert data["budget"] == {"budget_tokens": 32000, "keep_tokens": 20000, "max_messages": 500}
    chat = next(item for item in data["chats"] if item["chat_id"] == str(GROUP))
    assert chat["title"] == "The Group" and chat["scope"] == "group"
    [window] = chat["windows"]  # a chat with no forum topics has the one window
    assert window["thread_id"] is None and window["label"] is None
    assert window["messages"] >= 3 and window["first_at"] <= window["last_at"] and window["tokens"] > window["fixed_tokens"] > 0
    assert window["percent"] == round(100 * window["tokens"] / 32000, 1)
    assert [part["name"] for part in chat["prefix"]["parts"]][-1] == "Capabilities"
    assert chat["prefix"]["chars"] == sum(part["chars"] for part in chat["prefix"]["parts"]) + 2 * (len(chat["prefix"]["parts"]) - 1)
    assert chat["notes"]["captured_at"] is not None and f"memory/chats/{GROUP}.md" in [item["name"] for item in chat["notes"]["files"]]
    cache = chat["cache"]
    assert cache["turns"] == 3 and cache["system_moves"] == 0 and cache["tools_moves"] == 0  # the prefix held byte for byte
    assert chat["prefix"]["matches_last_turn"] is True


async def test_the_context_page_builds_each_scopes_prefix_once_off_the_event_loop(make_app, browser, monkeypatch):
    import threading

    from dom import context_view
    from dom.prompt import prefix_blocks

    app = make_app()
    for chat in (-1001, -1002, -1003):
        await app.store.set_chat_auth_status(chat, "approved", title=f"Group {chat}")
    for chat in (501, 502):
        await app.store.set_chat_auth_status(chat, "approved", title=f"Friend {chat}")
    loop_thread, built = threading.current_thread(), []

    def counted(*args, **kwargs):
        built.append(threading.current_thread() is not loop_thread)
        return prefix_blocks(*args, **kwargs)

    monkeypatch.setattr(context_view, "prefix_blocks", counted)
    async with browser(app) as client:
        data = (await client.get("/api/system/context")).json()
    assert len(data["chats"]) >= 5
    scopes = {chat["scope"] for chat in data["chats"]}
    assert {"group", "friend_dm"} <= scopes
    assert built == [True] * len(scopes)  # one build per scope (the groups share one), each in a worker thread
    groups = [chat for chat in data["chats"] if chat["scope"] == "group"]
    assert len({chat["prefix"]["hash"] for chat in groups}) == 1


async def test_a_settings_change_shows_as_one_prefix_move_in_the_cache_series(make_app, browser):
    from test_usage import deliver, online
    from tghelpers import tg

    app = make_app(contents=tuple('{"no_response": false, "react": null, "bubbles": [{"text": "ok"}]}' for _ in range(3)))
    await online(app)
    for n in (1, 2, 3):
        if n == 3:
            app.media_describer = SimpleNamespace(client=object(), stt=None)  # a media model was switched on
        await deliver(app, tg(text=f"message {n}", msg_id=n))
        app.dispatch.now.advance(minutes=11)  # past the yield after his last line
        await online(app)
    async with browser(app) as client:
        chat = next(item for item in (await client.get("/api/system/context")).json()["chats"] if item["chat_id"] == str(GROUP))
    assert chat["cache"]["system_moves"] == 1
    assert [point["system_moved"] for point in chat["cache"]["series"]] == [False, False, True]


async def test_the_context_read_never_moves_a_window(make_app, browser):
    from test_usage import online

    app = make_app()
    app.config = app.config.model_copy(update={"window_budget_tokens": 2000, "window_keep_tokens": 1000})
    await online(app)
    from dom.models import StoredMessage

    for n in range(1, 30):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=n, sender_user_id=1, role="user", visibility_scope=app.store.visibility_for(GROUP),
            text="x" * 400, created_at=f"2026-01-01T10:00:{n:02d}+00:00",
        ))
    async with browser(app) as client:
        first = (await client.get("/api/system/context")).json()
        second = (await client.get("/api/system/context")).json()
    [window] = next(item for item in first["chats"] if item["chat_id"] == str(GROUP))["windows"]
    assert window["percent"] > 100 and window["trims"] == 0 and window["messages"] == 29  # over budget, and left as it was
    assert first["chats"] == second["chats"]
    assert window["trim_blocked"] and window["next_tokens"] == window["tokens"]
    await app.store.advance_memory_cursor(GROUP, 29)
    from dom import window as chat_window

    raw, _, projected = await chat_window.preview(app.store, GROUP, app.config)
    assert projected.tokens < raw.tokens and not projected.blocked
    assert (await chat_window.peek(app.store, GROUP, app.config))[0].tokens == raw.tokens
    assert (await chat_window.load(app.store, GROUP, app.config)).tokens == projected.tokens


async def test_a_forum_chat_shows_each_topics_own_window_labelled_with_its_topic(make_app, browser):
    from dom import window as chat_window
    from dom.models import StoredMessage
    from test_usage import online

    app = make_app()
    await online(app)

    async def say(msg_id, thread_id, text="x" * 300):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=msg_id, sender_user_id=1, role="user", visibility_scope=app.store.visibility_for(GROUP),
            text=text, thread_id=thread_id, created_at=f"2026-01-01T10:00:{msg_id:02d}+00:00",
        ))

    for msg_id, thread_id in ((1, None), (2, 7), (3, 7), (4, 7), (5, 9)):
        await say(msg_id, thread_id)
    rows = await app.store.get_window_from(GROUP, None, 10, thread_id=9, filter_thread=True)
    await chat_window.measure(app.store, GROUP, rows, 9000, thread_id=9)  # topic 9 was measured at 9000 tokens in a real turn
    async with browser(app) as client:
        chat = next(item for item in (await client.get("/api/system/context")).json()["chats"] if item["chat_id"] == str(GROUP))
    by_topic = {window["thread_id"]: window for window in chat["windows"]}
    assert set(by_topic) == {None, 7, 9}
    assert [by_topic[topic]["messages"] for topic in (None, 7, 9)] == [1, 3, 1]  # each window holds only its own topic's messages
    assert by_topic[7]["label"] == "Topic 7" and by_topic[9]["label"] == "Topic 9" and by_topic[None]["label"] == "General"
    assert by_topic[9]["fixed_tokens"] > by_topic[7]["fixed_tokens"] == chat_window.DEFAULT_FIXED  # topic 9's own measurement


async def test_the_context_query_reads_a_chats_turns_through_its_index(make_app):
    from datetime import datetime, timedelta, timezone

    from tghelpers import FRIEND

    app = make_app()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for n in range(6):
        await app.store.record_turn(start + timedelta(minutes=n), GROUP if n % 2 else FRIEND, "group", 1, [], "m", False, 1, "Replied")
    statements = []
    app.store._conn.set_trace_callback(statements.append)
    rows = await app.store.chat_turns(str(GROUP), limit=2)
    app.store._conn.set_trace_callback(None)
    assert [row["chat_id"] for row in rows] == [str(GROUP)] * 2 and rows[0]["at"] > rows[1]["at"]  # newest first, only this chat
    [query] = [text for text in statements if "FROM turns" in text]
    plan = " ".join(row[3] for row in app.store._conn.execute("EXPLAIN QUERY PLAN " + query))
    assert "idx_turns_chat_at" in plan and "SCAN" not in plan


def test_a_turn_where_both_the_system_message_and_the_tools_moved_counts_once():
    from dom.context_view import cache_series

    def row(at, system, tools):
        call = {"kind": "chat", "system_hash": system, "tools_hash": tools, "input_tokens": 10, "cached_tokens": 5}
        return {"at": at, "model_calls": json.dumps([call])}

    rows = [row("2026-01-01T10:03", "b", "y"), row("2026-01-01T10:02", "b", "x"), row("2026-01-01T10:01", "a", "x")]  # newest first
    cache = cache_series(rows)
    assert (cache["system_moves"], cache["tools_moves"]) == (1, 1) and cache["turns"] == 3
    assert cache["moved_turns"] == 2  # turn two moved the system message, turn three the tools; none moved both
    both = cache_series([row("2026-01-01T10:02", "b", "y"), row("2026-01-01T10:01", "a", "x")])
    assert (both["system_moves"], both["tools_moves"], both["moved_turns"]) == (1, 1, 1)  # one turn, both hashes: counted once


def test_a_plugin_reviews_project_link_opens_the_files_page():
    """The review's "projects/…" link: the Files page's own address (/app/work/files), never a path the app doesn't
    route, which shows Chat."""
    from dom.web.api_system import _build

    assert _build({"project": "owner/plugin-dice"})["files_path"] == "/app/work/files?area=projects&path=owner/plugin-dice"
