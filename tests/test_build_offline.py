"""No internet in the owner's desktop container while a build runs (dom.desktop.offline)."""

from __future__ import annotations

import asyncio
import builtins
import io
import ipaddress
import json
import re
import socket

import pytest

from dom import projects
from dom.config import Config, DesktopConfig, DesktopHost
from dom.desktop import offline
from dom.desktop.client import SandboxError
from dom.desktop.sandbox import LocalSandbox, NetworkUntouched
from dom.desktop.worker import DesktopWorker
from test_build_fixtures import LocalBox, run_fixture
from test_desktop_worker import Model, adopt, call, task_row
from test_owner_events import events
from tghelpers import OWNER

INVALID = "not a tool call"
CONTAINER_ID = "c" * 64
IMAGE_ID = "sha256:" + "a" * 64


# ---- the helper and the check -----------------------------------------------------------------------------------------


def test_the_helper_is_the_desktops_own_image_by_id_never_pulled_and_holds_only_net_admin():
    gateway = str(ipaddress.IPv4Network(DesktopConfig().subnet)[1])
    argv = offline.helper_argv(CONTAINER_ID, IMAGE_ID, "dom-offline-1", offline.CUT, gateway)
    options = argv[:argv.index(IMAGE_ID)]
    assert "--pull=never" in options and "--rm" in options and "--read-only" in options
    assert options[options.index("--network") + 1] == f"container:{CONTAINER_ID}"  # by id: never a newer namesake
    caps = [options[i + 1] for i, word in enumerate(options) if word in ("--cap-add", "--cap-drop")]
    assert caps == ["ALL", "NET_ADMIN"]
    assert options[options.index("--security-opt") + 1] == "no-new-privileges"
    assert "--privileged" not in argv and "-v" not in argv and "--volume" not in argv
    for container, image in (("dom-desktop", IMAGE_ID), (CONTAINER_ID, "ghcr.io/agent-infra/sandbox:latest")):
        with pytest.raises(ValueError):
            offline.helper_argv(container, image, "dom-offline-1", offline.CUT)


def test_the_cut_drops_the_packets_not_only_the_routes():
    assert "ip route del default" in offline.CUT and "ip -6 route del default" in offline.CUT
    assert f"blackhole {offline.DNS}/32 table {offline.TABLE}" in offline.CUT
    # A socket bound to loopback with SO_BINDTODEVICE skips the blackhole route: the packets to the resolver go.
    assert f"dev lo egress pref 10 protocol ip u32 match ip dst {offline.DNS}/32 action drop" in offline.CUT
    # Every other interface sends nothing but ARP and packets to the gateway: other desktop containers get no answer.
    assert 'protocol arp u32 match u32 0 0 action pass' in offline.CUT
    # Only plain IPv4 to the gateway: a header with options (a source route naming another hop) is dropped.
    assert 'protocol ip u32 match ip dst "$gw"/32 match u8 0x45 0xff at 0 action pass' in offline.CUT
    assert 'protocol all u32 match u32 0 0 action drop' in offline.CUT
    # And it fails when any of it is not there afterwards.
    assert "grep -q '^default' && exit 3" in offline.CUT and "|| exit 3" in offline.CUT
    assert "RESTORE" not in dir(offline)  # nothing puts a build's container back: it is removed


class Resolver:
    """socket.socket, as CHECK's loopback-bound probe sees it: the resolver answers or stays silent."""

    answers = False
    bound: list[bytes] = []

    def __init__(self, family, kind):
        self.kind = kind

    def settimeout(self, seconds):
        pass

    def setsockopt(self, level, option, value):
        Resolver.bound.append(value)

    def bind(self, address):
        assert address[0] == "127.0.0.1"

    def sendto(self, data, address):
        assert address == ("127.0.0.11", 53)

    def connect(self, address):
        assert address == ("127.0.0.11", 53)
        if not Resolver.answers:
            raise TimeoutError

    def sendall(self, data):
        pass

    def recv(self, size):
        if not Resolver.answers:
            raise TimeoutError
        return b"\x44\x44\x81\x80"

    def close(self):
        pass


def run_check(monkeypatch, route: str, ipv6: str | None, resolves: bool, answers: bool = False) -> dict:
    """offline.CHECK, as the container runs it, over these /proc files and this resolver."""
    files = {"/proc/net/route": route, "/proc/net/ipv6_route": ipv6}

    def fake_open(path, *args, **kwargs):
        if files.get(path) is None:
            raise FileNotFoundError(path)
        return io.StringIO(files[path])

    def lookup(*args, **kwargs):
        if resolves:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
        raise socket.gaierror(-3, "Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "socket", Resolver)
    monkeypatch.setattr(socket, "SO_BINDTODEVICE", 25, raising=False)  # Linux's; this machine may lack it
    monkeypatch.setattr(Resolver, "answers", answers)
    monkeypatch.setattr(Resolver, "bound", [])
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    exec(offline.CHECK, {"open": fake_open, "__builtins__": builtins})
    return offline.read_check({"exit_code": 0, "stdout": out.getvalue()})


HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
Z8, Z32 = "0" * 8, "0" * 32  # /proc's all-zero addresses, built here
SUBNET = f"eth0\t00FA1FAC\t{Z8}\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
DEFAULT = f"eth0\t{Z8}\t01FA1FAC\t0003\t0\t0\t0\t{Z8}\t0\t0\t0\n"
SPLIT = f"eth0\t{Z8}\t01FA1FAC\t0003\t0\t0\t0\t00000080\t0\t0\t0\n"  # 0.0.0.0/1 through the gateway


def v6(dest: int, prefix: int, gateway: int, metric: int, flags: int, dev: str) -> str:
    """One line of /proc/net/ipv6_route: destination, prefix, source, source prefix, gateway, metric, refs, use, flags."""
    return f"{dest:032x} {prefix:02x} {Z32} 00 {gateway:032x} {metric:08x} {1:08x} {0:08x} {flags:08x} {dev}\n"


V6_LOCAL = v6(1, 128, 0, 0, 0x80200001, "lo")
V6_REJECT = v6(0, 0, 0, 0xFFFFFFFF, 0x00200200, "lo")  # RTF_REJECT: not a way out
V6_DEFAULT = v6(0, 0, 0xFE80 << 112 | 1, 1024, 0x3, "eth0")  # through a link-local gateway


CUT_OFF = {"routes": 0, "dns": "fails", "resolver": "silent"}


def test_the_check_counts_every_way_out(monkeypatch):
    assert run_check(monkeypatch, HEADER + SUBNET, V6_LOCAL + V6_REJECT, False) == CUT_OFF
    assert run_check(monkeypatch, HEADER + SUBNET + DEFAULT, None, True, True) == {
        "routes": 1, "dns": "resolves", "resolver": "answers"}
    assert run_check(monkeypatch, HEADER + SUBNET + SPLIT, None, False)["routes"] == 1  # any route via a gateway
    assert run_check(monkeypatch, HEADER + SUBNET, V6_DEFAULT, False)["routes"] == 1


def test_the_check_asks_the_resolver_from_a_socket_bound_to_loopback(monkeypatch):
    # Names fail and no route leads out, yet the resolver answers a device-bound socket: not cut.
    found = run_check(monkeypatch, HEADER + SUBNET, None, False, answers=True)
    assert found == {"routes": 0, "dns": "fails", "resolver": "answers"} and not offline.is_cut(found)
    assert Resolver.bound and set(Resolver.bound) == {b"lo"}
    assert offline.is_cut(CUT_OFF)
    assert not offline.is_cut({**CUT_OFF, "dns": "resolves"}) and not offline.is_cut({**CUT_OFF, "routes": 1})


@pytest.mark.parametrize("answer", [
    {"exit_code": 1, "stdout": json.dumps(CUT_OFF) + "\n"},
    {"exit_code": 0, "stdout": ""},
    {"exit_code": 0, "stdout": json.dumps(CUT_OFF) + "\n" + json.dumps(CUT_OFF) + "\n"},
    {"exit_code": 0, "stdout": json.dumps({**CUT_OFF, "x": 1}) + "\n"},
    {"exit_code": 0, "stdout": '{"routes": -1, "dns": "fails", "resolver": "silent"}\n'},
    {"exit_code": 0, "stdout": '{"routes": 0, "dns": "fails"}\n'},  # an answer without the resolver probe
])
def test_a_check_that_did_not_answer_as_dom_wrote_it_is_no_answer(answer):
    with pytest.raises(ValueError):
        offline.read_check(answer)


# ---- LocalSandbox, with Docker faked ----------------------------------------------------------------------------------


class Process:
    def __init__(self, code: int, stdout: bytes = b""):
        self.returncode, self.stdout = code, stdout

    async def communicate(self, data: bytes | None = None):
        return self.stdout, b""

    def kill(self):
        pass


class Docker:
    """The docker CLI as LocalSandbox calls it: the container's ids, the network's gateway, the helper and the check
    in the container."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.container = True
        self.cut_code = 0
        self.state = "open"
        self.leaves = "cut"  # what a cut that exits 0 leaves behind
        self.gateway = str(ipaddress.IPv4Network(DesktopConfig().subnet)[1])  # the default subnet's first address

    async def __call__(self, *argv, **kwargs):
        self.calls.append(argv)
        verb = argv[1]
        if verb == "container":
            return Process(0, f"{CONTAINER_ID} {IMAGE_ID}\n".encode()) if self.container else Process(1)
        if verb == "run":
            assert argv[argv.index(IMAGE_ID) + 2] == offline.CUT and argv[-1] == self.gateway
            self.state = self.leaves if self.cut_code == 0 else "half"
            return Process(self.cut_code)
        if verb == "exec":
            found = {"cut": CUT_OFF, "open": {"routes": 1, "dns": "resolves", "resolver": "answers"},
                     "half": {**CUT_OFF, "resolver": "answers"}}[self.state]
            return Process(0, json.dumps(found).encode() + b"\n")
        if verb == "network":
            details = {"Driver": "bridge", "EnableIPv6": False,
                       "IPAM": {"Config": [{"Subnet": DesktopConfig().subnet, "Gateway": self.gateway}]}}
            return Process(0, json.dumps([details]).encode())
        return Process(0)

    def runs(self):
        return [call for call in self.calls if call[1] == "run"]


def local(tmp_path, docker):
    config = Config(home=tmp_path / "home", desktop_mode="local",
                    desktop=DesktopConfig(lan_probes=["192.0.2.1:80"], hosts=[DesktopHost(name="pi", mode="local")]))
    return LocalSandbox(config, run=docker, http=object())


async def test_a_cut_is_proven_from_inside_the_container(tmp_path):
    docker = Docker()
    box = local(tmp_path, docker)
    assert await box.cut_internet() == CUT_OFF
    [run] = docker.runs()
    assert run[run.index("--network") + 1] == f"container:{CONTAINER_ID}" and IMAGE_ID in run
    check = next(call for call in docker.calls if call[1] == "exec")
    assert check[2:5] == ("-i", "-u", "gem") and "/usr/bin/python3" in check and "-I" in check  # not the shell


async def test_a_cut_fails_closed(tmp_path):
    docker = Docker()
    docker.container = False
    with pytest.raises(NetworkUntouched):
        await local(tmp_path, docker).cut_internet()
    assert not docker.runs()  # nothing ran, so nothing changed

    docker = Docker()
    docker.gateway = "not an address"
    with pytest.raises(NetworkUntouched):
        await local(tmp_path, docker).cut_internet()
    assert not docker.runs()

    docker = Docker()
    docker.cut_code = 3  # the script found part of the cut missing (no tc in this kernel, say)
    with pytest.raises(SandboxError, match="could not cut"):
        await local(tmp_path, docker).cut_internet()

    docker = Docker()
    docker.leaves = "half"  # the helper said it was done, yet the resolver still answers a bound socket
    with pytest.raises(SandboxError, match="could still reach out"):
        await local(tmp_path, docker).cut_internet()


async def test_a_helper_that_hangs_is_removed_and_waited_for(tmp_path, monkeypatch):
    docker = Docker()
    removed, finished = [], []

    async def run(*argv, **kwargs):
        if argv[1] == "run":
            try:
                await asyncio.sleep(0.2)
            finally:
                finished.append(True)
        if argv[1] == "rm":
            removed.append(argv[-1])
        return await docker(*argv, **kwargs)

    monkeypatch.setattr(offline, "SECONDS", 0.05)
    with pytest.raises(SandboxError, match="did not finish in time"):
        await local(tmp_path, run).cut_internet()
    assert removed and removed[0].startswith("dom-offline-") and finished  # the docker CLI ended before Dom went on


# ---- the build in the worker -----------------------------------------------------------------------------------------


async def test_a_build_runs_cut_off_and_its_container_is_removed_after(make_app):
    seen = []

    def setup(box):
        original = box.run_helper

        async def run_helper(code):  # the build's own steps run while the container is cut
            seen.append(box.net)
            return await original(code)

        box.run_helper = run_helper

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert row["outcome"] == "done", receipt
    assert box.network[:2] == ["cut", "check"] and box.network[-2:] == ["check", "stop"]
    assert seen and set(seen) == {"cut"} and box.stops == 1 and box.net == "open"
    assert box.exec_runs == 0  # removed, so nothing was left to reap
    assert receipt["offline"] == {"cut": True, **CUT_OFF, "held": True, "removed": True}
    lines = projects.receipt_lines(receipt)
    assert any(line.startswith("Internet: cut for the build") for line in lines)
    assert any("was removed after the build" in line for line in lines)


async def test_a_build_whose_cut_fails_never_starts_and_its_container_goes(make_app):
    def setup(box):
        box.cut_fails = True

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert row["status"] == "failed" and "could not start without internet" in row["error"]
    assert receipt is None and box.helper_runs == 0  # the build never started in the container
    assert box.network == ["cut", "stop"] and box.net == "open"  # a half-made cut goes with its container
    assert (projects.projects_dir(app.home.root) / "owner" / "fix-the-bug").is_dir()  # never moved in
    assert not box.check_runner.started


async def test_a_cut_that_never_started_leaves_the_container_alone(make_app):
    def setup(box):
        async def untouched():
            box.network.append("cut")
            raise NetworkUntouched("could not find the desktop container")

        box.cut_internet = untouched

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert row["status"] == "failed" and "could not find the desktop container" in row["error"]
    assert box.network == ["cut"]


@pytest.mark.parametrize("end", ["open", "unknown"])
async def test_a_build_not_proven_cut_at_the_end_is_not_done(make_app, end):
    def setup(box):
        original = box.cut_internet

        async def cut():
            found = await original()
            if end == "open":
                box.net = "open"  # as if a way out came back during the build
            else:
                async def broken():
                    raise SandboxError("the network check gave no answer")

                box.check_network = broken
            return found

        box.cut_internet = cut

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert receipt["offline"]["held"] is (False if end == "open" else None) and row["outcome"] == "partial"
    words = "could reach out again" if end == "open" else "could not be checked, so this build is not done"
    assert any(words in line for line in projects.receipt_lines(receipt))


async def test_a_container_that_cannot_be_removed_stays_cut_and_is_reported(make_app):
    def setup(box):
        box.stop_fails = True

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert receipt["offline"]["removed"] is False and box.net == "cut"  # never put back
    assert box.exec_runs == 1  # what still touched /projects was reaped before the project moved out
    assert any("could not remove the default desktop container" in event["text"] for event in await events(app))
    assert "cut off from the internet, and runs nothing" in str(app.bot.calls)
    assert any("could not be removed after the build" in line for line in projects.receipt_lines(receipt))


async def test_a_desktop_whose_removal_failed_retries_it_when_a_task_is_asked_for(make_app):
    from dom.desktop.worker import NOT_REMOVED
    from dom.tools import core_tools

    def setup(box):
        box.stop_fails = True

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert receipt["offline"]["removed"] is False and box.status() == "error" and box.net == "cut"
    # Still offered, so asking for a task is what retries the removal; never left stuck behind "unavailable".
    assert "start_desktop_task" in {tool.name for tool in core_tools(desktop=app.desktop_worker)}
    with pytest.raises(ValueError) as refused:
        await app.desktop_worker.enqueue(OWNER, "Look something up")
    assert str(refused.value) == NOT_REMOVED and box.retries == 1 and box.net == "cut"
    box.stop_fails = False  # Docker can remove it now
    app.client = Model(call("finish", result="Done."), INVALID)
    task_id = await app.desktop_worker.enqueue(OWNER, "Look something up")
    worker = app.desktop_worker.lanes["default"].worker
    await asyncio.wait_for(asyncio.shield(worker._job), 30)
    assert box.retries == 2 and (await task_row(app, task_id))["status"] == "done" and box.net == "open"


async def test_a_plain_owner_task_keeps_its_network_and_its_container(make_app):
    app = make_app()
    box = LocalBox(projects.stage(app.home.root, "default"))
    app.sandbox = box
    app.client = Model(call("finish", result="Done."), INVALID)
    worker = adopt(app, DesktopWorker(app, box))
    task_id = await app.desktop_worker.enqueue(OWNER, "Look something up")
    await asyncio.wait_for(asyncio.shield(worker._job), 30)
    assert (await task_row(app, task_id))["status"] == "done"
    assert box.network == []


async def test_startup_reports_a_build_container_it_could_not_remove(make_app):
    app = make_app()
    box = LocalBox(projects.stage(app.home.root, "default"))
    box.stop_fails = True
    worker = adopt(app, DesktopWorker(app, box))
    await worker.recover([])
    assert not [event for event in await events(app) if "could not remove" in event["text"]]  # no build: only logged
    running = {"id": 987654, "status": "running", "build_json": json.dumps({"name": "tides"}), "guest_chat_id": None}
    await worker.recover([running])
    [event] = [event for event in await events(app) if "could not remove" in event["text"]]
    assert event["text"].startswith("After a build that was running when Dom last stopped")
    assert box.network == ["stop", "stop"]  # removed, never put back


def test_old_receipts_count_as_held_and_an_unknown_end_does_not():
    assert projects.offline_held({}) and projects.offline_lines(None) == []
    assert not projects.offline_held({"offline": {"cut": True, "held": False}})
    assert not projects.offline_held({"offline": {"cut": True, "held": None}})
    assert not projects.offline_held({"offline": {"cut": True}})
