"""The container plugin runner without Docker: its command line, its seccomp profile, the plugin network's proof, and
which runner Dom picks. The real runs are in test_plugin_sandbox.py, against both runners."""

import inspect
import json
import re
import subprocess

import pytest

from dom.config import DesktopConfig
from dom.plugins import container_runner, runner as plugin_runner
from dom.plugins.container_runner import IMAGE, ContainerRunner, choose, seccomp_profile
from dom.plugins.manifest import Manifest
from dom.plugins.runner import PluginRunner, PluginsUnavailable
from test_plugins import MANIFEST

NETWORK = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true\ntimeout_seconds = 7\nmemory_mb = 96')


def runner(tmp_path, **options):
    return ContainerRunner(home=tmp_path, settings=DesktopConfig(), docker="/usr/bin/docker", **options)


def option(argv, name):
    return argv[argv.index(name) + 1]


def options(argv, name):
    return [argv[index + 1] for index, word in enumerate(argv) if word == name]


def test_each_call_is_a_fresh_locked_down_container_from_the_pinned_image(tmp_path, monkeypatch):
    monkeypatch.setattr(container_runner, "now", lambda: 1000.5)
    folder, lib, profile = tmp_path / "code" / "convert", tmp_path / "lib", tmp_path / "seccomp.json"
    argv = runner(tmp_path).argv("dom-plugin-1", folder, lib, profile, Manifest.parse(MANIFEST), False)
    assert argv[:4] == ["/usr/bin/docker", "run", "--rm", "-i"]
    assert "--pull=never" in argv and "--read-only" in argv and "--no-healthcheck" in argv
    assert option(argv, "--name") == "dom-plugin-1" and option(argv, "--network") == "none"
    assert option(argv, "--user") == "65534:65534" and option(argv, "--cap-drop") == "ALL"
    assert options(argv, "--security-opt") == ["no-new-privileges", f"seccomp={profile}"]
    assert option(argv, "--pids-limit") == "8" and option(argv, "--cpus") == "1"
    assert option(argv, "--memory") == "64m" and option(argv, "--memory-swap") == "64m"
    assert option(argv, "--tmpfs").startswith("/tmp:") and "size=8388608" in option(argv, "--tmpfs")
    assert options(argv, "--mount") == [f"type=bind,source={folder},target=/plugin,readonly",
                                        f"type=bind,source={lib},target=/dom,readonly"]
    assert "-v" not in argv and "--privileged" not in argv  # nothing else from this machine
    # This home's label, and a deadline past Dom's own wait (the manifest's 10 seconds, the start margin, the backstop).
    assert options(argv, "--label") == [runner(tmp_path).label, "dom.deadline=1020"]
    assert runner(tmp_path).label.startswith("dom.plugin=")
    assert IMAGE.startswith("python:") and "\x40sha256:" in IMAGE and argv[argv.index(IMAGE) - 1] == "/usr/bin/env"
    assert argv[argv.index(IMAGE) + 1:argv.index(IMAGE) + 3] == ["-i", "PATH=/usr/local/bin:/usr/bin:/bin"]
    # No fork, so no `timeout`: the container ends itself with an alarm a little after Dom stops waiting. The plugin is
    # PID 1, which ignores a signal left at its default action, so the alarm has a handler.
    assert "signal.signal(signal.SIGALRM, lambda *_: os._exit(124)); signal.alarm(15);" in argv[-1]
    assert argv[-4:-1] == ["-I", "-S", "-c"]


def test_a_comma_in_the_temporary_folder_stays_in_the_mount(tmp_path):
    folder = tmp_path / "a,b" / "c"
    argv = runner(tmp_path).argv("n", folder, folder, folder, Manifest.parse(MANIFEST), False)
    assert options(argv, "--mount")[0] == f'type=bind,"source={folder}",target=/plugin,readonly'


def test_only_a_network_plugin_called_online_joins_the_plugin_network(tmp_path):
    manifest = Manifest.parse(NETWORK)
    online = runner(tmp_path).argv("n", tmp_path, tmp_path, tmp_path, manifest, True)
    assert option(online, "--network") == "dom-plugins" and option(online, "--memory") == "96m"
    assert option(runner(tmp_path).argv("n", tmp_path, tmp_path, tmp_path, manifest, False), "--network") == "none"
    offline = Manifest.parse(MANIFEST)
    assert option(runner(tmp_path).argv("n", tmp_path, tmp_path, tmp_path, offline, True), "--network") == "none"


def rules(network):
    return json.loads(seccomp_profile(network))


def refused(profile, name):
    return [rule for rule in profile["syscalls"] if name in rule["names"]]


def bubblewrap_refuses():
    """The names of the calls Bubblewrap's filter refuses, from the comments on its syscall numbers."""
    source = inspect.getsource(plugin_runner)
    block = source[source.index("_NO_PROCESSES = ("):source.index("def _seccomp(")]
    names = re.findall(r"\),  # (\w+)", block)
    assert len(names) == len(plugin_runner._NO_PROCESSES) + len(plugin_runner._HARDENED)
    return [*names, "bind", "listen", "accept", "accept4"]


def test_the_seccomp_profile_is_bubblewraps_policy_by_name():
    for network in (False, True):
        profile = rules(network)
        assert profile["defaultAction"] == "SCMP_ACT_ALLOW"
        for rule in profile["syscalls"]:
            assert rule["action"] == "SCMP_ACT_ERRNO" and rule["errnoRet"] == 1  # EPERM, as Bubblewrap's filter
        for name in bubblewrap_refuses():
            assert refused(profile, name) and "args" not in refused(profile, name)[0], name
    assert [rule.get("args") for rule in refused(rules(False), "socket")] == [None]  # offline: no socket at all
    families = [rule["args"][0] for rule in refused(rules(True), "socket")]
    assert {(arg["op"], arg["value"]) for arg in families} == {
        ("SCMP_CMP_LT", 2), *(("SCMP_CMP_EQ", family) for family in range(3, 10)), ("SCMP_CMP_GT", 10),
    }  # online: AF_INET (2) and AF_INET6 (10) only


def test_bubblewrap_runs_offline_plugins_and_containers_run_network_plugins_where_docker_is(tmp_path, monkeypatch):
    settings = DesktopConfig()
    docker = ["/usr/local/bin/docker"]
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: docker[0])
    monkeypatch.setattr(PluginRunner, "unavailable", lambda self: None)
    monkeypatch.setattr(container_runner.os, "access", lambda path, mode: True)
    # The Pi: Bubblewrap for offline plugins, the container runner (internet, no LAN) for network plugins.
    pi = choose(tmp_path, None, settings, 9090)
    assert type(pi) is PluginRunner and isinstance(pi.online, ContainerRunner) and pi.online.web_port == 9090
    assert pi.online.online is pi.online
    # Bubblewrap without Docker: offline plugins only. Network plugins have nowhere to run, and never the host network.
    docker[0] = None
    assert type(choose(tmp_path, None, settings)) is PluginRunner and choose(tmp_path, None, settings).online is None
    # A Mac: containers for every plugin.
    docker[0] = "/usr/local/bin/docker"
    monkeypatch.setattr(PluginRunner, "unavailable", lambda self: "no bubblewrap")
    picked = choose(tmp_path, None, settings, 9090)
    assert isinstance(picked, ContainerRunner) and picked.kind == "container" and picked.web_port == 9090
    assert picked.online is picked
    docker[0] = None
    fallback = choose(tmp_path, None, settings)
    assert type(fallback) is PluginRunner and not fallback.self_test()


def test_a_host_without_docker_has_no_container_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: None)
    lonely = ContainerRunner(home=tmp_path, settings=DesktopConfig(), docker="docker")
    assert not lonely.self_test() and "Docker" in lonely.last_failure


class Docker:
    """A docker CLI that answers from a table and records each call."""

    def __init__(self, listed=b"", **codes):
        self.calls, self.envs, self.codes, self.listed = [], [], codes, listed

    def __call__(self, argv, **kwargs):
        self.calls.append(argv[1:])
        self.envs.append(kwargs.get("env"))
        if kwargs.get("timeout") is None:
            raise AssertionError("every docker call has a timeout")
        out = self.listed if argv[1] == "ps" else b""
        return subprocess.CompletedProcess(argv, self.codes.get(argv[1], 0), out, b"")


def test_the_sweep_removes_only_this_homes_containers_past_their_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(container_runner, "now", lambda: 2000.0)
    docker = Docker(listed=b"live 2005\ndead 1999\nold \n")
    sweeping = runner(tmp_path, run=docker)
    sweeping._sweep()
    listing, *removals = docker.calls
    assert listing[:4] == ["ps", "-a", "--filter", f"label={sweeping.label}"]  # this home only
    assert listing[-1] == '{{.ID}} {{.Label "dom.deadline"}}'
    # A live call, this process's or another's (`dom doctor`), is never past its deadline: it stays.
    assert removals == [["rm", "-f", "dead"], ["rm", "-f", "old"]]


def test_the_sweep_never_stops_a_call(tmp_path):
    def broken(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    runner(tmp_path, run=broken)._sweep()  # logs and goes on


def test_a_silent_docker_daemon_is_named_and_the_cli_gets_a_minimal_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/docker.sock")
    docker = Docker(version=1)
    down = runner(tmp_path, run=docker)
    assert not down.self_test() and down.last_failure == "Docker is not answering"
    assert docker.calls == [["version", "--format", "{{.Server.Version}}"]]
    assert docker.envs[0]["DOCKER_HOST"] == "unix:///tmp/docker.sock" and "OPENROUTER_API_KEY" not in docker.envs[0]
    assert set(docker.envs[0]) <= set(container_runner.DOCKER_ENV)


@pytest.mark.parametrize("exit_code", [0, 1, None])
def test_only_a_clean_completed_exchange_uses_docker_auto_removal(tmp_path, monkeypatch, exit_code):
    from io import BytesIO
    from types import SimpleNamespace

    from dom.plugins.manifest import read_plugin
    from test_plugins import write_plugin

    instance = runner(tmp_path)
    calls = []
    snapshot = read_plugin(write_plugin(tmp_path))

    def start(argv, **kwargs):
        assert "--rm" in argv
        calls.append(("run", option(argv, "--name")))
        return SimpleNamespace(returncode=exit_code, stderr=BytesIO())

    def answer(*args, **kwargs):
        if exit_code != 0:
            raise plugin_runner.PluginError("unfinished")
        return "ok"

    monkeypatch.setattr(instance, "_sweep", lambda: calls.append(("sweep", None)))
    monkeypatch.setattr(instance, "remove", lambda name: calls.append(("remove", name)))
    monkeypatch.setattr(instance, "_image_lost", lambda: None)
    monkeypatch.setattr(container_runner.subprocess, "Popen", start)
    monkeypatch.setattr(container_runner, "exchange", answer)
    if exit_code == 0:
        assert instance._container(snapshot, b"{}\n", False) == "ok"
    else:
        with pytest.raises(plugin_runner.PluginError, match="unfinished"):
            instance._container(snapshot, b"{}\n", False)
    assert [verb for verb, _ in calls[:2]] == ["sweep", "run"]
    assert calls[2:] == ([] if exit_code == 0 else [("remove", calls[1][1])])


def test_the_container_is_removed_even_when_removal_hangs(tmp_path):
    calls = []

    def hanging(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    hung = runner(tmp_path, run=hanging)
    hung.remove("dom-plugin-1")  # logs and goes on
    assert calls == [["/usr/bin/docker", "rm", "-f", "dom-plugin-1"]]


def test_a_pruned_image_is_tested_again_on_the_next_call(tmp_path):
    docker = Docker(image=1)  # `docker image inspect` fails: the image is gone
    lost = runner(tmp_path, run=docker)
    key = lost._probe_key()
    plugin_runner._PROBES[key] = (True, "", 0.0)
    try:
        with pytest.raises(PluginsUnavailable, match="fetches it again"):
            lost._image_lost()
        assert key not in plugin_runner._PROBES  # so self_test runs again, and pulls
    finally:
        plugin_runner._PROBES.pop(key, None)
    present = runner(tmp_path, run=Docker())
    present._image_lost()  # an image that is still there changes nothing


def test_the_plugin_network_proof_lasts_a_while_and_a_failure_is_retried_sooner(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(container_runner, "monotonic", lambda: clock[0])
    proving = runner(tmp_path)
    monkeypatch.setattr(proving, "_network_id", lambda: "net")
    answers = iter([None, "the plugin network can reach 192.0.2.80:80", None])
    proofs = []

    def prove():
        proofs.append(clock[0])
        proving._proved = "net"
        return next(answers)

    monkeypatch.setattr(proving, "_prove_network", prove)
    assert proving.network_ready() is None
    clock[0] += container_runner.ONLINE_SECONDS - 1
    assert proving.network_ready() is None and len(proofs) == 1  # still fresh
    clock[0] += 2
    assert "192.0.2.80" in proving.network_ready() and len(proofs) == 2  # expired: proved again, and failed
    clock[0] += container_runner.RETRY_SECONDS - 1
    assert "192.0.2.80" in proving.network_ready() and len(proofs) == 2
    clock[0] += 2
    assert proving.network_ready() is None and len(proofs) == 3


def test_a_network_call_is_refused_while_the_plugin_network_is_unproven(tmp_path, monkeypatch):
    refusing = runner(tmp_path)
    monkeypatch.setattr(refusing, "_network_locked", lambda: "the plugin network 'dom-plugins' is missing")
    monkeypatch.setattr(refusing, "_container", lambda *args, **kwargs: pytest.fail("no container without the proof"))
    snapshot = type("Snapshot", (), {"manifest": Manifest.parse(NETWORK)})()
    with pytest.raises(PluginsUnavailable, match="Network plugins are unavailable: the plugin network"):
        refusing._execute_locked(snapshot, b"{}\n", True)
    started = []
    monkeypatch.setattr(refusing, "_container", lambda *args, **kwargs: started.append(args[2]) or "ok")
    assert refusing._execute_locked(snapshot, b"{}\n", False) == "ok" and started == [False]  # a trial runs offline


# ---- no automatic image pulls on a Bubblewrap host; never a pull under the probe lock -----------------------------------

class NoImage:
    """subprocess.run for a host whose Docker answers but lacks the plugin image. A `docker pull` fails the test,
    unless `pulls` is given: then each pull waits for `release` and is recorded."""

    def __init__(self, pulls=None, release=None):
        self.calls, self.pulls, self.release, self.present = [], pulls, release, False

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if "pull" in argv:
            if self.pulls is None:
                pytest.fail(f"pulled an image: {argv}")
            self.pulls.append(argv)
            self.release.wait(5)
            self.present = True
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        missing = argv[1:3] == ["image", "inspect"] and not self.present
        return subprocess.CompletedProcess(argv, 1 if missing else 0, b"24.0\n", b"")


@pytest.fixture
def pi(tmp_path, monkeypatch):
    """A Bubblewrap host (the Pi) with Docker, whose subprocess.run is trapped: no image, and no pull allowed."""
    trap = NoImage()
    monkeypatch.setattr(subprocess, "run", trap)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("started a container"))
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(PluginRunner, "unavailable", lambda self: None)
    monkeypatch.setattr(PluginRunner, "_probe", lambda self: "")  # Bubblewrap's own offline probe passes
    monkeypatch.setattr(container_runner.os, "access", lambda path, mode: True)
    plugin_runner._PROBES.clear()
    yield trap
    plugin_runner._PROBES.clear()


MISSING = f"plugin image not present: run docker pull {IMAGE}"


def test_a_bubblewrap_host_never_pulls_the_plugin_image_on_a_plugin_call(tmp_path, pi):
    picked = choose(tmp_path, None, DesktopConfig())
    assert type(picked) is PluginRunner
    with pytest.raises(PluginsUnavailable) as raised:
        picked.run_request(tmp_path, {"tool": "length", "args": {}}, Manifest.parse(NETWORK), approved_hash="x")
    assert MISSING in str(raised.value)
    assert not any("pull" in call for call in pi.calls)
    assert picked.self_test()  # offline plugins still work


def test_a_pruned_image_on_a_bubblewrap_host_names_the_pull_command(tmp_path, pi):
    online = choose(tmp_path, None, DesktopConfig()).online
    plugin_runner._PROBES[online._probe_key()] = (True, "", 0.0)
    with pytest.raises(PluginsUnavailable, match=re.escape(f"run docker pull {IMAGE}")):
        online._image_lost()
    assert online._probe_key() not in plugin_runner._PROBES


def test_a_linux_host_without_bubblewrap_never_pulls_the_plugin_image(tmp_path, pi, monkeypatch):
    monkeypatch.setattr(PluginRunner, "unavailable", lambda self: "no bubblewrap")
    monkeypatch.setattr(container_runner.desktop_network, "in_vm", lambda: False)
    picked = choose(tmp_path, None, DesktopConfig())
    assert isinstance(picked, ContainerRunner) and picked.pull is False
    assert not picked.self_test() and MISSING in picked.last_failure
    assert not any("pull" in call for call in pi.calls)


def test_only_a_mac_may_fetch_the_plugin_image_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(PluginRunner, "unavailable", lambda self: "no bubblewrap")
    monkeypatch.setattr(container_runner.desktop_network, "in_vm", lambda: True)
    assert choose(tmp_path, None, DesktopConfig()).pull is True


def test_a_mac_fetches_the_image_in_the_background_without_holding_the_probe_lock(tmp_path, monkeypatch):
    import threading
    release, pulls = threading.Event(), []
    docker = NoImage(pulls, release)
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: "/usr/bin/docker")
    mac = runner(tmp_path, run=docker)
    monkeypatch.setattr(mac, "_run_probe", lambda network, **args: {"problems": []})
    plugin_runner._PROBES.clear()
    try:
        assert not mac.self_test() and "fetching the plugin image" in mac.last_failure
        assert not mac.self_test()  # cached: no second pull
        for _ in range(100):
            if pulls:
                break
            release.wait(0.01)
        assert len(pulls) == 1 and not plugin_runner._PROBE_LOCK.locked()  # the pull waits; the lock is free
        release.set()
        container_runner._PULLING.acquire(timeout=5)  # the pull is over
        container_runner._PULLING.release()
        assert mac.self_test()  # tested again at once, with the image there
        assert len(pulls) == 1
    finally:
        release.set()
        plugin_runner._PROBES.clear()


# ---- a stronger, fresher proof of the plugin network --------------------------------------------------------------------

def test_every_container_has_ipv6_switched_off(tmp_path):
    for network in (False, True):
        argv = runner(tmp_path).argv("n", tmp_path, tmp_path, tmp_path, Manifest.parse(NETWORK), network)
        assert options(argv, "--sysctl") == ["net.ipv6.conf.all.disable_ipv6=1"]


def probe_namespace():
    """The probe's own functions, loaded here with a stand-in for _dom."""
    import sys
    import types
    fake = types.ModuleType("_dom")
    fake.tool = lambda function: function
    fake.run = lambda: None
    sys.modules["_dom"] = fake
    try:
        space = {}
        exec(container_runner._PROBE_MAIN, space)
        return space
    finally:
        del sys.modules["_dom"]


LOOPBACK_INET6 = "00000000000000000000000000000001 01 80 10 80       lo\n"
ZERO = "0" * 32
LOOPBACK_ROUTE = " ".join([ZERO[:-1] + "1", "80", ZERO, "00", ZERO, "0" * 8, "0" * 7 + "2", "0" * 8, "802" + "00001",
                           "      lo\n"])


def test_the_probe_finds_an_ipv6_address_or_route_out():
    out = probe_namespace()["ipv6_out"]
    assert out("", "") == [] and out(LOOPBACK_INET6, LOOPBACK_ROUTE) == []
    assert out(LOOPBACK_INET6 + "20010db8000000000000000000000002 2a 40 00 00     eth0\n", LOOPBACK_ROUTE) == [
        "an IPv6 address on eth0"]
    route = LOOPBACK_ROUTE.replace("       lo", "     eth0")
    assert out(LOOPBACK_INET6, route) == ["an IPv6 route out through eth0"]
    # Both the offline and the online probe use it.
    assert container_runner._PROBE_MAIN.count("problems += ipv6_out(") == 1
    assert "if_inet6" in container_runner._PROBE_MAIN and "ipv6_route" in container_runner._PROBE_MAIN


def test_the_cloud_metadata_address_is_always_probed_and_must_not_answer():
    from dom.desktop import network
    assert network.METADATA == ".".join(["169", "254"] * 2) + ":80" and network.METADATA in network.SAMPLED
    lan = ["192.0.2.1:443"]
    results = {"203.0.113.1:443": "open", "192.0.2.1:443": "timeout",
               **{target: "timeout" for target in network.SAMPLED}}
    assert network.judge(results, "203.0.113.1:443", lan, [], set(lan)) is None
    for answer in ("open", "refused"):
        assert network.METADATA in network.judge({**results, network.METADATA: answer}, "203.0.113.1:443", lan, [],
                                                     set(lan))


def test_a_proof_lasts_a_minute_and_a_new_plugin_network_is_proved_again(tmp_path, monkeypatch):
    assert container_runner.ONLINE_SECONDS == 60
    clock, ids, proofs = [1000.0], ["net-a"], []
    monkeypatch.setattr(container_runner, "monotonic", lambda: clock[0])
    proving = runner(tmp_path)
    monkeypatch.setattr(proving, "_network_id", lambda: ids[0])

    def prove():
        proofs.append(clock[0])
        proving._proved = ids[0]
        return None

    monkeypatch.setattr(proving, "_prove_network", prove)
    assert proving.network_ready() is None and len(proofs) == 1
    clock[0] += 10
    assert proving.network_ready() is None and len(proofs) == 1
    ids[0] = "net-b"  # the bridge was removed and made again within the minute: its firewall is unproven
    assert proving.network_ready() is None and len(proofs) == 2


# ---- DNS on the plugin network ------------------------------------------------------------------------------------------

def test_an_online_call_resolves_through_public_dns_servers_not_the_hosts_lan_resolver(tmp_path):
    """Docker's resolver dials a non-loopback upstream from the container, where DOM-PLUGINS drops a LAN or Tailscale
    resolver: online containers get public servers instead."""
    manifest = Manifest.parse(NETWORK)
    online = runner(tmp_path).argv("n", tmp_path, tmp_path, tmp_path, manifest, True)
    assert options(online, "--dns") == ["1.1.1.1", "9.9.9.9"]
    assert options(runner(tmp_path).argv("n", tmp_path, tmp_path, tmp_path, manifest, False), "--dns") == []
    chosen = ContainerRunner(home=tmp_path, settings=DesktopConfig(plugin_dns=["8.8.8.8"]), docker="/usr/bin/docker")
    assert options(chosen.argv("n", tmp_path, tmp_path, tmp_path, manifest, True), "--dns") == ["8.8.8.8"]


@pytest.mark.parametrize("servers", [[], ["192.168.1.1"], ["100.100.100.100"], ["127.0.0.53"], ["2606:4700::1111"],
                                     ["dns.example"], ["1.1.1.1", "1.0.0.1", "9.9.9.9", "8.8.8.8"]])
def test_plugin_dns_must_be_one_to_three_public_ipv4_servers(servers):
    with pytest.raises(ValueError):
        DesktopConfig(plugin_dns=servers)


def test_the_probe_resolves_a_public_name_with_a_bounded_wait(monkeypatch):
    space = probe_namespace()
    asked = []

    class FakeSocket:
        AF_INET, SOCK_STREAM, gaierror = 2, 1, OSError

        @staticmethod
        def getaddrinfo(name, port, family, kind):
            asked.append((name, family, container_runner.os.environ.get("RES_OPTIONS")))
            if name == "nowhere.invalid":
                raise OSError("no answer")
            return [(2, 1, 6, "", ("192.0.2.7", port)), (2, 1, 6, "", ("192.0.2.7", port))]

    monkeypatch.setenv("RES_OPTIONS", "")  # restored after the test
    space["socket"] = FakeSocket
    assert space["lookup"]("example.com") == ["192.0.2.7"]
    assert space["lookup"]("nowhere.invalid") == []
    assert asked[0][:2] == ("example.com", 2) and asked[0][2] == "timeout:2 attempts:2"


def plugin_network(tmp_path, monkeypatch, resolved):
    """A runner whose plugin bridge is as configured, whose probe finds the LAN cut, and whose lookup of the public name
    gave `resolved`."""
    proving = ContainerRunner(home=tmp_path, settings=DesktopConfig(lan_probes=["192.0.2.1:443"]),
                              docker="/usr/bin/docker")
    details = {"Id": "net", "Driver": "bridge", "EnableIPv6": False, "IPAM": {"Config": [{"Subnet": "172.30.1.0/24"}]},
               "Options": {"com.docker.network.bridge.enable_icc": "false"}}
    monkeypatch.setattr(proving, "_docker", lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 0, json.dumps([details]), ""))
    monkeypatch.setattr(container_runner.desktop_network, "host_address", lambda control: None)
    monkeypatch.setattr(container_runner, "_answers", lambda target: True)
    seen = []

    def probe(network, **args):
        seen.append(args)
        results = {target: "timeout" for target in args["targets"]}
        return {"problems": [], "results": {**results, "1.1.1.1:443": "open"}, "resolved": resolved}

    monkeypatch.setattr(proving, "_run_probe", probe)
    return proving, seen


def test_the_plugin_network_proof_resolves_a_public_name(tmp_path, monkeypatch):
    proving, seen = plugin_network(tmp_path, monkeypatch, ["93.184.215.14"])
    assert proving._prove_network() is None
    assert seen[0]["resolve"] == container_runner.DNS_PROBE


@pytest.mark.parametrize("resolved", [[], ["192.168.1.1"], None])
def test_the_plugin_network_proof_fails_closed_when_public_names_do_not_resolve(tmp_path, monkeypatch, resolved):
    proving, _ = plugin_network(tmp_path, monkeypatch, resolved)
    reason = proving._prove_network()
    assert reason and "resolve" in reason and "plugin_dns" in reason
