"""Never means never, even for a card already waiting in the owner's DM (K2 PR 1, dom/desktop/permissions.py).

Setting a kind (or a site) to Never closes its open cards; an approval re-reads the policy inside the transaction that
claims it, so a stale Allow once or Allow always is refused and never overwrites the Never; each perform point checks
once more right before it runs; and the cards a restart expires are summed up in one line of the owner's DM history."""

import asyncio
import json

import pytest

from dom import allowances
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


async def ask(app, action, site="", detail="test", **kwargs):
    """Open an owner card for `action` at the gate and return the waiting task and its pending request."""
    waiting = asyncio.create_task(app.desktop_permissions.request_approval(action=action, site=site, detail=detail, **kwargs))
    return waiting, await _wait_for_pending_perm(app)


async def request_status(app, request_id) -> str:
    return (await app.store.get_desktop_permission_request(request_id))["status"]


async def waiting_download(app):
    """A desktop task that finishes with a file, stopped at its download card. Returns the worker and the card."""
    worker = await worker_for(
        app,
        call("finish", result="Here is the file", files=["/tmp/report.pdf"]),
        call("finish", result="Could not download."),
        {"content": '{"bubbles":[{"text":"ok"}]}'},
    )
    worker.sandbox.url = "https://files.example.org/doc"
    await worker.enqueue(OWNER, "Get PDF")
    return worker, await _wait_for_pending_perm(app)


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
    worker, row = await waiting_download(app)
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


# ---- review follow-ups: nothing saved after the action overrides what the owner set meanwhile -------------------------


async def governed(app, action, perform, **options):
    """Run `action` under Ask at the gate with an always-passing guard, and return its pending request."""
    async def guard() -> None:
        return None

    out = await app.desktop_permissions.run_governed(
        action, detail="Notes", lines=["Notes"], perform=perform, guard=guard, **options,
    )
    assert "Asked the owner" in out
    return await _wait_for_pending_perm(app)


async def finish(app) -> None:
    await asyncio.gather(*list(app.dispatch._tasks), return_exceptions=True)


@pytest.mark.parametrize("meanwhile", ["never", "ask"])
async def test_allow_always_saved_after_running_never_overwrites_what_the_owner_set_while_it_ran(make_app, meanwhile):
    app = make_app()
    perms = app.desktop_permissions

    async def perform(background: bool) -> str:
        app.dispatch.now.advance(seconds=1)  # the owner changes it a moment after the tap, while it runs
        await perms.set_policy("doc_create", meanwhile)
        return "done"

    row = await governed(app, "doc_create", perform)
    assert (await perms.decide(row["id"], "always", via="dashboard"))[0] is True
    await finish(app)
    assert (await perms.get_policies())["doc_create"] == meanwhile


async def test_allow_always_saved_after_running_still_sticks_when_nothing_changed(make_app):
    app = make_app()
    perms = app.desktop_permissions
    await perms.set_policy("doc_create", "ask")

    async def perform(background: bool) -> str:
        return "done"

    row = await governed(app, "doc_create", perform)
    app.dispatch.now.advance(seconds=5)
    assert (await perms.decide(row["id"], "always", via="dashboard"))[0] is True
    await finish(app)
    assert (await perms.get_policies())["doc_create"] == "allow"


async def test_invites_chosen_on_the_card_are_not_allowed_when_the_action_became_never_while_it_ran(make_app):
    app = make_app()
    perms = app.desktop_permissions

    async def perform(background: bool) -> str:
        await app.store.set_desktop_action_policy("calendar_add", "never", "2099-01-01T00:00:00+00:00")
        return "added"

    row = await governed(app, "calendar_add", perform, always_ask=True, invitees=["pat@example.org"])
    assert (await perms.decide(row["id"], "invites", via="dashboard"))[0] is True
    await finish(app)
    assert not await app.store.pac_read(allowances.allowed, "calendar_invite", "", "pat@example.org")
    assert "Invites were not allowed: Add a calendar event is set to Never now." in await owner_events(app)


async def test_invite_allowances_are_not_written_when_never_is_set_between_the_checks_and_the_write(make_app):
    """The Never check is part of the write's own transaction, so a Never set after the guard passed leaves nothing."""
    app = make_app()
    perms = app.desktop_permissions

    async def guard() -> None:
        return None

    real_pac_tx = app.store.pac_tx

    async def never_lands_first(fn, *args, **kwargs):
        await app.store.set_desktop_action_policy("calendar_add", "never", "2099-01-01T00:00:00+00:00")
        return await real_pac_tx(fn, *args, **kwargs)

    app.store.pac_tx = never_lands_first
    await perms._allow_invites("calendar_add", ["pat@example.org"], guard)
    assert not await app.store.pac_read(allowances.allowed, "calendar_invite", "", "pat@example.org")
    assert "Invites were not allowed: Add a calendar event is set to Never now." in await owner_events(app)


async def test_a_malformed_allowance_address_refuses_the_approval_and_leaves_the_card_pending(make_app):
    app = make_app()
    perms = app.desktop_permissions
    waiting, row = await ask(app, "type_secret", "keys.example.org", detail="openai", allowance=("openai", "keys.example.org"))
    perms._allowances[row["id"]] = ("", "keys.example.org")  # an allowance that cannot be made
    approved, message = await perms.decide(row["id"], "always", via="dashboard")
    assert approved is False and message == "the allowance for this one is not valid, so nothing was saved"
    assert await request_status(app, row["id"]) == "pending" and not waiting.done()
    assert await perms.decide(row["id"], "reject", via="dashboard") == (True, "❌ Rejected")  # still decidable
    assert await asyncio.wait_for(waiting, 2) == "rejected"


async def test_a_card_made_with_a_malformed_allowance_offers_no_always(make_app):
    app = make_app()
    perms = app.desktop_permissions
    waiting, row = await ask(app, "type_secret", "keys.example.org", detail="openai", allowance=("", "keys.example.org"))
    assert row["id"] not in perms._allowances  # never kept, so the card has nothing to make
    buttons = [b.callback_data for send in app.bot.of("send", OWNER) for r in send[3]["reply_markup"].inline_keyboard for b in r]
    assert any(":once:" in data for data in buttons) and any(":reject:" in data for data in buttons)
    assert not any(":always:" in data for data in buttons)
    approved, _ = await perms.decide(row["id"], "always", via="dashboard")  # a stale tap on "Always" runs once, saves nothing
    assert approved is True and await asyncio.wait_for(waiting, 2) == "allowed_once"
    assert not await app.store.pac_read(allowances.allowed, "site_secret", "", "keys.example.org")


async def test_a_type_secret_allowance_is_refused_with_its_claim_under_never(make_app):
    app = make_app()
    perms = app.desktop_permissions
    waiting, row = await ask(app, "type_secret", "keys.example.org", detail="openai", allowance=("openai", "keys.example.org"))
    await app.store.set_desktop_action_policy("type_secret", "never", "2099-01-01T00:00:00+00:00")
    assert await perms.decide(row["id"], "always", via="dashboard") == (False, SET_TO_NEVER)
    assert await asyncio.wait_for(waiting, 2) == "cancelled"
    assert not await app.store.pac_read(allowances.allowed, "site_secret", "openai", "keys.example.org")


async def test_a_type_secret_allowance_is_made_with_its_claim(make_app):
    app = make_app()
    perms = app.desktop_permissions
    waiting, row = await ask(app, "type_secret", "keys.example.org", detail="openai", allowance=("openai", "keys.example.org"))
    assert (await perms.decide(row["id"], "always", via="dashboard"))[0] is True
    assert await asyncio.wait_for(waiting, 2) == "allowed_always"
    assert await app.store.pac_read(allowances.allowed, "site_secret", "openai", "keys.example.org")


async def test_a_telegram_tap_refused_for_never_says_so(setup):
    app, fake, _ = await ready(setup, "calendar_write")
    await _calendar({"action": "add", "title": "Dentist", "start": "2099-03-02T15:00"}, owner_ctx(app))
    await pending(app)
    card = app.bot.of("send", OWNER)[-1]
    once = next(b.callback_data for r in card[3]["reply_markup"].inline_keyboard for b in r if ":once:" in (b.callback_data or ""))
    await app.store.set_desktop_action_policy("calendar_add", "never", "2099-01-01T00:00:00+00:00")
    await handle_callback(app, callback(once))
    await settle(app)
    assert [c[2] for c in app.bot.calls if c[0] == "answer"][-1] == "It is set to Never now"
    assert not fake.sent("POST", "/events")


# ---- review follow-ups: wording, the guest day pass, clearing site allows, no owner ------------------------------------


async def test_a_desktop_step_whose_card_never_closed_tells_the_worker_it_was_cancelled(make_app):
    app = make_app()
    await app.desktop_permissions.set_policy("download", "ask")
    worker, row = await waiting_download(app)
    await app.desktop_permissions.set_policy("download", "never")
    await wait_task(worker)
    assert await request_status(app, row["id"]) == "cancelled"
    sent = json.dumps(app.client.requests)
    assert "Permission request for download was cancelled." in sent and "Owner rejected" not in sent


async def test_a_self_task_whose_card_never_closed_says_approval_was_cancelled(make_app):
    app = self_app(make_app, call("finish", result="Done"))
    await app.desktop_permissions.set_policy("background_work", "ask")
    [task] = await planned(app, NOTES)
    await app.self_work.tick()
    await _wait_for_pending_perm(app)
    await app.desktop_permissions.set_policy("background_work", "never")
    await asyncio.wait_for(app.self_work._job, 2)
    row = await status(app, task["id"])
    assert (row["status"], row["error"]) == ("refused", "Approval was cancelled.")


async def test_no_day_pass_is_granted_while_guest_desktop_is_never(make_app):
    app = guest_app(make_app)
    await app.desktop_permissions.set_policy("guest_desktop", "never")
    assert await app.guest_desktop.grant_day_pass(GROUP) is None
    assert await app.guest_desktop.session_grant(GROUP) is None
    await app.desktop_permissions.set_policy("guest_desktop", "ask")
    assert await app.guest_desktop.grant_day_pass(GROUP) is not None


async def test_clearing_site_allows_closes_the_cards_a_global_never_now_governs(make_app):
    app = make_app()
    perms = app.desktop_permissions
    await perms.set_site_rule("files.example.org", "download", "allow")
    waiting, row = await ask(app, "download", "files.example.org")
    await perms.set_policy("download", "never")
    assert await request_status(app, row["id"]) == "pending"  # its own Allow still governs it
    assert await perms.clear_site_allows("download") == 1
    assert await asyncio.wait_for(waiting, 2) == "cancelled"
    assert settled_labels(app)[-1] == NEVER_LABEL


async def test_a_restart_with_no_owner_yet_expires_cards_without_an_owner_event(make_app):
    app = make_app()
    await app.desktop_permissions.open_request(action="download", site="a.example.org", detail="x")
    app.store.owner_id = None  # "No owner yet" (dom/cli.py)
    before = await owner_events(app)
    assert await app.desktop_permissions.expire_pending() == 1
    assert await owner_events(app) == before


# ---- an expiry settles only the card it expired ---------------------------------------------------------------------


async def test_a_cancelled_wait_expires_the_request_and_settles_its_card(make_app):
    app = make_app()
    waiting, row = await ask(app, "visit_site", site="example.org")
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert await request_status(app, row["id"]) == "expired"
    assert settled_labels(app)[-1] == "Expired"


async def test_an_expiry_that_lost_to_a_decision_neither_relabels_the_card_nor_wins(make_app):
    app = make_app()
    waiting, row = await ask(app, "visit_site", site="example.org")
    decided = await app.store.decide_desktop_permission_request(
        row["id"], "rejected", "dashboard", app.desktop_permissions._now())
    assert decided
    before = settled_labels(app)
    assert await app.desktop_permissions._expire_or_committed(row["id"]) == "rejected"
    assert settled_labels(app) == before and await request_status(app, row["id"]) == "rejected"
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert settled_labels(app) == before
