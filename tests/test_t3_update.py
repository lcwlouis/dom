"""The T3 Code updater, with fakes for npm, systemctl and the gateway's HTTP: nothing here touches a real service."""

import asyncio
import json
import subprocess
import tarfile
import time

import httpx
import pytest

from dom.cli import main
from dom.config import T3Config, load_config
from dom.home import init_home
from dom.t3 import update
from dom.t3.client import T3Unavailable
from dom.t3.tools import FAILED, OFFERED, SKIPPED, Bridge
from tghelpers import OWNER

OLD, NEW = "1.2.3", "1.2.4"


class Machine:
    """What npm, systemctl and the gateway do, as far as the updater can tell."""

    def __init__(self, account, home):
        self.account, self.home = account, home
        self.calls = []
        self.healthy = {OLD, NEW}  # versions whose unit answers HTTP 200
        self.restarts = {}  # version -> NRestarts its unit reports
        self.latest = NEW
        self.npm_fails = False
        self.fail_enable = set()  # versions whose unit cannot be enabled
        self.now = 0.0

    def version_running(self):
        unit = self.account / "config/systemd/user/t3.service"
        for version in (OLD, NEW):
            if f"/{version}/" in unit.read_text():
                return version

    def run(self, args, **kwargs):
        self.calls.append(args)
        out = ""
        if args[1:3] == ["view", "t3"]:
            out = self.latest + "\n"
        elif args[1] == "install":
            if self.npm_fails:
                (self.account / ".local/t3" / NEW).mkdir(parents=True, exist_ok=True)
                raise subprocess.CalledProcessError(1, args, stderr="npm ERR! network\nnpm ERR! 404 no such package")
            version = args[args.index("--save-exact") + 1].removeprefix("t3@")
            make_package(self.account, version)
        elif args[:3] == ["systemctl", "--user", "show"]:
            version = self.version_running()
            out = f"ActiveState=active\nNRestarts={self.restarts.get(version, 0)}\n"
        elif args[:3] == ["systemctl", "--user", "enable"]:
            version = self.version_running()
            if version in self.fail_enable:
                raise subprocess.CalledProcessError(1, args)
            if version == NEW:  # the new T3 migrates its state on first start
                (self.account / ".t3-dom/userdata/state.db").write_text("migrated")
        elif args[:3] == ["systemctl", "--user", "is-active"]:
            return subprocess.CompletedProcess(args, 3, "", "")
        return subprocess.CompletedProcess(args, 0, out, "")

    def respond(self, request):
        return httpx.Response(200 if self.version_running() in self.healthy else 503)

    def sleep(self, seconds):
        self.now += seconds

    def clock(self):
        return self.now

    def systemctl(self, *words):
        return [call for call in self.calls if call[:2] == ["systemctl", "--user"] and list(call[2:]) == list(words)]


def make_package(account, version):
    package = account / ".local/t3" / version / "node_modules/t3"
    (package / "bin").mkdir(parents=True, exist_ok=True)
    (package / "bin/t3.mjs").touch()
    (package / "package.json").write_text(json.dumps({
        "name": "t3", "version": version, "bin": {"t3": "bin/t3.mjs"},
    }))


@pytest.fixture
def machine(tmp_path, monkeypatch):
    account = tmp_path / "account"
    home = tmp_path / "instance" / "home"
    init_home(home, "UTC")
    config_path = home / "config.toml"
    config_path.write_text(config_path.read_text().replace('version = "0.1.10"', f'version = "{OLD}"'))
    node = account / ".local/node/bin/node"
    node.parent.mkdir(parents=True)
    node.touch(mode=0o755)
    make_package(account, OLD)
    (account / ".t3-dom/userdata").mkdir(parents=True)
    (account / ".t3-dom/userdata/state.db").write_text("original")
    monkeypatch.setenv("HOME", str(account))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(account / "config"))
    fake = Machine(account, home)
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(update, "sleep", fake.sleep)
    monkeypatch.setattr(update, "monotonic", fake.clock)
    # the unit that `dom t3-service` wrote for the old version
    config = load_config(home).t3
    from dom import service as dom_service
    from dom.t3 import service
    unit = dom_service.user_unit_folder() / "t3.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(service.render_unit(node, service._package_entry(OLD), config.port))
    fake.calls.clear()
    fake.transport = httpx.MockTransport(fake.respond)
    return fake


def run_update(machine, **kwargs):
    config = load_config(machine.home).t3
    kwargs.setdefault("check", lambda home, config: None)
    return update.update(machine.home, config, NEW, transport=machine.transport, **kwargs)


def state(machine):
    return (machine.account / ".t3-dom/userdata/state.db").read_text()


def archives(machine):
    return sorted((machine.home.parent / "backups").glob("t3-state-*.tar.gz"))


def test_success_installs_backs_up_switches_and_prunes(machine):
    folders = machine.account / ".local/t3"
    make_package(machine.account, "1.0.0")  # older than the version being replaced
    backups = machine.home.parent / "backups"
    backups.mkdir()
    for index in range(2):
        old = backups / f"t3-state-1.0.0-{index}.tar.gz"
        old.touch()
        import os
        os.utime(old, (1000 + index, 1000 + index))
    seen = []
    outcome = run_update(machine, check=lambda home, config: seen.append((home, config.version)), progress=lambda _: None)

    assert outcome.ok and outcome.message == f"T3 Code bridge updated {OLD} → {NEW}"
    assert seen == [(machine.home, NEW)]
    assert load_config(machine.home).t3.version == NEW
    assert f"/{NEW}/" in (machine.account / "config/systemd/user/t3.service").read_text()
    assert (folders / OLD).is_dir() and (folders / NEW).is_dir() and not (folders / "1.0.0").exists()
    assert len(archives(machine)) == 2 and archives(machine)[-1].name.startswith(f"t3-state-{OLD}-")
    with tarfile.open(archives(machine)[-1]) as tar:
        assert tar.extractfile(".t3-dom/userdata/state.db").read() == b"original"
    assert state(machine) == "migrated"
    # the order the owner approved: install beside, stop, then the unit is rewritten, reloaded and started
    npm = next(call for call in machine.calls if call[1] == "install")
    assert npm[1:] == ["install", "--prefix", str(folders / NEW), "--save-exact", f"t3@{NEW}"]
    names = [call[2:] for call in machine.calls if call[0] == "systemctl"]
    assert names.index(["stop", "t3.service"]) < names.index(["daemon-reload"]) < names.index(["enable", "--now", "t3.service"])
    assert (machine.home.parent / "backups").stat()  # next to the home


def test_comment_beside_the_version_survives(machine):
    path = machine.home / "config.toml"
    path.write_text(path.read_text().replace(f'version = "{OLD}"', f'version = "{OLD}"  # pinned'))
    assert run_update(machine).ok
    assert f'version = "{NEW}"  # pinned' in path.read_text()


def test_unhealthy_gateway_rolls_back_version_state_and_unit(machine):
    machine.healthy = {OLD}
    outcome = run_update(machine)

    assert not outcome.ok
    assert outcome.message == (
        f"T3 Code bridge update {OLD} → {NEW} failed (no HTTP 200 from http://127.0.0.1:39731/ within 5 minutes); "
        f"rolled back to {OLD}."
    )
    assert machine.now >= 300
    assert load_config(machine.home).t3.version == OLD
    assert f"/{OLD}/" in (machine.account / "config/systemd/user/t3.service").read_text()
    assert state(machine) == "original"  # the newer T3's migration is undone
    assert not any(path.name.startswith(".t3-restore-") for path in machine.account.iterdir())
    assert (machine.account / ".local/t3" / OLD).is_dir()


def test_a_restart_fails_the_update_at_once(machine):
    machine.restarts[NEW] = 1
    outcome = run_update(machine)
    assert not outcome.ok and "t3.service is active after 1 restarts" in outcome.message
    assert machine.now == 0  # no waiting once it has restarted
    assert load_config(machine.home).t3.version == OLD and state(machine) == "original"


def test_dom_not_reaching_the_gateway_rolls_back(machine):
    def refuse(home, config):
        raise T3Unavailable("T3 tool failed or the machine is unreachable.")

    outcome = run_update(machine, check=refuse)
    assert not outcome.ok and "T3 tool failed or the machine is unreachable." in outcome.message
    assert outcome.message.endswith(f"rolled back to {OLD}.")
    assert load_config(machine.home).t3.version == OLD and state(machine) == "original"


def test_a_unit_that_will_not_start_rolls_back(machine):
    machine.fail_enable = {NEW}
    outcome = run_update(machine)
    assert not outcome.ok and "`systemctl enable t3.service` exited 1" in outcome.message
    assert load_config(machine.home).t3.version == OLD
    assert f"/{OLD}/" in (machine.account / "config/systemd/user/t3.service").read_text()


def test_a_failed_install_changes_nothing(machine):
    machine.npm_fails = True
    outcome = run_update(machine)
    assert not outcome.ok and outcome.message.endswith("`npm install t3@1.2.4` exited 1: npm ERR! 404 no such package); nothing was changed.")
    assert machine.systemctl("stop", "t3.service") == []
    assert not (machine.account / ".local/t3" / NEW).exists()
    assert load_config(machine.home).t3.version == OLD and not archives(machine)


def test_a_failed_rollback_says_where_the_backup_is(machine):
    machine.healthy = set()
    outcome = run_update(machine)
    assert not outcome.ok
    assert "the rollback to 1.2.3 failed too" in outcome.message and "The bridge may be down." in outcome.message
    assert str(archives(machine)[-1]) in outcome.message


def test_latest_version_skips_prereleases(machine):
    config = load_config(machine.home).t3
    assert update.latest_version(config) == NEW
    machine.latest = "0.2.0-beta.1"
    assert update.latest_version(config) is None
    assert not update.newer("0.1.9", "0.1.10") and update.newer("0.1.14", "0.1.10")


def test_probe_makes_one_read_only_call_when_signed_in(machine, monkeypatch):
    calls = []

    class Client:
        def __init__(self, base_url, token_path, cli, **kwargs):
            calls.append(("client", base_url, cli[:2]))

        def environments(self):
            return [{"environmentId": "off", "status": "offline"}, {"environmentId": "on", "status": "reachable"}]

        def call(self, tool, args):
            calls.append((tool, args))

    monkeypatch.setattr(update, "T3Client", Client)
    config = load_config(machine.home).t3
    update.probe(machine.home, config)  # not signed in: only the CLI is checked
    assert [call[0] for call in calls] == ["client"]
    (machine.home / "t3-token.json").write_text(json.dumps({"access_token": "x", "expires_at": time.time() + 60}))
    update.probe(machine.home, config)
    assert calls[-1] == ("t3_project_list", {"environmentId": "on", "limit": 1})
    (machine.home / "t3-token.json").write_text(json.dumps({"access_token": "x", "expires_at": time.time() - 1}))
    calls.clear()
    update.probe(machine.home, config)
    assert [call[0] for call in calls] == ["client"]


def test_cli_previews_then_updates(machine, monkeypatch, capsys):
    monkeypatch.setattr(update, "probe", lambda home, config: None)
    wait = update.wait_healthy
    monkeypatch.setattr(update, "wait_healthy", lambda config, **kw: wait(config, transport=machine.transport))
    assert main(["t3-update", str(machine.home)]) == 0
    out = capsys.readouterr().out
    assert f"{OLD} -> {NEW}" in out and "Dry run. Add --yes" in out
    assert machine.systemctl("stop", "t3.service") == [] and load_config(machine.home).t3.version == OLD
    assert main(["t3-update", str(machine.home), "--version", NEW, "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"T3 Code bridge updated {OLD} → {NEW}" in out and "Restart Dom" in out
    assert load_config(machine.home).t3.version == NEW
    assert main(["t3-update", str(machine.home), "--version", NEW]) == 0
    assert "already at" in capsys.readouterr().out
    assert main(["t3-update", str(machine.home), "--version", "../x"]) == 1


def test_cli_reports_a_failed_update(machine, monkeypatch, capsys):
    machine.healthy = {OLD}
    monkeypatch.setattr(update, "probe", lambda home, config: None)
    wait = update.wait_healthy
    monkeypatch.setattr(update, "wait_healthy", lambda config, **kw: wait(config, transport=machine.transport))
    assert main(["t3-update", str(machine.home), "--yes"]) == 1
    assert "rolled back" in capsys.readouterr().out


# ---- the owner-DM bridge -----------------------------------------------------------------------------------------

@pytest.fixture
def bridge(make_app, monkeypatch):
    app = make_app()
    app.config = app.config.model_copy(update={"t3": T3Config(enabled=True, version=OLD)})
    bridge = app.t3 = Bridge(app)
    monkeypatch.setattr(update, "installed", lambda: True)
    monkeypatch.setattr(update, "latest_version", lambda config: NEW)
    bridge.runs = []

    def fake_update(home, config, version, **kwargs):
        bridge.runs.append((home, config.version, version))
        return bridge.outcome

    bridge.outcome = update.Outcome(True, f"T3 Code bridge updated {OLD} → {NEW}")
    monkeypatch.setattr(update, "update", fake_update)
    return bridge


async def settle(app):
    await asyncio.gather(*list(app.dispatch._tasks))


def sent(app):
    return app.bot.of("send")


async def events(app):
    return [row.text for row in await app.store.get_recent_chat_window(OWNER) if row.role == "event"]


async def test_auto_update_runs_in_the_background_and_sends_one_silent_line(bridge):
    app = bridge.app
    await bridge.check_update()
    assert bridge.updating  # started, not finished: the daily job does not wait for it
    with pytest.raises(T3Unavailable):
        bridge.gateway()
    await settle(app)
    assert bridge.runs == [(app.home.root, OLD, NEW)]
    assert not bridge.updating and bridge.client is None
    assert app.config.t3.version == NEW
    [call] = sent(app)
    assert call[2] == f"T3 Code bridge updated {OLD} → {NEW}" and call[3]["disable_notification"] is True
    assert await events(app) == [f"T3 Code bridge updated {OLD} → {NEW}"]


async def test_a_failed_update_reaches_the_owner_and_dom_once(bridge):
    app = bridge.app
    message = f"T3 Code bridge update {OLD} → {NEW} failed (boom); rolled back to {OLD}."
    bridge.outcome = update.Outcome(False, message)
    await bridge.check_update()
    await settle(app)
    assert app.config.t3.version == OLD and await app.store.kv_get(FAILED) == NEW
    assert [call[2] for call in sent(app)] == [message] and "disable_notification" not in sent(app)[0][3]
    assert await events(app) == [message]
    await bridge.check_update()  # the same release is not tried again tomorrow
    await settle(app)
    assert len(bridge.runs) == 1 and len(sent(app)) == 1


async def test_nothing_happens_when_off_or_not_installed_or_not_newer(bridge, monkeypatch):
    app = bridge.app
    app.config = app.config.model_copy(update={"t3": app.config.t3.model_copy(update={"enabled": False})})
    await bridge.check_update()
    app.config = app.config.model_copy(update={"t3": app.config.t3.model_copy(update={"enabled": True})})
    monkeypatch.setattr(update, "installed", lambda: False)
    await bridge.check_update()
    monkeypatch.setattr(update, "installed", lambda: True)
    for latest in (None, OLD, "0.0.1"):  # a prerelease comes back as None
        monkeypatch.setattr(update, "latest_version", lambda config, latest=latest: latest)
        await bridge.check_update()
    await settle(app)
    assert bridge.runs == [] and sent(app) == [] and not bridge.updating


async def test_a_lookup_failure_reaches_dom_without_a_dm(bridge, monkeypatch):
    def offline(config):
        raise update.UpdateError("npm exited 1")

    monkeypatch.setattr(update, "latest_version", offline)
    await bridge.check_update()
    assert sent(bridge.app) == [] and await events(bridge.app) == ["T3 Code update check failed: npm exited 1"]


async def test_never_updates_during_a_send_card_or_an_operation(bridge):
    from dom.t3.tools import Pending

    app = bridge.app
    bridge.pending["token"] = Pending(1, time.monotonic() + 600, {}, {}, "text")
    await bridge.check_update()
    assert bridge.runs == [] and not bridge.updating
    bridge.pending["token"] = Pending(1, time.monotonic() - 1, {}, {}, "text")  # expired: no longer in the way
    async with bridge.lock:  # an operation in progress
        await bridge.check_update()
        assert not bridge.updating
    await bridge.check_update()
    await settle(app)
    assert bridge.runs == [(app.home.root, OLD, NEW)]


async def test_restart_is_refused_while_updating(bridge):
    from dom.web.api_system import restart_refusal

    bridge.updating = True
    assert "being updated" in restart_refusal(bridge.app)
    bridge.updating = False


async def test_auto_update_off_offers_a_card_once_and_skip_is_remembered(bridge):
    from dom.telegram.handlers import handle_callback
    from test_owner_controls import buttons, callback

    app = bridge.app
    app.config = app.config.model_copy(update={"t3": app.config.t3.model_copy(update={"auto_update": False})})
    await bridge.check_update()
    await bridge.check_update()
    [card] = sent(app)
    assert NEW in card[2]
    assert buttons(card[3]["reply_markup"]) == [[("Update", f"t3update:{NEW}"), ("Skip", f"t3skip:{NEW}")]]
    assert bridge.runs == [] and await app.store.kv_get(OFFERED) == NEW

    await handle_callback(app, callback(app, OWNER + 1, f"t3skip:{NEW}"))  # only the owner decides
    assert await app.store.kv_get(SKIPPED) is None
    await handle_callback(app, callback(app, OWNER, f"t3skip:{NEW}"))
    assert await app.store.kv_get(SKIPPED) == NEW
    app.config = app.config.model_copy(update={"t3": app.config.t3.model_copy(update={"auto_update": True})})
    await bridge.check_update()  # skipped for good, even by auto-update
    assert bridge.runs == []


async def test_tapping_update_starts_it_unless_busy_or_stale(bridge):
    from dom.telegram.handlers import handle_callback
    from test_owner_controls import callback

    app = bridge.app
    app.config = app.config.model_copy(update={"t3": app.config.t3.model_copy(update={"auto_update": False})})
    bridge.updating = True
    await handle_callback(app, callback(app, OWNER, f"t3update:{NEW}"))
    assert "busy" in sent(app)[-1][2] and bridge.runs == []
    bridge.updating = False
    await handle_callback(app, callback(app, OWNER, f"t3update:{OLD}"))
    assert "already at" in sent(app)[-1][2]
    await handle_callback(app, callback(app, OWNER, "t3update:../x"))
    await handle_callback(app, callback(app, OWNER, f"t3update:{NEW}"))
    assert f"Updating the T3 Code bridge to {NEW}" in sent(app)[-1][2]
    await settle(app)
    assert bridge.runs == [(app.home.root, OLD, NEW)] and app.config.t3.version == NEW
    assert sent(app)[-1][2] == f"T3 Code bridge updated {OLD} → {NEW}"
