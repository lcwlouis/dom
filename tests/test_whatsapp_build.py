"""The reader's build: what it may link, how it is signed, and that it is installed only as signed."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_whatsapp_reader", ROOT / "scripts/build_whatsapp_reader.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)

GOOD_LIBRARIES = "reader:\n\t/usr/lib/libsqlite3.dylib (x)\n\t/System/Library/Frameworks/Foundation.framework/F (x)\n"
GOOD_SYMBOLS = "_open\n_read\n_sqlite3_deserialize\n_$s9CryptoKit4HMACV\n_flock\n_rename\n"


def fake(libraries=GOOD_LIBRARIES, symbols=GOOD_SYMBOLS):
    def run(words, **options):
        return subprocess.CompletedProcess(words, 0, libraries if "otool" in words[0] else symbols, "")
    return run


@pytest.fixture(autouse=True)
def listed(monkeypatch, tmp_path):
    imports = tmp_path / "imports.txt"
    imports.write_text("# a comment\n" + GOOD_SYMBOLS)
    monkeypatch.setattr(build, "IMPORTS", imports)
    return imports


def test_a_reader_importing_only_what_is_listed_passes(monkeypatch):
    monkeypatch.setattr(build.subprocess, "run", fake())
    assert build.problems(Path("reader")) == []


def test_any_new_import_fails_the_build_until_it_is_listed(monkeypatch, listed, capsys):
    monkeypatch.setattr(build.subprocess, "run", fake(symbols=GOOD_SYMBOLS + "_getenv\n"))
    assert build.problems(Path("reader")) == ["imports _getenv, which is not in mac/whatsapp-reader/imports.txt"]
    assert build.problems(Path("reader"), advisory=True) == []
    assert "_getenv" in capsys.readouterr().err
    listed.write_text(listed.read_text() + "_getenv\n")
    assert build.problems(Path("reader")) == []


@pytest.mark.parametrize("symbol", [
    "_socket", "_connect", "_posix_spawn", "_posix_spawnp", "_fork", "_execve", "_system", "_popen", "_clonefile",
    "_copyfile", "_dlopen", "_dlsym", "_NSClassFromString", "_objc_getClass", "_objc_lookUpClass",
    "_OBJC_CLASS_$_NSTask", "_OBJC_CLASS_$_NSURLSession", "_OBJC_CLASS_$_NSFileManager", "_CFSocketCreate",
    "_CFStreamCreatePairWithSocketToHost", "_$s10Foundation10URLSessionC6sharedACvgZ", "_$s10Foundation7ProcessCMa",
    "_nw_connection_create", "_xpc_connection_create",
])
def test_banned_names_fail_the_build_even_when_listed(monkeypatch, listed, symbol):
    """The bypasses of the old denylist: dlsym, Swift's Process (an NSTask), a class looked up by name, CFSocket."""
    listed.write_text(listed.read_text() + symbol + "\n")
    monkeypatch.setattr(build.subprocess, "run", fake(symbols=GOOD_SYMBOLS + symbol + "\n"))
    assert build.problems(Path("reader")) == [f"uses {symbol}"]
    assert build.problems(Path("reader"), advisory=True) == [f"uses {symbol}"]


def test_the_committed_list_holds_no_banned_name():
    real = (ROOT / "mac" / "whatsapp-reader" / "imports.txt").read_text().splitlines()
    names = [line for line in real if line and not line.startswith("#")]
    assert "_sqlite3_deserialize" in names
    assert not [name for name in names if build.BANNED.search(name)]


def test_a_library_outside_the_system_fails_the_build(monkeypatch):
    monkeypatch.setattr(build.subprocess, "run", fake(libraries=GOOD_LIBRARIES + "\t/opt/python/lib/libpython3.12.dylib (x)\n"))
    assert build.problems(Path("reader")) == ["links /opt/python/lib/libpython3.12.dylib"]


def test_the_signature_has_the_hardened_runtime_and_no_entitlements(tmp_path):
    for identity in (None, "Some Certificate"):
        words = build.sign_command(tmp_path / "x.app", identity)
        assert words[words.index("--options") + 1] == "runtime"
        assert not any("entitlements" in word for word in words)
        assert words[words.index("--sign") + 1] == (identity or "-")


def test_an_app_that_changed_before_it_landed_is_refused(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(build.subprocess, "run", lambda words, **options: ran.append(words))
    monkeypatch.setattr(build, "code_hash", lambda app: "1" * 40)
    with pytest.raises(SystemExit, match="changed between signing and installing"):
        build.install(tmp_path / "x.app", "0" * 40)
    assert [words[1] for words in ran] == ["/bin/rm", "/usr/bin/ditto", "/usr/sbin/chown", "/bin/chmod"]
    assert all(words[0] == "/usr/bin/sudo" for words in ran)


def test_the_app_is_a_background_agent_with_the_agents_identity():
    import plistlib

    info = plistlib.loads(build.info_plist())
    assert info["CFBundleIdentifier"] == build.AGENT_LABEL and info["LSUIElement"] is True
