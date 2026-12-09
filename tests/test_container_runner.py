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
    block = source[source.index("_NO_PROCESSES = ("):source.index("_SERVER_SOCKETS = (")]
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
    answers = iter([None, "the plugin network can reach 192.0.2.80:80", None])
    proofs = []

    def prove():
        proofs.append(clock[0])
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
