"""The owner can ask for a computer while the action itself still waits on a card."""

import asyncio

import pytest

from dom.config import DesktopHost
from dom.desktop.client import SandboxError
from dom.review import SERVER
from dom.tools import START_DESKTOP_TASK
from dom.turn_ledger import HELD_TASK_RESULT
from test_desktop_fleet import active, fleet_for, settle
from test_untrusted_sends import dm_ctx
from tghelpers import OWNER

REQUEST = "Can you play example.org?"
TASK = {"brief": "Play the puzzle at https://example.org."}


async def propose(app, fleet, *, texts=(REQUEST,), unread=True, **extra):
    await app.store.set_chat_auth_status(OWNER, "approved")
    ctx = dm_ctx(app, desktop=fleet, owner_texts=texts, owner_texts_unread=unread)
    ctx.mark_untrusted()
    return await START_DESKTOP_TASK.handler(TASK | extra, ctx)


async def test_prepare_computer_during_approval_without_running_the_task(make_app):
    app = make_app()
    fleet = fleet_for(app)
    assert await propose(app, fleet, checks="build_test") == HELD_TASK_RESULT
    await fleet._warming
    assert fleet.lane().status() == "ready"
    assert not await active(app)
    [card] = await app.proposals.pending()
    assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Approved"
    assert len(await active(app)) == 1
    await settle(app, fleet)


@pytest.mark.parametrize("opts", [
    {"texts": ("What is my desktop doing?",)}, {"texts": ("huh",)}, {"texts": ("Don't open example.org",)},
    {"texts": ("They said “open example.org”",)}, {"texts": (REQUEST, "Actually wait.")},
    {"texts": ("Can you play the piano?",)}, {"texts": ("Open example.org if I approve",)},
    {"unread": False}, {"container": "shop"}, {"texts": ()},
])
async def test_model_or_old_or_ambiguous_text_cannot_warm_a_computer(make_app, opts):
    app = make_app()
    fleet = fleet_for(app)
    assert await propose(app, fleet, **opts) == HELD_TASK_RESULT
    assert fleet._warming is None
    assert not await active(app)


async def test_decline_before_warmup_has_no_effect(make_app, monkeypatch):
    app = make_app()
    fleet = fleet_for(app)
    proceed = asyncio.Event()
    original = fleet._refusal

    async def wait(lane):
        await proceed.wait()
        return await original(lane)

    monkeypatch.setattr(fleet, "_refusal", wait)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    [card] = await app.proposals.pending()
    await app.proposals.decide(card["id"], False, revision=SERVER)
    proceed.set()
    await fleet._warming
    assert not await active(app)
    assert fleet.lane().status() == "stopped"


async def test_prewarm_obeys_memory_and_never_takes_a_slot_from_another_task(make_app):
    app = make_app()
    fleet = fleet_for(app, DesktopHost(name="pi", mode="local", memory_floor_mb=500), free=1601)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    assert fleet.lane().status() == "stopped"
    assert not await active(app)


async def test_failed_warmup_leaves_card_pending(make_app, monkeypatch):
    app = make_app()
    fleet = fleet_for(app)

    async def fail():
        raise SandboxError("failed")

    monkeypatch.setattr(fleet.lane().sandbox, "ensure_running", fail)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    assert len(await app.proposals.pending()) == 1
    assert not await active(app)


@pytest.mark.parametrize("text,extra", [
    ("Use the desktop to build my project", {"checks": "build_test"}),
    (REQUEST, {"checks": "build_test", "test_command": "python -m pytest"}),
    (REQUEST, {"checks": "run"}),
])
async def test_build_options_without_a_project_still_require_clarification(make_app, text, extra):
    app = make_app()
    fleet = fleet_for(app)
    assert "only goes with project" in await propose(app, fleet, texts=(text,), **extra)
    assert fleet._warming is None
    assert not await app.proposals.pending()


async def test_does_not_start_remote_host_or_refresh_an_idle_timer(make_app):
    app = make_app()
    remote = DesktopHost(name="studio", mode="remote", url="https://studio.example.org")
    for fleet in (fleet_for(app, remote), fleet_for(app)):
        app.desktop_worker = fleet
        if fleet.default == "default":
            await fleet.lane().sandbox.ensure_running()
        fleet.prepare_owner_computer(1)
        assert fleet._warming is None
        await fleet.close()


async def test_inflight_start_is_shared_and_closed_on_shutdown(make_app, monkeypatch):
    app = make_app()
    fleet = fleet_for(app)
    started = asyncio.Event()

    async def blocked():
        assert not started.is_set()
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(fleet.lane().sandbox, "ensure_running", blocked)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await asyncio.wait_for(started.wait(), 2)
    task = fleet._warming
    assert await propose(app, fleet) == HELD_TASK_RESULT
    assert fleet._warming is task
    await fleet.close()
    assert task.cancelled()
    assert not await active(app)
