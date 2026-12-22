"""A local cold start: the stage it is on, read while it runs, and the one log line of what each stage took."""

import asyncio
import logging

import httpx
import pytest

from dom.config import DesktopHost
from dom.desktop.client import SandboxError
from dom.desktop.fleet import DesktopFleet
from dom.desktop.sandbox import STAGES, Host, LocalSandbox, RemoteSandbox
from test_desktop_sandbox import FakeDocker, PROBES, local_config
from test_web_auth import ORIGIN, POST_HEADERS, TOKEN
from test_web_desktop import dashboard

READY = {"success": True, "data": []}


def mock_http(reply=lambda request: httpx.Response(200, json=READY)):
    return httpx.AsyncClient(transport=httpx.MockTransport(reply))


def starts(caplog):
    return [row.getMessage() for row in caplog.records if row.getMessage().startswith("desktop cold start")]


async def test_a_cold_start_reports_and_logs_each_stage_with_its_measured_time(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("dom.desktop.sandbox.secrets.token_urlsafe", lambda _: "secret-key")
    caplog.set_level(logging.INFO, "dom.desktop.sandbox")
    now = [100.0]
    seen = []

    class SlowDocker(FakeDocker):
        async def __call__(self, *args, **kwargs):
            seen.append(sandbox.startup())
            now[0] += 2  # every docker command takes two seconds
            return await super().__call__(*args, **kwargs)

    def reply(request):
        seen.append(sandbox.startup())
        now[0] += 30 if request.url.path == "/v1/sandbox" else 5
        return httpx.Response(200, json=READY)

    async with mock_http(reply) as http:
        docker = SlowDocker()
        sandbox = LocalSandbox(local_config(tmp_path), run=docker, http=http, clock=lambda: now[0], name="shop-for-ann")
        assert sandbox.startup() is None
        await sandbox.ensure_running()
        assert sandbox.startup() is None

        assert [row["stage"] for row in seen] == [
            "image", "network", "network", "firewall", "previous", "previous", "folders", "container", "services", "browser",
        ]
        assert [row["elapsed_seconds"] for row in seen] == [0, 2, 4, 6, 8, 10, 12, 14, 16, 46]
        assert all(set(row) == {"stage", "label", "elapsed_seconds"} and row["label"] == STAGES[row["stage"]] for row in seen)
        assert starts(caplog) == [
            "desktop cold start (named) ready after 51.0s: queue 0.0s, image 2.0s, network 4.0s, lan 0.0s, firewall 2.0s, "
            "previous 4.0s, folders 2.0s, container 2.0s, services 30.0s, gateway 0.0s, browser 5.0s, loopback 0.0s"
        ]
        # A warm reuse is no start: no stages and no line.
        calls = len(docker.calls)
        assert await sandbox.ensure_running() is sandbox.client
        assert len(docker.calls) == calls and len(starts(caplog)) == 1
        await sandbox.close()
    for private in ("secret-key", "shop-for-ann", str(tmp_path), "192.0.2", "172.30"):
        assert private not in "\n".join(starts(caplog))


async def test_a_failed_and_a_cancelled_start_name_their_stage_and_leave_no_progress(tmp_path, caplog):
    caplog.set_level(logging.INFO, "dom.desktop.sandbox")
    blocked = asyncio.Event()

    async def reply(request):
        blocked.set()
        await asyncio.Future()

    async with mock_http(reply) as http:
        sandbox = LocalSandbox(local_config(tmp_path, start_timeout_seconds=0.05), run=FakeDocker(), http=http)
        with pytest.raises(SandboxError, match="API not healthy"):
            await sandbox.ensure_running()
        assert sandbox.status() == "error" and sandbox.startup() is None
        assert starts(caplog)[0].startswith("desktop cold start (default) failed during services after ")
        assert ", cleanup " in starts(caplog)[0]
        await sandbox.close()

        blocked.clear()
        sandbox = LocalSandbox(local_config(tmp_path), run=FakeDocker(), http=http)
        start = asyncio.create_task(sandbox.ensure_running())
        await asyncio.wait_for(blocked.wait(), 2)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        assert sandbox.status() == "stopped" and sandbox.startup() is None
        assert starts(caplog)[1].startswith("desktop cold start (default) cancelled during services after ")
        await sandbox.close()


async def test_a_firewall_failure_keeps_its_details_out_of_the_timing_line(tmp_path, caplog):
    caplog.set_level(logging.INFO, "dom.desktop.sandbox")
    sandbox = LocalSandbox(local_config(tmp_path), run=FakeDocker(probe=7))
    with pytest.raises(SandboxError, match="LAN reachable"):
        await sandbox.ensure_running()
    [line] = starts(caplog)
    assert line.startswith("desktop cold start (default) failed during firewall after ")
    assert not any(probe.split(":")[0] in line for probe in PROBES)
    await sandbox.close()


async def test_a_start_waiting_behind_another_says_so_and_a_refusal_logs_no_start(tmp_path, caplog):
    caplog.set_level(logging.INFO, "dom.desktop.sandbox")
    host = Host(DesktopHost(name="pi", mode="local", max_containers=1, min_free_memory_mb=0))
    docker = FakeDocker()
    docker.run_gate = asyncio.Event()
    async with mock_http() as http:
        first, second = (
            LocalSandbox(local_config(tmp_path), run=docker, http=http, name=name, host=host) for name in ("default", "shop")
        )
        one = asyncio.create_task(first.ensure_running())
        await asyncio.wait_for(docker.run_entered.wait(), 2)
        two = asyncio.create_task(second.ensure_running())
        await asyncio.sleep(0)
        assert first.startup()["stage"] == "container" and second.startup()["stage"] == "queue"
        one.cancel()
        docker.run_gate.set()
        await asyncio.gather(one, two, return_exceptions=True)
        # The first one's slot is free again, so the second started; now the first is refused.
        assert second.status() == "ready"
        lines = len(starts(caplog))
        with pytest.raises(SandboxError, match="limit of 1"):
            await first.ensure_running()
        assert first.status() == "stopped" and first.startup() is None and len(starts(caplog)) == lines
        await second.close()


async def test_the_dashboard_reads_the_stage_while_the_computer_starts(make_app, monkeypatch):
    app = make_app()
    app.config = app.config.model_copy(update={
        "desktop_mode": "local",
        "desktop": app.config.desktop.model_copy(update={"lan_probes": PROBES}),
    })
    docker = FakeDocker()
    docker.run_gate = asyncio.Event()
    now = [0.0]
    async with mock_http() as http:
        app.desktop_worker = fleet = DesktopFleet(app, sandbox_factory=lambda host, name: LocalSandbox(
            app.config, run=docker, http=http, name=name, clock=lambda: now[0],
        ))
        web = dashboard(app, monkeypatch)
        auth = {"Authorization": f"Bearer {TOKEN}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN) as client:
            assert (await client.get("/api/work/desk", headers=auth)).json()["startup"] is None
            start = asyncio.create_task(client.post(
                "/api/work/desk/computer", json={"action": "start"}, headers=auth | POST_HEADERS,
            ))
            await asyncio.wait_for(docker.run_entered.wait(), 2)
            now[0] = 17.9
            # The start holds the container's lock; neither read waits for it.
            async with asyncio.timeout(2):
                desk = (await client.get("/api/work/desk", headers=auth)).json()
                viewer = (await client.get("/desktop/viewer/status", headers=auth)).json()
            assert desk["status"] == viewer["status"] == "starting"
            assert desk["startup"] == viewer["startup"] == {
                "stage": "container", "label": "Creating the container", "elapsed_seconds": 17,
            }
            docker.run_gate.set()
            answer = (await asyncio.wait_for(start, 5)).json()
            assert answer["ok"] and answer["status"] == "ready" and answer["startup"] is None
        await fleet.lane().sandbox.close()


async def test_a_remote_start_and_a_desktop_that_is_off_have_no_stages(make_app, monkeypatch):
    app = make_app()
    web = dashboard(app, monkeypatch)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    entered, gate = asyncio.Event(), asyncio.Event()

    async def reply(request):
        entered.set()
        await gate.wait()
        return httpx.Response(200, json=READY)

    async with mock_http(reply) as http, httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN) as client:
        app.desktop_worker = None
        for path in ("/api/work/desk", "/desktop/viewer/status"):
            off = (await client.get(path, headers=auth)).json()
            assert off["enabled"] is False and off["startup"] is None

        app.config = app.config.model_copy(update={"desktop_mode": "local"})
        remote = RemoteSandbox("https://desktop.example.org", None, http=http, isolation_confirmed=True)
        app.desktop_worker = DesktopFleet(app, sandbox_factory=lambda host, name: remote)
        start = asyncio.create_task(remote.ensure_running())
        await asyncio.wait_for(entered.wait(), 2)
        desk = (await client.get("/api/work/desk", headers=auth)).json()
        assert desk["status"] == "starting" and desk["startup"] is None
        gate.set()
        assert await start is remote.client
