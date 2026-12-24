"""The box file readers run in (dom.box): what it mounts, that a host without it reads as before, and, where Bubblewrap
works, that a reader in it has no network and no sight of the home."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from dom import box, workspace
from dom.workspace import ensure_workspace
from test_workspace import make_pdf


def test_the_box_mounts_only_the_runtime_read_only(tmp_path):
    command = box.box_command(workspace.PDF_WORKER, ("read", "10"), bwrap="/usr/bin/bwrap")
    assert command[0] == "/usr/bin/bwrap"
    for flag in ("--unshare-all", "--clearenv", "--die-with-parent", "--disable-userns"):
        assert flag in command
    assert command[command.index("--cap-drop") + 1] == "ALL" and command[command.index("--tmpfs") + 1] == "/tmp"
    assert "--bind" not in command and "--share-net" not in command
    mounted = [Path(command[at + 1]) for at, word in enumerate(command) if word == "--ro-bind"]
    assert workspace.PDF_WORKER in mounted and Path.home() not in mounted
    assert not [path for path in mounted if tmp_path.is_relative_to(path) or Path.home().is_relative_to(path)]


def test_a_runtime_that_holds_the_home_folder_gets_no_box(monkeypatch):
    monkeypatch.setattr(box.Path, "home", classmethod(lambda cls: Path(sys.base_prefix) / "person"))
    with pytest.raises(OSError):
        box.box_command(workspace.PDF_WORKER, ())


def test_a_box_that_cannot_start_is_found_once(monkeypatch, tmp_path):
    fake = tmp_path / "bwrap"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(box, "_boxed", {})
    monkeypatch.setattr(box.sys, "platform", "linux")
    runs, real = [], subprocess.run

    def run(*args, **kwargs):
        runs.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(box.subprocess, "run", run)
    assert not box.boxed(str(fake)) and not box.boxed(str(fake)) and len(runs) == 1
    assert not box.boxed(str(tmp_path / "missing"))


@pytest.mark.parametrize("works", [False, True])
async def test_a_file_leaves_the_box_only_when_the_box_itself_fails(tmp_path, monkeypatch, works):
    monkeypatch.setattr(box, "boxed", lambda fresh=False: works or not fresh)
    monkeypatch.setattr(box, "box_command", lambda script, args: [sys.executable, "-c", "raise SystemExit(1)"])
    tree = workspace.workspace(tmp_path)
    (tree.root / "a.pdf").write_bytes(make_pdf())
    if works:  # the box is fine, so it was this file that ended its reader
        with pytest.raises(workspace.WorkspaceError):
            await workspace.read_document(tree, "a.pdf")
    else:
        assert "Quarterly figures" in (await workspace.read_document(tree, "a.pdf"))["text"]


def _need_box() -> None:
    if not box.boxed():
        if os.environ.get("DOM_TEST_REQUIRE_BWRAP"):
            pytest.fail("Bubblewrap should work here")
        pytest.skip("needs a working Bubblewrap")


async def test_bwrap_readers_have_no_network_and_no_sight_of_the_home(tmp_path):
    _need_box()
    home = ensure_workspace(tmp_path / "home")
    (home / "mine.txt").write_text("private")
    script = tmp_path / "spy.py"
    script.write_text(
        "import os, socket, sys\n"
        "seen = [path for path in sys.argv[2:] if os.path.exists(path)]\n"
        "try:\n    socket.create_connection(('127.0.0.1', int(sys.argv[1])), 2); seen.append('network')\n"
        "except OSError:\n    pass\n"
        "seen += sorted(os.environ.keys() - {'PATH', 'PWD', 'LC_CTYPE'})\n"
        "print('clean' if not seen else seen)\n"
    )
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = str(listener.getsockname()[1])
        command = box.box_command(script, (port, str(home), str(home / "mine.txt"), str(Path.home() / ".ssh")))
        done = subprocess.run(command, capture_output=True, env={"DOM_SECRET": "x"}, timeout=20)
    assert done.stdout.decode().strip() == "clean", done.stderr.decode()


async def test_bwrap_reads_and_writes_every_kind(tmp_path):
    _need_box()
    document, _ = await workspace.make_document("# Hi\n\nthere")
    assert "there" in await workspace._doc_text(document, 100)
    book, _ = await workspace.make_sheet("a,b\n1,2\n")
    assert "B2=2" in await workspace._sheet_text(book, 100)
    assert "Quarterly figures" in await workspace._pdf_text(make_pdf(), 100)
    joined, report = await workspace.combine_pdfs([("a.pdf", "", make_pdf()), ("b.pdf", "1", make_pdf())])
    assert report["rows"] == "2 pages" and joined.startswith(b"%PDF")
