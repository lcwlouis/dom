import json
import shlex
import subprocess

import pytest

from dom.cli import main
from dom.config import Config
from dom.desktop import network
from dom.desktop.network import CHAIN, PLUGIN_CHAIN, PROBE_SCRIPT, check, firewall_script, jump, rules, setup

SUBNET = "172.30.0.0/24"
PLUGINS = "172.30.1.0/24"
JUMPS = [jump(SUBNET), jump(PLUGINS, PLUGIN_CHAIN)]
ICC = "com.docker.network.bridge.enable_icc"
LAN = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16",
       "0.0.0.0/8", "192.0.0.0/24", "198.18.0.0/15", "224.0.0.0/3")


def test_rules_for_subnet():
    subnet = "198.51.100.0/24"
    assert CHAIN == "DOM-DESKTOP"
    assert rules(subnet) == [
        ("-m", "addrtype", "--dst-type", "LOCAL", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"),
        ("-m", "addrtype", "--dst-type", "LOCAL", "-j", "DROP"),
        ("-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "RETURN"),
        ("-d", subnet, "-j", "RETURN"),
        *[("-d", dst, "-j", "DROP") for dst in LAN],
    ]
    assert jump(subnet) == ("-s", subnet, "-j", "DOM-DESKTOP")


class Runner:
    """A small stateful stand-in for docker and iptables."""

    def __init__(self, subnet=SUBNET):
        self.chains = {"DOCKER-USER": [], "INPUT": []}
        self.networks = {}  # name: (subnet, options) of the bridges docker has
        self.subnet = subnet
        self.commands = []
        self.check_status = None  # a status for every query that finds nothing

    def mutations(self):
        return [cmd for cmd in self.commands if cmd[0] == "iptables" and cmd[2] != "-C" and cmd[2] != "-S"]

    def __call__(self, args, **kwargs):
        args = tuple(args)
        self.commands.append(args)
        if args[:3] == ("docker", "network", "inspect"):
            if args[3] not in self.networks:
                return subprocess.CompletedProcess(args, 1, "[]")
            subnet, options = self.networks[args[3]]
            body = [{"Driver": "bridge", "EnableIPv6": False, "IPAM": {"Config": [{"Subnet": subnet}]}, "Options": options}]
            return subprocess.CompletedProcess(args, 0, json.dumps(body))
        if args[:3] == ("docker", "network", "create"):
            options = dict(args[index + 1].split("=", 1) for index, word in enumerate(args) if word == "-o")
            self.networks[args[-1]] = (self.subnet if args[-1] == "dom-desktop" else args[args.index("--subnet") + 1],
                                       options)
            return subprocess.CompletedProcess(args, 0)
        if args[0] != "iptables":
            return subprocess.CompletedProcess(args, 0)
        assert args[1] == "-w", f"iptables must be called with -w: {args}"
        op, chain, rest = args[2], args[3], args[4:]
        absent = subprocess.CompletedProcess(args, self.check_status or 1)
        if op == "-N":
            assert chain not in self.chains
            self.chains[chain] = []
        elif op == "-S":
            if chain not in self.chains:
                return absent
            lines = [f"-A {chain} {shlex.join(rule)}" for rule in self.chains[chain]]
            return subprocess.CompletedProcess(args, 0, "\n".join([f"-N {chain}", *lines]) + "\n")
        elif op == "-C":
            if chain not in self.chains or tuple(rest) not in self.chains[chain]:
                return absent
        elif op == "-I":
            self.chains[chain].insert(int(rest[0]) - 1, tuple(rest[1:]))
        elif op == "-A":
            self.chains[chain].append(tuple(rest))
        elif op == "-D":
            del self.chains[chain][int(rest[0]) - 1]
        else:
            raise AssertionError(f"unexpected iptables call: {args}")
        return subprocess.CompletedProcess(args, 0)


def test_setup_builds_both_chains_and_puts_the_jumps_first(tmp_path, capsys):
    config = Config(home=tmp_path, desktop_mode="local")
    runner = Runner()
    runner.chains["INPUT"] = [("-j", "ACCEPT")]
    runner.chains["DOCKER-USER"] = [("-j", "RETURN")]
    setup(config, runner)
    assert runner.chains[CHAIN] == rules(SUBNET) and runner.chains[PLUGIN_CHAIN] == rules(PLUGINS)
    assert runner.chains["DOCKER-USER"] == [*JUMPS, ("-j", "RETURN")]
    assert runner.chains["INPUT"] == [*JUMPS, ("-j", "ACCEPT")]
    assert ("docker", "network", "create", "--driver", "bridge", "--ipv6=false",
            "--subnet", SUBNET, "dom-desktop") in runner.commands
    # Plugins get their own bridge, where containers cannot reach each other.
    assert ("docker", "network", "create", "--driver", "bridge", "--ipv6=false", "-o", f"{ICC}=false",
            "--subnet", PLUGINS, "dom-plugins") in runner.commands
    assert capsys.readouterr().out.count("iptables -w") == len(runner.mutations())


def test_a_plugin_bridge_that_lets_containers_talk_is_refused(tmp_path):
    runner = Runner()
    runner.networks["dom-plugins"] = (PLUGINS, {})
    with pytest.raises(ValueError, match="enable_icc=false"):
        setup(Config(home=tmp_path, desktop_mode="local"), runner)
    assert runner.mutations() == []


def test_the_plugin_subnet_must_not_overlap_the_desktops(tmp_path):
    config = Config(home=tmp_path, desktop_mode="local").model_copy(update={"desktop": Config(
        home=tmp_path, desktop_mode="local").desktop.model_copy(update={"plugin_subnet": "172.16.0.0/12"})})
    with pytest.raises(ValueError, match="overlap"):
        setup(config, Runner())


def test_the_vm_script_inserts_the_same_chains_and_jumps_without_flushing(tmp_path):
    script = firewall_script(Config(home=tmp_path, desktop_mode="local"))
    assert " -F " not in script and " -D " not in script and script.startswith("#!/bin/sh\nset -e\n")
    for chain, subnet in ((CHAIN, SUBNET), (PLUGIN_CHAIN, PLUGINS)):
        for position, rule in enumerate(rules(subnet), 1):
            assert (f"{shlex.join(['iptables', '-w', '-C', chain, *rule])} 2>/dev/null || "
                    f"{shlex.join(['iptables', '-w', '-I', chain, str(position), *rule])}") in script.splitlines()
    for parent in ("DOCKER-USER", "INPUT"):
        for position, entry in enumerate(JUMPS, 1):
            assert shlex.join(["iptables", "-w", "-I", parent, str(position), *entry]) in script
    assert PLUGIN_CHAIN not in firewall_script(Config(home=tmp_path, desktop_mode="local"), plugins=False)


def test_a_host_with_bubblewrap_gets_no_plugin_bridge(tmp_path):
    config = Config(home=tmp_path, desktop_mode="local")
    clashing = config.model_copy(update={"desktop": config.desktop.model_copy(update={"plugin_subnet": "172.16.0.0/12"})})
    runner = Runner()
    setup(clashing, runner, plugins=False)  # a clashing plugin subnet does not matter where it is never used
    assert list(runner.networks) == ["dom-desktop"] and PLUGIN_CHAIN not in runner.chains
    assert runner.chains["DOCKER-USER"] == [jump(SUBNET)]


def test_setup_is_idempotent(tmp_path, capsys):
    config = Config(home=tmp_path, desktop_mode="local")
    runner = Runner()
    setup(config, runner)
    capsys.readouterr()
    runner.commands.clear()
    setup(config, runner)
    assert runner.mutations() == [] and not any(cmd[1:3] == ("network", "create") for cmd in runner.commands)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("before", [
    [("-j", "RETURN"), jump(SUBNET)],
    [("-j", "RETURN"), jump(SUBNET), ("-j", "DROP"), jump(SUBNET)],
    [("-j", "RETURN")],
    [JUMPS[1], JUMPS[0], ("-j", "RETURN")],
    [JUMPS[0], ("-j", "RETURN"), JUMPS[1]],
])
def test_setup_moves_displaced_jumps_back_to_the_top(tmp_path, before):
    runner = Runner()
    runner.chains["DOCKER-USER"] = list(before)
    runner.chains["INPUT"] = list(before)
    setup(Config(home=tmp_path, desktop_mode="local"), runner)
    for parent in ("DOCKER-USER", "INPUT"):
        others = [rule for rule in before if rule not in JUMPS]
        assert runner.chains[parent] == [*JUMPS, *others]


def test_setup_completes_a_partially_built_chain_in_order(tmp_path):
    runner = Runner()
    runner.chains[CHAIN] = [rules(SUBNET)[0], rules(SUBNET)[4]]
    setup(Config(home=tmp_path, desktop_mode="local"), runner)
    assert runner.chains[CHAIN] == rules(SUBNET)


def test_setup_never_leaves_the_jump_missing_while_moving_it(tmp_path):
    runner = Runner()
    runner.chains["DOCKER-USER"] = [("-j", "RETURN"), jump(SUBNET)]
    seen = []
    original = runner.__call__

    def watch(args, **kwargs):
        result = original(args, **kwargs)
        if tuple(args)[:3] == ("iptables", "-w", "-D"):
            seen.append(jump(SUBNET) in runner.chains["DOCKER-USER"])
        return result

    setup(Config(home=tmp_path, desktop_mode="local"), watch)
    assert seen == [True]
    assert runner.chains["DOCKER-USER"] == [*JUMPS, ("-j", "RETURN")]


def test_check_runs_the_probe_in_a_throwaway_container_and_never_pulls(tmp_path):
    runner = Runner()
    check(Config(home=tmp_path, desktop_mode="local"), "192.0.2.1", run=runner)
    cmd, = runner.commands
    assert cmd == ("docker", "run", "--rm", "--pull=never", "--network", "dom-desktop", "alpine:3.22",
                   "sh", "-c", PROBE_SCRIPT, "probe", "3", "1.1.1.1:443", "192.0.2.1:443")


@pytest.mark.parametrize(("status", "message"), [(7, "can reach"), (8, "control"), (125, "could not verify")])
def test_check_reports_each_probe_outcome(tmp_path, status, message):
    with pytest.raises(ValueError, match=message):
        check(Config(home=tmp_path, desktop_mode="local"), "192.0.2.1", run=lambda args, **kw: subprocess.CompletedProcess(args, status))


def test_desktop_cli_accepts_home(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('[desktop]\nmode = "local"\n')
    seen = []
    monkeypatch.setattr(network, "in_vm", lambda: False)
    monkeypatch.setattr("dom.plugins.container_runner.uses_containers", lambda home: False)
    monkeypatch.setattr("dom.cli.desktop_network.setup", lambda config, plugins: seen.append((config.home, plugins)))
    assert main(["desktop-setup", str(tmp_path), "--yes"]) == 0
    assert seen == [(tmp_path, False)]  # Bubblewrap here: no plugin bridge


def test_desktop_cli_on_a_mac_writes_the_vm_script(tmp_path, monkeypatch, capsys):
    (tmp_path / "config.toml").write_text('[desktop]\nmode = "local"\n')
    created = []
    monkeypatch.setattr(network, "in_vm", lambda: True)
    monkeypatch.setattr("dom.plugins.container_runner.uses_containers", lambda home: True)
    monkeypatch.setattr("dom.cli.desktop_network.setup", lambda config, plugins: pytest.fail("no iptables on a Mac"))
    monkeypatch.setattr("dom.cli.desktop_network.create_bridges", lambda config, plugins: created.append(config.home))
    assert main(["desktop-setup", str(tmp_path), "--yes"]) == 0
    assert created == [tmp_path]
    assert (tmp_path / "desktop-firewall.sh").read_text() == firewall_script(Config(home=tmp_path, desktop_mode="local"))
    assert "docker-desktop-on-a-mac" in capsys.readouterr().out


@pytest.mark.parametrize("status", [2, 4, 127])
def test_only_status_one_means_the_rule_is_absent(tmp_path, status):
    runner = Runner()
    runner.check_status = status
    with pytest.raises(subprocess.CalledProcessError):
        setup(Config(home=tmp_path, desktop_mode="local"), runner)
    assert runner.mutations() == []
