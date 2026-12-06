"""`dom-wa`, the request and answer between it and the reader, and the rules the Full Disk Access process keeps."""

import ast
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dom.whatsapp import cli, reader, settings
from dom.whatsapp.paths import AGENT_LABEL, BUNDLE_NAME
from wa_fixtures import DIRECT, GROUP, FakeWhatsApp, copy, reader_paths

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def mac(tmp_path):
    paths = reader_paths(tmp_path)
    app = FakeWhatsApp(paths.database)
    app.message(app.chat(f"sam{DIRECT}", 0, "Sam\x1b[2J‮"), "canary text")
    big = app.chat(f"club{GROUP}", 1, "Club")
    for number in range(25):
        member = app.member(big, f"{chr(97 + number)}{DIRECT}", saved="Member")
    app.message(big, "hi", member=member)
    yield paths, lambda: reader.run(paths, copy)
    app.close()


def test_chats_allow_remove_and_status(mac):
    paths, start = mac
    listed = cli.ask(paths, "chats", start)["chats"]
    lines = cli._chat_lines(listed)
    assert all("\x1b" not in line and "‮" not in line for line in lines)
    assert not paths.request.exists() and not paths.answer.exists()
    ids = {c["kind"]: c["id"] for c in listed}
    assert "Consider" not in " ".join(cli.allow(paths, ids["direct"][:8], "Sam", "full", start))
    assert "Consider --level activity" in " ".join(cli.allow(paths, ids["group"], "Club", "full", start))
    cli.allow(paths, ids["group"], "Club", "activity", start)  # changing a level replaces the entry
    assert cli.status(paths)[1:] == ["Allowed chats: 2", "  Sam (direct, full)", "  Club (group, activity)"]
    assert b"sam" + DIRECT.encode() not in paths.allowlist.read_bytes()
    assert oct(paths.allowlist.stat().st_mode & 0o777) == "0o600"
    cli.remove(paths, "club")
    assert [c.label for c in settings.load_allowlist(paths)] == ["Sam"]
    body = cli.ask(paths, "dry-run", start)
    assert "canary" not in "\n".join(cli._dry_run_lines(body))


@pytest.mark.parametrize("prefix, label", [("ffffff", "x"), ("abc", "x"), (None, ""), (None, "two\nlines"), (None, "x" * 41)])
def test_allow_refuses_doubtful_input(mac, prefix, label):
    paths, start = mac
    good = cli.ask(paths, "chats", start)["chats"][0]["id"]
    with pytest.raises(cli.Failure):
        cli.allow(paths, prefix or good, label, "full", start)
    assert settings.load_allowlist(paths) == ()


def test_a_disabled_reader_says_so(mac):
    paths, start = mac
    paths.config.write_text("enabled = false\n")
    with pytest.raises(cli.Failure, match="off"):
        cli.allow(paths, "abcdef", "x", "full", start)


def test_the_reader_answers_only_a_fresh_request(mac):
    paths, start = mac
    for request in (b"junk", b"[]", json.dumps({"id": "a" * 32, "command": "chats", "at": time.time() - 3600}).encode()):
        paths.request.write_bytes(request)
        start()
        assert not paths.answer.exists() and not paths.request.exists()
    paths.answer.write_text("left behind")
    start()
    assert not paths.answer.exists()


def test_a_command_that_is_not_one_reads_nothing(mac):
    paths, _ = mac
    assert reader.answer("send", paths, copy) == {"ok": False, "error": "unknown_command"}


def test_links_in_the_readers_folder_are_not_followed(mac, tmp_path):
    paths, start = mac
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    paths.request.write_text(json.dumps({"id": "a" * 32, "command": "chats", "at": time.time()}))
    paths.answer.symlink_to(victim)
    start()
    assert victim.read_text() == "untouched" and not paths.answer.is_symlink()
    paths.allowlist.symlink_to(victim)
    assert reader.answer("dry-run", paths, copy)["error"] == "settings"


@pytest.mark.parametrize("content", ["{", '{"v": 2, "chats": []}', '{"v": 1, "chats": [{"id": "x"}]}',
                                     '{"v": 1, "chats": [{"id": "' + "a" * 24 + '", "label": "a", "kind": "status"}]}'])
def test_a_damaged_allowlist_reads_no_chat(mac, content):
    paths, _ = mac
    paths.allowlist.write_text(content)
    assert reader.answer("dry-run", paths, copy)["error"] == "settings"


def test_setup_installs_an_agent_that_only_runs_when_asked_and_leaves_the_reader_off(tmp_path):
    paths = reader_paths(tmp_path)
    paths.config.unlink()
    app = tmp_path / f"{BUNDLE_NAME}.app"
    with pytest.raises(cli.Failure):
        cli.setup(paths, app, tmp_path / "home")
    (app / "Contents" / "MacOS").mkdir(parents=True)
    program = app / "Contents" / "MacOS" / BUNDLE_NAME
    program.write_text("")
    for path in (app, *app.rglob("*")):
        path.chmod(0o755)
    ran = []

    def execute(command, **options):
        ran.append(command[:2])
        return subprocess.CompletedProcess(command, 0)

    with pytest.raises(cli.Failure, match="chown"):
        cli.setup(paths, app, tmp_path / "home", execute)  # not owned by root
    program.chmod(0o775)
    with pytest.raises(cli.Failure, match="chown"):
        cli.setup(paths, app, tmp_path / "home", execute, owner=os.getuid())
    program.chmod(0o755)
    assert ran == []
    cli.setup(paths, app, tmp_path / "home", execute, owner=os.getuid())
    assert settings.load_config(paths).enabled is False
    plist = plistlib.loads((tmp_path / "home" / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist").read_bytes())
    assert plist["ProgramArguments"] == [str(app / "Contents" / "MacOS" / BUNDLE_NAME)]
    assert not {"RunAtLoad", "StartInterval", "WatchPaths", "KeepAlive", "StandardOutPath", "StandardErrorPath"} & set(plist)
    assert ["/bin/launchctl", "bootstrap"] in ran and ["/usr/bin/tmutil", "addexclusion"] in ran
    paths.config.write_text("enabled = true\n")
    cli.setup(paths, app, tmp_path / "home", execute, owner=os.getuid())
    assert settings.load_config(paths).enabled is True  # the owner's choice is kept


def test_purge_removes_only_the_readers_files(mac):
    paths, start = mac
    cli.ask(paths, "dry-run", start)
    cli.purge(paths)
    assert not paths.support.exists() and not paths.clones.exists() and paths.database.exists()


def test_the_full_disk_access_process_can_neither_network_nor_start_programs():
    script = "import sys, json; import dom.whatsapp.reader; print(json.dumps(sorted(sys.modules)))"
    loaded = set(json.loads(subprocess.check_output([sys.executable, "-S", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); " + script])))
    banned = {"socket", "_socket", "ssl", "_ssl", "subprocess", "_posixsubprocess", "asyncio", "multiprocessing",
              "http", "http.client", "urllib.request", "ftplib", "smtplib", "ctypes.util", "webbrowser"}
    assert not banned & loaded
    ours = {name for name in loaded if name == "dom" or name.startswith("dom.")}
    assert ours == {"dom", "dom.secret_patterns", "dom.whatsapp"} | {
        f"dom.whatsapp.{name}" for name in ("extract", "paths", "protocol", "reader", "redact", "schema", "settings",
                                            "snapshot", "sync")}
    third_party = {name.split(".")[0] for name in loaded} - set(sys.stdlib_module_names) - {"dom", "__main__"}
    assert not third_party


def test_the_reader_calls_nothing_that_starts_a_program():
    started = ("system", "popen", "fork", "forkpty")
    for name in {p.stem for p in (ROOT / "dom" / "whatsapp").glob("*.py")} - {"cli"}:
        tree = ast.parse((ROOT / "dom" / "whatsapp" / f"{name}.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
                assert node.attr not in started and not node.attr.startswith(("exec", "spawn", "posix_spawn")), name
            if isinstance(node, ast.Name):
                assert node.id not in ("eval", "exec", "__import__"), name


def test_nothing_else_in_dom_reads_whatsapp_yet():
    """Slice 1 is the reader alone: no prompt, chat or plugin has a path to it. Whatever adds one must bring the
    untrusted-content and owner-only rules with it."""
    for file in (ROOT / "dom").rglob("*.py"):
        if "whatsapp" not in file.relative_to(ROOT / "dom").parts:
            assert "dom.whatsapp" not in file.read_text(), file.name
            assert "from dom import whatsapp" not in file.read_text(), file.name
