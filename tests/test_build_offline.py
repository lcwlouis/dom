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


# ---- the helper and the check -----------------------------------------------------------------------------------------


def test_the_route_helper_is_pinned_never_pulled_and_holds_only_net_admin():
    argv = offline.helper_argv("dom-desktop", "dom-offline-1", offline.CUT)
    assert re.fullmatch(r"alpine@sha256:[0-9a-f]{64}", offline.IMAGE)
    options = argv[:argv.index(offline.IMAGE)]
    assert "--pull=never" in options and "--rm" in options and "--read-only" in options
    assert options[options.index("--network") + 1] == "container:dom-desktop"
    caps = [options[i + 1] for i, word in enumerate(options) if word in ("--cap-add", "--cap-drop")]
    assert caps == ["ALL", "NET_ADMIN"]
    assert options[options.index("--security-opt") + 1] == "no-new-privileges"
    assert "--privileged" not in argv and "-v" not in argv and "--volume" not in argv


def test_the_cut_takes_every_default_route_and_blackholes_the_resolver():
    assert "ip route del default" in offline.CUT and "ip -6 route del default" in offline.CUT
    assert f"blackhole {offline.DNS}/32 table {offline.TABLE}" in offline.CUT
    assert "grep -q '^default' && exit 3" in offline.CUT  # it fails when a default route is still there
    # The restore puts the local table's rule back before it removes Dom's, so loopback is never without one.
    assert offline.RESTORE.index("add pref 0 lookup local") < offline.RESTORE.index("del pref 100")


def run_check(monkeypatch, route: str, ipv6: str | None, resolves: bool) -> dict:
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


def test_the_check_counts_every_way_out_and_whether_names_resolve(monkeypatch):
    assert run_check(monkeypatch, HEADER + SUBNET, V6_LOCAL + V6_REJECT, False) == {"routes": 0, "dns": "fails"}
    assert run_check(monkeypatch, HEADER + SUBNET + DEFAULT, None, True) == {"routes": 1, "dns": "resolves"}
    assert run_check(monkeypatch, HEADER + SUBNET + SPLIT, None, False)["routes"] == 1  # any route via a gateway
    assert run_check(monkeypatch, HEADER + SUBNET, V6_DEFAULT, False)["routes"] == 1
    assert offline.is_cut({"routes": 0, "dns": "fails"})
    assert not offline.is_cut({"routes": 0, "dns": "resolves"}) and not offline.is_cut({"routes": 1, "dns": "fails"})


@pytest.mark.parametrize("answer", [
    {"exit_code": 1, "stdout": '{"routes": 0, "dns": "fails"}\n'},
    {"exit_code": 0, "stdout": ""},
    {"exit_code": 0, "stdout": '{"routes": 0, "dns": "fails"}\n{"routes": 0, "dns": "fails"}\n'},
    {"exit_code": 0, "stdout": '{"routes": 0, "dns": "fails", "x": 1}\n'},
    {"exit_code": 0, "stdout": '{"routes": -1, "dns": "fails"}\n'},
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
    """The docker CLI as LocalSandbox calls it: the helper image, the route helper, the check in the container and
    the network's gateway."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.image = True
        self.cut_code = self.restore_code = 0
        self.state = "open"
        self.leaves = "cut"  # what a cut that exits 0 leaves behind
        self.gateway = str(ipaddress.IPv4Network(DesktopConfig().subnet)[1])  # the default subnet's first address

    async def __call__(self, *argv, **kwargs):
        self.calls.append(argv)
        verb = argv[1]
        if verb == "image":
            return Process(0 if self.image else 1)
        if verb == "run":
            script = argv[argv.index(offline.IMAGE) + 2]
            if script == offline.CUT:
                self.state = self.leaves if self.cut_code == 0 else "half"
                return Process(self.cut_code)
            assert script == offline.RESTORE and argv[-1] == self.gateway
            if self.restore_code == 0:
                self.state = "open"
            return Process(self.restore_code)
        if verb == "exec":
            found = {"cut": (0, "fails"), "open": (1, "resolves"), "half": (0, "resolves")}[self.state]
            return Process(0, json.dumps({"routes": found[0], "dns": found[1]}).encode() + b"\n")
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
    assert await box.cut_internet() == {"routes": 0, "dns": "fails"}
    [run] = docker.runs()
    assert run[run.index("--network") + 1] == "container:dom-desktop"
    check = next(call for call in docker.calls if call[1] == "exec")
    assert check[2:5] == ("-i", "-u", "gem") and "/usr/bin/python3" in check and "-I" in check  # not the shell
    await box.restore_internet()
    assert docker.state == "open"


async def test_a_cut_fails_closed(tmp_path):
    docker = Docker()
    docker.image = False
    with pytest.raises(NetworkUntouched, match=re.escape(f"docker pull {offline.IMAGE}")):
        await local(tmp_path, docker).cut_internet()
    assert not docker.runs()  # nothing ran, so nothing needs putting back

    docker = Docker()
    docker.cut_code = 2
    with pytest.raises(SandboxError, match="could not cut"):
        await local(tmp_path, docker).cut_internet()

    docker = Docker()
    docker.leaves = "half"  # the helper said it was done, yet a name still resolves
    with pytest.raises(SandboxError, match="could still reach the internet"):
        await local(tmp_path, docker).cut_internet()


async def test_a_restore_is_proven_too(tmp_path):
    docker = Docker()
    docker.state = "cut"
    docker.restore_code = 1
    box = local(tmp_path, docker)
    with pytest.raises(SandboxError, match="could not restore"):
        await box.restore_internet()
    docker.restore_code = 0
    docker.gateway = "not an address"
    with pytest.raises(SandboxError, match="gateway"):
        await box.restore_internet()


async def test_a_helper_that_hangs_is_removed(tmp_path, monkeypatch):
    docker = Docker()
    removed = []

    async def run(*argv, **kwargs):
        if argv[1] == "run":
            await asyncio.sleep(60)
        if argv[1] == "rm":
            removed.append(argv[-1])
        return await docker(*argv, **kwargs)

    monkeypatch.setattr(offline, "SECONDS", 0.05)
    with pytest.raises(SandboxError, match="did not finish in time"):
        await local(tmp_path, run).cut_internet()
    assert removed and removed[0].startswith("dom-offline-")


# ---- the build in the worker -----------------------------------------------------------------------------------------


def reaped(box):
    """The reap confirms the container is clean, as it does on Linux (this machine has no /proc for it to read), so the
    container is not stopped at the end and its internet is put back."""
    original = box.exec_helper

    async def exec_helper(code):
        if json.dumps(json.dumps({"action": "reap"}))[2:-3] in code:  # the request, as build.helper writes it
            box.exec_runs += 1
            return {"exit_code": 0, "stdout": json.dumps({"verified": True, "left": []}), "stderr": ""}
        return await original(code)

    box.exec_helper = exec_helper


async def test_a_build_runs_cut_off_and_its_receipt_says_so(make_app):
    seen = []

    def setup(box):
        reaped(box)
        original = box.run_helper

        async def run_helper(code):  # the build's own steps run while the container is cut
            seen.append(box.net)
            return await original(code)

        box.run_helper = run_helper

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert row["outcome"] == "done", receipt
    assert box.network[:2] == ["cut", "check"] and box.network[-2:] == ["check", "restore"]
    assert seen and set(seen) == {"cut"} and box.net == "open"
    assert receipt["offline"] == {"cut": True, "routes": 0, "dns": "fails", "held": True, "restored": True}
    assert any(line.startswith("Internet: cut for the build") for line in projects.receipt_lines(receipt))


async def test_a_build_whose_cut_fails_never_starts(make_app):
    def setup(box):
        box.cut_fails = True

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert row["status"] == "failed" and "could not start without internet" in row["error"]
    assert receipt is None and box.helper_runs == 0  # the build never started in the container
    assert box.network == ["cut", "restore"]  # a cut that failed halfway is put back
    assert (projects.projects_dir(app.home.root) / "owner" / "fix-the-bug").is_dir()  # never moved in
    assert not box.check_runner.started


async def test_a_build_whose_container_got_out_again_is_not_done(make_app):
    def setup(box):
        reaped(box)
        original = box.cut_internet

        async def cut():
            found = await original()
            box.net = "open"  # as if a route came back during the build
            return found

        box.cut_internet = cut

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert receipt["offline"]["held"] is False and row["outcome"] == "partial"
    assert any("had a way out again" in line for line in projects.receipt_lines(receipt))


async def test_a_restore_that_fails_is_reported_and_the_container_stopped(make_app):
    def setup(box):
        reaped(box)
        box.restore_fails = True

    row, receipt, box, app = await run_fixture(make_app, "fix-the-bug", setup)
    assert receipt["offline"]["restored"] is False and box.stops == 1
    assert any("could not be put back" in event["text"] for event in await events(app))
    assert "could not be put back" in str(app.bot.calls)
    assert any("next task starts on a fresh desktop" in line for line in projects.receipt_lines(receipt))


async def test_a_plain_owner_task_keeps_its_internet(make_app):
    app = make_app()
    box = LocalBox(projects.stage(app.home.root, "default"))
    app.sandbox = box
    app.client = Model(call("finish", result="Done."), INVALID)
    worker = adopt(app, DesktopWorker(app, box))
    task_id = await app.desktop_worker.enqueue(OWNER, "Look something up")
    await asyncio.wait_for(asyncio.shield(worker._job), 30)
    assert (await task_row(app, task_id))["status"] == "done"
    assert box.network == []


async def test_startup_puts_back_the_internet_of_a_build_container_it_could_not_stop(make_app):
    app = make_app()
    box = LocalBox(projects.stage(app.home.root, "default"))
    box.net = "cut"  # the last Dom process died mid-build

    async def stuck():
        box.stops += 1
        raise SandboxError("could not stop the desktop container")

    box.stop = stuck
    worker = adopt(app, DesktopWorker(app, box))
    await worker.recover([])
    assert box.network == ["restore"] and box.net == "open"

    box.net, box.network, box.restore_fails = "cut", [], True
    await worker.recover([])
    assert box.network == ["restore"]
    assert any("could not be put back" in event["text"] for event in await events(app))


async def test_startup_leaves_other_containers_networks_alone(make_app, tmp_path):
    app = make_app()
    box = LocalBox(tmp_path / "unused")  # a container with no projects staging folder: guests, Dom's own work

    async def stuck():
        raise SandboxError("could not stop the desktop container")

    box.stop = stuck
    worker = adopt(app, DesktopWorker(app, box))
    worker.container = "guest"
    await worker.recover([])
    assert box.network == []


def test_a_receipt_from_before_the_cut_counts_as_held():
    assert projects.offline_held({}) and projects.offline_lines(None) == []
    assert not projects.offline_held({"offline": {"cut": True, "held": False}})
    assert projects.offline_held({"offline": {"cut": True, "held": None}})
    assert "could not be checked" in projects.offline_lines({"cut": True, "held": None, "restored": True})[-1]
    assert "was stopped at the end" in projects.offline_lines({"cut": True, "restored": "stopped"})[-1]
