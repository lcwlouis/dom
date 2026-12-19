"""Validate and capture the exact plugin files presented for approval."""

from __future__ import annotations

import io
import json
import keyword
import os
import re
import stat
import tokenize
import tomllib
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from dom.skills import _visible

CODE_BYTES = 64 * 1024  # plugin.toml and the .py files
CODE_FILES = 10
PAGE_BYTES = 256 * 1024  # the page's files under page/ (plugins-as-builds spec §7)
PAGE_FILES = 5
MAX_BYTES = 320 * 1024  # in all
MAX_FILES = CODE_FILES + PAGE_FILES
PAGE_DIR = "page/"
PAGE_TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}
_PAGE_FILE = re.compile(r"page/[a-z0-9][a-z0-9_-]{0,31}\.(?:html|css|js|svg)")
MAX_PARAMETERS = 4 * 1024
SCOPES = ("owner_dm", "friend_dm", "group")
NETWORK_NOTICE = "This plugin can reach the internet"
SECRET_NETWORK_NOTICE = "It can send your saved secret anywhere on the internet"  # a network plugin that declares one
# The plugin format in words, for whoever writes one (the build engine; the drafting model).
PLUGIN_FORMAT = (
    "plugin.toml starts with name, description and version. Optional network, storage, secrets, timeout_seconds and "
    "memory_mb go before [[tools]], [[commands]] and [[panels]]. Tools declare name, description, parameters (a JSON "
    "schema of type object) and scopes. Commands declare name, description and scopes. Panels declare id and title. "
    "Scopes are owner_dm, friend_dm or group, default owner_dm. Network plugins may only use owner_dm. Use the "
    "standard library and _dom. Decorate each matching function with tool, command or panel and end main.py with "
    "run(). Tools take keyword arguments and return text. Commands take text and scope and return text. Panels take "
    "no arguments and return data with only title, paragraphs (list of text), items (pairs) or table (columns and "
    "rows). An offline plugin can opt in with storage = true and use load_storage() and save_storage(value) for a "
    "64 KB JSON blob per chat: each chat its tools or page are used in has its own, starting empty, and the owner's "
    "DM and panels share one; a storage plugin's commands are owner_dm only. A plugin that needs an API key or token "
    "never has it in its code or arguments: it names up to 4 of the owner's saved secrets in secrets = [\"name\"] and "
    "reads each with secret(\"name\"), which gives the value or None; such a plugin is owner_dm only. Never return, "
    "print or store the value: Dom removes it from results and storage. Trials and tests get a fake value. Include a zero-argument self_test decorator for a function that returns text or None "
    "and raises on failure. Trials use empty disposable state and no network. A network plugin's live check runs only its "
    "self_test, with the network on, where online() from _dom is True: it should then make one real fetch. "
    "For a custom page (uploads false), use a [page] table (after the top-level keys) with entry (a page/ .html file), "
    "title and scopes (owner_dm, friend_dm, group; default owner_dm; a network plugin's page is owner_dm only), "
    "and up to 5 files directly under page/ (.html, .css, .js, .svg; 256 KB in all). Dom inlines the "
    "page's own CSS, JS and SVG files by name and shows it in a sandboxed frame with no network, no storage and no "
    "popups, and no frames, objects, embeds, declarative shadow roots or WebRTC: a page that names one is refused. "
    "Form submission is disabled. Use type=button with a click handler for actions, including Save. "
    "Its only way out is `await dom.call(tool, args)`, which runs one of the plugin's own tools allowed in "
    "the viewer's chat and resolves to the tool's text (parse JSON yourself); `dom.viewer` holds scope, owner and id "
    "once the `dom:ready` event fires. With send = true in [page], `await dom.send(file, options)` (options may give caption and name) posts a PNG, "
    "JPEG, PDF or CSV of up to 2 MB the page made (a Blob, such as a canvas's) into the viewer's chat, with a caption of "
    "up to 200 characters; Dom checks it and may refuse it. With uploads = true the entire page is Dom's trusted template. "
    "No entry, page/ files, markup, script or send. Manual entry only, no OCR. Declare title, scopes, "
    "fields (name, type text/integer/money, limit), submit (save tool), and optionally read (no-argument tool) "
    "and columns (labels for per-record calculated amounts in cents). A records page can set list_total to the name "
    "of one money field to sum across the viewer's list. Use one currency for that field and have read and submit "
    "return the full list in the intended display order. On these pages viewers enter money in decimal units with "
    "a dot and up to two decimal digits. Limits, tool arguments and record values still use whole cents "
    "(numeric fields are digit strings). Other pages continue to take whole cents. "
    "For a build with page.records.list_total use the same explicitly requested field in [page]. "
    "Store rows in insertion order, return them newest first, and let Dom calculate and render the total. "
    "The acceptance examples give input as UI text and values as the expected confirmed and stored strings. "
    "Dom handles review, IDs, retries, rendering and editing. "
    "Only custom pages need an html lang, title and main landmark. No console errors, network or "
    "serious accessibility problems: it is checked with axe-core at 390 px and 1280 px wide. "
    "When the owner asked for a page, Dom's acceptance run then holds it to his request, which the build note gives: "
    "viewers open it in throwaway chats (a group when the request says so), press its buttons by their exact labels "
    "(after typing a made-up value into any empty field), and read the number shown right after the request's value "
    "label. Every number must be exact: each press changes it by what the request says and is kept when the page "
    "opens again; everyone in a chat shares that chat's state and another chat starts fresh; two viewers pressing at "
    "once must both count (the tool changes what is stored, never sets a value the page worked out); and a press "
    "retried after a failed call must count once (send an id with each press, keep it until the call succeeds, and "
    "have the tool ignore an id it has seen)."
)
COMMAND_KEYS = ("name", "description", "scopes")
PANEL_KEYS = ("id", "title")
PAGE_KEYS = {"entry", "title", "scopes", "send", "uploads", "fields", "submit", "read", "columns", "list_total"}
# The rules the loader refuses a plugin for most often, short and checkable, for whoever writes one. PLUGIN_FORMAT says
# the rest; Dom's checks (run_checks in a build) are what enforce both.
PLUGIN_RULES = (
    "Hard rules: the loader refuses a plugin that breaks one, and no card is made. "
    "1. In plugin.toml every top-level key (name, description, version, network, storage, secrets, timeout_seconds, "
    "memory_mb) comes before the first [[tools]], [[commands]], [[panels]] or [page] table. "
    f"2. [[commands]] take only {', '.join(COMMAND_KEYS)}; [[panels]] take only {' and '.join(PANEL_KEYS)} (a panel has "
    f"no scopes); [page] takes only {', '.join(sorted(PAGE_KEYS))}. "
    "3. A plugin with storage = true offers its commands in owner_dm only. One with network = true or secrets offers "
    "its tools, commands and page in owner_dm only. "
    "4. Scopes are owner_dm, friend_dm or group. Command names are lowercase and never a core command such as start, "
    "help or settings. "
    "5. main.py has a zero-argument function decorated with self_test and ends with run(); tests/test_*.py exist and pass."
)
_NAME = re.compile(r"[a-z][a-z0-9_]{1,31}")
_TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]+")
_SURFACE_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")  # Telegram's command rule, also used for panel ids
_SECRET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # a saved secret's key (dom.secrets), as the card names it
MAX_SECRETS = 4
MAX_COMMANDS = 10
MAX_PANELS = 5
# Core slash commands, Telegram conventions and names core code reserves. Plugins may never use these.
RESERVED_COMMANDS = frozenset({
    "start", "help", "settings", "claim", "desktop", "update", "status", "wake", "sleep", "pending", "chats",
    "preset", "proposals", "plugins", "reminders", "skills", "ownwork", "t3", "tasks", "modelchoice", "stickers", "import", "export",
    "cancel", "stop", "studio", "fresh", "assistant", "relay", "setup", "side",
})


# The words a refusal may name and still be only Dom's: the format's own keys, tables, scopes and core commands. A
# name the plugin chose (an unknown key, a command or panel of its own) is never one of them.
VOCABULARY = frozenset({
    "name", "description", "version", "network", "storage", "secrets", "timeout_seconds", "memory_mb", "tools",
    "commands", "panels", "page", "parameters", *COMMAND_KEYS, *PANEL_KEYS, *PAGE_KEYS, *SCOPES,
    *(f"/{command}" for command in RESERVED_COMMANDS),
})
# An apostrophe inside a word ("A plugin's page") opens no quote.
_QUOTED = re.compile(r"""(["`]|(?<![A-Za-z0-9])')(.*?)(?:\1|$)""")
_LISTED = re.compile(r"(?P<head>[^:]*): (?P<items>[a-z_/]+(?:, [a-z_/]+)*)"
                     r"(?P<tail>\. Top-level settings go (?:first|before \[page\])\.)?")
_DETAIL = re.compile(r":\s.*")
_LONG_WORD = re.compile(r"\S{33,}")
REFUSAL_LIMIT = 200


def plain_refusal(error: object) -> str:
    """Why the loader refused a plugin, in Dom's own words only, fit for the owner and the receipt. The loader's
    sentences stay; what the plugin wrote does not: quoted text is cut unless it is a word of the format
    (VOCABULARY), and so is a listed detail ("Unknown panels keys: scopes") unless every item in it is. Anything else
    after a colon (a TOML error's place, a name) is cut, as is any word longer than a plugin name. So no instruction
    or link written into plugin.toml becomes Dom's words."""
    text = " ".join("".join(char if _visible(char) else " " for char in str(error)).split())
    text = _QUOTED.sub(lambda match: match[0] if match[2] in VOCABULARY and len(match[0]) > 1 and match[0][-1] == match[1]
                       else "…", text)
    listed = _LISTED.fullmatch(text)
    if listed is not None and all(item in VOCABULARY for item in listed["items"].split(", ")):
        text = f"{listed['head']}: {listed['items']}{listed['tail'] or '.'}"
    else:
        text = _DETAIL.sub("", text)
    text = _LONG_WORD.sub("…", text).strip()
    return text[:REFUSAL_LIMIT] or "it was refused"


def validate_name(name: object) -> None:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("Plugin name must match [a-z][a-z0-9_]{1,31}.")


def _label(value: object, field: str, maximum: int) -> str:
    if (
        not isinstance(value, str) or not value.strip() or len(value) > maximum
        or not value.isprintable() or not _visible(value)
    ):
        raise ValueError(f"{field} must be printable text of up to {maximum} characters.")
    return value


def _integer(data: dict, field: str, default: int, lower: int, upper: int) -> int:
    value = data.get(field, default)
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{field} must be an integer from {lower} to {upper}.")
    return value


@dataclass(frozen=True)
class ToolManifest:
    name: str
    description: str
    parameters: dict[str, Any]
    scopes: tuple[str, ...]


@dataclass(frozen=True)
class CommandManifest:
    name: str
    description: str
    scopes: tuple[str, ...]


@dataclass(frozen=True)
class PanelManifest:
    id: str
    title: str


@dataclass(frozen=True)
class PageManifest:
    entry: str
    title: str
    scopes: tuple[str, ...]
    send: bool = False  # the page may post an image or file it made into its own chat (stage C, PR 10)
    uploads: bool = False
    fields: tuple[dict, ...] = ()
    submit: str = ""
    read: str = ""
    columns: tuple[str, ...] = ()
    list_total: str = ""


@dataclass(frozen=True)
class Manifest:
    name: str
    description: str
    version: str
    tools: tuple[ToolManifest, ...]
    network: bool
    timeout_seconds: int
    memory_mb: int
    commands: tuple[CommandManifest, ...] = ()
    panels: tuple[PanelManifest, ...] = ()
    storage: bool = False
    page: PageManifest | None = None
    secrets: tuple[str, ...] = ()  # names of the owner's saved secrets it may read (stage 5 safety spec §4.4)

    @classmethod
    def parse(cls, text: str) -> Manifest:
        if not _visible(text.replace("\r\n", "\n")):
            raise ValueError("Manifest contains invisible or control characters.")
        data = tomllib.loads(text)
        name = data.get("name")
        validate_name(name)
        description = _label(data.get("description"), "Description", 200)
        version = _label(data.get("version"), "Version", MAX_BYTES)
        tools = data.get("tools", [])
        if not isinstance(tools, list):
            raise ValueError("tools must be a list of [[tools]] tables.")
        parsed = []
        for tool in tools:
            if not isinstance(tool, dict):
                raise ValueError("Each tool must be a TOML table.")
            tool_name = tool.get("name")
            if (
                not isinstance(tool_name, str) or not _TOOL_NAME.fullmatch(tool_name)
                or len(f"plugin_{name}_{tool_name}") > 64
                or any(previous.name == tool_name for previous in parsed)
            ):
                raise ValueError("Invalid, duplicate or too long plugin tool name.")
            params = tool.get("parameters")
            if not isinstance(params, dict) or params.get("type") != "object":
                raise ValueError("Tool parameters must be a JSON schema of type object.")
            try:
                encoded = json.dumps(params, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            except (TypeError, ValueError, RecursionError):
                raise ValueError("Tool parameters must be a JSON schema object.") from None
            if len(encoded.encode("utf-8")) > MAX_PARAMETERS or not _visible(encoded):
                raise ValueError("Tool parameters must be visible JSON of at most 4 KB.")
            scopes = tool.get("scopes", ["owner_dm"])
            if not isinstance(scopes, list) or any(scope not in SCOPES for scope in scopes):
                raise ValueError("Tool scopes must be a list of supported chat scopes.")
            parsed.append(ToolManifest(tool_name, _label(tool.get("description"), "Tool description", 200),
                                       params, tuple(dict.fromkeys(scopes))))
        network = data.get("network", False)
        if type(network) is not bool:
            raise ValueError("network must be a boolean.")
        storage = data.get("storage", False)
        if type(storage) is not bool:
            raise ValueError("storage must be a boolean.")
        if storage and network:
            raise ValueError("Plugin storage requires an offline sandbox.")
        if any(set(tool) & {"network", "storage", "secrets", "timeout_seconds", "memory_mb"} for tool in tools):
            raise ValueError("Set network, storage, secrets, timeout_seconds and memory_mb before the tools tables.")
        secrets = _secrets(data.get("secrets", []))
        commands, panels = _commands(data.get("commands", [])), _panels(data.get("panels", []))
        page = _page(data["page"]) if "page" in data else None
        if page:
            for target in (page.submit, page.read):
                if target and not any(t.name == target and set(page.scopes) <= set(t.scopes) for t in parsed):
                    raise ValueError("The page submit and read tools must be offered in every page scope.")
        if not (parsed or commands or panels or page):
            raise ValueError("Manifest must declare at least one tool, command, panel or page.")
        # Only the owner may trigger calls that can reach the internet. An offline storage plugin may offer its tools and
        # page in other chats, because each chat gets a storage partition of its own (spec §7, decision 6); its
        # commands stay the owner's.
        if network and page is not None and page.scopes != ("owner_dm",):
            raise ValueError('A plugin with network access can only offer its page in the "owner_dm" scope.')
        if network and any(item.scopes != ("owner_dm",) for item in (*parsed, *commands)):
            raise ValueError('A plugin with network access can only offer tools and commands in the "owner_dm" scope.')
        if storage and any(item.scopes != ("owner_dm",) for item in commands):
            raise ValueError('A plugin with storage can only offer commands in the "owner_dm" scope.')
        # Only the owner's own calls may use the owner's secrets, as with network and storage commands.
        if secrets and (
            any(item.scopes != ("owner_dm",) for item in (*parsed, *commands))
            or (page is not None and page.scopes != ("owner_dm",))
        ):
            raise ValueError('A plugin that uses a saved secret can only offer tools, commands and its page in the '
                             '"owner_dm" scope.')
        return cls(name, description, version, tuple(parsed), network,
                   _integer(data, "timeout_seconds", 10, 1, 30), _integer(data, "memory_mb", 64, 16, 256),
                   commands, panels, storage, page, secrets)


def _secrets(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError("secrets must be a list of saved secret names.")
    if len(value) > MAX_SECRETS:
        raise ValueError(f"A plugin can use at most {MAX_SECRETS} saved secrets.")
    for name in value:
        if not isinstance(name, str) or not _SECRET_NAME.fullmatch(name):
            raise ValueError("Each saved secret name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}.")
    if len(set(value)) != len(value):
        raise ValueError("A saved secret is named twice in secrets.")
    return tuple(value)


def _page(value: object) -> PageManifest:
    if not isinstance(value, dict):
        raise ValueError("page must be a [page] table.")
    if extra := set(value) - PAGE_KEYS:
        raise ValueError(f"Unknown page keys: {', '.join(sorted(extra))}. Top-level settings go before [page].")
    entry = value.get("entry")
    if value.get("uploads") is True:
        if value.get("send"):
            raise ValueError("The upload template cannot send files.")
        if "entry" in value:
            raise ValueError("The upload template takes no entry or page files.")
        entry = ""
    elif not isinstance(entry, str) or not _PAGE_FILE.fullmatch(entry) or not entry.endswith(".html"):
        raise ValueError("page entry must be an .html file directly under page/.")
    scopes = value.get("scopes", ["owner_dm"])
    if not isinstance(scopes, list) or not scopes or any(scope not in SCOPES for scope in scopes):
        raise ValueError("Page scopes must be a non-empty list of supported chat scopes.")
    flags = {}
    for flag in ("send", "uploads"):
        flags[flag] = value.get(flag, False)
        if type(flags[flag]) is not bool:
            raise ValueError(f"page {flag} must be a boolean.")
    fields = value.get("fields", [])
    if not isinstance(fields, list) or len(fields) > 12:
        raise ValueError("page fields must be a list of up to 12 field tables.")
    names = set()
    for item in fields:
        if not isinstance(item, dict) or set(item) != {"name", "type", "limit"}:
            raise ValueError("Each page field needs name, type and limit.")
        name = _surface_name(item["name"], "Field name")
        if name in names or name in {"file", "filename", "metadata", "exif", "mime", "blob", "data_url", "base64"}:
            raise ValueError("Use distinct structured field names, never files or metadata.")
        names.add(name)
        kind, limit = item["type"], item["limit"]
        if (kind not in ("text", "integer", "money") or type(limit) is not int
                or not 1 <= limit <= (200 if kind == "text" else 999_999_999)):
            raise ValueError("Each page field takes text (1 to 200 characters) or integer or money (positive maximum).")
    submit, read = value.get("submit", ""), value.get("read", "")
    if (not isinstance(submit, str) or not isinstance(read, str) or bool(fields) != bool(submit)
            or (read and not fields) or (fields and not flags["uploads"]) or (submit and submit == read)):
        raise ValueError("Page fields require uploads and a submit tool distinct from the optional read tool.")
    columns = value.get("columns", [])
    if not isinstance(columns, list) or len(columns) > 12 or (columns and not (read and fields)):
        raise ValueError("Template columns need fields, a read tool and up to 12 labels.")
    labels = tuple(_label(label, "Column", 32) for label in columns)
    if len(set(labels)) != len(labels):
        raise ValueError("Use distinct column labels.")
    list_total = value.get("list_total", "")
    if "list_total" in value and (not read or not any(
        item["type"] == "money" and item["name"] == list_total for item in fields
    )):
        raise ValueError("Page list_total needs a read tool and the name of one money field.")
    return PageManifest(entry, _label(value.get("title"), "Page title", 80), tuple(dict.fromkeys(scopes)),
                        **flags, fields=tuple(fields), submit=submit, read=read, columns=labels, list_total=list_total)


def _surface_name(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SURFACE_NAME.fullmatch(value) or keyword.iskeyword(value):
        raise ValueError(f"{field} must match [a-z][a-z0-9_]{{0,31}} and not be a Python keyword.")
    return value


def _tables(value: object, field: str, keys: set[str], maximum: int) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(table, dict) for table in value):
        raise ValueError(f"{field} must be a list of [[{field}]] tables.")
    if len(value) > maximum:
        raise ValueError(f"A plugin can declare at most {maximum} {field}.")
    for table in value:
        if extra := set(table) - keys:
            # Keys written after a [[...]] header belong to that table, so this also catches misplaced settings.
            raise ValueError(f"Unknown {field} keys: {', '.join(sorted(extra))}. Top-level settings go first.")
    return value


def _commands(value: object) -> tuple[CommandManifest, ...]:
    parsed: list[CommandManifest] = []
    for table in _tables(value, "commands", set(COMMAND_KEYS), MAX_COMMANDS):
        name = _surface_name(table.get("name"), "Command name")
        if name in RESERVED_COMMANDS:
            raise ValueError(f'"/{name}" is a core command.')
        if any(previous.name == name for previous in parsed):
            raise ValueError(f'duplicate command "/{name}".')
        scopes = table.get("scopes", ["owner_dm"])
        if not isinstance(scopes, list) or not scopes or any(scope not in SCOPES for scope in scopes):
            raise ValueError("Command scopes must be a non-empty list of supported chat scopes.")
        description = _label(table.get("description"), "Command description", 100)
        parsed.append(CommandManifest(name, description, tuple(dict.fromkeys(scopes))))
    return tuple(parsed)


def _panels(value: object) -> tuple[PanelManifest, ...]:
    parsed: list[PanelManifest] = []
    for table in _tables(value, "panels", set(PANEL_KEYS), MAX_PANELS):
        panel_id = _surface_name(table.get("id"), "Panel id")
        if any(previous.id == panel_id for previous in parsed):
            raise ValueError(f'duplicate panel "{panel_id}".')
        parsed.append(PanelManifest(panel_id, _label(table.get("title"), "Panel title", 80)))
    return tuple(parsed)


@dataclass(frozen=True)
class Plugin:
    manifest: Manifest
    files: dict[str, bytes]
    hash: str

    def tool_name(self, tool: ToolManifest) -> str:
        return f"plugin_{self.manifest.name}_{tool.name}"


def _text_file(contents: bytes, kind: str) -> str:
    """A .py or page file's text: UTF-8 without invisible or control characters."""
    try:
        if kind == "Python source":
            encoding, _ = tokenize.detect_encoding(io.BytesIO(contents).readline)
            if encoding != "utf-8":
                raise UnicodeError
        text = contents.decode("utf-8")
    except (UnicodeError, SyntaxError):
        raise ValueError(f"{kind} must be UTF-8.") from None
    if not _visible(text.replace("\r\n", "\n")):
        raise ValueError(f"{kind} must be UTF-8 without invisible or control characters.")
    return text


def validate_plugin(name: str, files: dict[str, bytes]) -> Plugin:
    validate_name(name)
    if not {"plugin.toml", "main.py"} <= files.keys():
        raise ValueError("Plugins require plugin.toml and main.py.")
    page_files = {path: data for path, data in files.items() if path.startswith(PAGE_DIR)}
    code = len(files) - len(page_files), sum(len(data) for path, data in files.items() if path not in page_files)
    if code[0] > CODE_FILES or code[1] > CODE_BYTES:
        raise ValueError("Plugins are limited to 10 files and 64 KB in total, besides a page.")
    if len(page_files) > PAGE_FILES or sum(map(len, page_files.values())) > PAGE_BYTES:
        raise ValueError("A plugin's page is limited to 5 files and 256 KB in total.")
    digest = sha256()
    for relative, contents in sorted(files.items()):
        parts = relative.split("/")
        if (
            not _visible(relative) or not relative.isprintable() or "\\" in relative
            or any(part in ("", ".", "..", "_dom") for part in parts)
            or (relative != "plugin.toml" and not relative.endswith(".py") and not _PAGE_FILE.fullmatch(relative))
            or (relative.startswith(PAGE_DIR) and not _PAGE_FILE.fullmatch(relative))
        ):
            raise ValueError("Plugins may contain only plugin.toml, Python source files and page/ files "
                             "(.html, .css, .js, .svg).")
        if relative.endswith(".py"):
            _text_file(contents, "Python source")
        elif relative in page_files:
            _text_file(contents, "Page files")
        path_bytes = relative.encode("utf-8")
        digest.update(len(path_bytes).to_bytes(4, "big") + path_bytes)
        digest.update(len(contents).to_bytes(4, "big") + contents)
    manifest = Manifest.parse(files["plugin.toml"].decode("utf-8"))
    if manifest.name != name:
        raise ValueError("Manifest name must match its plugin folder.")
    if manifest.page is None and page_files:
        raise ValueError("page/ files need a [page] table in plugin.toml.")
    if manifest.page and manifest.page.uploads:
        if page_files:
            raise ValueError("The upload template accepts no plugin page/ files.")
    elif manifest.page is not None and manifest.page.entry not in page_files:
        raise ValueError("The page entry is not among the page/ files.")
    return Plugin(manifest, files, digest.hexdigest())


def read_files(directory: int) -> dict[str, bytes]:
    """A plugin folder's files, read from an open folder descriptor: only regular, non-linked files, with bounded reads
    before anything is hashed or parsed. ValueError says what is wrong."""
    files: dict[str, bytes] = {}
    remaining = MAX_BYTES
    entries = 0

    def walk(directory: int, prefix: str = "") -> None:
        nonlocal remaining, entries
        with os.scandir(directory) as listing:
            for entry in listing:
                # Every useful directory is an ancestor of a permitted file. Bound traversal too.
                entries += 1
                if entries > MAX_BYTES:
                    raise ValueError("Plugin folder contains too many entries.")
                relative = prefix + entry.name
                if entry.is_dir(follow_symlinks=False):
                    child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    try:
                        walk(child, relative + "/")
                    finally:
                        os.close(child)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise ValueError("Plugins require regular files without links.")
                fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as file:
                    info = os.fstat(file.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("Plugins require regular files without links.")
                    if len(files) >= MAX_FILES or info.st_size > remaining:
                        raise ValueError("Plugins are limited to 15 files and 320 KB in total, with a page.")
                    files[relative] = file.read(remaining + 1)
                remaining -= len(files[relative])
                if remaining < 0:
                    raise ValueError("Plugins are limited to 320 KB in total, with a page.")

    walk(directory)
    return files


def read_plugin(folder: Path, name: str | None = None) -> Plugin:
    """Open only regular, non-linked files and bound reads before hashing or parsing. The plugin is named after its
    folder unless `name` is given (a plugin project keeps it in plugin/)."""
    name = folder.name if name is None else name
    validate_name(name)
    if folder.is_symlink():
        raise ValueError("Plugin folders cannot be links.")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        files = read_files(fd)
    finally:
        os.close(fd)
    return validate_plugin(name, files)
