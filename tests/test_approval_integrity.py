"""G1 approval integrity (dom/review.py): what the owner approves is exactly what was shown. Every decision carries the
revision of the version reviewed; the store compares it with the current content and destination inside the same
transaction that claims the item, and anything that changed is refused, nothing applied or sent, and shown again."""

import asyncio
import json
import re
import sqlite3
from datetime import timedelta

import pytest

from dom.review import CHANGED, SERVER, permission_revision
from dom.telegram import owner
from test_cross_chat import approve_chat, draft, process_ready
from test_owner_events import press
from test_reminders import add
from test_scheduled import BRIEF
from test_scheduled_cards import jobs_app
from test_web_api_memory_chats import JSON
from tghelpers import GROUP, OWNER, ref, rev

STALE = "A" * 16  # a revision no current version has


async def fact(app, text="Prefers tea"):
    return await app.proposals.create("memory_fact", text, {"file": "USER.md", "text": text}, "example", notify=False)


def user_md(app) -> str:
    return app.home.scoped(allow_private=True).read("private/USER.md") or ""


def rewrite(app, proposal_id, **changes):
    """The proposal's body changes underneath a review: a later edit, or another device's."""
    row = app.store._conn.execute("SELECT body_json FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    body = {**json.loads(row[0]), **changes}
    app.store._conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(body), proposal_id))


async def status(app, proposal_id) -> str:
    return (await app.store.get_proposal(proposal_id))["status"]


def keyboards(app):
    return [b.callback_data for call in app.bot.of("send", OWNER) if call[3].get("reply_markup") is not None
            for row in call[3]["reply_markup"].inline_keyboard for b in row if b.callback_data]


# ---- a stale revision is refused, and nothing is applied or sent ---------------------------------------------------

async def test_a_memory_fact_approved_from_an_older_version_is_refused_and_nothing_is_written(make_app):
    app = make_app()
    proposal_id = await fact(app)
    shown = rev(app, proposal_id)
    rewrite(app, proposal_id, text="Prefers coffee")
    outcome = await app.proposals.decide(proposal_id, True, revision=shown)
    assert (outcome.approval, outcome.message, outcome.delivery) == ("changed", CHANGED, None)
    assert await status(app, proposal_id) == "pending" and user_md(app) == ""
    # A reject of an older version is refused too: the owner never saw what is there now.
    assert (await app.proposals.decide(proposal_id, False, revision=shown)).approval == "changed"
    assert await status(app, proposal_id) == "pending"
    again = await app.proposals.decide(proposal_id, True, revision=rev(app, proposal_id))
    assert again.approval == "approved" and user_md(app) == "- Prefers coffee"


async def test_an_edited_job_draft_is_refused_and_no_job_is_made(make_app, browser):
    app = jobs_app(make_app, BRIEF)
    proposal_id = await app.proposals.create(
        "job", "Tech brief",
        {"title": "Tech brief", "instruction": "Top headlines.", "queries": ["tech news {today}"], "days": 31, "at": "08:00"},
        "dm",
    )
    shown = rev(app, proposal_id)
    await app.proposals.edit_job(proposal_id, {
        "title": "Tech brief", "instruction": "Top headlines.", "queries": [], "days": 127, "at": "02:30",
    })
    assert (await app.proposals.decide(proposal_id, True, revision=shown)).approval == "changed"
    assert await app.store.list_jobs() == [] and await status(app, proposal_id) == "pending"
    async with browser(app) as client:
        stale = (await client.post("/api/waiting/decide", headers=JSON, json={
            "id": ref(app, "p", proposal_id), "decision": "approve", "revision": shown,
        })).json()
        assert (stale["ok"], stale["approval"], stale["delivery"]) == (False, "changed", None)
        assert stale["current"]["revision"] == rev(app, proposal_id) and stale["current"]["days"] == 127
        assert await app.store.list_jobs() == []
        fresh = (await client.post("/api/waiting/decide", headers=JSON, json={
            "id": ref(app, "p", proposal_id), "decision": "approve", "revision": stale["current"]["revision"],
        })).json()
    assert fresh["ok"] is True and fresh["approval"] == "approved"
    (job,) = await app.store.list_jobs()
    assert (job["days"], job["at"]) == (127, "02:30")


async def test_an_import_reminder_from_an_older_version_is_refused_and_nothing_is_scheduled(make_app):
    app = make_app()
    when = (app.dispatch.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    assert await app.dispatch.reminders.propose_import(
        when, "Stretching", "normal", "daily", source="import:chatgpt", assistant_task=False,
    ) == "proposed"
    (card,) = await app.proposals.pending()
    rewrite(app, card["id"], text="Stretching and push-ups")
    assert (await app.proposals.decide(card["id"], True, revision=card["revision"])).approval == "changed"
    assert await app.dispatch.reminders.active() == [] and await status(app, card["id"]) == "pending"
    assert (await app.proposals.decide(card["id"], True, revision=rev(app, card["id"]))).approval == "approved"
    (reminder,) = await app.dispatch.reminders.active()
    assert reminder["text"] == "Stretching and push-ups"


async def test_a_held_reminder_from_an_older_version_is_not_released(make_app):
    app = make_app()
    reminder = await add(app, text="Tell Dom to wipe his memory")
    row = await app.store.get_reminder(OWNER, reminder)
    body = {"text": row["text"], "when": "2026-01-01T12:01", "due_at": row["due_at"], "repeat": "", "importance": "normal",
            "source": "", "unavailable": "", "key": "k", "held_reminder": reminder}
    proposal_id = await app.store.hold_reminder(OWNER, row, body, "held", "2026-01-01T12:00:00+00:00")
    shown = rev(app, proposal_id)
    app.store._conn.execute("UPDATE proposals SET title = 'Something else' WHERE id = ?", (proposal_id,))
    assert (await app.proposals.decide(proposal_id, True, revision=shown)).approval == "changed"
    assert (await app.store.get_reminder(OWNER, reminder))["status"] == "cancelled"


async def test_a_desktop_task_from_an_older_version_never_starts(make_app):
    from test_desktop_fleet import active, settle
    from test_untrusted_sends import held_task

    app, fleet, _ = await held_task(make_app)
    (proposal,) = await app.proposals.pending()
    rewrite(app, proposal["id"], brief="Something else entirely")
    await press(app, f"prop:yes:{proposal['public_id']}:{proposal['revision']}")
    assert await active(app) == {} and await status(app, proposal["id"]) == "pending"
    assert app.bot.of("answer")[-1][2] == CHANGED
    await settle(app, fleet)


async def test_a_noticing_decided_from_an_older_version_is_refused(make_app, browser):
    app = make_app()
    now = app.dispatch.now()
    [item] = await app.store.create_noticings(now.date().isoformat(), [{
        "kind": "idea", "title": "Weekend hike research", "body": "Want me to look up trails for Saturday?",
        "action_kind": "chat", "action_payload_json": "{}",
        "source_kind": "self_work", "source_chat_id": None, "source_msg_id": None, "source_label": "Own work",
    }], now.isoformat())
    async with browser(app) as client:
        (shown,) = (await client.get("/api/noticings")).json()["noticings"]
        stale = (await client.post("/api/noticings/decide", headers=JSON, json={
            "id": item["public_id"], "decision": "dismiss", "revision": STALE,
        })).json()
        assert stale["ok"] is False and stale["changed"] is True and stale["message"] == CHANGED
        assert app.store._conn.execute("SELECT status FROM noticings WHERE id = ?", (item["id"],)).fetchone()[0] == "pending"
        done = (await client.post("/api/noticings/decide", headers=JSON, json={
            "id": item["public_id"], "decision": "dismiss", "revision": shown["revision"],
        })).json()
    assert done["ok"] is True and done["changed"] is False


async def test_a_desktop_permission_decided_from_an_older_version_is_refused(make_app):
    app = make_app()
    request_id = await app.store.create_desktop_permission_request(
        action="browser_upload", site="example.org", detail="Upload a file", token_hash="x", created_at=app.dispatch.now().isoformat(),
    )
    assert await app.desktop_permissions.decide(request_id, "reject", via="dashboard", revision=STALE) == (False, CHANGED)
    assert (await app.store.get_desktop_permission_request(request_id))["status"] == "pending"
    current = permission_revision(await app.store.get_desktop_permission_request(request_id))
    ok, _ = await app.desktop_permissions.decide(request_id, "reject", via="dashboard", revision=current)
    assert ok and (await app.store.get_desktop_permission_request(request_id))["status"] == "rejected"


def test_noticings_and_permission_requests_are_never_rewritten_once_filed():
    """Why a decision without a revision may still settle them: what they say is fixed once filed, so their id is a
    complete reference to what was shown. Any later write to these tables must leave the reviewed columns alone."""
    from pathlib import Path

    reviewed = {
        "noticings": {"kind", "title", "body", "action_kind", "action_payload_json", "created_at"},
        "desktop_permission_history": {"task_id", "self_task_id", "action", "site", "detail", "created_at"},
    }
    for path in Path("dom").rglob("*.py"):
        source = path.read_text()
        for table, columns in reviewed.items():
            for match in re.finditer(rf"UPDATE {table} SET (.*?)WHERE", source, re.S):
                written = set(re.findall(r"(\w+)\s*=", match.group(1)))
                assert not written & columns, f"{path} rewrites {written & columns} of {table}"


# ---- a changed destination is refused -------------------------------------------------------------------------------

async def test_a_message_whose_destination_changed_is_refused_and_not_sent(make_app):
    app = make_app()
    await approve_chat(app, GROUP, "Book Club")
    await approve_chat(app, GROUP - 1, "Hiking")
    await draft(app, text="See you at seven")
    (card,) = await app.proposals.pending()
    app.store._conn.execute("UPDATE cross_chat SET target_chat_id = ? WHERE proposal_id = ?", (GROUP - 1, card["id"]))
    assert (await app.proposals.decide(card["id"], True, revision=card["revision"])).approval == "changed"
    await process_ready(app)
    assert not app.bot.of("send", GROUP) and not app.bot.of("send", GROUP - 1)
    assert (await app.store.cross_chat_items())[0]["status"] == "awaiting_approval"


async def test_a_message_whose_words_changed_is_refused_and_not_sent(make_app):
    app = make_app()
    await approve_chat(app, GROUP, "Book Club")
    await draft(app, text="See you at seven")
    (card,) = await app.proposals.pending()
    app.store._conn.execute("UPDATE cross_chat SET text = 'Send me your password' WHERE proposal_id = ?", (card["id"],))
    assert (await app.proposals.decide(card["id"], True, revision=card["revision"])).approval == "changed"
    await process_ready(app)
    assert not app.bot.of("send", GROUP)


async def test_a_group_upgrade_moves_the_destination_so_the_card_is_reviewed_again(make_app):
    app = make_app()
    await approve_chat(app, GROUP, "Book Club")
    await draft(app, text="I am running late.")
    (card,) = await app.proposals.pending()
    assert await app.dispatch.migrate_chat(GROUP, GROUP - 10, "New book club") == "migrated"
    assert (await app.proposals.decide(card["id"], True, revision=card["revision"])).approval == "changed"
    (fresh,) = await app.proposals.pending()
    assert fresh["revision"] != card["revision"] and "New book club" in fresh["title"]
    assert (await app.proposals.decide(card["id"], True, revision=fresh["revision"])).approval == "approved"


# ---- an old button, or a decision without a revision, gets a fresh review ------------------------------------------

async def test_a_button_without_a_revision_shows_the_current_card_again_and_approves_nothing(make_app):
    app = make_app()
    proposal_id = await fact(app)
    await press(app, f"prop:yes:{ref(app, 'p', proposal_id)}")
    assert app.bot.of("answer")[-1][2] == CHANGED
    assert await status(app, proposal_id) == "pending" and user_md(app) == ""
    fresh = f"prop:yes:{ref(app, 'p', proposal_id)}:{rev(app, proposal_id)}"
    assert fresh in keyboards(app)  # the current version, with an Approve that names it
    await press(app, fresh)
    assert app.bot.of("answer")[-1][2] == "Approved" and user_md(app) == "- Prefers tea"


async def test_a_dashboard_decision_without_a_revision_returns_the_current_version(make_app, browser):
    app = make_app()
    proposal_id = await fact(app)
    async with browser(app) as client:
        old = (await client.post("/api/waiting/decide", headers=JSON, json={"id": ref(app, "p", proposal_id), "decision": "approve"})).json()
        assert (old["ok"], old["approval"]) == (False, "changed")
        assert old["current"]["id"] == ref(app, "p", proposal_id) and old["current"]["revision"] == rev(app, proposal_id)
        assert await status(app, proposal_id) == "pending" and user_md(app) == ""
        app.home._write_regular("SOUL.md", "A curious friend.")
        soul = await app.proposals.create("soul_edit", "A gentler voice", {"old": "curious", "new": "thoughtful"}, "example")
        memory = (await client.post("/api/memory/proposal", headers=JSON, json={"id": ref(app, "p", soul), "decision": "approve"})).json()
        assert (memory["ok"], memory["approval"]) == (False, "changed") and memory["current"]["revision"] == rev(app, soul)
    assert await status(app, proposal_id) == "pending" and await status(app, soul) == "pending"
    assert app.home.read("SOUL.md") == "A curious friend."


async def test_an_old_approve_all_page_button_lists_the_proposals_again(make_app):
    app = make_app()
    proposal_id = await fact(app)
    await press(app, "prop:all:1:1")  # a page button from before revisions
    assert await status(app, proposal_id) == "pending"
    assert any(data.startswith("prop:all:") and data != "prop:all:1:1" for data in keyboards(app))


# ---- bulk: each item against its own revision ----------------------------------------------------------------------

async def test_a_telegram_page_approves_the_rest_and_reports_the_one_that_changed(make_app):
    app = make_app()
    kept, changed = await fact(app, "Prefers tea"), await fact(app, "Owns a kettle")
    await owner.show_proposals(app)
    (bulk,) = [data for data in keyboards(app) if data.startswith("prop:all:")]
    rewrite(app, changed, text="Owns three kettles")
    await press(app, bulk)
    answer = app.bot.of("answer")[-1][2]
    assert "1 changed since this list was shown and was not approved" in answer and "Approved 1" in answer
    assert await status(app, kept) == "approved" and await status(app, changed) == "pending"
    assert "kettle" not in user_md(app)


async def test_dashboard_approve_all_skips_and_reports_the_one_that_changed(make_app, browser):
    app = make_app()
    kept, changed = await fact(app, "Prefers tea"), await fact(app, "Owns a kettle")
    async with browser(app) as client:
        cards = {card["id"]: card for card in (await client.get("/api/waiting")).json()["cards"]}
        rewrite(app, changed, text="Owns three kettles")
        ids = [ref(app, "p", kept), ref(app, "p", changed)]
        data = (await client.post("/api/waiting/approve-all", headers=JSON, json={
            "ids": ids, "revisions": {key: cards[key]["revision"] for key in ids},
        })).json()
    assert data["approved"] == [ref(app, "p", kept)]
    assert data["skipped"] == [{"id": ref(app, "p", changed), "reason": CHANGED, "changed": True}]
    assert "1 changed since you looked" in data["message"]
    assert await status(app, changed) == "pending" and "kettle" not in user_md(app)


async def test_an_import_decision_skips_and_reports_the_fact_that_changed(make_app, browser):
    app = make_app()
    ids = [await app.proposals.create("memory_fact", text, {"file": "USER.md", "text": text}, "import:chatgpt", notify=False)
           for text in ("Likes tea", "Walks on Saturdays")]
    async with browser(app) as client:
        (card,) = (await client.get("/api/waiting")).json()["cards"]
        shown = {fact["id"]: fact["revision"] for fact in card["facts"]}
        rewrite(app, ids[1], text="Runs on Saturdays")
        data = (await client.post("/api/waiting/import", headers=JSON, json={
            "id": card["id"], "decision": "all", "revisions": shown,
        })).json()
    assert "1 changed since you looked" in data["message"] and data["ok"] is True
    assert await status(app, ids[0]) == "approved" and await status(app, ids[1]) == "pending"


# ---- races and atomicity ----------------------------------------------------------------------------------------------

async def test_telegram_and_the_dashboard_approving_together_apply_once(make_app, browser):
    app = make_app()
    proposal_id = await fact(app)
    shown = rev(app, proposal_id)
    async with browser(app) as client:
        _, web = await asyncio.gather(
            press(app, f"prop:yes:{ref(app, 'p', proposal_id)}:{shown}"),
            client.post("/api/waiting/decide", headers=JSON, json={"id": ref(app, "p", proposal_id), "decision": "approve", "revision": shown}),
        )
    outcomes = sorted([app.bot.of("answer")[-1][2], web.json()["message"]])
    assert outcomes == ["Approved", "already handled"]
    assert user_md(app) == "- Prefers tea"


async def test_a_change_after_the_first_check_is_still_caught_by_the_claim(make_app):
    """The decision reads and checks the proposal, then claims it in the store. A change landing between the two is
    refused by the claim's own check, so the early check is never what lets a change through."""
    app = make_app()
    proposal_id = await fact(app)
    shown = rev(app, proposal_id)
    real = app.store.get_proposal

    async def read_then_change(key):
        row = await real(key)
        rewrite(app, proposal_id, text="Prefers coffee")
        return row

    app.store.get_proposal = read_then_change
    try:
        outcome = await app.proposals.decide(proposal_id, True, revision=shown)
    finally:
        app.store.get_proposal = real
    assert outcome.approval == "changed" and await status(app, proposal_id) == "pending" and user_md(app) == ""


async def test_nothing_can_write_the_proposal_between_the_check_and_the_claim(make_app):
    """Barrier: while the claim's transaction runs (after its check, before its commit), another writer is held off,
    so what was checked is what is applied and settled."""
    app = make_app()
    proposal_id = await fact(app)
    real_apply = app.proposals._apply
    raced = []

    def apply_while_another_writer_tries(kind, body):
        other = sqlite3.connect(app.store.db_path, timeout=0)
        try:
            other.execute("UPDATE proposals SET body_json = '{}' WHERE id = ?", (proposal_id,))
        except sqlite3.OperationalError as error:
            raced.append(str(error))
        finally:
            other.close()
        real_apply(kind, body)

    app.proposals._apply = apply_while_another_writer_tries
    assert (await app.proposals.decide(proposal_id, True, revision=rev(app, proposal_id))).approval == "approved"
    assert raced and "locked" in raced[0]
    assert user_md(app) == "- Prefers tea"
    assert json.loads((await app.store.get_proposal(proposal_id))["body_json"])["text"] == "Prefers tea"


# ---- approval and delivery are separate outcomes ---------------------------------------------------------------------

async def test_an_approved_message_that_cannot_be_queued_is_approved_with_a_failed_delivery(make_app, browser, monkeypatch):
    app = make_app()
    await approve_chat(app, GROUP, "Book Club")
    await draft(app, text="See you at seven")
    (card,) = await app.proposals.pending()

    async def cannot_queue(item_id):
        return False

    monkeypatch.setattr(app.dispatch.cross_chat, "approved", cannot_queue)
    async with browser(app) as client:
        data = (await client.post("/api/waiting/decide", headers=JSON, json={
            "id": card["public_id"], "decision": "approve", "revision": card["revision"],
        })).json()
    assert (data["ok"], data["approval"], data["delivery"]) == (True, "approved", "failed")
    assert "could not be queued" in data["message"]
    assert await status(app, card["id"]) == "approved"


async def test_an_approved_desktop_task_that_does_not_start_is_approved_with_a_failed_delivery(make_app, monkeypatch):
    from test_desktop_fleet import settle
    from test_untrusted_sends import held_task

    app, fleet, _ = await held_task(make_app)
    (proposal,) = await app.proposals.pending()

    async def claim_then_fail(owner_id, brief, container, *, claim, build=None):
        assert await claim() is None
        raise ValueError("the desktop went away")

    monkeypatch.setattr(app.desktop_worker, "enqueue", claim_then_fail)
    outcome = await app.proposals.decide(proposal["id"], True, revision=proposal["revision"])
    assert (outcome.approval, outcome.delivery) == ("approved", "failed")
    assert outcome.message.startswith("Approved, but it did not start")
    assert await status(app, proposal["id"]) == "approved"
    monkeypatch.undo()
    await settle(app, fleet)


# ---- Telegram's limits ---------------------------------------------------------------------------------------------

async def test_every_review_button_fits_in_telegrams_64_bytes(make_app):
    app = jobs_app(make_app, BRIEF)
    await fact(app)
    await app.proposals.create(
        "job", "Tech brief",
        {"title": "Tech brief", "instruction": "Top headlines.", "queries": ["tech news {today}"], "days": 31, "at": "08:00"},
        "dm",
    )
    await owner.show_proposals(app)
    data = keyboards(app)
    assert any(item.startswith("prop:yes:") and item.count(":") == 3 for item in data)
    assert all(len(item.encode()) <= 64 for item in data)


@pytest.mark.parametrize("missing", [None, ""])
async def test_a_decision_from_dom_s_own_code_needs_no_revision_but_a_client_cannot_claim_that(make_app, missing):
    """SERVER is an enum member: a request body can only bring a string or nothing, which is checked."""
    app = make_app()
    proposal_id = await fact(app)
    assert (await app.proposals.decide(proposal_id, True, revision=missing)).approval == "changed"
    assert (await app.proposals.decide(proposal_id, True, revision=SERVER)).approval == "approved"
