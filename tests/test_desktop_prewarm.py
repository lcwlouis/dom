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
    app.dispatch.now.advance(hours=2)
    if expired_by == "tap":
        assert await app.proposals.decide(card["id"], True, revision=SERVER) == "Expired"
    else:
        await app.proposals.expire()
    assert not await active(app)
    assert not docker.running
    assert (await app.store.get_proposal(card["id"]))["status"] == "expired"


async def test_preparation_is_skipped_if_the_card_expired_during_admission(local_fleet, monkeypatch):
    app, fleet, docker = local_fleet
    admission = fleet._refusal

    async def slow(lane):
        reason = await admission(lane)
        app.dispatch.now.advance(hours=2)
        return reason

    monkeypatch.setattr(fleet, "_refusal", slow)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    assert not docker.started()


@pytest.mark.parametrize("in_use", [False, True])
async def test_long_idle_setting_cannot_keep_an_untouched_preparation_past_expiry(local_fleet, monkeypatch, in_use):
    app, fleet, docker = local_fleet
    sandbox = fleet.lane().sandbox
    desktop = sandbox.config.desktop.model_copy(update={"idle_minutes": 360})
    monkeypatch.setattr(sandbox, "config", sandbox.config.model_copy(update={"desktop": desktop}))
    now = app.dispatch.now
    monkeypatch.setattr(sandbox, "_clock", lambda: now().timestamp())
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    now.advance(hours=2, seconds=-1)
    await app.proposals.expire()
    assert not await sandbox.stop_if_idle()
    assert docker.running and len(await app.proposals.pending()) == 1
    if in_use:
        sandbox.touch()
    now.advance(seconds=1)
    await sandbox.stop_if_idle()
    assert bool(docker.running) is in_use


async def test_cancelled_preparation_keeps_host_port_and_isolation_until_docker_removes_it(local_fleet, monkeypatch):
    app, fleet, docker = local_fleet
    lane = fleet.lane()
    sandbox = lane.sandbox
    started, removing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    start, discard = sandbox._start, sandbox._discard

    async def boot():
        await start()
        started.set()
        await asyncio.Event().wait()

    async def cleanup():
        removing.set()
        await finish.wait()
        return await discard()

    monkeypatch.setattr(sandbox, "_start", boot)
    monkeypatch.setattr(sandbox, "_discard", cleanup)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    try:
        await asyncio.wait_for(started.wait(), 5)
        await fleet.release_preparation(fleet._warming_for)
        await asyncio.wait_for(removing.wait(), 5)
        assert docker.running
        assert lane.host.start_lock.locked()
        assert lane.host.running("shop") == [lane.name]
        assert lane.host.claim_port("shop", sandbox.port) != sandbox.port
        assert await lane.host.refusal(fleet.guest_lane().sandbox)
        assert await fleet._refusal(lane)
        # A second cancellation cannot orphan the removal and admit a replacement.
        fleet._warming.cancel()
        await next_turn()
        assert sandbox._lock.locked()
    finally:
        finish.set()
        await asyncio.gather(fleet._warming, return_exceptions=True)
    assert not docker.running and sandbox.status() == "stopped"
    assert not lane.host.start_lock.locked()
    assert not lane.host.running("shop")


async def test_declining_a_card_revokes_admission_before_the_start_unwinds(local_fleet, monkeypatch):
    from dom import workspace

    app, fleet, _ = local_fleet
    lane = fleet.lane()
    started = asyncio.Event()

    async def boot():
        started.set()
        await asyncio.Event().wait()

    async def cap(*args, **kwargs):
        return False  # no suspension between cancellation and the next admission check

    monkeypatch.setattr(lane.sandbox, "_start", boot)
    monkeypatch.setattr(workspace, "check_cap", cap)
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await asyncio.wait_for(started.wait(), 5)
    assert lane.sandbox.start_admitted
    await fleet.release_preparation(fleet._warming_for)
    assert await fleet._refusal(lane)
    await asyncio.gather(fleet._warming, return_exceptions=True)


async def test_failed_removal_keeps_an_isolated_guest_registered_until_retry(local_fleet, monkeypatch):
    _, fleet, docker = local_fleet
    guest = fleet.guest_lane()
    sandbox = guest.sandbox
    await sandbox.ensure_running()
    run = sandbox._docker

    async def fail(*args, **kwargs):
        if args[0] in ("stop", "rm"):
            return 1, b""
        return await run(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "_docker", fail)
        with pytest.raises(SandboxError):
            await sandbox.stop()
        assert sandbox.removal_failed and docker.running
        await fleet.drop_idle()
        assert fleet.guest_lane() is guest and guest.host.sandboxes[guest.name] is sandbox
        assert await fleet._refusal(fleet.lane())
        assert guest.host.claim_port("shop", sandbox.port) != sandbox.port
    assert await sandbox.retry_removal()
    assert not docker.running
    await fleet.drop_idle()
    assert guest.name not in guest.host.sandboxes


async def test_close_does_not_report_an_unremoved_container_as_stopped(local_fleet, monkeypatch):
    _, fleet, _ = local_fleet
    lane = fleet.lane()
    await lane.sandbox.ensure_running()

    async def failed():
        lane.sandbox.removal_failed = True
        return False

    with monkeypatch.context() as patch:
        patch.setattr(lane.sandbox, "_discard", failed)
        await lane.sandbox.close()
    assert lane.status() == "error" and lane.sandbox.removal_failed
    assert lane.name in lane.host.running("shop")
    assert await lane.sandbox.retry_removal()


async def test_idle_collection_keeps_a_named_lane_during_admission(local_fleet):
    _, fleet, _ = local_fleet
    named = fleet.lane("shop")
    async with named.worker.control:
        await fleet.drop_idle()
        assert fleet.lane("shop") is named
    await fleet.drop_idle()
    assert "shop" not in fleet.lanes


@pytest.mark.parametrize("reclaim", ["idle", "guest"])
async def test_pending_owner_claim_keeps_warm_computer(local_fleet, reclaim):
    app, fleet, docker = local_fleet
    lane = fleet.lane()
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    entered, finish = asyncio.Event(), asyncio.Event()

    async def claim():
        entered.set()
        await finish.wait()
        return "Card changed"

    claiming = asyncio.create_task(fleet.enqueue(OWNER, TASK["brief"], claim=claim))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if reclaim == "idle":
            lane.sandbox._last_use -= app.config.desktop.idle_minutes * 60 + 5
            await lane.sandbox.stop_if_idle()
        else:
            assert await fleet._guest_refusal(fleet.guest_lane())
        assert lane.status() == "ready" and docker.running
    finally:
        finish.set()
        with pytest.raises(ValueError, match="Card changed"):
            await claiming


async def test_decline_during_worker_check_still_releases_without_holding_control_over_docker(local_fleet, monkeypatch):
    app, fleet, docker = local_fleet
    lane = fleet.lane()
    assert await propose(app, fleet) == HELD_TASK_RESULT
    await fleet._warming
    release, entered = asyncio.Event(), asyncio.Event()
    held = []
    remove = lane.sandbox._remove_container

    async def removing(running):
        held.append(lane.worker.control.locked())
        entered.set()
        await release.wait()
        return await remove(running)

    monkeypatch.setattr(lane.sandbox, "_remove_container", removing)
    async with lane.worker.control:
        pending = asyncio.create_task(fleet.release_preparation(fleet._warming_for))
        await next_turn()
    try:
        assert not pending.done()
        await asyncio.wait_for(entered.wait(), 5)
        assert held == [False] and await fleet._refusal(lane)
    finally:
        release.set()
        await pending
    assert not docker.running


async def test_boot_failure_after_creation_keeps_removal_recoverable(local_fleet, monkeypatch):
    app, fleet, docker = local_fleet
    lane = fleet.lane()
    start = lane.sandbox._start

    async def failed():
        await start()
        raise SandboxError("health probe lost its connection")

    with monkeypatch.context() as patch:
        patch.setattr(lane.sandbox, "_start", failed)
        assert await propose(app, fleet) == HELD_TASK_RESULT
        await fleet._warming
    assert lane.worker.available()
    await lane.worker._unblock()
    assert lane.status() == "stopped" and not docker.running


async def next_turn():
    """Run callbacks already queued (including cancellation) before the next assertion."""
    reached = asyncio.Event()
    asyncio.get_running_loop().call_soon(reached.set)
    await reached.wait()


@pytest.mark.parametrize("verb", ["run", "rm"])
async def test_repeated_cancellation_waits_for_docker_to_finish(local_fleet, monkeypatch, verb):
    _, fleet, _ = local_fleet
    sandbox = fleet.lane().sandbox
    started, finish, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def docker(*args, **kwargs):
        assert args[0] == verb
        started.set()
        await finish.wait()
        completed.set()
        return 0, b""

    monkeypatch.setattr(sandbox, "_docker", docker)
    operation = sandbox._docker_to_completion("run") if verb == "run" else sandbox._remove_container(False)
    call = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(started.wait(), 5)
        for _ in range(2):
            call.cancel()
            await next_turn()
        assert not call.done()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert completed.is_set()


async def test_cancelled_close_finishes_cleanup_under_the_lock(local_fleet, monkeypatch):
    _, fleet, docker = local_fleet
    sandbox = fleet.lane().sandbox
    await sandbox.ensure_running()
    started, finish = asyncio.Event(), asyncio.Event()
    discard = sandbox._discard

    async def cleanup():
        started.set()
        await finish.wait()
        return await discard()

    monkeypatch.setattr(sandbox, "_discard", cleanup)
    call = asyncio.create_task(sandbox.close())
    try:
        await asyncio.wait_for(started.wait(), 5)
        call.cancel()
        await next_turn()
        assert sandbox._lock.locked()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert sandbox.status() == "stopped" and not docker.running


async def test_cold_owner_admission_reserves_the_bridge_for_the_owner(local_fleet):
    _, fleet, _ = local_fleet
    lane = fleet.lane()
    async with lane.worker.control:
        assert lane.status() == "stopped"
        assert await fleet._guest_refusal(fleet.guest_lane())


async def test_guest_rechecks_an_owner_claim_after_waiting_for_the_lock(local_fleet):
    _, fleet, docker = local_fleet
    lane = fleet.lane()
    await lane.sandbox.ensure_running()
    async with lane.sandbox._lock:
        waiting = asyncio.create_task(fleet._guest_refusal(fleet.guest_lane()))
        await next_turn()
        assert not waiting.done()
    async with lane.worker.control:
        assert await waiting
        assert lane.status() == "ready" and docker.running
