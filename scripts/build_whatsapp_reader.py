"""Build the WhatsApp reader's app bundle on the Mac: a frozen, stdlib-only Python program with no network modules.

    uv run python scripts/build_whatsapp_reader.py [--identity "Name of a code signing certificate"]

PyInstaller is fetched by uvx for the build only; it is not a dependency of Dom.
"""

from __future__ import annotations

import argparse
import ast
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from dom.whatsapp.paths import AGENT_LABEL, BUNDLE_NAME

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts" / "whatsapp_reader_entry.py"
PYINSTALLER = "pyinstaller==6.22.3"
PYTHON = "3.12"
# Python's network and process modules, left out of the bundle. Their C halves may be compiled into the Python library
# itself and cannot be removed; what keeps the reader off the network is its code, whose imports a test checks.
EXCLUDED = (
    "socket", "_socket", "ssl", "_ssl", "subprocess", "_posixsubprocess", "asyncio", "_asyncio", "multiprocessing",
    "_multiprocessing", "http", "urllib.request", "ftplib", "smtplib", "xmlrpc", "webbrowser", "ctypes.util",
)


def command(entry: Path, work: Path, identity: str | None) -> list[str]:
    words = [
        "uvx", "--python", PYTHON, "--python-preference", "only-managed", "--from", PYINSTALLER, "pyinstaller",
        "--noconfirm", "--clean", "--onedir", "--windowed", "--noupx", "--name", BUNDLE_NAME,
        "--osx-bundle-identifier", AGENT_LABEL, "--paths", str(ROOT),
        "--distpath", str(work / "dist"), "--workpath", str(work / "work"), "--specpath", str(work),
    ]
    for module in EXCLUDED:
        words += ["--exclude-module", module]
    if identity:
        words += ["--codesign-identity", identity]
    return [*words, str(entry)]


def bundled(work: Path, app: Path) -> set[str]:
    """The Python modules that went into the bundle."""
    names = set()
    for archive in app.rglob("base_library.zip"):
        with zipfile.ZipFile(archive) as library:
            names |= {n.removesuffix(".pyc").removesuffix("/__init__").replace("/", ".") for n in library.namelist()}
    for listing in work.rglob("PYZ-*.toc"):
        names |= {entry[0] for entry in ast.literal_eval(listing.read_text(encoding="utf-8"))[1]}
    return names


def sign(app: Path, identity: str | None, work: Path) -> None:
    """Always with the hardened runtime: without it, anyone who can run the program can load their own code into it
    (`DYLD_INSERT_LIBRARIES`) and use its Full Disk Access.

    The runtime also insists that libraries carry the program's Apple team ID. A signature with none (ad hoc, or a
    self-made certificate) has to switch that one check off, so the installed app must be owned by root.
    """
    words = ["codesign", "--force", "--options", "runtime", "--sign", identity or "-"]
    subprocess.run([*words, str(app)], check=True)
    shown = subprocess.run(["codesign", "--display", "--verbose=4", str(app)], check=True, capture_output=True, text=True)
    if "TeamIdentifier=not set" in shown.stderr:
        entitlements = work / "entitlements.plist"
        entitlements.write_bytes(plistlib.dumps({"com.apple.security.cs.disable-library-validation": True}))
        subprocess.run([*words, "--entitlements", str(entitlements), str(app)], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)


def build(entry: Path, work: Path, identity: str | None) -> Path:
    subprocess.run(command(entry, work, identity), check=True, cwd=work)
    app = work / "dist" / f"{BUNDLE_NAME}.app"
    info_path = app / "Contents" / "Info.plist"
    info = plistlib.loads(info_path.read_bytes())
    info["LSUIElement"] = True  # no Dock icon or menu: it runs for a moment and exits
    info_path.write_bytes(plistlib.dumps(info))
    sign(app, identity, work)
    names = bundled(work, app)
    if "dom.whatsapp.reader" not in names:
        raise SystemExit("Could not read the bundle's module list, so it was not checked.")
    if found := sorted(names & set(EXCLUDED)):
        raise SystemExit(f"The bundle holds network or process modules: {', '.join(found)}")
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--identity", help="a code signing certificate in your keychain; without one the signature "
                        "is ad hoc and Full Disk Access must be granted again after a rebuild")
    parser.add_argument("--out", type=Path, default=ROOT / "dist" / "whatsapp-reader")
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        print("Build the reader on the Mac that will run it.", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        app = build(ENTRY, Path(folder).resolve(), args.identity)
        target = args.out / app.name
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(app, target, symlinks=True)
    installed = f"/Applications/{app.name}"
    print(f"Built {target}\nInstall it owned by root, so nothing running as you can change what holds Full Disk Access:\n"
          f"  sudo rm -rf {installed}\n  sudo ditto {shlex.quote(str(target))} {installed}\n"
          f"  sudo chown -R root:wheel {installed}\n  sudo chmod -R go-w {installed}\n"
          "Then run `uv run dom-wa setup`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
