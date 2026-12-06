"""The T3 Code updater, with fakes for npm, systemctl and the gateway's HTTP: nothing here touches a real service."""

import asyncio
import json
import os
import subprocess
import tarfile
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from dom import release
from dom.cli import main
from dom.config import T3Config, load_config
from dom.home import init_home
from dom.t3 import update
from dom.t3.client import T3Unavailable
from dom.t3.tools import ERRORS, FAILED, OFFERED, SKIPPED, Bridge
from tghelpers import OWNER

OLD, NEW, BIGGER = "1.2.3", "1.2.4", "1.3.0"


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat().replace("+00:00", "Z")


class Machine:
    """What npm, systemctl and the gateway do, as far as the updater can tell."""

    def __init__(self, account, home):
        self.account, self.home = account, home
        self.calls = []
        self.envs = []
        self.healthy = {OLD, NEW}  # versions whose unit answers HTTP 200
        self.restarts = {}  # version -> NRestarts its unit reports
        self.times = {
            "created": ago(days=900), "modified": ago(days=1), "1.2.2": ago(days=200), OLD: ago(days=100),
            "1.2.5": ago(days=2),  # too fresh
            NEW: ago(days=10), BIGGER: ago(days=9), "2.0.0-beta.1": ago(days=30),
        }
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
        self.envs.append(kwargs.get("env"))
        out = ""
        if args[1:4] == ["view", "t3", "time"]:
            out = json.dumps(self.times)
        elif args[1] == "install":
            if self.npm_fails:
                (self.account / ".local/t3" / NEW).mkdir(parents=True, exist_ok=True)
                raise subprocess.CalledProcessError(1, args, stderr="npm ERR! network\nnpm ERR! 404 no such package")
            version = args[-1].removeprefix("t3@")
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
    for name in (OLD, "0.9.0"):  # runtimes the service staged, as folders named by version
        (account / ".t3-dom/runtime/versions" / name).mkdir(parents=True)
        (account / ".t3-dom/runtime/versions" / name / "bundle").write_text(name)
    monkeypatch.setenv("HOME", str(account))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(account / "config"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-bot-token")
    fake = Machine(account, home)
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(update, "sleep", fake.sleep)
    monkeypatch.setattr(update, "monotonic", fake.clock)
    # the unit that `dom t3-service` wrote for the old version
    from dom import service as dom_service
    from dom.t3 import service
    config = load_config(home).t3
    unit = dom_service.user_unit_folder() / "t3.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(service.render_unit(node, service._package_entry(OLD), config.port))
    fake.calls.clear()
    fake.transport = httpx.MockTransport(fake.respond)
    return fake


def run_update(machine, version=NEW, **kwargs):
    config = load_config(machine.home).t3
    kwargs.setdefault("check", lambda home, config: None)
    return update.run(machine.home, config, version, transport=machine.transport, **kwargs)


def state(machine):
    return (machine.account / ".t3-dom/userdata/state.db").read_text()


def archives(machine):
    return sorted(update.backups_folder().glob("t3-state-*.tar.gz"))


def unit_version(machine):
    return machine.version_running()


# ---- choosing a release ------------------------------------------------------------------------------------------

def test_candidates_wait_a_week_skip_prereleases_and_split_by_minor(machine):
    config = load_config(machine.home).t3
    assert update.candidates(config) == (NEW, BIGGER)  # 1.2.5 is two days old, 2.0.0-beta.1 is a prerelease
    machine.times[NEW] = ago(days=3)
    assert update.candidates(config) == (None, BIGGER)
    machine.times[BIGGER] = ago(days=3)
    assert update.candidates(config) == (None, None)
    assert not update.newer("0.1.9", "0.1.10") and update.newer("0.1.14", "0.1.10")


def test_npm_runs_with_an_allowlisted_environment(machine):
    update.candidates(load_config(machine.home).t3)
    run_update(machine)
    envs = [env for env in machine.envs if env is not None]
    assert envs and all("TELEGRAM_BOT_TOKEN" not in env and set(env) <= {*update.ENV_PASSTHROUGH} for env in envs)
    assert envs[0]["PATH"].startswith(str(machine.account / ".local/node/bin"))


# ---- the update --------------------------------------------------------------------------------------------------

def test_success_installs_with_a_cutoff_backs_up_privately_switches_and_prunes(machine):
    folders = machine.account / ".local/t3"
    make_package(machine.account, "1.0.0")  # older than the version being replaced
    backups = update.backups_folder()
    backups.mkdir(parents=True)
    for index in range(2):
        old = backups / f"t3-state-1.0.0-{index}.tar.gz"
        old.touch()
        os.utime(old, (1000 + index, 1000 + index))
    seen, steps = [], []
    outcome = run_update(machine, check=lambda home, config: seen.append((home, config.version)), progress=steps.append)

    assert outcome == update.Outcome(True, f"T3 Code bridge updated {OLD} → {NEW}", "ok")
    assert seen == [(machine.home, NEW)] and len(steps) == 6
    assert load_config(machine.home).t3.version == NEW
    assert f"/{NEW}/" in (machine.account / "config/systemd/user/t3.service").read_text()
    assert (folders / OLD).is_dir() and (folders / NEW).is_dir() and not (folders / "1.0.0").exists()
    # the archives live in their own private folder, never in the home's backups that leave the machine
    assert backups == machine.account / ".local/share/dom/t3-backups" and backups.stat().st_mode & 0o777 == 0o700
    assert not (machine.home.parent / "backups").exists()
    assert len(archives(machine)) == 2 and archives(machine)[-1].name.startswith(f"t3-state-{OLD}-")
    assert archives(machine)[-1].stat().st_mode & 0o777 == 0o600
    with tarfile.open(archives(machine)[-1]) as tar:
        assert tar.extractfile(".t3-dom/userdata/state.db").read() == b"original"
        assert not any("runtime" in name for name in tar.getnames())
    assert state(machine) == "migrated"
    # staged runtimes are pruned to the versions kept
    assert sorted(path.name for path in (machine.account / ".t3-dom/runtime/versions").iterdir()) == [OLD]
    npm = next(call for call in machine.calls if len(call) > 1 and call[1] == "install")
    assert npm[1:4] == ["install", "--prefix", str(folders / NEW)] and npm[-1] == f"t3@{NEW}"
    assert "--save-exact" in npm and "--ignore-scripts" in npm
    cutoff = next(arg for arg in npm if arg.startswith("--before="))
    assert datetime.fromisoformat(cutoff.removeprefix("--before=")) <= datetime.now(timezone.utc) - timedelta(days=7, seconds=-1)  # rounded up to the second
    names = [call[2:] for call in machine.calls if call[0] == "systemctl"]
    assert names.index(["stop", "t3.service"]) < names.index(["daemon-reload"]) < names.index(["enable", "--now", "t3.service"])
    assert update.read_state(machine.home)["status"] == "done" and update.read_state(machine.home)["ok"] is True


def test_the_flag_can_let_install_scripts_run(machine):
    config = load_config(machine.home).t3.model_copy(update={"ignore_scripts": False})
    update.run(machine.home, config, NEW, check=lambda *a: None, transport=machine.transport)
    npm = next(call for call in machine.calls if len(call) > 1 and call[1] == "install")
    assert "--ignore-scripts" not in npm


def test_the_journal_names_each_step_before_it_runs(machine):
    seen = []
    run_update(machine, progress=lambda text: seen.append((text, update.read_state(machine.home)["step"])))
    assert [step for _, step in seen] == ["check", "install", "stop", "config", "health", "probe"]
    assert update.read_state(machine.home)["archive"].startswith(str(update.backups_folder()))


def test_comment_beside_the_version_survives(machine):
    path = machine.home / "config.toml"
    path.write_text(path.read_text().replace(f'version = "{OLD}"', f'version = "{OLD}"  # pinned'))
    assert run_update(machine).ok
    assert f'version = "{NEW}"  # pinned' in path.read_text()
    assert (machine.home / "config.toml.bak").exists()  # written the way the dashboard writes settings


def test_a_second_update_never_runs_beside_the_first(machine):
    with update._lock(machine.home):
        outcome = run_update(machine)
        assert outcome.kind == "busy" and update.read_state(machine.home) is None
    assert machine.calls == [] and load_config(machine.home).t3.version == OLD


def test_an_update_waits_for_a_dom_deploy(machine):
    release.write_state(machine.home, {"status": "pending", "tag": "v9.9.9"})
    assert run_update(machine).kind == "busy" and machine.calls == []


def test_unhealthy_gateway_rolls_back_version_state_and_unit(machine):
    machine.healthy = {OLD}
    outcome = run_update(machine)

    assert outcome.kind == "error" and not outcome.ok  # a slow start without restarts says nothing about the release
    assert outcome.message == (
        f"T3 Code bridge update {OLD} → {NEW} failed (no HTTP 200 from http://127.0.0.1:39731/ within 5 minutes); "
        f"rolled back to {OLD}."
    )
    assert machine.now >= 300
    assert load_config(machine.home).t3.version == OLD and unit_version(machine) == OLD
    assert state(machine) == "original"  # the newer T3's migration is undone
    assert not any(path.name.startswith(".t3-restore-") for path in machine.account.iterdir())
    # the staged runtimes are kept, not restored from the archive, and the failed version's leftovers are gone
    assert (machine.account / ".t3-dom/runtime/versions" / OLD / "bundle").read_text() == OLD
    assert (machine.account / ".local/t3" / OLD).is_dir() and not (machine.account / ".local/t3" / NEW).exists()
    assert machine.systemctl("start", "t3.service")


def test_a_restart_fails_the_update_at_once(machine):
    machine.restarts[NEW] = 1
    outcome = run_update(machine)
    assert outcome.kind == "rejected" and "t3.service is active after 1 restarts" in outcome.message
    assert machine.now == 0  # no waiting once it has restarted
    assert load_config(machine.home).t3.version == OLD and state(machine) == "original"


def test_dom_not_reaching_the_gateway_rolls_back(machine):
    def refuse(home, config):
        raise T3Unavailable("T3 tool failed or the machine is unreachable.")

    outcome = run_update(machine, check=refuse)
    assert outcome.kind == "rejected" and "T3 tool failed or the machine is unreachable." in outcome.message
    assert outcome.message.endswith(f"rolled back to {OLD}.")
    assert load_config(machine.home).t3.version == OLD and state(machine) == "original"


def test_a_unit_that_will_not_start_rolls_back_but_does_not_blame_the_release(machine):
    machine.fail_enable = {NEW}
    outcome = run_update(machine)
    assert outcome.kind == "error" and "`systemctl enable t3.service` exited 1" in outcome.message
    assert load_config(machine.home).t3.version == OLD and unit_version(machine) == OLD


def test_a_failed_install_changes_nothing(machine):
    machine.npm_fails = True
    outcome = run_update(machine)
    assert outcome.kind == "error"
    assert outcome.message.endswith("`npm install t3@1.2.4` exited 1: npm ERR! 404 no such package); nothing was changed.")
    assert machine.systemctl("stop", "t3.service") == []
    assert not (machine.account / ".local/t3" / NEW).exists()
    assert load_config(machine.home).t3.version == OLD and not archives(machine)


def test_a_release_npm_does_not_list_is_refused_before_anything_changes(machine):
    outcome = run_update(machine, "1.2.9")
    assert outcome.kind == "error" and "npm has no stable release t3@1.2.9" in outcome.message
    assert machine.systemctl("stop", "t3.service") == []


def test_a_failed_backup_restarts_the_old_service_untouched(machine, monkeypatch):
    def full(version):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(update, "backup_state", full)
    outcome = run_update(machine)
    assert outcome.kind == "error" and "No space left on device" in outcome.message
    assert outcome.message.endswith(f"rolled back to {OLD}.")
    assert machine.systemctl("stop", "t3.service") and machine.systemctl("start", "t3.service")
    assert load_config(machine.home).t3.version == OLD and unit_version(machine) == OLD and state(machine) == "original"


def test_a_failed_restore_still_puts_the_version_and_the_old_unit_back(machine, monkeypatch):
    machine.healthy = {OLD}

    def broken(archive):
        raise tarfile.TarError("not a gzip file")

    monkeypatch.setattr(update, "restore_state", broken)
    outcome = run_update(machine)
    assert outcome.kind == "error"
    assert "restore the state: TarError: not a gzip file" in outcome.message
    assert "The bridge may be down." in outcome.message and str(archives(machine)[-1]) in outcome.message
    assert load_config(machine.home).t3.version == OLD and unit_version(machine) == OLD  # the other steps still ran
    assert machine.systemctl("start", "t3.service")


def test_one_failing_rollback_step_does_not_stop_the_rest(machine, monkeypatch):
    machine.healthy = set()

    def no_config(home, version):
        raise update.UpdateError("config.toml: Configuration changed.")

    original = update.set_version
    monkeypatch.setattr(update, "set_version", lambda home, version: no_config(home, version) if version == OLD else original(home, version))
    outcome = run_update(machine)
    assert "restore [t3] version: config.toml: Configuration changed." in outcome.message
    assert state(machine) == "original" and unit_version(machine) == OLD  # restore and unit still ran
    assert "check the service" in outcome.message


def test_a_restore_refuses_links_that_leave_the_folder(machine):
    state_folder = machine.account / ".t3-dom"
    archive = machine.account / "evil.tar.gz"
    outside = machine.account / "outside"
    outside.mkdir()
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(state_folder, arcname=".t3-dom")
        link = tarfile.TarInfo(".t3-dom/escape")
        link.type, link.linkname = tarfile.SYMTYPE, str(outside)
        tar.addfile(link)
    with pytest.raises(tarfile.TarError):
        update.restore_state(archive)
    assert (state_folder / "userdata/state.db").read_text() == "original"  # nothing was destroyed
    assert not any(path.name.startswith(".t3-restore-") for path in machine.account.iterdir())


def test_a_link_out_of_the_folder_stops_the_update_before_the_stop(machine):
    (machine.account / ".t3-dom/escape").symlink_to(machine.account / "elsewhere")
    outcome = run_update(machine)
    assert outcome.kind == "error" and "links outside ~/.t3-dom" in outcome.message
    assert machine.systemctl("stop", "t3.service") == []


def test_too_little_disk_stops_the_update_before_the_stop(machine, monkeypatch):
    monkeypatch.setattr(update.shutil, "disk_usage", lambda path: type("Usage", (), {"free": 10 * 2**20})())
    outcome = run_update(machine)
    assert outcome.kind == "error" and "MiB free and an update needs" in outcome.message
    assert machine.systemctl("stop", "t3.service") == [] and not archives(machine)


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


# ---- the journal, a dead worker, and starting outside Dom -------------------------------------------------------

def interrupted_in_health(machine, step="health"):
    """The worker died in the new version's first start: the state is migrated, the unit is the new one."""
    config = load_config(machine.home).t3
    archive = update.backup_state(OLD)
    make_package(machine.account, NEW)
    update.set_version(machine.home, NEW)
    update._install_unit(config.model_copy(update={"version": NEW}))  # a stand-in for the new unit; no health check
    (machine.account / ".t3-dom/userdata/state.db").write_text("migrated")
    update.write_state(machine.home, {
        "status": "running", "old": OLD, "new": NEW, "step": step, "archive": str(archive),
    })
    machine.healthy = {OLD}
    machine.calls.clear()


def test_a_dead_worker_is_rolled_back_from_the_journal(machine):
    """The worker died in the new version's first start: the state is migrated, the unit is the new one."""
    interrupted_in_health(machine)
    assert update.interrupted(machine.home) and not update.in_progress(machine.home)

    outcome = update.recover(machine.home, load_config(machine.home).t3, transport=machine.transport)

    assert outcome.kind == "error"  # an interrupted worker proves nothing about the release
    assert outcome.message == f"T3 Code bridge update {OLD} → {NEW} was interrupted; rolled back to {OLD}."
    assert load_config(machine.home).t3.version == OLD and unit_version(machine) == OLD and state(machine) == "original"
    assert update.read_state(machine.home)["status"] == "done"
    assert update.recover(machine.home, load_config(machine.home).t3) is None  # nothing left to settle


def test_a_worker_that_died_before_touching_anything_is_just_reported(machine):
    update.write_state(machine.home, {"status": "running", "old": OLD, "new": NEW, "step": "install", "archive": None})
    outcome = update.recover(machine.home, load_config(machine.home).t3)
    assert not outcome.ok and "interrupted before it changed anything" in outcome.message
    assert machine.calls == []


def test_a_worker_that_is_still_running_is_left_alone(machine):
    update.write_state(machine.home, {"status": "running", "old": OLD, "new": NEW, "step": "health", "archive": None})
    with update._lock(machine.home):
        assert update.in_progress(machine.home) and not update.interrupted(machine.home)
        assert update.recover(machine.home, load_config(machine.home).t3) is None
    assert machine.calls == []


def test_a_launch_nobody_picked_up_goes_stale(machine):
    update.write_state(machine.home, {"status": "pending", "old": OLD, "new": NEW, "step": "", "archive": None})
    assert update.in_progress(machine.home)
    stale = time.time() - update.PENDING_SECONDS - 1
    os.utime(machine.home / update.STATE, (stale, stale))
    assert not update.in_progress(machine.home) and update.interrupted(machine.home)


def test_launch_starts_the_fixed_unit_outside_dom(machine):
    config = load_config(machine.home).t3
    update.launch(machine.home, config, NEW, python=machine.account / "python")
    command = next(call for call in machine.calls if call[0] == "systemd-run")
    assert command[:5] == ["systemd-run", "--user", "--unit=dom-t3-update", "--collect", "--quiet"]
    assert command[command.index("--") + 1:] == [
        str(machine.account / "python"), "-m", "dom", "t3-update", str(machine.home), "--version", NEW, "--yes",
    ]
    assert update.read_state(machine.home)["status"] == "pending" and update.in_progress(machine.home)
    with pytest.raises(update.UpdateBusy):
        update.launch(machine.home, config, NEW)  # the journal says one is already under way


def test_launch_failures_leave_no_journal(machine, monkeypatch):
    config = load_config(machine.home).t3
    real = machine.run

    def fails(args, **kwargs):
        if args[0] == "systemd-run":
            return subprocess.CompletedProcess(args, 1, "", "Failed to start transient service: Unit dom-t3-update.service already exists.")
        return real(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fails)
    with pytest.raises(update.UpdateBusy):
        update.launch(machine.home, config, NEW)
    assert update.read_state(machine.home) is None
    release.write_state(machine.home, {"status": "pending", "tag": "v9.9.9"})  # a Dom deploy has the same claim on the machine
    with pytest.raises(update.UpdateBusy):
        update.launch(machine.home, config, NEW)


# ---- the CLI ----------------------------------------------------------------------------------------------------

def test_cli_previews_then_updates(machine, monkeypatch, capsys):
    monkeypatch.setattr(update, "probe", lambda home, config: None)
    wait = update.wait_healthy
    monkeypatch.setattr(update, "wait_healthy", lambda config, **kw: wait(config, transport=machine.transport))
    assert main(["t3-update", str(machine.home)]) == 0
    out = capsys.readouterr().out
    assert f"{OLD} -> {BIGGER}" in out and "Dry run. Add --yes" in out  # the newest release a week old, in any minor
    assert machine.systemctl("stop", "t3.service") == [] and load_config(machine.home).t3.version == OLD
    assert main(["t3-update", str(machine.home), "--version", NEW, "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"T3 Code bridge updated {OLD} → {NEW}" in out
    assert load_config(machine.home).t3.version == NEW
    assert main(["t3-update", str(machine.home), "--version", NEW]) == 0
    assert "already at" in capsys.readouterr().out
    assert main(["t3-update", str(machine.home), "--version", "../x"]) == 1


def test_cli_reports_a_failed_update(machine, monkeypatch, capsys):
    machine.healthy = {OLD}
    monkeypatch.setattr(update, "probe", lambda home, config: None)
    wait = update.wait_healthy
    monkeypatch.setattr(update, "wait_healthy", lambda config, **kw: wait(config, transport=machine.transport))
    assert main(["t3-update", str(machine.home), "--version", NEW, "--yes"]) == 1
    assert "rolled back" in capsys.readouterr().out


# ---- the owner-DM bridge -----------------------------------------------------------------------------------------

@pytest_asyncio.fixture
async def bridge(make_app, monkeypatch, tmp_path):
    app = make_app()
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'[t3]\nenabled = true\nversion = "{OLD}"\n')
    app.config = app.config.model_copy(update={"t3": T3Config(enabled=True, version=OLD)})
    bridge = app.t3 = Bridge(app)
    monkeypatch.setattr(update, "installed", lambda: True)
    bridge.looked = []
    bridge.times = (NEW, BIGGER)

    def candidates(config):
        bridge.looked.append(config.version)
        return bridge.times

    monkeypatch.setattr(update, "candidates", candidates)
    bridge.launched = []
    bridge.finish = None  # what the worker leaves in the journal, when the test has it finish

    def launch(home, config, version, **kwargs):
        bridge.launched.append((home, config.version, version))
        update.write_state(home, {"status": "pending", "old": config.version, "new": version, "step": "", "archive": None})
        if bridge.finish is not None:
            update.write_state(home, {"old": config.version, "new": version, "step": "probe", "archive": None,
                                      "status": "done", **bridge.finish})

    monkeypatch.setattr(update, "launch", launch)

    async def yielding(seconds):  # the watch loop must give the loop back between looks at the journal
        await asyncio.sleep(0)

    app.sleep = yielding
    yield bridge
    if bridge.watching is not None:
        bridge.watching.cancel()


async def settle(app):
    while tasks := [task for task in app.dispatch._tasks if not task.done()]:
        await asyncio.gather(*tasks)


def sent(app):
    return app.bot.of("send")


async def events(app):
    return [row.text for row in await app.store.get_recent_chat_window(OWNER) if row.role == "event"]


def success():
    return {"ok": True, "kind": "ok", "message": f"T3 Code bridge updated {OLD} → {NEW}"}


def failure(kind, message="T3 Code bridge update 1.2.3 → 1.2.4 failed (boom); rolled back to 1.2.3."):
    return {"ok": False, "kind": kind, "message": message}


async def test_auto_update_launches_outside_dom_and_sends_one_silent_line(bridge):
    app = bridge.app
    bridge.finish = success()
    await bridge.check_update()
    await settle(app)
    assert bridge.launched == [(app.home.root, OLD, NEW)]  # the newest in the same 0.MINOR, not the bigger release
    assert app.config.t3.version == NEW and bridge.client is None
    [call] = sent(app)
    assert call[2] == f"T3 Code bridge updated {OLD} → {NEW}" and call[3]["disable_notification"] is True
    assert await events(app) == [f"T3 Code bridge updated {OLD} → {NEW}"]
    assert update.read_state(app.home.root) is None  # reported once, then forgotten


async def test_success_changes_the_current_config_not_the_one_from_when_it_started(bridge):
    app = bridge.app
    bridge.finish = success()
    await bridge.check_update()
    app.config = app.config.model_copy(update={"t3": app.config.t3.model_copy(update={"port": 39999})})  # edited meanwhile
    await settle(app)
    assert app.config.t3.version == NEW and app.config.t3.port == 39999


async def test_a_release_that_fails_its_health_check_is_not_tried_again(bridge):
    app = bridge.app
    bridge.times = (NEW, NEW)
    bridge.finish = failure("rejected")
    await bridge.check_update()
    await settle(app)
    assert app.config.t3.version == OLD and await app.store.kv_get(FAILED) == NEW
    message = failure("rejected")["message"]
    assert [call[2] for call in sent(app)] == [message] and "disable_notification" not in sent(app)[0][3]
    assert await events(app) == [message]
    await bridge.check_update()  # the next day
    await settle(app)
    assert len(bridge.launched) == 1 and len(sent(app)) == 1


async def test_other_failures_try_again_tomorrow_up_to_three_times(bridge):
    app = bridge.app
    bridge.finish = failure("error", "T3 Code bridge update 1.2.3 → 1.2.4 failed (npm ERR! network); nothing was changed.")
    bridge.times = (NEW, NEW)
    for day in range(5):
        await bridge.check_update()
        await settle(app)
    assert len(bridge.launched) == 3 and await app.store.kv_get(FAILED) is None
    assert await app.store.kv_get(ERRORS) == f"{NEW}:3"
    # three notices, then the owner is offered the release on a card instead of a fourth try
    assert len(sent(app)) == 4 and "Update the bridge now?" in sent(app)[-1][2]


async def test_a_launch_that_cannot_start_is_reported_and_counted(bridge, monkeypatch):
    def broken(home, config, version, **kwargs):
        raise update.UpdateError("Could not start the update: no systemd")

    monkeypatch.setattr(update, "launch", broken)
    await bridge.check_update()
    assert sent(bridge.app)[0][2] == f"Could not start the T3 Code bridge update to {NEW}: Could not start the update: no systemd"
    assert await bridge.app.store.kv_get(ERRORS) == f"{NEW}:1"


async def test_a_bigger_release_waits_for_a_tap_even_with_auto_update_on(bridge):
    from dom.telegram.handlers import handle_callback
    from test_owner_controls import buttons, callback

    app = bridge.app
    bridge.times = (None, BIGGER)
    await bridge.check_update()
    await bridge.check_update()
    [card] = sent(app)
    assert BIGGER in card[2]
    assert buttons(card[3]["reply_markup"]) == [[("Update", f"t3update:{BIGGER}"), ("Skip", f"t3skip:{BIGGER}")]]
    assert bridge.launched == [] and await app.store.kv_get(OFFERED) == BIGGER
    bridge.finish = success()
    await handle_callback(app, callback(app, OWNER, f"t3update:{BIGGER}"))
    await settle(app)
    assert bridge.launched == [(app.home.root, OLD, BIGGER)]
    assert any(f"Updating the T3 Code bridge to {BIGGER}" in call[2] for call in sent(app))


async def test_auto_update_off_offers_every_release_and_skip_is_remembered(bridge, tmp_path):
    from dom.telegram.handlers import handle_callback
    from test_owner_controls import callback

    app = bridge.app
    (tmp_path / "config.toml").write_text(f'[t3]\nenabled = true\nversion = "{OLD}"\nauto_update = false\n')
    await bridge.check_update()
    [card] = sent(app)
    assert BIGGER in card[2] and bridge.launched == []
    await handle_callback(app, callback(app, OWNER + 1, f"t3skip:{BIGGER}"))  # only the owner decides
    assert await app.store.kv_get(SKIPPED) is None
    await handle_callback(app, callback(app, OWNER, f"t3skip:{BIGGER}"))
    assert await app.store.kv_get(SKIPPED) == BIGGER
    (tmp_path / "config.toml").write_text(f'[t3]\nenabled = true\nversion = "{OLD}"\n')
    bridge.times = (None, BIGGER)
    await bridge.check_update()  # skipped for good
    assert bridge.launched == [] and len(sent(app)) == 2


async def test_tapping_update_starts_it_unless_busy_or_stale(bridge):
    from dom.telegram.handlers import handle_callback
    from test_owner_controls import callback

    app = bridge.app
    update.write_state(app.home.root, {"status": "running", "old": OLD, "new": NEW, "step": "health"})
    with update._lock(app.home.root):
        await handle_callback(app, callback(app, OWNER, f"t3update:{BIGGER}"))
        assert "busy" in sent(app)[-1][2] and bridge.launched == []
    (app.home.root / update.STATE).unlink()
    await handle_callback(app, callback(app, OWNER, f"t3update:{OLD}"))
    assert "already at" in sent(app)[-1][2]
    await handle_callback(app, callback(app, OWNER, "t3update:../x"))
    bridge.finish = success()
    await handle_callback(app, callback(app, OWNER, f"t3update:{NEW}"))
    await settle(app)
    assert bridge.launched == [(app.home.root, OLD, NEW)]


async def test_nothing_happens_when_off_or_not_installed_or_nothing_is_ready(bridge, monkeypatch, tmp_path):
    app = bridge.app
    (tmp_path / "config.toml").write_text(f'[t3]\nenabled = false\nversion = "{OLD}"\n')
    await bridge.check_update()
    (tmp_path / "config.toml").write_text(f'[t3]\nenabled = true\nversion = "{OLD}"\n')
    monkeypatch.setattr(update, "installed", lambda: False)
    await bridge.check_update()
    monkeypatch.setattr(update, "installed", lambda: True)
    bridge.times = (None, None)  # a prerelease, or nothing a week old, comes back as nothing
    await bridge.check_update()
    await settle(app)
    assert bridge.launched == [] and sent(app) == []


async def test_a_lookup_failure_reaches_dom_without_a_dm(bridge, monkeypatch):
    def offline(config):
        raise update.UpdateError("npm exited 1")

    monkeypatch.setattr(update, "candidates", offline)
    await bridge.check_update()
    assert sent(bridge.app) == [] and await events(bridge.app) == ["T3 Code update check failed: npm exited 1"]


async def test_the_check_reads_the_version_from_the_file(bridge, tmp_path):
    app = bridge.app
    (tmp_path / "config.toml").write_text(f'[t3]\nenabled = true\nversion = "{NEW}"\n')  # updated by hand since Dom started
    bridge.client = object()
    bridge.times = (None, None)
    await bridge.check_update()
    assert bridge.looked == [NEW] and app.config.t3.version == NEW and bridge.client is None


async def test_never_updates_during_a_send_card_an_operation_or_a_deploy(bridge):
    from dom.t3.tools import Pending

    app = bridge.app
    bridge.pending["token"] = Pending(1, time.monotonic() + 600, {}, {}, "text")
    await bridge.check_update()
    assert bridge.launched == []
    bridge.pending["token"] = Pending(1, time.monotonic() - 1, {}, {}, "text")  # expired: no longer in the way
    async with bridge.lock:  # an operation in progress
        await bridge.check_update()
    release.write_state(app.home.root, {"status": "pending", "tag": "v9.9.9"})
    await bridge.check_update()
    assert bridge.launched == []
    (app.home.root / release.STATE).unlink()
    update.write_state(app.home.root, {"status": "pending", "old": OLD, "new": NEW, "step": ""})
    await bridge.check_update()
    assert bridge.launched == []
    (app.home.root / update.STATE).unlink()
    bridge.finish = success()
    await bridge.check_update()
    await settle(app)
    assert len(bridge.launched) == 1


async def test_a_dom_update_waits_for_the_t3_update(bridge):
    from dom.telegram import owner

    app = bridge.app
    await app.store.kv_set(owner.UPDATE_OFFER_KEY, json.dumps({"nonce": "n", "tag": "v9.9.9", "commit": "abc"}))
    update.write_state(app.home.root, {"status": "pending", "old": OLD, "new": NEW, "step": ""})
    assert await owner.decide_update(app, "go", "n") == "Not started"
    assert "being updated" in sent(app)[-1][2]
    assert await app.store.kv_get(owner.UPDATE_OFFER_KEY)  # the offer stays for a retry


async def test_reconnect_is_refused_while_an_update_runs(bridge, monkeypatch):
    from dom.telegram.handlers import handle_callback
    from test_owner_controls import callback

    app = bridge.app
    calls = []
    monkeypatch.setattr("dom.t3.tools.connect_home", lambda home, config: calls.append(home))
    update.write_state(app.home.root, {"status": "running", "old": OLD, "new": NEW, "step": "health"})
    with update._lock(app.home.root):
        await handle_callback(app, callback(app, OWNER, "t3reconnect"))
        assert calls == [] and "being updated" in sent(app)[-1][2]
        with pytest.raises(T3Unavailable):
            bridge.gateway()
    (app.home.root / update.STATE).unlink()
    await handle_callback(app, callback(app, OWNER, "t3reconnect"))
    assert calls == [app.home.root]


async def test_an_interrupted_update_is_settled_and_reported_on_the_next_start(bridge, monkeypatch):
    app = bridge.app
    update.write_state(app.home.root, {"status": "running", "old": OLD, "new": NEW, "step": "health", "archive": "/a"})
    seen = []

    def recover(home, config):
        seen.append(config.version)
        update.write_state(home, {**update.read_state(home), "status": "done", **failure("rejected", "T3 Code bridge update 1.2.3 → 1.2.4 was interrupted; rolled back to 1.2.3.")})
        return update.Outcome(False, "x", "rejected")

    monkeypatch.setattr(update, "recover", recover)
    bridge.watch()
    await settle(app)
    assert seen == [OLD]
    assert [call[2] for call in sent(app)] == ["T3 Code bridge update 1.2.3 → 1.2.4 was interrupted; rolled back to 1.2.3."]
    assert await app.store.kv_get(FAILED) == NEW and update.read_state(app.home.root) is None


async def test_an_update_that_finished_while_dom_was_down_is_reported_once(bridge):
    app = bridge.app
    update.write_state(app.home.root, {"status": "done", "old": OLD, "new": NEW, "step": "probe", **success()})
    bridge.watch()
    bridge.watch()
    await settle(app)
    assert len(sent(app)) == 1 and app.config.t3.version == NEW


async def test_a_running_update_is_waited_for(bridge):
    app = bridge.app
    update.write_state(app.home.root, {"status": "running", "old": OLD, "new": NEW, "step": "health", "archive": None})
    polls = []

    async def sleep(seconds):
        polls.append(sent(app))  # nothing is said while the worker runs
        await asyncio.sleep(0)
        if len(polls) == 3:  # the worker finishes
            update.write_state(app.home.root, {"old": OLD, "new": NEW, "step": "probe", "status": "done", **success()})

    app.sleep = sleep
    with update._lock(app.home.root):
        bridge.watch()
        await settle(app)
    assert polls == [[], [], []] and sent(app)[0][2].startswith("T3 Code bridge updated")


async def test_the_daily_check_runs_in_the_quiet_hours_and_not_straight_after_a_start(bridge):
    dispatcher = bridge.app.dispatch
    assert "t3-update" in dispatcher.jobs._jobs
    four = datetime(2026, 12, 7, 4, 30, tzinfo=timezone.utc)
    dispatcher._born = time.monotonic() - 3600
    assert dispatcher._t3_update_due(four, None)
    assert not dispatcher._t3_update_due(four.replace(hour=3), None)
    assert not dispatcher._t3_update_due(four.replace(hour=6), None)
    dispatcher._born = time.monotonic()
    assert not dispatcher._t3_update_due(four, None)


# ---- review fixes: what counts against a release ----------------------------------------------------------------

def test_only_real_restarts_or_a_failed_probe_blame_the_release(machine):
    machine.restarts[NEW] = 1
    assert run_update(machine).kind == "rejected"

    def refuse(home, config):
        raise T3Unavailable("no")

    assert run_update(machine, check=refuse).kind == "rejected"
    machine.restarts.clear()
    machine.healthy = {OLD}
    assert run_update(machine).kind == "error"  # no 200 within five minutes, no restart


@pytest.mark.parametrize("step", ["health", "probe"])
def test_an_interrupted_worker_is_never_the_releases_fault(machine, step):
    interrupted_in_health(machine, step)
    assert update.recover(machine.home, load_config(machine.home).t3, transport=machine.transport).kind == "error"


# ---- a hand run that is cut short -------------------------------------------------------------------------------

def test_ctrl_c_rolls_back_and_exits_cleanly(machine):
    def ctrl_c(home, config):
        raise KeyboardInterrupt

    outcome = run_update(machine, check=ctrl_c)
    assert not outcome.ok and outcome.kind == "error" and "interrupted" in outcome.message
    assert outcome.message.endswith(f"rolled back to {OLD}.")
    assert machine.systemctl("start", "t3.service")
    assert load_config(machine.home).t3.version == OLD and unit_version(machine) == OLD and state(machine) == "original"
    assert update.read_state(machine.home)["status"] == "done"


@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM"])
def test_hangup_and_terminate_signals_roll_back_too(machine, name):
    import signal

    number = getattr(signal, name)
    before = signal.getsignal(number)

    def closed(home, config):
        signal.raise_signal(number)

    outcome = run_update(machine, check=closed)
    assert not outcome.ok and f"interrupted by {name}" in outcome.message and outcome.message.endswith(f"rolled back to {OLD}.")
    assert load_config(machine.home).t3.version == OLD and state(machine) == "original"
    assert signal.getsignal(number) == before  # the handlers last only as long as the update


def test_a_signal_before_the_service_is_stopped_changes_nothing(machine, monkeypatch):
    real = machine.run

    def killed(args, **kwargs):
        if len(args) > 1 and args[1] == "install":
            raise KeyboardInterrupt
        return real(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", killed)
    outcome = run_update(machine)
    assert not outcome.ok and outcome.message.endswith("nothing was changed.")
    assert machine.systemctl("stop", "t3.service") == [] and not (machine.account / ".local/t3" / NEW).exists()


def test_the_rollback_ignores_a_second_signal(machine, monkeypatch):
    import signal

    seen = []
    real = update.restore_state
    monkeypatch.setattr(update, "restore_state", lambda archive: (seen.append(
        [signal.getsignal(n) for n in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)]), real(archive)))
    machine.healthy = {OLD}
    run_update(machine)
    assert seen == [[signal.SIG_IGN] * 3]


def test_the_cli_settles_an_earlier_cut_short_run_first(machine, monkeypatch, capsys):
    interrupted_in_health(machine)
    machine.healthy = {OLD, NEW}
    assert main(["t3-update", str(machine.home), "--version", NEW]) == 0  # a preview settles nothing
    assert "was interrupted" in capsys.readouterr().out and update.interrupted(machine.home)
    monkeypatch.setattr(update, "probe", lambda home, config: None)
    wait = update.wait_healthy
    monkeypatch.setattr(update, "wait_healthy", lambda config, **kw: wait(config, transport=machine.transport))
    assert main(["t3-update", str(machine.home), "--version", NEW, "--yes"]) == 0
    out = capsys.readouterr().out
    assert out.index("was interrupted; rolled back") < out.index(f"T3 Code bridge updated {OLD} → {NEW}")
    assert load_config(machine.home).t3.version == NEW


def test_nothing_new_starts_over_an_unsettled_run(machine):
    interrupted_in_health(machine)
    config = load_config(machine.home).t3
    assert run_update(machine).kind == "busy" and machine.calls == []
    with pytest.raises(update.UpdateBusy, match="interrupted"):
        update.launch(machine.home, config, NEW)
    assert machine.calls == []


# ---- restoring and cleaning up ----------------------------------------------------------------------------------

def test_a_restore_never_deletes_the_live_folder_first(machine, monkeypatch):
    archive = update.backup_state(OLD)
    live = machine.account / ".t3-dom"
    (live / "userdata/state.db").write_text("migrated")
    real, seen = os.replace, []

    def replace(source, target):
        if str(source).endswith("/.t3-dom") and ".t3-restore-" in str(source):
            seen.append(live.exists())  # the live folder is already aside, and still whole
            assert any(path.name.startswith(".t3-restore-old-") for path in machine.account.iterdir())
            raise OSError("disk went away")
        return real(source, target)

    monkeypatch.setattr(update.os, "replace", replace)
    with pytest.raises(OSError):
        update.restore_state(archive)
    assert seen == [False]
    assert (live / "userdata/state.db").read_text() == "migrated"  # put back where it was
    assert not [path for path in machine.account.iterdir() if path.name.startswith(".t3-restore")]


def test_a_restore_keeps_the_staged_runtimes(machine):
    archive = update.backup_state(OLD)
    (machine.account / ".t3-dom/userdata/state.db").write_text("migrated")
    update.restore_state(archive)
    assert state(machine) == "original"
    assert (machine.account / ".t3-dom/runtime/versions" / OLD / "bundle").read_text() == OLD
    assert not [path for path in machine.account.iterdir() if path.name.startswith(".t3-restore")]


def test_recovery_clears_a_killed_restore_and_brings_back_state_moved_aside(machine):
    (machine.account / ".t3-restore-abc").mkdir()
    (machine.account / ".t3-restore-abc/junk").write_text("x")
    update.clean_strays()  # the live folder is there: both are only litter
    assert not (machine.account / ".t3-restore-abc").exists() and state(machine) == "original"
    live = machine.account / ".t3-dom"
    live.rename(machine.account / ".t3-restore-old-1234")  # killed between the two renames
    update.clean_strays()
    assert state(machine) == "original" and not (machine.account / ".t3-restore-old-1234").exists()
    # and it happens when a dead worker is settled
    (machine.account / ".t3-restore-xyz").mkdir()
    update.write_state(machine.home, {"status": "running", "old": OLD, "new": NEW, "step": "check", "archive": None})
    update.recover(machine.home, load_config(machine.home).t3)
    assert not (machine.account / ".t3-restore-xyz").exists()


def test_the_cutoff_is_rounded_up_to_a_whole_second(machine):
    assert update._cutoff(datetime(2026, 12, 5, 20, 35, 3, 439000, tzinfo=timezone.utc)) == "2026-12-05T20:35:04Z"
    assert update._cutoff(datetime(2026, 12, 5, 20, 35, 3, tzinfo=timezone.utc)) == "2026-12-05T20:35:03Z"
    config = load_config(machine.home).t3
    machine.times[NEW] = "2026-12-05T20:35:03.439Z"
    update.install_package(config, NEW, update.release_times(config)[NEW])
    npm = next(call for call in machine.calls if len(call) > 1 and call[1] == "install")
    assert "--before=2026-12-05T20:35:04Z" in npm


def test_a_file_that_vanishes_mid_check_is_an_update_error(machine, monkeypatch):
    class Ghost:
        def is_symlink(self):
            return False

        def is_file(self):
            return True

        def stat(self):
            raise FileNotFoundError

    monkeypatch.setattr(update, "_files", lambda state: iter([Ghost()]))
    outcome = run_update(machine)
    assert outcome.kind == "error" and "changed while it was being checked" in outcome.message
    assert machine.systemctl("stop", "t3.service") == []


def test_a_killed_backup_leaves_no_archive_and_never_counts_toward_the_kept_two(machine, monkeypatch):
    def killed(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(update.tarfile, "open", killed)
        with pytest.raises(KeyboardInterrupt):
            update.backup_state(OLD)
    assert list(update.backups_folder().iterdir()) == []
    folder = update.backups_folder()
    for index in range(2):
        path = folder / f"t3-state-1.0.0-{index}.tar.gz"
        path.touch()
        os.utime(path, (1000 + index, 1000 + index))
    (folder / "t3-state-1.2.3-half.tar.gz.part").write_text("half")
    update.prune(machine.home, keep={OLD, NEW})
    assert sorted(path.name for path in folder.iterdir()) == ["t3-state-1.0.0-0.tar.gz", "t3-state-1.0.0-1.tar.gz"]


# ---- the unit's memory limits and a user's drop-in --------------------------------------------------------------

def test_a_drop_in_survives_an_update_and_the_rollback(machine):
    from dom import service as dom_service

    drop_in = dom_service.user_unit_folder() / "t3.service.d/memory.conf"
    drop_in.parent.mkdir()
    drop_in.write_text("[Service]\nMemoryHigh=550M\n")
    before = drop_in.read_bytes()
    assert run_update(machine).ok
    assert drop_in.read_bytes() == before
    assert not run_update(machine, BIGGER).ok  # a second update that fails and rolls back, rewriting the unit twice
    assert unit_version(machine) == NEW
    assert drop_in.read_bytes() == before and drop_in.parent.is_dir()


def test_the_unit_limits_memory_softly_at_550_and_hard_at_600(machine):
    unit = (machine.account / "config/systemd/user/t3.service").read_text()
    assert "MemoryHigh=550M" in unit and "MemoryMax=600M" in unit


# ---- the bridge treats a cut short update as busy ---------------------------------------------------------------

async def test_a_cut_short_update_is_busy_and_gets_settled(bridge, monkeypatch):
    app = bridge.app
    update.write_state(app.home.root, {"status": "running", "old": OLD, "new": NEW, "step": "health", "archive": "/a"})
    seen = []

    def recover(home, config):
        seen.append(config.version)
        update.write_state(home, {**update.read_state(home), "status": "done", **failure("error", "T3 Code bridge update 1.2.3 → 1.2.4 was interrupted; rolled back to 1.2.3.")})
        return update.Outcome(False, "x", "error")

    monkeypatch.setattr(update, "recover", recover)
    assert bridge.updating and bridge.busy()  # busy() starts the watch that settles it
    with pytest.raises(T3Unavailable):
        bridge.gateway()
    await settle(app)
    assert seen == [OLD] and not bridge.updating
    assert await app.store.kv_get(ERRORS) == f"{NEW}:1" and await app.store.kv_get(FAILED) is None


async def test_an_operation_during_a_cut_short_update_starts_the_settling(bridge, monkeypatch):
    app = bridge.app
    update.write_state(app.home.root, {"status": "running", "old": OLD, "new": NEW, "step": "health", "archive": "/a"})
    monkeypatch.setattr(update, "recover", lambda home, config: update.write_state(home, {**update.read_state(home), "status": "done", **failure("error")}) or update.Outcome(False, "x", "error"))
    with pytest.raises(Exception):
        await bridge.execute("t", lambda _: bridge.gateway())
    await settle(app)
    assert update.read_state(app.home.root) is None  # reported and forgotten


async def test_the_nightly_check_over_an_unfinished_journal_only_settles_it(bridge, monkeypatch):
    app = bridge.app
    update.write_state(app.home.root, {"status": "running", "old": OLD, "new": NEW, "step": "health", "archive": "/a"})
    monkeypatch.setattr(update, "recover", lambda home, config: update.write_state(home, {**update.read_state(home), "status": "done", **failure("error")}) or update.Outcome(False, "x", "error"))
    await bridge.check_update()
    await settle(app)
    assert bridge.launched == [] and bridge.looked == []  # no new update, not even a lookup, until tomorrow
    assert len(sent(app)) == 1
