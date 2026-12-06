"""`dom-wa`: the request and answer between it and the reader, the checks before setup, and what it never does.

The reader itself is Swift and has its own tests (`swift test` in mac/whatsapp-reader). Here a fake reader answers.
"""

import json
import os
import plistlib
import re
import subprocess
from pathlib import Path

import pytest

from dom.whatsapp import cli, settings
from dom.whatsapp.paths import AGENT_LABEL, BUNDLE_NAME, SUPPORT, Paths

ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / "mac" / "whatsapp-reader"
HASH = "e904e15ad318be85f7d0a9374ad1a257d1282e08"
LISTING = [
    {"id": "a1" * 12, "name": "Sam\x1b[2J‮", "kind": "direct", "last": "2026-12-01T10:00:00Z", "members": None},
    {"id": "b2" * 12, "name": "Club", "kind": "group", "last": "2026-11-30T10:00:00Z", "members": 25},
]


def reader_paths(root: Path, enabled: bool = True) -> Paths:
    paths = Paths(root / "support")
    settings.ensure_dir(paths.support)
    settings.write_private(paths.config, f"enabled = {'true' if enabled else 'false'}\n".encode())
    return paths


def fake_reader(paths: Paths, answers: dict | None = None, seen: list | None = None):
    """Answers each request the way the Swift reader does: the request is deleted, the answer carries its id."""

    def start():
        request = json.loads(paths.request.read_bytes())
        paths.request.unlink()
        if seen is not None:
            seen.append(request)
        if not settings.load_config(paths).enabled:
            body = {"ok": False, "error": "disabled"}
        else:
            body = (answers or {}).get(request["command"], {"ok": True, "chats": LISTING})
        settings.write_private(paths.answer, json.dumps({**body, "id": request["id"]}).encode())

    return start


@pytest.fixture
def mac(tmp_path):
    paths = reader_paths(tmp_path)
    return paths, fake_reader(paths)


def test_chats_allow_remove_and_status(mac):
    paths, start = mac
    listed = cli.ask(paths, "chats", start)["chats"]
    lines = cli._chat_lines(listed)
    assert all("\x1b" not in line and "‮" not in line for line in lines)
    assert not paths.request.exists() and not paths.answer.exists()
    assert "Consider" not in " ".join(cli.allow(paths, "a1a1a1a1", "Sam", "full", start))
    assert "Consider --level activity" in " ".join(cli.allow(paths, "b2" * 12, "Club", "full", start))
    cli.allow(paths, "b2" * 12, "Club", "activity", start)  # changing a level replaces the entry
    assert cli.status(paths)[1:] == ["Allowed chats: 2", "  Sam (direct, full)", "  Club (group, activity)"]
    assert oct(paths.allowlist.stat().st_mode & 0o777) == "0o600"
    cli.remove(paths, "club")
    assert [c.label for c in settings.load_allowlist(paths)] == ["Sam"]


@pytest.mark.parametrize("prefix, label", [("ffffff", "x"), ("a1a", "x"), ("a1" * 12, ""), ("a1" * 12, "two\nlines"),
                                           ("a1" * 12, "x" * 41)])
def test_allow_refuses_doubtful_input(mac, prefix, label):
    paths, start = mac
    with pytest.raises(cli.Failure):
        cli.allow(paths, prefix, label, "full", start)
    assert settings.load_allowlist(paths) == ()


def test_a_disabled_reader_says_so(mac):
    paths, start = mac
    paths.config.write_text("enabled = false\n")
    with pytest.raises(cli.Failure, match="off"):
        cli.allow(paths, "a1a1a1", "x", "full", start)


def test_requests_carry_only_an_id_a_command_and_a_time(mac):
    paths, _ = mac
    seen = []
    cli.ask(paths, "doctor", fake_reader(paths, seen=seen))
    assert set(seen[0]) == {"id", "command", "at"} and re.fullmatch(r"[0-9a-f]{32}", seen[0]["id"])


def test_an_interrupted_ask_leaves_no_request_or_answer(mac):
    paths, start = mac

    def answer_then_interrupt():
        start()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cli.ask(paths, "chats", answer_then_interrupt)
    assert not paths.request.exists() and not paths.answer.exists()


def test_an_answer_to_someone_else_is_not_taken(mac):
    paths, _ = mac

    def stranger():
        paths.request.unlink()
        settings.write_private(paths.answer, json.dumps({"ok": True, "chats": [], "id": "f" * 32}).encode())

    with pytest.raises(cli.Failure, match="did not answer"):
        cli.ask(paths, "chats", stranger, wait=0.3)
    assert not paths.answer.exists()


@pytest.mark.parametrize("answer", [b"not json", b"[1, 2]", b'"text"'])
def test_a_malformed_answer_is_a_clean_failure(mac, answer):
    paths, _ = mac

    def garbled():
        paths.request.unlink()
        settings.write_private(paths.answer, answer)

    with pytest.raises(cli.Failure, match="could not be read"):
        cli.ask(paths, "chats", garbled)
    assert not paths.answer.exists()


def test_failures_are_explained_without_quoting_content(mac):
    paths, _ = mac
    answers = {"doctor": {"ok": False, "error": "schema_changed", "problems": ["ZWAMESSAGE.ZTEXT: missing\x1b[2J"]}}
    with pytest.raises(cli.Failure) as raised:
        cli._checked(cli.ask(paths, "doctor", fake_reader(paths, answers)))
    assert "not shaped as expected" in str(raised.value) and "\x1b" not in str(raised.value)


def test_dry_run_lines_carry_counts_only(mac):
    paths, _ = mac
    body = {"ok": True, "window_days": 14, "skipped_types": 1, "unreadable": 2, "schema_version": 1, "chats": [
        {"label": "Sam", "kind": "direct", "level": "full", "found": True, "messages": 3, "by_kind": {"text": 3},
         "with_text": 3, "oldest": "2026-12-01T00:00:00Z", "newest": "2026-12-02T00:00:00Z"},
        {"label": "Gone", "kind": "group", "level": "activity", "found": False}]}
    lines = cli._dry_run_lines(cli.ask(paths, "dry-run", fake_reader(paths, {"dry-run": body})))
    assert lines[1].startswith("Sam (direct, full): 3 messages (3 text), 3 with text") and "not found" in lines[2]
    assert lines[-1] == "1 messages of unknown type and 2 unreadable rows skipped."


def make_app(root: Path) -> Path:
    app = root / f"{BUNDLE_NAME}.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / BUNDLE_NAME).write_text("")
    (app / "Contents" / "Info.plist").write_text("")
    for path in (app, *app.rglob("*")):
        path.chmod(0o755 if path.is_dir() or path.name == BUNDLE_NAME else 0o644)
    return app


def codesign(verified: int = 0, cdhash: str = HASH, flags: str = "adhoc,runtime", entitlements: bytes = b""):
    ran = []

    def execute(command, **options):
        ran.append(command)
        if command[:2] == [cli.CODESIGN, "--verify"]:
            return subprocess.CompletedProcess(command, verified, b"", b"")
        if "--entitlements" in command:
            return subprocess.CompletedProcess(command, 0, entitlements, b"")
        if command[0] == cli.CODESIGN:
            shown = f"Identifier={AGENT_LABEL}\nCodeDirectory v=20500 flags=0x10002({flags}) hashes=16+3\nCDHash={cdhash}\n"
            return subprocess.CompletedProcess(command, 0, "", shown)
        return subprocess.CompletedProcess(command, 0)

    return execute, ran


def test_setup_installs_an_agent_that_only_runs_when_asked_and_leaves_the_reader_off(tmp_path):
    paths = reader_paths(tmp_path)
    paths.config.unlink()
    app = make_app(tmp_path)
    execute, ran = codesign()
    cli.setup(paths, app, tmp_path / "home", HASH.upper(), execute, owner=os.getuid())
    assert settings.load_config(paths).enabled is False
    assert re.fullmatch(rb"[0-9a-f]{64}", paths.key.read_bytes())  # the reader only ever reads it
    plist = plistlib.loads((tmp_path / "home" / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist").read_bytes())
    assert plist["ProgramArguments"] == [str(app / "Contents" / "MacOS" / BUNDLE_NAME)]
    assert not {"RunAtLoad", "StartInterval", "WatchPaths", "KeepAlive", "StandardOutPath", "StandardErrorPath"} & set(plist)
    assert ["/bin/launchctl", "bootstrap"] in [c[:2] for c in ran] and ["/usr/bin/tmutil", "addexclusion"] in [c[:2] for c in ran]
    assert [cli.CODESIGN, "--verify", "--deep", "--strict", str(app)] in ran
    paths.config.write_text("enabled = true\n")
    cli.setup(paths, app, tmp_path / "home", HASH, execute, owner=os.getuid())
    assert settings.load_config(paths).enabled is True  # the owner's choice is kept


@pytest.mark.parametrize("problem, message", [
    ("not root", "chown"), ("group can write", "chown"), ("link out", "links that lead out"),
    ("bad signature", "broken or incomplete"), ("other hash", "not the reader you built"),
    ("no hash given", "not the reader you built"), ("no runtime", "hardened runtime"),
    ("entitlements", "exceptions to the hardened runtime"), ("missing", "No reader app"),
])
def test_setup_refuses_an_app_it_cannot_vouch_for(tmp_path, problem, message):
    paths = reader_paths(tmp_path)
    app = make_app(tmp_path)
    owner, code_hash = os.getuid(), HASH
    execute, ran = codesign()
    if problem == "not root":
        owner = 0
    elif problem == "group can write":
        (app / "Contents" / "Info.plist").chmod(0o664)
    elif problem == "link out":
        (app / "Contents" / "Resources").symlink_to(tmp_path)
    elif problem == "bad signature":
        execute, ran = codesign(verified=1)
    elif problem == "other hash":
        execute, ran = codesign(cdhash="0" * 40)
    elif problem == "no hash given":
        code_hash = "nothing"
    elif problem == "no runtime":
        execute, ran = codesign(flags="adhoc")
    elif problem == "entitlements":
        execute, ran = codesign(entitlements=plistlib.dumps({"com.apple.security.cs.disable-library-validation": True}))
    else:
        (app / "Contents" / "MacOS" / BUNDLE_NAME).unlink()
    with pytest.raises(cli.Failure, match=message):
        cli.setup(paths, app, tmp_path / "home", code_hash, execute, owner=owner)
    assert not any(c[0] == "/bin/launchctl" for c in ran)
    assert not (tmp_path / "home").exists()


def test_a_link_inside_the_app_is_allowed(tmp_path):
    app = make_app(tmp_path)
    (app / "Contents" / "Alias").symlink_to(app / "Contents" / "MacOS")
    assert cli.links_outside(app) == []


def test_purge_removes_only_the_readers_files(mac, tmp_path):
    paths, _ = mac
    whatsapp = tmp_path / "ChatStorage.sqlite"
    whatsapp.write_text("theirs")
    cli.purge(paths)
    assert not paths.support.exists() and whatsapp.exists()


def test_the_reader_and_dom_wa_agree_on_where_things_are():
    swift = (READER / "Sources" / "WhatsAppReader" / "Paths.swift").read_text()
    assert f'"{SUPPORT}"' in swift
    files = (READER / "Sources" / "WhatsAppReader" / "Files.swift").read_text()
    for name in ("config", "allowlist", "key", "request", "answer"):
        assert f'static let {name} = "{getattr(Paths(Path("x")), name).name}"' in files
    build = (ROOT / "scripts" / "build_whatsapp_reader.py").read_text()
    assert f'"{AGENT_LABEL}"' in build and f'"{BUNDLE_NAME}"' in build


def test_the_reader_source_neither_networks_nor_starts_programs():
    """The build checks the linked symbols too; this catches it on every platform, before a build."""
    banned = re.compile(r"import (Network|FoundationNetworking)|URLSession|URLRequest|NSURLConnection|\bProcess\(|"
                        r"posix_spawn|\bfork\(|\bexecv|\bsystem\(|\bpopen\(|\bsocket\(|\bconnect\(|clonefile|copyfile|"
                        r"dlopen|NSTask")
    sources = [*(READER / "Sources").rglob("*.swift"), *(READER / "Sources").rglob("*.c")]
    assert sources
    for source in sources:
        assert not banned.search(source.read_text()), source.name


def test_nothing_else_in_dom_reads_whatsapp_yet():
    """Slice 1 is the reader alone: no prompt, chat or plugin has a path to it. Whatever adds one must bring the
    untrusted-content and owner-only rules with it."""
    for file in (ROOT / "dom").rglob("*.py"):
        if "whatsapp" not in file.relative_to(ROOT / "dom").parts:
            assert "dom.whatsapp" not in file.read_text(), file.name
            assert "from dom import whatsapp" not in file.read_text(), file.name
