"""Build the WhatsApp reader and install it, owned by root, as /Applications/DomWhatsAppReader.app.

    uv run python scripts/build_whatsapp_reader.py [--identity "Name of a code signing certificate"] [--check]

The reader is one Swift program (mac/whatsapp-reader) linked only to system libraries, signed with the hardened
runtime and no entitlements, so library validation stays on: nothing can be loaded into it, and any change to a copy
changes its code hash, which is what macOS ties the access grant to. The build happens in a private temporary folder
that is deleted afterwards; `sudo` copies the signed app into place. `--check` builds and checks without installing.

The build also fails on any symbol the program imports that is not in mac/whatsapp-reader/imports.txt. That is a
tripwire for review, not the security boundary (the code hash is): a new import means a person reads the change, then
runs `--check --write-imports` and commits the list. A few names fail even when listed.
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
IMPORTS = PACKAGE / "imports.txt"
# Never, even if someone lists them: networking, starting programs, copying files, and looking up code by name.
BANNED = re.compile(
    r"^_(socket|connect|bind|listen|accept|sendto|sendmsg|getaddrinfo|posix_spawnp?|fork|vfork|exec[lv]p?e?|system|"
    r"popen|clonefile|fclonefileat|copyfile|fcopyfile|dlopen|dlsym|dlvsym|NSClassFromString|NSSelectorFromString|"
    r"objc_getClass|objc_lookUpClass|objc_getRequiredClass|class_getInstanceMethod|method_getImplementation)$"
    r"|NSTask|URLSession|NSURLConnection|NSStream|NSSocket|NSPort|NSHost|NSPipe|NSFileHandle|NSFileManager|"
    r"10Foundation7ProcessC|CFNetwork|CFSocket|CFStream|CFHost|nw_|xpc_connection",
)
SYSTEM_LIBRARIES = ("/usr/lib/", "/System/Library/")


def imported(binary: Path) -> set[str]:
    return set(subprocess.run(["/usr/bin/nm", "-u", str(binary)], check=True, capture_output=True, text=True).stdout.split())


def listed() -> set[str]:
    lines = IMPORTS.read_text().splitlines() if IMPORTS.exists() else []
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def problems(binary: Path, advisory: bool = False) -> list[str]:
    """What the built program links or imports that it must not. `advisory` lets unlisted imports through (CI,
    whose toolchain differs from the one the list was made with); banned names fail either way."""
    found = []
    linked = subprocess.run(["/usr/bin/otool", "-L", str(binary)], check=True, capture_output=True, text=True).stdout
    for line in linked.splitlines()[1:]:
        library = line.strip().split(" (")[0]
        if not library.startswith(SYSTEM_LIBRARIES):
            found.append(f"links {library}")
    symbols = imported(binary)
    found += [f"uses {name}" for name in sorted(symbols) if BANNED.search(name)]
    unlisted = sorted(symbols - listed())
    if unlisted and advisory:
        print("Imports not in imports.txt (advisory):\n  " + "\n  ".join(unlisted), file=sys.stderr)
    elif unlisted:
        found += [f"imports {name}, which is not in mac/whatsapp-reader/imports.txt" for name in unlisted]
    return found


def write_imports(binary: Path) -> None:
    toolchain = subprocess.run(["swift", "--version"], check=True, capture_output=True, text=True).stdout.splitlines()
    header = ["# Every symbol the WhatsApp reader imports, from `nm -u`. A new one fails the build until a person has",
              "# reviewed the change and run `scripts/build_whatsapp_reader.py --check --write-imports`.",
              f"# Made with: {toolchain[0] if toolchain else 'unknown'}"]
    IMPORTS.write_text("\n".join(header + sorted(imported(binary))) + "\n")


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


def build(work: Path, identity: str | None, write: bool = False, advisory: bool = False) -> Path:
    scratch = work / "build"
    subprocess.run(["swift", "build", "-c", "release", "--package-path", str(PACKAGE), "--scratch-path", str(scratch),
                    "--product", BUNDLE_NAME], check=True)
    binary = Path(subprocess.run(["swift", "build", "-c", "release", "--package-path", str(PACKAGE), "--scratch-path",
                                  str(scratch), "--show-bin-path"], check=True, capture_output=True, text=True).stdout.strip())
    if write:
        write_imports(binary / BUNDLE_NAME)
    if found := problems(binary / BUNDLE_NAME, advisory):
        raise SystemExit("The reader links or imports what it must not:\n  " + "\n  ".join(found))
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
    parser.add_argument("--write-imports", action="store_true", help="with --check: after reviewing the change, "
                        "record what the program now imports")
    parser.add_argument("--advisory-imports", action="store_true", help="with --check: report unlisted imports "
                        "without failing (CI, on another toolchain)")
    args = parser.parse_args(argv)
    if (args.write_imports or args.advisory_imports) and not args.check:
        parser.error("--write-imports and --advisory-imports go with --check")
    if sys.platform != "darwin":
        print("Build the reader on the Mac that will run it.", file=sys.stderr)
        return 1
    shutil.rmtree(ROOT / "dist" / "whatsapp-reader", ignore_errors=True)  # left by earlier builds
    with tempfile.TemporaryDirectory(prefix="dom-wa-build-") as folder:
        try:
            app = build(Path(folder).resolve(), args.identity, args.write_imports, args.advisory_imports)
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
