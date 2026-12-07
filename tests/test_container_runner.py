"""The container plugin runner without Docker: its command line, and which runner Dom picks. The real runs are in
test_plugin_sandbox.py, against both runners."""


from dom.config import DesktopConfig
from dom.plugins import container_runner
from dom.plugins.container_runner import IMAGE, ContainerRunner, choose
from dom.plugins.manifest import Manifest
from dom.plugins.runner import PluginRunner
from test_plugins import MANIFEST

NETWORK = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true\ntimeout_seconds = 7\nmemory_mb = 96')


def runner(tmp_path):
    return ContainerRunner(home=tmp_path, settings=DesktopConfig(network="dom-desktop"), docker="/usr/bin/docker")


def option(argv, name):
    return argv[argv.index(name) + 1]


def test_each_call_is_a_fresh_locked_down_container_from_the_pinned_image(tmp_path):
    folder, lib = tmp_path / "code" / "convert", tmp_path / "lib"
    argv = runner(tmp_path).argv("dom-plugin-1", folder, lib, Manifest.parse(MANIFEST), False)
    assert argv[:4] == ["/usr/bin/docker", "run", "--rm", "-i"]
    assert "--pull=never" in argv and "--read-only" in argv and "--no-healthcheck" in argv
    assert option(argv, "--name") == "dom-plugin-1" and option(argv, "--network") == "none"
    assert option(argv, "--user") == "65534:65534" and option(argv, "--cap-drop") == "ALL"
    assert option(argv, "--security-opt") == "no-new-privileges" and "seccomp=unconfined" not in argv
    assert option(argv, "--pids-limit") == "32" and option(argv, "--cpus") == "1"
    assert option(argv, "--memory") == "64m" and option(argv, "--memory-swap") == "64m"
    assert option(argv, "--tmpfs").startswith("/tmp:") and "size=8388608" in option(argv, "--tmpfs")
    mounts = [argv[index + 1] for index, word in enumerate(argv) if word == "--mount"]
    assert mounts == [f"type=bind,source={folder},target=/plugin,readonly", f"type=bind,source={lib},target=/dom,readonly"]
    assert "-v" not in argv and "--privileged" not in argv  # nothing else from this machine
    assert IMAGE.startswith("python:") and "\x40sha256:" in IMAGE and argv[argv.index(IMAGE) - 1] == "/usr/bin/timeout"
    # The container kills itself a little after Dom stops waiting (the manifest's 10 seconds, plus the start margin).
    assert argv[argv.index(IMAGE) + 1:argv.index(IMAGE) + 4] == ["-s", "KILL", "20s"]
    assert argv[argv.index(IMAGE) + 4:argv.index(IMAGE) + 6] == ["/usr/bin/env", "-i"]  # no environment but PATH


def test_only_a_network_plugin_called_online_joins_the_desktop_network(tmp_path):
    manifest = Manifest.parse(NETWORK)
    online = runner(tmp_path).argv("n", tmp_path, tmp_path, manifest, True)
    assert option(online, "--network") == "dom-desktop" and option(online, "--memory") == "96m"
    assert option(runner(tmp_path).argv("n", tmp_path, tmp_path, manifest, False), "--network") == "none"  # a trial
    offline = Manifest.parse(MANIFEST)
    assert option(runner(tmp_path).argv("n", tmp_path, tmp_path, offline, True), "--network") == "none"


def test_dom_picks_bubblewrap_where_it_exists_and_containers_only_without_it(tmp_path, monkeypatch):
    settings = DesktopConfig()
    monkeypatch.setattr(PluginRunner, "unavailable", lambda self: None)
    monkeypatch.setattr(container_runner.os, "access", lambda path, mode: True)
    assert type(choose(tmp_path, None, settings)) is PluginRunner
    monkeypatch.setattr(PluginRunner, "unavailable", lambda self: "no bubblewrap")
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: "/usr/local/bin/docker")
    picked = choose(tmp_path, None, settings)
    assert isinstance(picked, ContainerRunner) and picked.kind == "container"
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: None)
    fallback = choose(tmp_path, None, settings)
    assert type(fallback) is PluginRunner and not fallback.self_test()


def test_a_host_without_docker_has_no_container_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: None)
    lonely = ContainerRunner(home=tmp_path, settings=DesktopConfig(), docker="docker")
    assert not lonely.self_test() and "Docker" in lonely.last_failure


def test_the_container_is_removed_even_when_removal_hangs(tmp_path):
    import subprocess

    calls = []

    def hanging(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    hung = ContainerRunner(home=tmp_path, settings=DesktopConfig(), docker="/usr/bin/docker", run=hanging)
    hung.remove("dom-plugin-1")  # logs and goes on
    assert calls == [["/usr/bin/docker", "rm", "-f", "dom-plugin-1"]]
