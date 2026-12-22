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
    await asyncio.gather(fleet._warming, return_exceptions=True)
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


@pytest.fixture
async def local_fleet(make_app, tmp_path):
    """Exercise the actual sandbox state machine. Only Docker, free memory, HTTP and the model are simulated."""
    import httpx
    from dom.desktop.fleet import DesktopFleet
    from dom.desktop.sandbox import LocalSandbox
    from test_desktop_fleet import Docker, Gate, config

    app = make_app()
    docker = Docker()
    app.config = config(tmp_path, memory_floor_mb=500).model_copy(update={"home": app.config.home})
    app.client = Gate()
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"success": True, "data": []}),
    )) as http:
        fleet = DesktopFleet(
            app, free_memory=lambda: 8000,
            sandbox_factory=lambda host, name: LocalSandbox(app.config, run=docker, http=http, name=name, host=host),
        )
        app.desktop_worker = fleet
        try:
            yield app, fleet, docker
        finally:
            await fleet.close()


async def test_transient_preparation_failure_can_start_normally_after_approval(local_fleet, monkeypatch):
    app, fleet, docker = local_fleet
    sandbox = fleet.lane().sandbox
    real = sandbox._verify_firewall
    attempts = 0

    async def verify():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SandboxError("the control address did not answer")
        await real()

    monkeypatch.setattr(sandbox, "_verify_firewall", verify)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    assert not docker.started() and not await active(app)
    assert sandbox.status() == "stopped" and fleet.owner_task_unavailable() is None
    [card] = await app.proposals.pending()
    assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Approved"
    await settle(app, fleet)
    assert attempts == 2 and len(docker.started()) == 1
    [task] = await app.store.desktop_tasks(OWNER)
    assert task["status"] == "done"


@pytest.mark.parametrize("failure", ["firewall", "removal"])
async def test_preparation_preserves_safety_errors(local_fleet, monkeypatch, failure):
    from dom.desktop.sandbox import LAN_REACHABLE

    app, fleet, docker = local_fleet
    sandbox = fleet.lane().sandbox

    async def fail():
        sandbox.removal_failed = failure == "removal"
        raise SandboxError(LAN_REACHABLE if failure == "firewall" else "could not remove the desktop container")

    monkeypatch.setattr(sandbox, "_start", fail)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    assert sandbox.status() == "error"
    assert sandbox.removal_failed == (failure == "removal")
    assert len(await app.proposals.pending()) == 1 and not docker.started()


@pytest.mark.parametrize("used", [False, True])
async def test_decline_stops_only_untouched_preparation(local_fleet, used):
    app, fleet, docker = local_fleet
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    assert docker.running
    if used:
        fleet.lane().sandbox.touch()  # a new viewer or task is now using this computer
    [card] = await app.proposals.pending()
    await app.proposals.decide(card["id"], False, revision=SERVER)
    assert bool(docker.running) == used
    assert not await active(app)


async def test_decline_while_starting_stops_background_work(local_fleet, monkeypatch):
    app, fleet, docker = local_fleet
    sandbox = fleet.lane().sandbox
    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sandbox, "_verify_firewall", blocked)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await asyncio.wait_for(started.wait(), 2)
    [card] = await app.proposals.pending()
    await app.proposals.decide(card["id"], False, revision=SERVER)
    assert fleet._warming.cancelling() or fleet._warming.done()
    await asyncio.gather(fleet._warming, return_exceptions=True)
    assert sandbox.status() == "stopped" and not docker.started()


async def test_waiting_for_host_lock_does_not_bypass_memory_check(local_fleet, monkeypatch):
    app, fleet, docker = local_fleet
    lane = fleet.lane()
    ready = asyncio.Event()
    original = lane.sandbox.ensure_running

    async def marked(*args, **kwargs):
        ready.set()
        return await original(*args, **kwargs)

    monkeypatch.setattr(lane.sandbox, "ensure_running", marked)
    async with lane.host.start_lock:
        assert await propose(app, fleet) == HELD_TASK_RESULT
        await asyncio.wait_for(ready.wait(), 2)
        [card] = await app.proposals.pending()
        lane.host.free_memory = lambda: 0
        result = await app.proposals.decide(card["id"], True, revision=SERVER)
        assert "free memory" in result
    await fleet._warming
    assert len(await app.proposals.pending()) == 1
    assert not await active(app) and not docker.started()


@pytest.mark.parametrize("expired_by", ["tap", "sweep"])
async def test_expired_preparation_has_no_task_and_no_idle_container(local_fleet, expired_by):
    app, fleet, docker = local_fleet
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    [card] = await app.proposals.pending()
    assert docker.running
    app.dispatch.now.advance(days=16)
    if expired_by == "tap":
        assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Expired"
    else:
        await app.proposals.expire()
    assert not await active(app)
    assert not docker.running
    assert (await app.store.get_proposal(card["id"]))["status"] == "expired"
