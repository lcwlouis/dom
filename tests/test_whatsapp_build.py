"""The app bundle's recipe: what is left out, and that it is never signed without the hardened runtime."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_whatsapp_reader", ROOT / "scripts/build_whatsapp_reader.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


@pytest.mark.parametrize("team, entitled", [("not set", True), ("TEAMEXAMPLE", False)])
def test_every_signature_has_the_hardened_runtime(tmp_path, monkeypatch, team, entitled):
    ran = []

    def run(words, **options):
        ran.append(words)
        return subprocess.CompletedProcess(words, 0, "", f"TeamIdentifier={team}\n")

    monkeypatch.setattr(build.subprocess, "run", run)
    build.sign(tmp_path / "x.app", None, tmp_path)
    signing = [words for words in ran if "--sign" in words]
    assert signing and all(words[words.index("--options") + 1] == "runtime" for words in signing)
    assert ("--entitlements" in signing[-1]) is entitled
    assert not any("dyld-environment" in str(words) for words in ran)


def test_the_build_leaves_network_and_process_modules_out(tmp_path):
    words = build.command(build.ENTRY, tmp_path, None)
    excluded = {words[i + 1] for i, word in enumerate(words) if word == "--exclude-module"}
    assert {"socket", "ssl", "subprocess", "http", "urllib.request", "asyncio"} <= excluded
    assert "==" in words[words.index("--from") + 1]
