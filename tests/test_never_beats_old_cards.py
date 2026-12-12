"""Never means never, even for a card already waiting in the owner's DM (K2 PR 1, dom/desktop/permissions.py).

Setting a kind (or a site) to Never closes its open cards; an approval re-reads the policy inside the transaction that
claims it, so a stale Allow once or Allow always is refused and never overwrites the Never; each perform point checks
once more right before it runs; and the cards a restart expires are summed up in one line of the owner's DM history."""

import asyncio
import json

from dom.desktop.permissions import NEVER_LABEL, SET_TO_NEVER
from dom.google_tools import _calendar
from dom.telegram.handlers import handle_callback
from test_credentials_and_permissions import _wait_for_pending_perm
from test_desktop_worker import call, wait_task, worker_for
from test_google import callback, owner_ctx, pending, ready, settle, setup  # noqa: F401  (setup: the fixture)
from test_guest_desktop import SAY, approve, cards, guest_app, quick, request, settled  # noqa: F401  (quick: autouse)
from test_selfwork import NOTES, planned, self_app, status
from tghelpers import GROUP, OWNER


async def owner_events(app) -> list[str]:
    return [row[0] for row in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]


def settled_labels(app) -> list[str]:
    return [b.text for call_ in app.bot.of("markup") for row in call_[3].inline_keyboard for b in row]


async def ask(app, action, site=""):
    """Open an owner card for `action` at the gate and return the waiting task and its pending request."""
    waiting = asyncio.create_task(app.desktop_permissions.request_approval(action=action, site=site, detail="test"))
    return waiting, await _wait_for_pending_perm(app)


async def request_status(app, request_id) -> str:
    return (await app.store.get_desktop_permission_request(request_id))["status"]


# ---- 1. a stale Allow always: refused, nothing runs, the policy stays Never ----------------------------------------


async def test_never_closes_an_open_google_card_and_its_allow_always_tap_does_nothing(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await _calendar({"action": "add", "title": "Dentist", "start": "2099-03-02T15:00"}, owner_ctx(app))
    row = await pending(app)
    card = app.bot.of("send", OWNER)[-1]
    always = next(b.callback_data for r in card[3]["reply_markup"].inline_keyboard for b in r if ":always:" in (b.callback_data or ""))

    await app.desktop_permissions.set_policy("calendar_add", "never")
    assert await request_status(app, row["id"]) == "cancelled"
    assert settled_labels(app)[-1] == NEVER_LABEL  # the card's buttons are gone, and it says why

    await handle_callback(app, callback(always))  # the old button, tapped anyway
    await settle(app)
    assert not fake.sent("POST", "/events")
    assert (await app.desktop_permissions.get_policies())["calendar_add"] == "never"


async def test_a_never_written_while_the_card_waits_refuses_allow_always_in_the_claim(setup):
    """The race set_policy's cancel cannot close: Never lands after the card is listed but before the tap's claim."""
    app, fake, _ = await ready(setup, "calendar_write")
    await _calendar({"action": "add", "title": "Dentist", "start": "2099-03-02T15:00"}, owner_ctx(app))
    row = await pending(app)
    await app.store.set_desktop_action_policy("calendar_add", "never", "2099-01-01T00:00:00+00:00")  # no cancel ran

    assert await app.desktop_permissions.decide(row["id"], "always", via="dashboard") == (False, SET_TO_NEVER)
    await settle(app)
    assert not fake.sent("POST", "/events")
    assert (await app.desktop_permissions.get_policies())["calendar_add"] == "never"
    assert await request_status(app, row["id"]) == "cancelled"
    assert "was cancelled; nothing changed" in "\n".join(await owner_events(app))


async def test_a_stale_allow_always_on_background_work_never_writes_allow(make_app):
    app = make_app()
    await app.desktop_permissions.set_policy("background_work", "ask")
    waiting, row = await ask(app, "background_work")
    await app.store.set_desktop_action_policy("background_work", "never", "2099-01-01T00:00:00+00:00")
    assert await app.desktop_permissions.decide(row["id"], "always", via="dashboard") == (False, SET_TO_NEVER)
    assert await asyncio.wait_for(waiting, 2) == "cancelled"
    assert (await app.desktop_permissions.get_policies())["background_work"] == "never"


async def test_a_stale_allow_always_never_writes_a_site_rule_under_a_global_never(make_app):
    app = make_app()
    await app.desktop_permissions.set_policy("download", "ask")
    waiting, row = await ask(app, "download", "files.example.org")
    await app.store.set_desktop_action_policy("download", "never", "2099-01-01T00:00:00+00:00")
    assert await app.desktop_permissions.decide(row["id"], "always", via="dashboard") == (False, SET_TO_NEVER)
    assert await asyncio.wait_for(waiting, 2) == "cancelled"
    assert await app.store.list_desktop_site_permissions() == []
    assert await app.desktop_permissions.resolve("download", "files.example.org") == "never"


# ---- 2. guest desktop: no day pass, no task ---------------------------------------------------------------------------


async def test_a_guest_card_approved_after_never_starts_no_task_and_gives_no_pass(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    await request(app)
    row = await cards(app)
    await app.desktop_permissions.set_policy("guest_desktop", "never")
    assert await request_status(app, row["id"]) == "cancelled"
    assert (await app.desktop_permissions.decide(row["id"], "once", via="dashboard"))[0] is False
    await settled(app)  # the chat hears its vague no
    assert await app.store.desktop_tasks(OWNER) == []
    assert await app.guest_desktop.session_grant(GROUP) is None


async def test_a_guest_desktop_set_to_never_after_the_tap_starts_nothing(make_app, monkeypatch):
    app = guest_app(make_app, SAY)
    await approve(app)
    perms, asked = app.desktop_permissions, app.desktop_permissions.request_approval

    async def then_never(**kwargs):
        outcome = await asked(**kwargs)
        await perms.set_policy("guest_desktop", "never")  # between the approval and the enqueue
        return outcome

    monkeypatch.setattr(perms, "request_approval", then_never)
    await request(app)
    row = await cards(app)
    assert (await perms.decide(row["id"], "once", via="dashboard"))[0] is True
    await settled(app)
    assert await app.store.desktop_tasks(OWNER) == []
    assert await app.guest_desktop.session_grant(GROUP) is None
    assert any("was approved but not run" in text for text in await owner_events(app))


# ---- 3. Never, then a plain Approve: refused --------------------------------------------------------------------------


async def test_background_work_set_to_never_closes_its_card_and_a_late_approve_runs_nothing(make_app):
    app = self_app(make_app, call("finish", result="Done"))
    await app.desktop_permissions.set_policy("background_work", "ask")
    [task] = await planned(app, NOTES)
    await app.self_work.tick()
    row = await _wait_for_pending_perm(app)
    await app.desktop_permissions.set_policy("background_work", "never")
    assert (await app.desktop_permissions.decide(row["id"], "once", via="dashboard"))[0] is False
    await asyncio.wait_for(app.self_work._job, 2)
    assert (await status(app, task["id"]))["status"] == "refused"
    assert app.client.requests == []  # the task never started


async def test_a_never_written_while_the_card_waits_refuses_allow_once(make_app):
    app = make_app()
    waiting, row = await ask(app, "fill_login", "bank.example.org")
    await app.store.set_desktop_action_policy("fill_login", "never", "2099-01-01T00:00:00+00:00")
    assert await app.desktop_permissions.decide(row["id"], "once", via="dashboard") == (False, SET_TO_NEVER)
    assert await asyncio.wait_for(waiting, 2) == "cancelled"
    # a Reject is still taken: it only ever says no
    waiting, row = await ask(app, "download", "files.example.org")
    await app.store.set_desktop_action_policy("download", "never", "2099-01-01T00:00:00+00:00")
    assert (await app.desktop_permissions.decide(row["id"], "reject", via="dashboard"))[0] is True
    assert await asyncio.wait_for(waiting, 2) == "rejected"


async def test_a_site_never_closes_only_that_sites_cards(make_app):
    app = make_app()
    first, kept = await ask(app, "download", "files.example.org")
    second = asyncio.create_task(app.desktop_permissions.request_approval(action="download", site="other.example.org", detail="x"))
    async with asyncio.timeout(2):
        while len(await app.store.pending_desktop_permission_requests()) < 2:
            await asyncio.sleep(0.005)
    await app.desktop_permissions.set_site_rule("other.example.org", "download", "never")
    assert await asyncio.wait_for(second, 2) == "cancelled"
    assert not first.done() and await request_status(app, kept["id"]) == "pending"
    assert (await app.desktop_permissions.decide(kept["id"], "once", via="dashboard"))[0] is True
    assert await asyncio.wait_for(first, 2) == "allowed_once"


# ---- 4. precedence: a site Allow beats a global Never -------------------------------------------------------------


async def test_a_site_allow_over_a_global_never_still_approves(make_app):
    app = make_app()
    perms = app.desktop_permissions
    await perms.set_policy("download", "ask")
    await perms.set_site_rule("files.example.org", "download", "allow")
    await perms.set_site_rule("files.example.org", "download", "ask")  # asked on this site, for now
    waiting, row = await ask(app, "download", "files.example.org")
    await perms.set_site_rule("files.example.org", "download", "allow")
    await perms.set_policy("download", "never")  # global Never: this site's own rule still wins
    assert await request_status(app, row["id"]) == "pending"
    ok, _ = await perms.decide(row["id"], "always", via="dashboard")
    assert ok and await asyncio.wait_for(waiting, 2) == "allowed_always"
    assert await perms.resolve("download", "files.example.org") == "allow"
    assert await perms.resolve("download", "elsewhere.example.org") == "never"


# ---- 5. changed between the approval and the action: not performed --------------------------------------------------


async def test_a_google_action_set_to_never_after_the_tap_does_not_run(make_app):
    app = make_app()
    perms, ran = app.desktop_permissions, []

    async def perform(background: bool) -> str:
        ran.append(background)
        return "done"

    async def guard() -> None:  # checked right before the action: the owner turns it off at that moment
        await app.store.set_desktop_action_policy("doc_create", "never", "2099-01-01T00:00:00+00:00")

    out = await perms.run_governed("doc_create", detail="Notes", lines=["Notes"], perform=perform, guard=guard)
    assert "Asked the owner" in out
    row = await _wait_for_pending_perm(app)
    assert (await perms.decide(row["id"], "always", via="dashboard"))[0] is True
    await asyncio.gather(*list(app.dispatch._tasks), return_exceptions=True)
    assert ran == []
    assert (await perms.get_policies())["doc_create"] == "never"  # Allow always did not overwrite it
    assert any("was approved but not run: it is set to Never now" in text for text in await owner_events(app))


async def test_an_approved_desktop_step_set_to_never_meanwhile_does_not_run(make_app, monkeypatch):
    app = make_app()
    perms, asked = app.desktop_permissions, app.desktop_permissions.request_approval
    await perms.set_policy("download", "ask")

    async def then_never(**kwargs):
        outcome = await asked(**kwargs)
        await app.store.set_desktop_action_policy("download", "never", "2099-01-01T00:00:00+00:00")
        return outcome

    monkeypatch.setattr(perms, "request_approval", then_never)
    worker = await worker_for(
        app,
        call("finish", result="Here is the file", files=["/tmp/report.pdf"]),
        call("finish", result="Could not download."),
        {"content": '{"bubbles":[{"text":"ok"}]}'},
    )
    worker.sandbox.url = "https://files.example.org/doc"
    await worker.enqueue(OWNER, "Get PDF")
    row = await _wait_for_pending_perm(app)
    assert (await perms.decide(row["id"], "once", via="dashboard"))[0] is True
    await wait_task(worker)
    assert "is set to never on files.example.org" in json.dumps(app.client.requests).lower()
    assert not app.bot.of("document", OWNER)
    assert any("was approved but not run" in text for text in await owner_events(app))


async def test_an_approved_self_task_set_to_never_before_it_starts_does_not_run(make_app):
    app = self_app(make_app, call("finish", result="Done"))
    await app.desktop_permissions.set_policy("background_work", "ask")
    [task] = await planned(app, NOTES)
    await app.self_work.tick()
    row = await _wait_for_pending_perm(app)
    assert (await app.desktop_permissions.decide(row["id"], "once", via="dashboard"))[0] is True
    await asyncio.wait_for(app.self_work._job, 2)
    assert (await status(app, task["id"]))["status"] == "done"  # the control: approved and unchanged, it runs

    again = self_app(make_app, call("finish", result="Done"))
    perms, asked = again.desktop_permissions, again.desktop_permissions.request_approval
    await perms.set_policy("background_work", "ask")

    async def then_never(**kwargs):
        outcome = await asked(**kwargs)
        await again.store.set_desktop_action_policy("background_work", "never", "2099-01-01T00:00:00+00:00")
        return outcome

    perms.request_approval = then_never
    [task] = await planned(again, NOTES)
    await again.self_work.tick()
    row = await _wait_for_pending_perm(again)
    assert (await perms.decide(row["id"], "once", via="dashboard"))[0] is True
    await asyncio.wait_for(again.self_work._job, 2)
    assert (await status(again, task["id"]))["status"] == "refused"
    assert again.client.requests == []


# ---- 6. restart expiry: one owner event ------------------------------------------------------------------------------


async def test_cards_a_restart_expires_are_summed_up_in_one_owner_event(make_app):
    app = make_app()
    for site in ("a.example.org", "b.example.org"):
        await app.desktop_permissions.open_request(action="download", site=site, detail="x")
    before = await owner_events(app)
    assert await app.desktop_permissions.expire_pending() == 2
    added = (await owner_events(app))[len(before):]
    assert added == ["2 permission requests expired when Dom restarted; nothing they asked was done."]
    assert await app.desktop_permissions.expire_pending() == 0  # nothing left: no line at all
    assert (await owner_events(app))[len(before):] == added
