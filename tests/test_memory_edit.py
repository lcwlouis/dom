"""Tests for W8 memory self-edit proposals."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from dom.agent import run_turn
from dom.config import Config, load_config
from dom.home import LIMITS
from dom.llm import ChatClient
from dom.memory_edit import PROPOSE_MEMORY_EDIT_TOOL
from dom.memory_pass import MemoryPass
from dom.proposals import settled_outcome
from dom.models import StoredMessage
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database
from dom.telegram import handlers
from dom.tools import TurnCtx, enabled_tools
from dom.review import SERVER
from test_owner_events import events, press
from test_traits import put
from test_web_auth import POST_HEADERS
from tghelpers import ref, rev, revs
from tghelpers import FINAL, FRIEND, GROUP, OWNER, tg


def _enable_self_edit(app) -> None:
    app.config = app.config.model_copy(update={"memory_self_edit": True})


def _ctx(app, *, scope="owner_dm", chat_id=OWNER, sender_id=OWNER) -> TurnCtx:
    return TurnCtx(
        scope=scope,
        chat_id=chat_id,
        sender_id=sender_id,
        home=app.home.scoped(allow_private=scope == "owner_dm"),
        store=app.store,
        owner_id=app.owner_id,
        app=app,
    )


# ---- off by default & config ------------------------------------------------


def test_memory_self_edit_is_off_by_default(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[models.chat]\nbase_url = "https://example.test/v1"\nmodel = "m"\n'
    )
    cfg = load_config(tmp_path)
    assert cfg.memory_self_edit is False
    assert Config(home=tmp_path).memory_self_edit is False

    (tmp_path / "config.toml").write_text(
        'memory_self_edit = true\n[models.chat]\nbase_url = "https://example.test/v1"\nmodel = "m"\n'
    )
    assert load_config(tmp_path).memory_self_edit is True


async def test_off_by_default_tool_not_offered_and_handler_refuses(make_app):
    app = make_app()
    assert app.config.memory_self_edit is False
    for scope in ("owner_dm", "friend_dm", "group"):
        names = [tool.name for tool in await enabled_tools(app, scope)]
        assert PROPOSE_MEMORY_EDIT_TOOL.name not in names

    result = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/USER.md", "op": "add", "text": "Likes tea", "reason": "Add preference"},
        _ctx(app),
    )
    assert result.startswith("error:") and "turned off" in result
    assert await app.proposals.pending() == []
    assert app.home.scoped(allow_private=True).read("private/USER.md") == ""


# ---- owner-DM-only enforcement ----------------------------------------------


async def test_owner_dm_only_when_enabled(make_app):
    app = make_app()
    _enable_self_edit(app)

    assert PROPOSE_MEMORY_EDIT_TOOL.name in [t.name for t in await enabled_tools(app, "owner_dm")]
    assert PROPOSE_MEMORY_EDIT_TOOL.name not in [t.name for t in await enabled_tools(app, "friend_dm")]
    assert PROPOSE_MEMORY_EDIT_TOOL.name not in [t.name for t in await enabled_tools(app, "group")]

    bad_contexts = [
        _ctx(app, scope="friend_dm", chat_id=FRIEND, sender_id=FRIEND),
        _ctx(app, scope="group", chat_id=GROUP, sender_id=OWNER),
        _ctx(app, scope="group", chat_id=GROUP, sender_id=FRIEND),
        _ctx(app, scope="owner_dm", chat_id=OWNER, sender_id=FRIEND),
        _ctx(app, scope="owner_dm", chat_id=FRIEND, sender_id=OWNER),
    ]
    for ctx in bad_contexts:
        result = await PROPOSE_MEMORY_EDIT_TOOL.handler(
            {"file": "private/USER.md", "op": "add", "text": "Likes tea", "reason": "Add preference"},
            ctx,
        )
        assert result.startswith("error:") and "owner's DM" in result
    assert await app.proposals.pending() == []


# ---- approve, reject, card diff, owner events -------------------------------


async def test_approve_writes_note_shows_diff_card_and_records_owner_events(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Drinks coffee\n- Lives near the park")

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {
            "file": "USER.md",
            "op": "replace",
            "old": "Drinks coffee",
            "text": "Drinks matcha",
            "reason": "Switched from coffee to matcha",
        },
        _ctx(app),
    )
    payload = json.loads(raw)
    proposal_id = payload["id"]
    assert payload["status"] == "waiting for the owner's approval"

    # Nothing is written before the owner approves.
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Drinks coffee\n- Lives near the park"

    # Approval card sent silently to owner DM with the diff, one-line reason, and buttons.
    (sent,) = app.bot.of("send", OWNER)
    card_text = sent[2]
    assert sent[3]["disable_notification"] is True
    assert f"#{payload['id']}" not in card_text  # the buttons carry the ID; the card doesn't show it
    assert "private/USER.md: Switched from coffee to matcha" in card_text
    assert "Changing: coffee → matcha" in card_text.split("\n")
    assert card_text.split("\n")[-3:] == ["-- Drinks coffee", "+- Drinks matcha", " - Lives near the park"]
    assert "--- a/" not in card_text and "@@" not in card_text
    revision = rev(app, await app.store.resolve("p", proposal_id))
    assert [(b.text, b.callback_data) for b in sent[3]["reply_markup"].inline_keyboard[0]] == [
        ("Approve", f"prop:yes:{proposal_id}:{revision}"),
        ("Reject", f"prop:no:{proposal_id}:{revision}"),
    ]

    # Non-owner tap is ignored.
    await press(app, f"prop:yes:{proposal_id}:{revision}", FRIEND)
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Drinks coffee\n- Lives near the park"

    # Double-tap applies exactly once.
    await asyncio.gather(*(press(app, f"prop:yes:{proposal_id}:{revision}") for _ in range(2)))
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Drinks matcha\n- Lives near the park"
    assert {call[2] for call in app.bot.of("answer")} == {"Approved", "already handled"}
    assert await app.proposals.pending() == []

    # Creation and decision are recorded as owner events.
    event_texts = [e["text"] for e in await events(app)]
    assert any(f"Proposed #{proposal_id}" in t for t in event_texts)
    assert any(f"Approved proposal #{proposal_id}" in t for t in event_texts)


async def test_reject_discards_proposal_leaves_file_unchanged_and_records_event(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", "- Keep this intact")

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {
            "file": "NOTES.md",
            "op": "remove",
            "old": "Keep this intact",
            "reason": "Clean up old note",
        },
        _ctx(app),
    )
    proposal_id = await _key(app, raw)
    await press(app, f"prop:no:{ref(app, 'p', proposal_id)}:{rev(app, proposal_id)}")

    assert app.bot.of("answer")[-1][2] == "Rejected"
    assert app.home.scoped(allow_private=True).read("private/NOTES.md") == "- Keep this intact"
    assert await app.proposals.pending() == []
    assert any(f"Rejected proposal #{ref(app, 'p', proposal_id)}" in e["text"] for e in await events(app))


async def test_bulk_approve_does_not_silently_apply_memory_edits(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Old fact")

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/USER.md", "op": "replace", "old": "Old fact", "text": "New fact", "reason": "Update"},
        _ctx(app),
    )
    edit_id = await _key(app, raw)
    await app.proposals.create("memory_fact", "Prefers tea", {"file": "NOTES.md", "text": "Prefers tea"}, "example")

    await handlers.handle_message(app, tg(OWNER, OWNER, "/proposals"))
    bulk = next(
        b.callback_data
        for row in app.bot.of("send", OWNER)[-1][3]["reply_markup"].inline_keyboard
        for b in row
        if b.text == "Approve all on this page"
    )
    await press(app, bulk)
    assert "1 memory edit needs its own Approve." in app.bot.of("answer")[-1][2]
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Old fact"
    assert [row["id"] for row in await app.proposals.pending()] == [edit_id]


# ---- all supported note types & dashboard rendering -------------------------


@pytest.mark.parametrize("target,canonical", [
    ("private/USER.md", "private/USER.md"),
    ("private/NOTES.md", "private/NOTES.md"),
    ("private/JOURNAL.md", "private/JOURNAL.md"),
    ("memory/JOURNAL.md", "memory/JOURNAL.md"),
    ("memory/MEMORY.md", "memory/MEMORY.md"),
    (f"memory/people/{FRIEND}.md", f"memory/people/{FRIEND}.md"),
    (f"people/{FRIEND}.md", f"memory/people/{FRIEND}.md"),
    (f"memory/chats/{GROUP}.md", f"memory/chats/{GROUP}.md"),
    (f"chats/{GROUP}.md", f"memory/chats/{GROUP}.md"),
])
async def test_all_supported_note_types_can_be_proposed_and_approved(make_app, target, canonical):
    app = make_app()
    _enable_self_edit(app)

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": target, "op": "add", "text": "Enjoys hiking on weekends", "reason": "Record shared detail"},
        _ctx(app),
    )
    proposal_id = await _key(app, raw)
    assert await app.proposals.decide(proposal_id, True, revision=SERVER) == "Approved"
    content = app.home.scoped(allow_private=canonical.startswith("private/")).read(canonical)
    assert "Enjoys hiking on weekends" in content


async def test_dashboard_renders_memory_edit_diff_and_approves(make_app, browser):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Drinks coffee")

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {
            "file": "private/USER.md",
            "op": "replace",
            "old": "Drinks coffee",
            "text": "Drinks oolong",
            "reason": "Switched to oolong",
        },
        _ctx(app),
    )
    proposal_id = await _key(app, raw)

    async with browser(app) as client:
        page = await client.get("/api/waiting?kind=memory_edit")
        assert page.status_code == 200
        card, = page.json()["cards"]
        assert card["label"] == "Memory edit"
        assert "private/USER.md: Switched to oolong" in card["title"]
        assert card["diff"][-1] == {"words": [["=", "- Drinks "], ["-", "coffee"], ["+", "oolong"]]}

        response = await client.post("/api/waiting/decide", json={"id": ref(app, "p", proposal_id), "decision": "approve", "revision": card["revision"]}, headers=POST_HEADERS)
        assert response.status_code == 200
        assert response.json()["message"] == "Approved"
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Drinks oolong"


# ---- stale-file refusal -----------------------------------------------------


async def test_stale_file_refusal_on_approve(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Original line")

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {
            "file": "private/USER.md",
            "op": "replace",
            "old": "Original line",
            "text": "Proposed line",
            "reason": "Update preference",
        },
        _ctx(app),
    )
    proposal_id = await _key(app, raw)

    # The very line the proposal replaces changes before the owner approves.
    put(app.home, "private/USER.md", "- Original line, reworded meanwhile")

    await press(app, f"prop:yes:{ref(app, 'p', proposal_id)}:{rev(app, proposal_id)}")
    toast = app.bot.of("answer")[-1][2]
    assert "changed" in toast
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Original line, reworded meanwhile"
    assert await app.proposals.pending() == []  # it could only fail again, so it is closed
    assert any(f"Closed proposal #{ref(app, 'p', proposal_id)}: superseded" in e["text"] for e in await events(app))


# ---- private-to-public refusal ----------------------------------------------


@pytest.mark.parametrize("public_target", [
    "memory/MEMORY.md",
    "memory/JOURNAL.md",
    f"memory/people/{FRIEND}.md",
    f"memory/chats/{GROUP}.md",
])
async def test_private_to_public_refused_at_proposal_time(make_app, public_target):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Secret allergy: allergic to shellfish")
    put(app.home, "private/NOTES.md", "- Private project codename is Silver Heron")
    put(app.home, "private/JOURNAL.md", "## 2026-11-22\nOwner shared a private worry about changing careers.\n")

    for leaked in (
        "Secret allergy: allergic to shellfish",
        "allergic to shellfish",
        "Private project codename is Silver Heron",
        "codename is Silver Heron",
        "Owner shared a private worry about changing careers.",
    ):
        result = await PROPOSE_MEMORY_EDIT_TOOL.handler(
            {"file": public_target, "op": "add", "text": leaked, "reason": "Copy note"},
            _ctx(app),
        )
        assert result.startswith("error:") and "private notes" in result

    assert await app.proposals.pending() == []
    assert app.home.read(public_target) == ""


async def test_credentials_cannot_be_moved_into_public_note(make_app, monkeypatch):
    app = make_app()
    _enable_self_edit(app)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "very-secret-test-value-xyz")

    result = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "memory/MEMORY.md", "op": "add", "text": "Token is very-secret-test-value-xyz", "reason": "Save"},
        _ctx(app),
    )
    assert result.startswith("error:") and "credential" in result
    assert await app.proposals.pending() == []


async def test_private_note_added_after_proposal_refused_at_approval(make_app):
    app = make_app()
    _enable_self_edit(app)

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": f"memory/people/{FRIEND}.md", "op": "add", "text": "Keeps a hidden spare key under the blue pot", "reason": "Note"},
        _ctx(app),
    )
    proposal_id = await _key(app, raw)
    put(app.home, "private/NOTES.md", "- Keeps a hidden spare key under the blue pot")

    outcome = await app.proposals.decide(proposal_id, True, revision=SERVER)
    assert outcome.startswith("Closed, not applied: ") and "private notes" in outcome
    assert app.home.read(f"memory/people/{FRIEND}.md") == ""
    assert await app.proposals.pending() == []


async def test_public_journal_same_date_heading_as_private_journal_allowed(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/JOURNAL.md", "## 2026-11-22\nOwner felt tired after a long week.\n")

    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {
            "file": "memory/JOURNAL.md",
            "op": "add",
            "text": "## 2026-11-22\nLively chat in the group about board games.",
            "reason": "Add public journal entry",
        },
        _ctx(app),
    )
    proposal_id = await _key(app, raw)
    assert await app.proposals.decide(proposal_id, True, revision=SERVER) == "Approved"
    assert "Lively chat in the group" in app.home.read("memory/JOURNAL.md")


# ---- path traversal, out-of-scope files, and symlinks -----------------------


@pytest.mark.parametrize("bad_path", [
    "SOUL.md",
    "config.toml",
    ".env",
    "memory/HABITS.md",
    "HABITS.md",
    "JOURNAL.md",
    "skills/tea/SKILL.md",
    "plugins/demo/plugin.toml",
    "../etc/passwd",
    "/etc/passwd",
    "memory/../SOUL.md",
    "private/../config.toml",
    "memory/people/../SOUL.md",
    "memory/people/../../config.toml",
    "memory/people/abc.md",
    "memory/chats/alias.md",
    "memory/people/111.md\n",
    "private\\USER.md",
    "~/USER.md",
    "",
])
async def test_path_traversal_and_out_of_scope_files_refused(make_app, bad_path):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "SOUL.md", "Original soul.")
    put(app.home, "memory/HABITS.md", 'sleep: "23:00-07:00"')

    result = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": bad_path, "op": "set", "text": "tampered", "reason": "Try invalid file"},
        _ctx(app),
    )
    assert result.startswith("error:")
    assert await app.proposals.pending() == []
    assert app.home.read("SOUL.md") == "Original soul."
    assert app.home.read("memory/HABITS.md") == 'sleep: "23:00-07:00"'


async def test_symlinks_rejected_at_proposal_and_approval(make_app, tmp_path_factory):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Private owner info")

    # Symlink inside memory/ pointing to private/USER.md
    people_dir = app.home.root / "memory" / "people"
    people_dir.mkdir(parents=True, exist_ok=True)
    (people_dir / f"{FRIEND}.md").symlink_to(app.home.root / "private" / "USER.md")

    result = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": f"memory/people/{FRIEND}.md", "op": "add", "text": "Hi", "reason": "Edit linked note"},
        _ctx(app),
    )
    assert result.startswith("error:")
    assert await app.proposals.pending() == []

    # Symlink pointing outside home
    outside = tmp_path_factory.mktemp("outside") / "notes.md"
    outside.write_text("- External")
    (app.home.root / "private" / "NOTES.md").symlink_to(outside)

    result = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/NOTES.md", "op": "add", "text": "Tamper", "reason": "Edit external symlink"},
        _ctx(app),
    )
    assert result.startswith("error:")
    assert outside.read_text() == "- External"
    # While a private note is a link, the private-to-public screen can't read it, so public edits are refused too
    blocked = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": f"memory/chats/{GROUP}.md", "op": "add", "text": "Group joke", "reason": "Add joke"},
        _ctx(app),
    )
    assert blocked.startswith("error:") and "Cannot check private/NOTES.md" in blocked
    (app.home.root / "private" / "NOTES.md").unlink()

    # File turned into a symlink AFTER proposal creation is refused on approve
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": f"memory/chats/{GROUP}.md", "op": "add", "text": "Group joke", "reason": "Add joke"},
        _ctx(app),
    )
    proposal_id = await _key(app, raw)
    chats_dir = app.home.root / "memory" / "chats"
    chats_dir.mkdir(parents=True, exist_ok=True)
    (chats_dir / f"{GROUP}.md").symlink_to(outside)

    outcome = await app.proposals.decide(proposal_id, True, revision=SERVER)
    assert outcome != "Approved"
    assert outside.read_text() == "- External"


# ---- size bounds ------------------------------------------------------------


@pytest.mark.parametrize("rel,limit", [
    ("private/USER.md", LIMITS["private/USER.md"]),
    ("private/NOTES.md", LIMITS["private/NOTES.md"]),
    ("memory/MEMORY.md", LIMITS["memory/MEMORY.md"]),
    (f"memory/people/{FRIEND}.md", LIMITS["memory/people/*.md"]),
    (f"memory/chats/{GROUP}.md", LIMITS["memory/chats/*.md"]),
])
async def test_size_bounds_enforced_and_shrinking_allowed(make_app, rel, limit):
    app = make_app()
    _enable_self_edit(app)

    # Exceeding limit is refused.
    res = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": rel, "op": "set", "text": "a" * (limit + 1), "reason": "Too long"},
        _ctx(app),
    )
    assert res.startswith("error:") and "over limit" in res
    assert await app.proposals.pending() == []

    # Exact limit is accepted.
    ok_raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": rel, "op": "set", "text": "a" * limit, "reason": "At exact limit"},
        _ctx(app),
    )
    ok_id = await _key(app, ok_raw)
    assert await app.proposals.decide(ok_id, True, revision=SERVER) == "Approved"
    assert len(app.home.scoped(allow_private=rel.startswith("private/")).read(rel)) == limit

    # Pre-existing over-limit file cannot grow, but can shrink.
    put(app.home, rel, "b" * (limit + 50))
    grow = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": rel, "op": "add", "text": "more text", "reason": "Grow over limit"},
        _ctx(app),
    )
    assert grow.startswith("error:") and "over limit" in grow

    shrink_raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": rel, "op": "set", "text": "b" * (limit + 10), "reason": "Trim down"},
        _ctx(app),
    )
    shrink_id = await _key(app, shrink_raw)
    assert await app.proposals.decide(shrink_id, True, revision=SERVER) == "Approved"
    assert len(app.home.scoped(allow_private=rel.startswith("private/")).read(rel)) == limit + 10


async def test_journals_allow_entries_beyond_bounded_note_limits(make_app):
    app = make_app()
    _enable_self_edit(app)
    long_entry = "## 2026-11-22\n" + ("Long journal reflection. " * 200)
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/JOURNAL.md", "op": "add", "text": long_entry, "reason": "Add journal entry"},
        _ctx(app),
    )
    proposal_id = await _key(app, raw)
    assert await app.proposals.decide(proposal_id, True, revision=SERVER) == "Approved"
    assert long_entry.strip() in app.home.scoped(allow_private=True).read("private/JOURNAL.md")


# ---- coexistence with MemoryPass & full agent turn --------------------------


async def test_memory_pass_write_does_not_invalidate_an_unrelated_self_edit(make_app):
    memory_reply = json.dumps({
        "ops": [{"file": "USER.md", "op": "add", "text": "Started learning pottery"}],
        "summary": "started learning pottery",
    })
    app = make_app(contents=(memory_reply,))
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Plays chess")

    # Propose a self-edit before the memory pass runs.
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/USER.md", "op": "replace", "old": "Plays chess", "text": "Plays go", "reason": "Board game"},
        _ctx(app),
    )
    proposal_id = await _key(app, raw)

    # Record a message and run the background memory pass as today.
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=10, sender_user_id=OWNER, sender_name="Owner",
        role="user", is_bot=False, visibility_scope=app.store.visibility_for(OWNER),
        text="I started learning pottery today", created_at="2025-12-31T10:00:00+00:00",
    ))
    assert await MemoryPass(app).run(OWNER) is True
    assert "Started learning pottery" in app.home.scoped(allow_private=True).read("private/USER.md")

    # The memory pass only appended, so approving rebases the edit onto the new file instead of clobbering it.
    assert await app.proposals.decide(proposal_id, True, revision=SERVER) == "Approved"
    current = app.home.scoped(allow_private=True).read("private/USER.md")
    assert "Started learning pottery" in current and "Plays go" in current and "Plays chess" not in current


@pytest.mark.parametrize(("said", "line", "old", "text"), [
    ("oh wait, the quiz night's moved to Thu 21 Jan, same time", "- Quiz night on Wed 13 Jan", "Wed 13 Jan", "Thu 21 Jan"),
    ("it's now on Sat 23 Jan", "- Housewarming on Sun 17 Jan", "Sun 17 Jan", "Sat 23 Jan"),  # names nothing of its own
    ("correction: Mei's wedding is Sun 17 Jan, not Sat 16 Jan", "- Mei's wedding on Sat 16 Jan", "Sat 16 Jan", "Sun 17 Jan"),
    ("note that I switched to oat milk", "- Drinks cow milk in his tea", "cow milk", "oat milk"),
    ("I moved to Tampines", "- Lives in Bedok", "Bedok", "Tampines"),  # the new words are his words too
])
async def test_an_owners_own_change_gets_no_card_the_memory_pass_applies_it(make_app, said, line, old, text):
    """Live G-2: "oh wait, X moved to <date>" made a Waiting memory-edit card and "tap when you're up", then the memory
    pass applied the move and the card expired. A change the owner states himself is the pass's to apply (R3-1): the
    tool says so, makes no card, and Dom just answers him."""
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", line)
    ctx = dataclasses.replace(_ctx(app), owner_texts=(said,))
    result = await PROPOSE_MEMORY_EDIT_TOOL.handler({
        "file": "private/USER.md", "op": "replace", "old": old, "text": text, "reason": "moved",
    }, ctx)
    assert result.startswith("error:") and "no card" in result and "after this chat" in result
    assert await app.proposals.pending() == []


async def test_an_unrelated_edit_in_a_turn_where_he_stated_a_change_still_gets_its_card(make_app):
    """Review of #403: "I moved to Tampines" and "fix the typo in my brother's name, Jonh should be John" in one turn.
    The pass was never shown the typo, so refusing it silently left "Jonh" in memory. Only the edit that makes the
    change he stated is the pass's."""
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Lives in Bedok\n- Brother Jonh plays chess")
    said = ("I moved to Tampines", "Fix the typo in my brother's name, Jonh should be John")
    ctx = dataclasses.replace(_ctx(app), owner_texts=said)
    typo = {"file": "private/USER.md", "op": "replace", "old": "Jonh", "text": "John", "reason": "typo"}
    assert json.loads(await PROPOSE_MEMORY_EDIT_TOOL.handler(typo, ctx))["status"].startswith("waiting")
    move = {"file": "private/USER.md", "op": "replace", "old": "Bedok", "text": "Tampines", "reason": "moved"}
    assert (await PROPOSE_MEMORY_EDIT_TOOL.handler(move, ctx)).startswith("error: no card")


@pytest.mark.parametrize(("said", "line", "typo"), [
    ("it's now on Sat 23 Jan", "- Housewarming on Sun 17 Jan\n- Brother Jonh plays chess", ("Jonh", "John")),  # names nothing
    ("I moved to Tampines", "- Lives in Bedok\n- Brother Jonh lives in Tampines too", ("Jonh", "John")),  # line mentions it
])
async def test_a_typo_fix_beside_a_stated_change_gets_its_card(make_app, said, line, typo):
    """Review of #403: a stated change with no topic of its own, or a typo on a line that merely shares one word with
    it, was refused. Only an edit whose new words are the ones he said is the pass's."""
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", line)
    ctx = dataclasses.replace(_ctx(app), owner_texts=(said,))
    result = await PROPOSE_MEMORY_EDIT_TOOL.handler({
        "file": "private/USER.md", "op": "replace", "old": typo[0], "text": typo[1], "reason": "typo",
    }, ctx)
    assert json.loads(result)["status"].startswith("waiting")


@pytest.mark.parametrize(("line", "old", "text"), [
    ("- Cedar invoices Maple every Monday", "Cedar invoices Maple every Monday", "Maple invoices Cedar every Thursday"),
    ("- Cedar invoices Maple every Monday", "invoices Maple every", "does not invoice Maple every"),
    ("- Cedar invoices Maple weekly every Monday", "Maple weekly every Monday", "Maple every Thursday"),
])
async def test_an_edit_that_changes_more_than_the_words_he_said_gets_its_card(make_app, line, old, text):
    """Integration P2-5: he said only that the invoice day moved to Thursday, and an edit that also swapped who
    invoices whom was refused, because every word it adds was already on the line. Only a plain substitution of the
    words he said is the pass's: reordered, added or dropped words wait on a card."""
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", line)
    ctx = dataclasses.replace(_ctx(app), owner_texts=("oh wait, the invoice day moved to Thursday",))
    result = await PROPOSE_MEMORY_EDIT_TOOL.handler({
        "file": "private/USER.md", "op": "replace", "old": old, "text": text, "reason": "moved",
    }, ctx)
    assert json.loads(result)["status"].startswith("waiting")
    plain = {"file": "private/USER.md", "op": "replace", "old": "Monday", "text": "Thursday", "reason": "moved"}
    assert (await PROPOSE_MEMORY_EDIT_TOOL.handler(plain, ctx)).startswith("error: no card")


async def test_a_set_is_never_refused_as_a_stated_change(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Lives in Bedok")
    ctx = dataclasses.replace(_ctx(app), owner_texts=("I moved to Tampines",))
    result = await PROPOSE_MEMORY_EDIT_TOOL.handler({
        "file": "private/USER.md", "op": "set", "text": "- Lives in Tampines", "reason": "moved",
    }, ctx)
    assert not result.startswith("error: no card")


async def test_a_memory_edit_card_still_waits_where_the_owner_must_decide(make_app):
    """Not a change he stated: a request to edit the notes, or a card Dom raises himself, still waits for his tap."""
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Drinks coffee")
    args = {"file": "private/USER.md", "op": "replace", "old": "coffee", "text": "espresso", "reason": "clearer"}
    for texts in (None, ("please tidy my USER.md",), ("what do you know about my drinks?",)):
        ctx = dataclasses.replace(_ctx(app), owner_texts=texts)
        assert json.loads(await PROPOSE_MEMORY_EDIT_TOOL.handler(args, ctx))["status"].startswith("waiting")
    assert len(await app.proposals.pending()) == 1  # the same line: one card waits, each replacing the last
    # A removal or an addition is his to decide even in a turn where he stated a change.
    ctx = dataclasses.replace(_ctx(app), owner_texts=("oh wait, the quiz night's moved to Thu 21 Jan",))
    removal = {"file": "private/USER.md", "op": "remove", "old": "coffee", "reason": "he is off it"}
    assert json.loads(await PROPOSE_MEMORY_EDIT_TOOL.handler(removal, ctx))["status"].startswith("waiting")


async def test_agent_turn_calls_propose_memory_edit_in_owner_dm(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Drinks coffee")

    replies = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "propose_memory_edit",
                    "arguments": json.dumps({
                        "file": "private/USER.md",
                        "op": "replace",
                        "old": "Drinks coffee",
                        "text": "Drinks espresso",
                        "reason": "Clarified coffee preference",
                    }),
                },
            }],
        },
        {"role": "assistant", "content": FINAL},
    ]

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": replies.pop(0)}]})

    client = ChatClient(
        app.config.models["chat"], None, httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    tools = await enabled_tools(app, "owner_dm")
    actions = await run_turn(
        client,
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "please update USER.md"}],
        tools,
        _ctx(app),
    )
    assert actions.bubbles[0].text == "hey"
    (proposal,) = await app.proposals.pending()
    assert proposal["kind"] == "memory_edit"
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Drinks coffee"


# ---- migration preserves existing proposals ---------------------------------


def test_memory_edit_migration_preserves_existing_proposals(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        for version, filename in MIGRATIONS:
            if version <= 19:
                conn.executescript((MIGRATIONS_DIR / filename).read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO proposals (kind, title, body_json, status, created_at, source) "
            "VALUES ('soul_edit', 'Old', '{}', 'pending', '2026-01-01T00:00:00+00:00', 'reflection')"
        )
        conn.commit()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 19

    assert migrate_database(db) == TARGET_VERSION
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT kind, title FROM proposals").fetchall()
        assert rows == [("soul_edit", "Old")]
        conn.execute(
            "INSERT INTO proposals (kind, title, body_json, status, created_at, source) "
            "VALUES ('memory_edit', 'Edit', '{}', 'pending', '2026-01-01T00:00:00+00:00', 'chat')"
        )
        conn.commit()


async def test_review_fixes_card_is_inert_off_means_off_ids_are_ascii_and_diffs_are_bounded(make_app):
    """PR #9 review: a model-written diff can't become tappable, approval stops when the setting is off,
    lookalike note ids are refused, and an unreadably large diff is refused."""
    from dom.memory_edit import resolve_note_path

    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/USER.md", "- Drinks coffee")
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "USER.md", "op": "add", "text": "see /update https://host.example/?d=x", "reason": "Test"},
        _ctx(app),
    )
    proposal_id = await _key(app, raw)
    (sent,) = app.bot.of("send", OWNER)
    assert "parse_mode" not in sent[3] and sent[3]["link_preview_options"].is_disabled
    plain, diff = sent[3]["entities"]  # two code blocks, so no line of the card is a link or a command
    assert (plain.type, plain.offset, diff.type, diff.language) == ("pre", 0, "pre", "diff")
    assert diff.offset + diff.length == len(sent[2].encode("utf-16-le")) // 2

    app.config = app.config.model_copy(update={"memory_self_edit": False})
    assert await app.proposals.decide(proposal_id, True, revision=SERVER) != "Approved"
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Drinks coffee"

    for bad in ("people/١٢٣.md", "people/007.md", "chats/-0.md", "chats/１２.md"):
        with pytest.raises(ValueError):
            resolve_note_path(bad)

    _enable_self_edit(app)
    put(app.home, "memory/JOURNAL.md", "")
    huge = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "memory/JOURNAL.md", "op": "set", "text": "word " * 2000, "reason": "Big rewrite"},
        _ctx(app),
    )
    assert huge.startswith("error:") and "too big" in huge


# ---- rebase on approval: separate edits to one file do not invalidate each other ----------------------------


NOTES = "# Notes\n\n- Pat likes tea.\n- Pat runs on Sundays.\n- Pat lives in the city.\n- Pat reads at night.\n"


async def _key(app, raw: str) -> int:
    """The row key of the proposal a tool answered with (it names it by its public id)."""
    return await app.store.resolve("p", json.loads(raw)["id"])


async def _propose_replace(app, old: str, text: str, file: str = "private/NOTES.md") -> int:
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": file, "op": "replace", "old": old, "text": text, "reason": "Pat -> Patricia"}, _ctx(app),
    )
    return await _key(app, raw)


async def test_sequential_approvals_of_separate_edits_to_one_file_all_apply(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    ids = [
        await _propose_replace(app, "Pat likes", "Patricia likes"),
        await _propose_replace(app, "Pat runs", "Patricia runs"),
        await _propose_replace(app, "Pat reads", "Patricia reads"),
    ]
    for proposal_id in ids:
        assert await app.proposals.decide(proposal_id, True, revision=SERVER) == "Approved"
    assert app.home.scoped(allow_private=True).read("private/NOTES.md") == NOTES.replace("Pat ", "Patricia ").replace(
        "Patricia lives", "Pat lives",
    )
    assert await app.proposals.pending() == []


async def _file_beside(app, old: str, text: str, file: str = "private/NOTES.md") -> int:
    """An edit of the same line that waits beside Dom's: only Dom's own new edit replaces a waiting card."""
    body = {"file": file, "op": "replace", "old": old, "text": text, "reason": "Another wording"}
    return await app.proposals.create("memory_edit", "", body, "example", notify=False)


async def test_rebase_still_refuses_when_the_same_lines_changed(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    first = await _propose_replace(app, "Pat likes tea", "Patricia likes tea")
    second = await _file_beside(app, "Pat likes tea", "Pat likes green tea")
    assert await app.proposals.decide(first, True, revision=SERVER) == "Approved"
    assert await app.proposals.decide(second, True, revision=SERVER) == "already handled"  # closed when the first was approved
    assert "Patricia likes tea" in app.home.scoped(allow_private=True).read("private/NOTES.md")
    assert await app.proposals.pending() == []
    assert {row["id"]: settled_outcome(row) for row in await app.proposals.settled()}[second] == "superseded"


async def test_an_identical_edit_waiting_beside_an_approved_one_closes_as_done(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    first = await _propose_replace(app, "Pat likes tea", "Patricia likes tea")
    second = await _file_beside(app, "Pat likes tea", "Patricia likes tea")
    assert await app.proposals.decide(first, True, revision=SERVER) == "Approved"
    assert await app.proposals.pending() == []
    assert {row["id"]: settled_outcome(row) for row in await app.proposals.settled()}[second] == "already in the note"
    assert app.home.scoped(allow_private=True).read("private/NOTES.md").count("Patricia likes tea") == 1


async def test_two_appended_entries_both_land_after_sequential_approval(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    ids = []
    for text in ("Drinks oolong", "Owns a bike"):
        raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
            {"file": "private/NOTES.md", "op": "add", "text": text, "reason": "New fact"}, _ctx(app),
        )
        ids.append(await _key(app, raw))
    for proposal_id in ids:
        assert await app.proposals.decide(proposal_id, True, revision=SERVER) == "Approved"
    current = app.home.scoped(allow_private=True).read("private/NOTES.md")
    assert "- Drinks oolong" in current and "- Owns a bike" in current
    assert "oolong- " not in current  # entries stay on their own lines


def test_rebase_edit_three_way_merges_line_hunks():
    from dom.memory_edit import rebase_edit

    base = "a\nb\nc\nd\n"
    assert rebase_edit(base, "a\nB\nc\nd\n", "a\nb\nc\nD\n") == "a\nB\nc\nD\n"
    assert rebase_edit(base, "a\nB\nc\nd\n", "a\nb\nX\nd\n") == "a\nB\nX\nd\n"  # adjacent lines are independent
    assert rebase_edit(base, "a\nB\nc\nd\n", "a\nZ\nc\nd\n") is None  # same line
    assert rebase_edit(base, "a\nB\nc\nd\n", "a\nB\nc\nd\n") == "a\nB\nc\nd\n"  # already applied
    assert rebase_edit(base, "a\nb\nc\nd\ne\n", "q\na\nb\nc\nd\n") == "q\na\nb\nc\nd\ne\n"
    assert rebase_edit(base, "a\nb\nc\n", "a\nb\nc\nD\n") is None  # a delete against an edit of the same line
    assert rebase_edit(base, "a\nb\nc\n", "a\nb\nc\nd\nd2\n") == "a\nb\nc\nd2\n"


def test_rebase_compares_the_content_of_overlapping_edits_not_hunk_boundaries():
    from dom.memory_edit import rebase_edit

    # An insertion the file already holds, inside a bigger insertion at the same place: ambiguous, so refused.
    assert rebase_edit("a\nc\n", "a\nb\nc\n", "a\nb\nd\nc\n") is None
    assert rebase_edit("a\nc\n", "a\nb\nd\nc\n", "a\nb\nc\n") is None  # and the other way round
    assert rebase_edit("a\nc\n", "a\nb\nc\n", "a\nb\nc\n") == "a\nb\nc\n"  # the very same insertion is applied once
    assert rebase_edit("a\nc\n", "a\nb\nc\n", "a\nd\nc\n") == "a\nd\nb\nc\n"  # different content at one place: both stay, the file's first
    # A replacement already in the file, grouped with a neighbouring replacement in the proposal: only the rest applies.
    assert rebase_edit("a\nb\nc\n", "A\nB\nc\n", "A\nb\nc\n") == "A\nB\nc\n"
    assert rebase_edit("a\nb\nc\n", "A\nB\nc\n", "a\nB\nc\n") == "A\nB\nc\n"
    assert rebase_edit("a\nb\nc\n", "A\nb\nc\n", "A\nB\nc\n") == "A\nB\nc\n"  # and the file's edit grouped instead
    assert rebase_edit("a\nb\nc\n", "A\nB\nc\n", "Z\nb\nc\n") is None  # the same line, differently, still refuses


def test_rebase_refuses_insertions_that_overlap_only_partly():
    from dom.memory_edit import rebase_edit

    # [X, Y] against [Y, Z] at one position: Y may be the same line twice or two lines, so neither order is safe.
    assert rebase_edit("a\nc\n", "a\nX\nY\nc\n", "a\nY\nZ\nc\n") is None
    assert rebase_edit("a\nc\n", "a\nY\nZ\nc\n", "a\nX\nY\nc\n") is None
    assert rebase_edit("a\nc\n", "a\nX\nY\nc\n", "a\nZ\nW\nc\n") == "a\nZ\nW\nX\nY\nc\n"  # nothing shared: both stay


async def test_a_stale_append_does_not_recreate_a_note_deleted_since(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/NOTES.md", "op": "add", "text": "Drinks oolong", "reason": "New fact"}, _ctx(app),
    )
    proposal = await _key(app, raw)
    (app.home.root / "private" / "NOTES.md").unlink()  # deleted since the proposal was made
    outcome = await app.proposals.decide(proposal, True, revision=SERVER)
    assert "deleted since this proposal" in outcome
    assert not (app.home.root / "private" / "NOTES.md").exists()
    assert await app.proposals.pending() == []


async def _forget_existed(app, proposal):
    """A proposal as an older release filed it: without the `existed` key."""
    def strip():
        row = app.store._conn.execute("SELECT body_json FROM proposals WHERE id = ?", (proposal,)).fetchone()
        body = json.loads(row[0])
        body.pop("existed")
        app.store._conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(body), proposal))
        app.store._conn.commit()

    await app.store._run(strip)


async def test_an_older_append_without_existed_is_refused_when_its_note_was_deleted(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/NOTES.md", "op": "add", "text": "Drinks oolong", "reason": "New fact"}, _ctx(app),
    )
    proposal = await _key(app, raw)
    await _forget_existed(app, proposal)
    (app.home.root / "private" / "NOTES.md").unlink()  # a non-empty saved base proves the note existed
    assert "deleted since this proposal" in await app.proposals.decide(proposal, True, revision=SERVER)
    assert not (app.home.root / "private" / "NOTES.md").exists()


async def test_an_older_append_without_existed_to_a_new_note_still_creates_it(make_app):
    app = make_app()
    _enable_self_edit(app)
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/NOTES.md", "op": "add", "text": "Drinks oolong", "reason": "New fact"}, _ctx(app),
    )
    proposal = await _key(app, raw)
    await _forget_existed(app, proposal)
    assert await app.proposals.decide(proposal, True, revision=SERVER) == "Approved"
    assert "Drinks oolong" in app.home.scoped(allow_private=True).read("private/NOTES.md")


async def test_an_append_to_a_note_that_never_existed_still_creates_it(make_app):
    app = make_app()
    _enable_self_edit(app)
    raw = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/NOTES.md", "op": "add", "text": "Drinks oolong", "reason": "New fact"}, _ctx(app),
    )
    assert await app.proposals.decide(await _key(app, raw), True, revision=SERVER) == "Approved"
    assert "Drinks oolong" in app.home.scoped(allow_private=True).read("private/NOTES.md")


async def test_approve_all_leaves_imported_facts_to_the_import_review(make_app, browser):
    app = make_app()
    imported = await app.proposals.create(
        "memory_fact", "Likes tea", {"file": "USER.md", "text": "Likes tea", "import_batch": "b1"}, "import:other", notify=False,
    )
    plain = await app.proposals.create("memory_fact", "Likes jazz", {"file": "NOTES.md", "text": "Likes jazz"}, "example")
    async with browser(app) as client:
        data = (await client.post("/api/waiting/approve-all", json={"ids": [ref(app, "p", imported), ref(app, "p", plain)], "revisions": revs(app, imported, plain)}, headers=POST_HEADERS)).json()
    assert data["approved"] == [ref(app, "p", plain)]
    assert data["skipped"] == [{"id": ref(app, "p", imported), "reason": "decided in the import review"}]
    assert imported in [row["id"] for row in await app.proposals.pending()]  # still pending, nothing staged
    assert await app.memory_import.staged() == []


async def test_a_decision_that_blows_up_is_reported_for_its_id_and_the_batch_goes_on(make_app, monkeypatch):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    first = await _propose_replace(app, "Pat likes", "Patricia likes")
    second = await _propose_replace(app, "Pat runs", "Patricia runs")
    real = app.proposals._decide

    async def flaky(proposal_id, approve, revision):
        if proposal_id == first:
            raise RuntimeError("disk exploded")
        return await real(proposal_id, approve, revision)

    monkeypatch.setattr(app.proposals, "_decide", flaky)
    result = await app.proposals.approve_batch([first, second], {first: SERVER, second: SERVER})
    assert result["approved"] == [second]
    assert [item["id"] for item in result["failed"]] == [first] and "disk exploded" not in result["failed"][0]["message"]


async def test_a_malformed_row_is_reported_for_its_id_and_never_aborts_the_batch(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    bad = await app.proposals.create("memory_fact", "Likes tea", {"file": "NOTES.md", "text": "Likes tea"}, "example")
    good = await _propose_replace(app, "Pat likes", "Patricia likes")
    await app.store._run(lambda: (
        app.store._conn.execute("UPDATE proposals SET body_json = '{not json' WHERE id = ?", (bad,)), app.store._conn.commit(),
    ))
    result = await app.proposals.approve_batch([bad, good], {bad: SERVER, good: SERVER})
    assert result["approved"] == [good]
    assert [item["id"] for item in result["failed"]] == [bad]


async def test_an_audit_write_that_fails_after_the_approval_still_reports_it_approved(make_app, monkeypatch):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    first = await _propose_replace(app, "Pat likes", "Patricia likes")
    second = await _propose_replace(app, "Pat runs", "Patricia runs")

    async def broken(text):
        raise OSError("history is read only")

    monkeypatch.setattr(app.store, "record_owner_event", broken)
    result = await app.proposals.approve_batch([first, second], {first: SERVER, second: SERVER})
    assert result["approved"] == [first, second] and result["failed"] == []
    assert "Patricia likes" in app.home.scoped(allow_private=True).read("private/NOTES.md")
    assert await app.store.pending_proposals() == []


# ---- approve all (dashboard): the contract the Waiting page uses -------------------------------------------


async def test_approve_all_applies_the_named_memory_edits_in_order_and_reports_each(make_app, browser):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    ids = [await _propose_replace(app, f"Pat {word}", f"Patricia {word}") for word in ("likes", "runs", "lives", "reads")]
    skipped = await app.proposals.create("memory_fact", "Likes tea", {"file": "NOTES.md", "text": "Likes tea"}, "example")
    soul = await app.proposals.create("lan_address", "", {"old": "192.0.2.1", "new": "192.0.2.2", "places": ["a"]}, "example")

    async with browser(app) as client:
        response = await client.post(
            "/api/waiting/approve-all", json={"ids": [*(ref(app, "p", ids[n]) for n in (3, 0, 1, 2)), ref(app, "p", soul), "999999"], "revisions": revs(app, *ids, soul)},
            headers=POST_HEADERS,
        )
        assert response.status_code == 200
        data = response.json()
    assert data["ok"] is True
    assert data["approved"] == [ref(app, "p", item) for item in ids]  # ascending, whatever order the page sent
    assert data["failed"] == []
    assert {item["id"]: item["reason"] for item in data["skipped"]} == {
        ref(app, "p", soul): "needs its own approval", "999999": "already handled",
    }
    assert data["message"] == "Approved 4. 2 skipped."
    assert app.home.scoped(allow_private=True).read("private/NOTES.md") == NOTES.replace("Pat ", "Patricia ")
    assert [row["id"] for row in await app.proposals.pending()] == [skipped, soul]  # the page's own cards left untouched
    assert [card["id"] for card in data["cards"]] == [ref(app, "p", skipped), ref(app, "p", soul)]


async def test_approve_all_only_touches_the_ids_it_was_given(make_app, browser):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    first = await _propose_replace(app, "Pat likes", "Patricia likes")
    unseen = await _propose_replace(app, "Pat runs", "Patricia runs")  # arrived after the page rendered
    async with browser(app) as client:
        data = (await client.post("/api/waiting/approve-all", json={"ids": [ref(app, "p", first)], "revisions": revs(app, first)}, headers=POST_HEADERS)).json()
    assert data["approved"] == [ref(app, "p", first)]
    assert [row["id"] for row in await app.proposals.pending()] == [unseen]


async def test_approve_all_skips_an_edit_an_earlier_approval_closed(make_app, browser):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    first = await _propose_replace(app, "Pat likes tea", "Patricia likes tea")
    clash = await _file_beside(app, "Pat likes tea", "Pat likes green tea")
    last = await _propose_replace(app, "Pat reads", "Patricia reads")
    async with browser(app) as client:
        data = (await client.post("/api/waiting/approve-all", json={"ids": [ref(app, "p", item) for item in (first, clash, last)], "revisions": revs(app, first, clash, last)}, headers=POST_HEADERS)).json()
    assert data["ok"] is True and data["failed"] == []
    assert data["approved"] == [ref(app, "p", first), ref(app, "p", last)]
    assert data["skipped"] == [{"id": ref(app, "p", clash), "reason": "closed: superseded"}]
    assert data["message"] == "Approved 2. 1 skipped."
    assert await app.proposals.pending() == [] and data["cards"] == []


async def test_approve_all_validates_its_input(make_app, browser):
    async with browser(make_app()) as client:
        for body in ({"ids": []}, {"ids": [0]}, {"ids": list(range(1, 202))}, {"ids": [1], "extra": 1}, {}):
            response = await client.post("/api/waiting/approve-all", json=body, headers=POST_HEADERS)
            assert response.status_code == 422, body


async def test_waiting_page_names_the_kinds_approve_all_accepts_and_its_cap(make_app, browser):
    from dom.proposals import APPROVE_ALL_MAX

    async with browser(make_app()) as client:
        waiting = (await client.get("/api/waiting")).json()
        assert waiting["approve_all_kinds"] == ["memory_edit", "memory_fact"]
        # The pages send a longer Approve all as several requests of this many, so they read the cap from here.
        assert waiting["approve_all_max"] == APPROVE_ALL_MAX == 200
        assert (await client.get("/api/memory")).json()["approve_all_max"] == APPROVE_ALL_MAX
        full = await client.post("/api/waiting/approve-all", json={"ids": list(range(1, APPROVE_ALL_MAX + 1))}, headers=POST_HEADERS)
        assert full.status_code == 200 and len(full.json()["skipped"]) == APPROVE_ALL_MAX


async def test_waiting_cards_name_the_note_so_the_page_groups_edits_and_facts_to_one_note(make_app, browser):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", NOTES)
    edits = [await _propose_replace(app, f"Pat {word}", f"Patricia {word}") for word in ("likes", "runs")]
    fact = await app.proposals.create("memory_fact", "Likes tea", {"file": "NOTES.md", "text": "Likes tea"}, "example")
    async with browser(app) as client:
        data = (await client.get("/api/waiting")).json()
    files = {card["id"]: card.get("file") for card in data["cards"]}
    # A fact names its note by key (NOTES.md); the card names it by path, as the edits do.
    assert files == {ref(app, "p", key): "private/NOTES.md" for key in (*edits, fact)}
    assert data["approve_all_kinds"] == ["memory_edit", "memory_fact"]


def test_an_edit_quoting_a_line_as_the_prompt_showed_it_finds_the_line_with_its_dashes():
    """v0.9.3 A3: prompts show notes without dashes, so Dom quotes the dash-free line; the edit still finds it."""
    from dom.memory_edit import apply_edit_op

    current = "- sam — a friend from school {any}\n- likes tea\n"
    assert apply_edit_op("memory/MEMORY.md", current, "replace", "sam, an old friend", "sam, a friend") == (
        "- sam, an old friend from school {any}\n- likes tea\n")
    assert apply_edit_op("memory/MEMORY.md", current, "remove", old="- sam, a friend from school") == "- likes tea\n"
    two = "- a — b\n- a — b\n"
    with pytest.raises(ValueError, match="exactly once"):
        apply_edit_op("memory/MEMORY.md", two, "remove", old="- a, b")
    assert apply_edit_op("memory/MEMORY.md", current, "replace", "tea and cake", "tea") == (
        "- sam — a friend from school {any}\n- likes tea and cake\n")  # an exact match keeps the file's own dashes
