"""`dom-wa`, the owner's command on the Mac. It never opens WhatsApp's files: it asks the reader, which does."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from dom.whatsapp import paths as locations
from dom.whatsapp.paths import AGENT_LABEL, BUNDLE_NAME, SUPPORT, Paths
from dom.whatsapp.settings import (
    CONFIG_TEMPLATE, LEVELS, MAX_CHATS, MAX_LABEL, AllowedChat, SettingsError, ensure_dir, load_allowlist, load_config,
    printable, read_private, save_allowlist, valid_id, valid_label, write_private,
)

WAIT_SECONDS = 90
LARGE_GROUP = 20
DEFAULT_APP = f"/Applications/{BUNDLE_NAME}.app"
ERRORS = {
    "disabled": "The reader is off. Set enabled = true in its config.toml to turn it on.",
    "no_access": "macOS refused access. Grant the reader app Full Disk Access in System Settings.",
    "db_missing": "No WhatsApp database found. Is the WhatsApp Mac app installed and linked?",
    "snapshot_busy": "WhatsApp kept writing while the reader copied. Try again in a moment.",
    "corrupt_clone": "The copy did not pass SQLite's check. Try again in a moment.",
    "schema_changed": "WhatsApp's database is not shaped as expected, so nothing was read.",
}


class Failure(Exception):
    pass


def kickstart() -> None:
    target = f"gui/{os.getuid()}/{AGENT_LABEL}"
    result = subprocess.run(["/bin/launchctl", "kickstart", target], capture_output=True, text=True)
    if result.returncode:
        raise Failure("launchd could not start the reader. Run `dom-wa setup` first.")


def ask(paths: Paths, command: str, start: Callable[[], None] = kickstart, wait: float = WAIT_SECONDS) -> dict:
    """Leave a request, start the reader, collect its answer and delete it."""
    ensure_dir(paths.support)
    identity = secrets.token_hex(16)
    paths.answer.unlink(missing_ok=True)
    write_private(paths.request, json.dumps({"id": identity, "command": command, "at": time.time()}).encode())
    try:
        start()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            data = read_private(paths.answer, 8 * 1024 * 1024)
            if data is not None:
                body = json.loads(data)
                if body.get("id") == identity:
                    paths.answer.unlink(missing_ok=True)
                    return body
            time.sleep(0.2)
        raise Failure("The reader did not answer. Check that it is installed and has Full Disk Access.")
    finally:
        paths.request.unlink(missing_ok=True)


def _checked(body: dict) -> dict:
    if body.get("ok"):
        return body
    lines = [ERRORS.get(body.get("error"), f"The reader failed ({printable(body.get('detail') or body.get('error'), 80)}).")]
    lines += [f"  {printable(problem, 200)}" for problem in body.get("problems", [])]
    raise Failure("\n".join(lines))


def agent_plist(app: Path) -> bytes:
    """The LaunchAgent. It runs only when asked: nothing is read on a schedule in this version."""
    return plistlib.dumps({
        "Label": AGENT_LABEL,
        "ProgramArguments": [str(app / "Contents" / "MacOS" / BUNDLE_NAME)],
        "AssociatedBundleIdentifiers": [AGENT_LABEL],
        "ProcessType": "Background",
        "Umask": 0o077,
    })


def changeable(app: Path, owner: int = 0) -> bool:
    """Whether anyone but the owner (root) could rewrite part of the app, and so run code with its access."""
    for path in (app, *app.rglob("*")):
        info = path.lstat()
        if info.st_uid != owner or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022):
            return True
    return False


def setup(paths: Paths, app: Path, home: Path, execute: Callable = subprocess.run, owner: int = 0) -> list[str]:
    if not app.is_absolute() or not (app / "Contents" / "MacOS" / BUNDLE_NAME).is_file():
        raise Failure(f"No reader app at {app}. Build it first and copy it to /Applications.")
    if changeable(app, owner):
        raise Failure(f"{app} can be changed without your password, and it will hold Full Disk Access. Run:\n"
                      f"  sudo chown -R root:wheel {shlex.quote(str(app))}\n  sudo chmod -R go-w {shlex.quote(str(app))}")
    ensure_dir(paths.support)
    if read_private(paths.config) is None:
        write_private(paths.config, CONFIG_TEMPLATE.encode())
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = agents / f"{AGENT_LABEL}.plist"
    plist.write_bytes(agent_plist(app))
    domain = f"gui/{os.getuid()}"
    execute(["/bin/launchctl", "bootout", f"{domain}/{AGENT_LABEL}"], capture_output=True)
    if execute(["/bin/launchctl", "bootstrap", domain, str(plist)], capture_output=True).returncode:
        raise Failure("launchd did not accept the reader's agent.")
    excluded = execute(["/usr/bin/tmutil", "addexclusion", str(paths.support)], capture_output=True).returncode == 0
    lines = [
        f"Installed. The reader is off until you set enabled = true in ~/{SUPPORT}/config.toml.",
        f"Then add {app} under System Settings > Privacy & Security > Full Disk Access, and run `dom-wa doctor`.",
    ]
    if not excluded:
        lines.append(f"Time Machine exclusion failed: exclude ~/{SUPPORT} yourself.")
    return lines


def _chat_lines(chats: list[dict]) -> list[str]:
    lines = []
    for chat in chats:
        members = f", {int(chat['members'])} members" if chat.get("members") is not None else ""
        lines.append(f"{printable(chat['id'], 24)}  {printable(chat['kind'], 8)}{members}  "
                     f"last {printable(chat['last'], 10) or 'never'}  {printable(chat['name'], 60)}")
    return lines or ["No direct chats or groups found."]


def allow(paths: Paths, prefix: str, label: str, level: str, start: Callable[[], None] = kickstart) -> list[str]:
    if not valid_label(label):
        raise Failure(f"A label is 1 to {MAX_LABEL} printable characters on one line.")
    prefix = prefix.lower()
    if len(prefix) < 6:
        raise Failure("Give at least the first 6 characters of the chat's id from `dom-wa chats`.")
    listed = _checked(ask(paths, "chats", start))["chats"]
    matches = [chat for chat in listed if chat["id"].startswith(prefix)]
    if len(matches) != 1 or not valid_id(matches[0]["id"]):
        raise Failure("That id matches no single chat. Only direct chats and groups can be added.")
    chat = matches[0]
    current = load_allowlist(paths)
    others = tuple(c for c in current if c.id != chat["id"])
    if any(c.label.casefold() == label.casefold() for c in others):
        raise Failure("Another chat already has that label.")
    if len(others) >= MAX_CHATS:
        raise Failure(f"At most {MAX_CHATS} chats can be allowed.")
    save_allowlist(paths, (*others, AllowedChat(chat["id"], label, chat["kind"], level)))
    lines = [f"Allowed {label} ({chat['kind']}, {level})."]
    if level == "full" and (chat.get("members") or 0) > LARGE_GROUP:
        lines.append(f"It has {int(chat['members'])} members. Consider --level activity (who and when, no text).")
    lines.append("Don't add chats with disappearing messages: the reader cannot detect them yet.")
    return lines


def remove(paths: Paths, label: str) -> list[str]:
    current = load_allowlist(paths)
    kept = tuple(c for c in current if c.label.casefold() != label.casefold())
    if len(kept) == len(current):
        raise Failure("No allowed chat has that label.")
    save_allowlist(paths, kept)
    return ["Removed."]


def status(paths: Paths) -> list[str]:
    config = load_config(paths)
    chats = load_allowlist(paths)
    lines = [f"Reader: {'on' if config.enabled else 'off'}. Window: {config.window_days} days.",
             f"Allowed chats: {len(chats)}"]
    return lines + [f"  {c.label} ({c.kind}, {c.level})" for c in chats]


def purge(paths: Paths) -> list[str]:
    """Delete every file the reader keeps on this Mac. WhatsApp's own files are not touched."""
    for folder in (paths.clones, paths.support):
        if folder.is_symlink():
            folder.unlink()
        elif folder.exists():
            shutil.rmtree(folder)
    return ["Removed the reader's files. To stop it for good, also remove its Full Disk Access."]


def _dry_run_lines(body: dict) -> list[str]:
    lines = [f"Dry run over the last {int(body['window_days'])} days. Nothing was sent or saved."]
    for chat in body["chats"]:
        name = f"{printable(chat['label'], MAX_LABEL)} ({chat['kind']}, {chat['level']})"
        if not chat["found"]:
            lines.append(f"{name}: not found in WhatsApp")
            continue
        kinds = ", ".join(f"{n} {printable(kind, 12)}" for kind, n in sorted(chat["by_kind"].items()))
        lines.append(f"{name}: {int(chat['messages'])} messages ({kinds or 'none'}), {int(chat['with_text'])} with text; "
                     f"newest {printable(chat['newest'], 20) or 'none'}")
    if not body["chats"]:
        lines.append("No chats are allowed yet.")
    lines.append(f"{int(body['batches'])} batch(es), {int(body['bytes'])} bytes, "
                 f"{int(body['redactions'])} redactions, {int(body['skipped_types'])} messages of unknown type skipped.")
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dom-wa", description="Dom's read-only WhatsApp reader for this Mac.")
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("setup", help="install the reader's launch agent; leaves the reader off")
    install.add_argument("--app", default=DEFAULT_APP, help="where the reader app is")
    commands.add_parser("status", help="whether the reader is on, and which chats are allowed")
    commands.add_parser("chats", help="list chats that can be allowed (names and last activity, no messages)")
    add = commands.add_parser("allow", help="let the reader read one chat")
    add.add_argument("id", help="the id shown by `dom-wa chats` (6 characters or more)")
    add.add_argument("--as", dest="label", required=True, help="your own name for the chat")
    add.add_argument("--level", choices=LEVELS, default="full", help="activity: who, when and what kind, no text")
    commands.add_parser("remove", help="stop reading a chat").add_argument("label")
    commands.add_parser("doctor", help="check access, the database's shape and copy timings; prints no content")
    commands.add_parser("dry-run", help="count what a sync would carry; prints no content")
    commands.add_parser("purge", help="delete the reader's files on this Mac")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if sys.platform != "darwin":
        print("dom-wa runs on the Mac that has WhatsApp.", file=sys.stderr)
        return 1
    try:
        paths = Paths.for_user()
        if args.command == "setup":
            lines = setup(paths, Path(args.app), locations.user_home())
        elif args.command == "status":
            lines = status(paths)
        elif args.command == "chats":
            lines = _chat_lines(_checked(ask(paths, "chats"))["chats"])
        elif args.command == "allow":
            lines = allow(paths, args.id, args.label, args.level)
        elif args.command == "remove":
            lines = remove(paths, args.label)
        elif args.command == "doctor":
            body = _checked(ask(paths, "doctor"))
            body.pop("id", None)
            lines = [json.dumps(body, indent=1, sort_keys=True)]
        elif args.command == "dry-run":
            lines = _dry_run_lines(_checked(ask(paths, "dry-run")))
        else:
            lines = purge(paths)
    except (Failure, SettingsError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
