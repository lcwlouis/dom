"""Build the WhatsApp reader and install it, owned by root, as /Applications/DomWhatsAppReader.app.

    uv run python scripts/build_whatsapp_reader.py [--identity "Name of a code signing certificate"] [--check]

The reader is one Swift program (mac/whatsapp-reader) linked only to system libraries, signed with the hardened
runtime and no entitlements, so library validation stays on: nothing can be loaded into it, and any change to a copy
changes its code hash, which is what macOS ties the access grant to. The build happens in a private temporary folder
that is deleted afterwards; `sudo` copies the signed app into place. `--check` builds and checks without installing.
"""

from __future__ import annotations

import argparse
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "mac" / "whatsapp-reader"
BUNDLE_NAME = "DomWhatsAppReader"
AGENT_LABEL = "io.github.lcwlouis.dom.whatsapp-reader"
INSTALLED = Path("/Applications") / f"{BUNDLE_NAME}.app"
CODESIGN = "/usr/bin/codesign"
# Symbols the reader must never link: networking, starting programs, copying files.
FORBIDDEN = re.compile(
    r"^_(socket|connect|bind|listen|accept|sendto|sendmsg|getaddrinfo|posix_spawnp?|fork|vfork|exec[lv]p?e?|system|"
    r"popen|clonefile|fclonefileat|copyfile|fcopyfile|dlopen|NSTask)$"
    r"|URLSession|NSURLConnection|10Foundation7ProcessC|CFNetwork|nw_",
)
SYSTEM_LIBRARIES = ("/usr/lib/", "/System/Library/")


def problems(binary: Path) -> list[str]:
    """What the built program links that it must not."""
    found = []
    linked = subprocess.run(["/usr/bin/otool", "-L", str(binary)], check=True, capture_output=True, text=True).stdout
    for line in linked.splitlines()[1:]:
        library = line.strip().split(" (")[0]
        if not library.startswith(SYSTEM_LIBRARIES):
            found.append(f"links {library}")
    symbols = subprocess.run(["/usr/bin/nm", "-u", str(binary)], check=True, capture_output=True, text=True).stdout
    found += [f"uses {name}" for name in symbols.split() if FORBIDDEN.search(name)]
    return found


def info_plist() -> bytes:
    return plistlib.dumps({
        "CFBundleIdentifier": AGENT_LABEL,
        "CFBundleName": BUNDLE_NAME,
        "CFBundleExecutable": BUNDLE_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1",
        "CFBundleVersion": "1",
        "LSUIElement": True,  # no Dock icon or menu: it runs for a moment and exits
    })


def sign_command(app: Path, identity: str | None) -> list[str]:
    """Always the hardened runtime, never entitlements: library validation stays on."""
    return [CODESIGN, "--force", "--options", "runtime", "--identifier", AGENT_LABEL, "--sign", identity or "-", str(app)]


def code_hash(app: Path) -> str:
    shown = subprocess.run([CODESIGN, "--display", "--verbose=4", str(app)], check=True, capture_output=True, text=True)
    found = re.search(r"^CDHash=([0-9a-f]{40})$", shown.stderr, re.MULTILINE)
    if not found:
        raise SystemExit("codesign did not show a code hash.")
    return found[1]


def build(work: Path, identity: str | None) -> Path:
    scratch = work / "build"
    subprocess.run(["swift", "build", "-c", "release", "--package-path", str(PACKAGE), "--scratch-path", str(scratch),
                    "--product", BUNDLE_NAME], check=True)
    binary = Path(subprocess.run(["swift", "build", "-c", "release", "--package-path", str(PACKAGE), "--scratch-path",
                                  str(scratch), "--show-bin-path"], check=True, capture_output=True, text=True).stdout.strip())
    if found := problems(binary / BUNDLE_NAME):
        raise SystemExit("The reader links what it must not:\n  " + "\n  ".join(found))
    app = work / f"{BUNDLE_NAME}.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(info_plist())
    shutil.copy2(binary / BUNDLE_NAME, app / "Contents" / "MacOS" / BUNDLE_NAME)
    subprocess.run(sign_command(app, identity), check=True)
    subprocess.run([CODESIGN, "--verify", "--deep", "--strict", str(app)], check=True)
    return app


def install(app: Path, expected: str) -> None:
    """Copy the app into place as root, then check that what landed there is what was signed."""
    quoted = str(INSTALLED)
    for words in (["/bin/rm", "-rf", quoted], ["/usr/bin/ditto", str(app), quoted],
                  ["/usr/sbin/chown", "-R", "root:wheel", quoted], ["/bin/chmod", "-R", "go-w", quoted]):
        subprocess.run(["/usr/bin/sudo", *words], check=True)
    if code_hash(INSTALLED) != expected:
        raise SystemExit(f"{INSTALLED} changed between signing and installing. Delete it and build again.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--identity", help="a code signing certificate in your keychain; without one the signature "
                        "is ad hoc and access must be granted again after a rebuild")
    parser.add_argument("--check", action="store_true", help="build, sign and check, then delete; install nothing")
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        print("Build the reader on the Mac that will run it.", file=sys.stderr)
        return 1
    shutil.rmtree(ROOT / "dist" / "whatsapp-reader", ignore_errors=True)  # left by earlier builds
    with tempfile.TemporaryDirectory(prefix="dom-wa-build-") as folder:
        try:
            app = build(Path(folder).resolve(), args.identity)
            expected = code_hash(app)
            if not args.check:
                install(app, expected)
        finally:
            for lock in Path(tempfile.gettempdir()).glob(f"*{Path(folder).name}*.lock"):  # SwiftPM's, beside the folder
                lock.unlink(missing_ok=True)
    if args.check:
        print(f"Built and checked; nothing installed. Code hash: {expected}")
        return 0
    print(f"Installed {INSTALLED}, owned by root.\nCode hash: {expected}\n"
          f"Next: uv run dom-wa setup --code-hash {expected}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
