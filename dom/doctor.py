"""Read-only checks for a Dom instance. Remote probes only run on request."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Collection
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args, get_origin
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import BaseModel

from dom.backup import ARCHIVE_NAME
from dom.config import Config, DesktopConfig, ProviderEndpoint, WebConfig, validate_config
from dom import box, guard, notes, previews, service, video_links, workspace
from dom.previews import image as page_image
from dom.desktop.sandbox import desktop_profile_path, valid_remote_url
from dom.embedding import EmbeddingProvider
from dom.home import LIMITS, MAX_SOUL, ROOM_GROWTH, Home, has_room
from dom.jev import JevClient, JevUnavailable
from dom.adapters import adapter_for
from dom.llm import MissingProviderKey
from dom.memory import known, migrate
from dom.plugins.container_runner import ContainerRunner, choose as choose_runner
from dom.plugins.runner import NO_PLUGIN_NETWORK, PluginRunner
from dom.search import PROVIDER_INFO, SearchClient, search_provider_available, search_provider_kind
from dom.selfwork import GUARD_KEY
from dom.secret_patterns import API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN
from dom.store.store import ERA_SUSPECT, TARGET_VERSION
from dom.usage import UsageRecorder, provider_address
from dom import web as dashboard
from dom.web.auth import Auth

Status = Literal["ok", "warn", "fail"]
BOT_TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class Check:
    status: Status
    name: str
    id: str
    module: str
    detail: str


def _plugin_runner(runner: PluginRunner) -> list[Check]:
    """Which runner plugins use here (container_runner.choose), whether its isolation self-test passes, and where network
    plugins run: the container runner's plugin network, which must reach the internet and not the LAN, or nowhere."""
    if reason := runner.unavailable():
        return [Check("warn", "plugin runner", "bwrap", "plugins", f"{reason} Install bubblewrap on Linux, or Docker, to enable plugins."),
                Check("warn", "plugin sandbox", "plugin.sandbox", "plugins", "Install a plugin runner before the isolation self-test.")]
    if isinstance(runner, ContainerRunner):
        found = Check("ok", "plugin runner", "bwrap", "plugins", "Containers: no Bubblewrap here, so each plugin call runs in a fresh, "
                      "locked-down Docker container from a pinned image.")
    elif runner.online is not None:
        found = Check("ok", "plugin runner", "bwrap", "plugins", "Bubblewrap for offline plugins; network plugins in containers, "
                      "each call a fresh, locked-down Docker container on the plugin network.")
    else:
        found = Check("ok", "plugin runner", "bwrap", "plugins", "Bubblewrap.")
    if not runner.self_test():
        return [found, Check("warn", "plugin sandbox", "plugin.sandbox", "plugins", f"Isolation self-test failed ({runner.kind}): {runner.last_failure}")]
    checks = [found, Check("ok", "plugin sandbox", "plugin.sandbox", "plugins", f"Isolation self-test passed ({runner.kind}).")]
    online = runner.online
    if online is None:
        reason = NO_PLUGIN_NETWORK
    elif online is not runner and not online.self_test():
        reason = online.last_failure
    else:
        reason = online.network_ready()
    if reason:
        checks.append(Check("warn", "network plugins", "plugin.sandbox", "plugins", f"Off: {reason}. Offline plugins still work."))
    else:
        checks.append(Check("ok", "network plugins", "plugin.sandbox", "plugins", "Last check from the plugin network: the public test address connects and a public name resolves; the lan_probes services, "
                            "this host, the bridge's gateway, sampled private addresses and the cloud metadata address do not "
                            "answer."))
    return checks


def _soul(home: Home) -> Check:
    try:
        length = len(home.read_memory_file("SOUL.md"))
    except (ValueError, OSError):
        return Check("fail", "SOUL.md", "soul", "persona", "Make SOUL.md a readable regular UTF-8 file.")
    if not 0 < length <= MAX_SOUL:
        return Check("fail", "SOUL.md", "soul", "persona", f"Provide a nonempty SOUL.md of at most {MAX_SOUL} characters.")
    return Check("ok", "SOUL.md", "soul", "persona", f"{length}/{MAX_SOUL} characters.")


def _memory(home: Home) -> Check:
    too_long = unreadable = 0
    for pattern, limit in LIMITS.items():
        for path in home.root.glob(pattern):
            try:
                rel = path.relative_to(home.root).as_posix()
                effective_limit = limit * ROOM_GROWTH if has_room(rel) else limit
                if not path.is_file() or notes.visible_len(home.read_memory_file(rel)) > effective_limit:
                    too_long += 1
            except (ValueError, OSError):
                unreadable += 1
    if unreadable:
        return Check(
            "fail", "memory", "memory", "home",
            f"{unreadable} unreadable notes and {too_long} non-file or oversized entries. "
            "Check memory/ and private/ for file types, UTF-8 and character limits.",
        )
    if too_long:  # imported notes often start over their limit; Dom's notes pass trims them
        return Check(
            "warn", "memory", "memory", "home",
            f"{too_long} non-file or oversized entries. Review them in the dashboard; "
            "some notes may need editing to fit their limits.",
        )
    return Check("ok", "memory", "memory", "home", "Notes are within their character limits.")


def _private_texts(config: Config, home: Path) -> list[str]:
    """What the leak check would ask about: with layered memory, for each approved chat but the owner's, with nobody in
    its window (the most it can be); else the private notes."""
    path = home / "state.db"
    if config.memory.layered and config.owner_id is not None and path.is_file():
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            if migrate.migrated(db):
                chats = [row["chat_id"] for row in db.execute(
                    "SELECT chat_id FROM chats WHERE authorization_status = 'approved' AND chat_id != ?",
                    (str(config.owner_id),),
                )]
                return ["\n".join(" ".join(fact.split()) for fact in known.private(db, config.owner_id, chat))
                        for chat in chats or [None]]
    files, complete = guard._read_private(Home(home, allow_private=True))
    if not complete:
        raise guard.PrivateUnreadable("the private notes couldn't all be read")
    return ["\n".join(text for _, text in files)]


def _leak_check(config: Config, home: Path) -> Check | None:
    """How near what is private is to what one leak check can ask about (guard.MAX_PRIVATE_PARTS), past which every
    checked reply is held, as it is when some of it can't be read or a line is too long to ask about. A percentage only,
    never what is private. Nothing to say when the check is off, nothing is private, or the database can't be read (its
    own check says that)."""
    if not config.leak_check:
        return None
    try:
        parts = max(len(guard.private_parts(text)) for text in _private_texts(config, home))
    except guard.PrivateUnreadable:
        return Check("warn", "leak check", "leak-check", "home",
                     "The leak check can't read all that is private, so every checked reply is held. Look for a private "
                     f"note that can't be read, or a line over {guard.MAX_PRIVATE_PART_CHARS} characters.")
    except (OSError, sqlite3.Error):
        return None
    if not parts:
        return None
    full = f"What is private from one chat is at {parts * 100 // guard.MAX_PRIVATE_PARTS}% of what the leak check can read."
    if parts < guard.MAX_PRIVATE_PARTS * guard.WARN_SHARE:
        return Check("ok", "leak check", "leak-check", "home", full)
    return Check("warn", "leak check", "leak-check", "home",
                 f"{full} Past 100% every checked reply is held: forget or tidy private facts.")


def _database(home: Path) -> Check:
    path = home / "state.db"
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            return Check("fail", "state.db", "database", "home", "Use a regular SQLite database in the instance home.")
        if not path.exists():
            return Check("warn", "state.db", "database", "home", "Missing. Start Dom to initialize it on first run.")
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
    except (OSError, sqlite3.Error):
        return Check("fail", "state.db", "database", "home", "Could not read the SQLite database. Check permissions or restore a backup.")
    if version < TARGET_VERSION:
        return Check(
            "fail", "state.db", "database", "home",
            f"Schema version {version}, expected {TARGET_VERSION}. Back up the home and start this release to apply migrations.",
        )
    if version > TARGET_VERSION:  # a rollback onto a migrated database, the documented path: this release skips what it doesn't know
        return Check(
            "warn", "state.db", "database", "home",
            f"Schema version {version} is newer than this release's {TARGET_VERSION}, as after rolling back an update. "
            "This release runs on it. Update again once the newer release is fixed; if Dom misbehaves, restore the "
            "pre-update archive (docs/guides/update-and-roll-back.md).",
        )
    return Check("ok", "state.db", "database", "home", f"Schema version {version}.")


def _scheduled_jobs(config: Config, home: Path) -> list[Check]:
    """Diagnose scheduled jobs from configuration and SQLite without contacting a provider."""
    path = home / "state.db"
    if not path.is_file() or path.is_symlink():
        return []
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            paused, needs_search = db.execute(
                "SELECT COUNT(*) FILTER (WHERE paused_reason = 'setup'), "
                "COUNT(*) FILTER (WHERE json_array_length(queries_json) > 0) FROM jobs",
            ).fetchone()
            # The latest real run (previews aside) of each job that still runs or paused itself after failures.
            latest = db.execute(
                "SELECT j.title, r.state, r.detail FROM job_runs r JOIN jobs j ON j.id = r.job_id "
                "WHERE (j.status = 'active' OR j.paused_reason = 'failures') "
                "AND r.id IN (SELECT MAX(id) FROM job_runs WHERE slot NOT LIKE 'preview:%' GROUP BY job_id) "
                "ORDER BY r.id DESC",
            ).fetchall()
    except sqlite3.Error:
        return []  # the regular database check reports unreadable or old databases

    findings = []
    if paused:
        findings.append(Check("warn", "scheduled jobs", "jobs.paused", "jobs", f"{paused} jobs are paused for setup. Check search and Jev."))
    if needs_search and not search_ready(config):
        findings.append(Check("warn", "scheduled jobs", "jobs.search", "jobs", f"{needs_search} jobs need a configured web search route."))
    if failing := [(title, state, detail) for title, state, detail in latest if state in ("held", "failed", "missed")]:
        from dom.scheduled import shown_detail  # lazily: doctor runs without the bot's modules loaded

        def said(title: str, state: str, detail: str) -> str:
            return f"{title} was {state}" + (f" ({shown_detail(detail)})" if detail else "")

        runs = "; ".join(said(*row) for row in failing)  # each one, never one named for "2 of 2"
        lead = "The latest run didn't go out" if len(failing) == 1 else f"The latest run of {len(failing)} jobs didn't go out"
        findings.append(Check("warn", "scheduled jobs", "jobs.runs", "jobs", f"{lead}: {runs}. See Today → Jobs."))
    return findings


def search_ready(config: Config, *, lists_only: bool = False) -> bool:
    """A configured provider has its key, and can return titled results when they are required."""
    try:
        return any(
            search_provider_available(endpoint, config.secret(endpoint.api_key_env) if endpoint.api_key_env else None)
            for endpoint in config.providers("search")
            if not lists_only or PROVIDER_INFO[search_provider_kind(endpoint)].returns_list
        )
    except (OSError, ValueError):
        return False


def _jobs_setup(config: Config) -> list[Check]:
    """Jobs switched on without what they need, or with a budget that blocks every run. Nothing while they are off."""
    jobs = config.jobs
    if not jobs.enabled:
        return []
    lacking = []
    if "triage" not in config.models or not _route_key_set(config, "triage"):
        lacking.append("Jev")
    if not search_ready(config):
        lacking.append("a web search route")
    checks = [
        Check("warn", "jobs prerequisites", "jobs.prereq", "jobs", f"Scheduled jobs are on but need {' and '.join(lacking)}. Their runs pause until then.")
        if lacking else Check("ok", "jobs prerequisites", "jobs.prereq", "jobs", "Jev and a web search route are set up."),
    ]
    blocked = [name for name, value in (("daily", jobs.day_usd), ("per-run", jobs.run_usd)) if value == 0]
    checks.append(
        Check("warn", "jobs budget", "jobs.budget", "jobs", f"The {' and '.join(blocked)} job budget is 0, so every run is blocked.")
        if blocked else Check("ok", "jobs budget", "jobs.budget", "jobs", "Job budgets allow runs."),
    )
    return checks


def _route_key_set(config: Config, role: str) -> bool:
    route = config.models.get(role)
    return route is not None and (not route.api_key_env or bool(config.secret(route.api_key_env)))


def _backups(home: Path) -> Check:
    cutoff = time.time() - 36 * 3600
    try:
        recent = any(
            archive.stat().st_mtime > cutoff
            for archive in (home.parent / "backups").iterdir()
            if ARCHIVE_NAME.fullmatch(archive.name) and not archive.is_symlink() and archive.is_file()
        )
    except OSError:
        recent = False
    if recent:
        return Check("ok", "backups", "backups", "backups", "An archive is newer than 36 hours.")
    return Check("warn", "backups", "backups", "backups", "No recent archive in the sibling backups folder. Run dom backup and check the timer.")


def _disk(home: Path) -> Check:
    try:
        free = shutil.disk_usage(home).free
    except OSError:
        return Check("fail", "disk", "disk", "backups", "Cannot measure free space. Check that the home exists and is accessible.")
    if free < 500_000_000:
        return Check("fail", "disk", "disk", "backups", "Less than 500 MB free. Free space on the instance filesystem.")
    if free < 2_000_000_000:
        return Check("warn", "disk", "disk", "backups", "Less than 2 GB free. Free space before taking more backups.")
    return Check("ok", "disk", "disk", "backups", f"{free / 1_000_000_000:.2f} GB free.")


def _workspace(home: Path) -> Check:
    """The shared workspace's size against its cap, and whether the desktop could be given the folder."""
    folder = workspace.workspace_dir(home)
    if not folder.is_dir():
        return Check("ok", "workspace", "workspace", "desktop", "Not created yet; it appears when the desktop or a document first needs it.")
    used = workspace.Tree(folder).used_bytes()
    cap = workspace.MAX_TOTAL_BYTES
    size = f"{used // 1_000_000} MB of {cap // 1_000_000} MB"
    if used > cap:
        return Check("fail", "workspace", "workspace", "desktop", f"{size}: over its cap, so the desktop refuses new work. Delete files in Work > Files.")
    if problem := workspace.mount_problem(home):
        return Check("warn", "workspace", "workspace", "desktop", f"{size}. {problem} The desktop runs without the workspace; chown the folder to the desktop's uid, or run Dom as that user (docs/guides/desktop.md).")
    return Check("warn" if used > cap * 0.8 else "ok", "workspace", "workspace", "desktop", f"{size}.")


def _page_previews(config: Config, home: Path) -> Check:
    """Whether documents on the Files page can show their pages."""
    def said(state: str, detail: str) -> Check:
        return Check(state, "page pictures", "page-previews", "home", detail)

    if not config.web.enabled:
        return said("ok", "Off with the dashboard.")
    if not shutil.which("docker"):
        return said("ok", "No Docker here, so the Files page shows documents as text or not at all.")
    try:
        found = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", page_image.tag()],
                               capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return said("warn", "Docker does not answer, so documents can't show their pages.")
    if found:
        return said("ok", "Ready.")
    if page_image.failures(home / previews.FOLDER)[0]:
        return said("warn", f"Setting them up failed. Run dom build-page-images {home} to see why.")
    return said("ok", "Not set up yet. Dom does it in the background, or run dom build-page-images now.")


def _desktop(config: Config) -> Check:
    settings = config.desktop
    hosts = config.desktop_hosts
    if not hosts:
        return Check("ok", "desktop", "desktop", "desktop", "Disabled.")
    problems = []
    for host in (host for host in hosts if host.mode == "remote"):
        where = "[desktop] " if not settings.hosts else f"desktop host {host.name}'s "
        if not valid_remote_url(host.url):
            problems.append(f"Set {where}url to the remote HTTP(S) URL.")
        elif not host.remote_isolation_confirmed:
            problems.append(f"Verify LAN isolation, then set {where}remote_isolation_confirmed = true.")
    if any(host.mode == "local" for host in hosts):
        if not shutil.which("docker"):
            problems.append("Install Docker or turn off local desktop mode.")
        if not settings.lan_probes:
            problems.append("Set [desktop] lan_probes to LAN ipv4:port or <name>.local:port targets.")
        try:
            ipaddress.IPv4Network(settings.subnet)
        except ValueError:
            problems.append("Set [desktop] subnet to a valid IPv4 network in CIDR notation.")
        try:
            desktop_profile_path(config)
        except (OSError, RuntimeError):
            problems.append("Set [desktop] profile_dir to a directory outside and separate from DOM_HOME.")
        if not all(value.strip() for value in (settings.network, settings.image, settings.probe_image)):
            problems.append("Set [desktop] network, image and probe_image to nonempty names.")
    if problems:
        return Check("fail", "desktop", "desktop", "desktop", " ".join(problems))
    kinds = {host.mode for host in hosts}
    if kinds == {"remote"}:
        return Check("ok", "desktop", "desktop", "desktop", "Remote URL and isolation confirmation are set.")
    return Check("ok", "desktop", "desktop", "desktop", "Local settings and Docker executable are present." if kinds == {"local"} else "Local and remote hosts are set up.")


# Config fields that are not TOML keys, and TOML keys that Config reads into another field.
NOT_CONFIG_KEYS = {Config: {"home", "desktop_mode"}}
SHORTHAND_KEYS = {DesktopConfig: {"mode"}}


def _self_work(config: Config, home: Path) -> Check:
    """Whether self-directed work (W13) can run: a local desktop host, and the network guard Dom last verified
    from inside the sandbox. Dom checks the guard before every task; this reports the last result."""
    if not config.self_work.enabled:
        return Check("ok", "self-directed work", "self-work", "desktop", "Off.")
    if not any(host.mode == "local" for host in config.desktop_hosts):
        return Check("ok", "self-directed work", "self-work", "desktop", "Inactive: it runs only on a local desktop host.")
    hint = "To fix it, run sudo dom desktop-setup <home> --yes on the machine Dom runs on."
    try:
        with closing(sqlite3.connect(f"{(home / 'state.db').as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            row = db.execute("SELECT value FROM kv WHERE key = ?", (GUARD_KEY,)).fetchone()
        guard = json.loads(row[0]) if row else None
        ok, at = guard["ok"], guard["at"]
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        guard = None
    if guard is None:
        return Check("ok", "self-directed work", "self-work", "desktop", "No task has run yet; Dom verifies the network guard before each one.")
    at = local_stamp(at, config)
    if ok is not True:
        # Plain words for Setup and /setup; the probe's own reason (`detail`) is on the Own work page, behind its glyph.
        # The time is the last task's: the guard runs inside a started sandbox, so a restart doesn't check it (R4-9).
        return Check(
            "warn", "self-directed work", "self-work", "desktop",
            f"Dom's last own task was held back ({at}): he couldn't confirm his sandbox is cut off from your home "
            f"network. {AGAIN} {hint}",
        )
    return Check(
        "ok", "self-directed work", "self-work", "desktop",
        f"Dom's sandbox was cut off from your home network at his last own task ({at}). {AGAIN}",
    )


AGAIN = "He checks again before each task."


def local_stamp(stamp: object, config: Config) -> str:
    """A stored UTC ISO time as the owner reads it: "Wed 9 Dec 02:02" in the configured timezone."""
    try:
        local = datetime.fromisoformat(str(stamp)).astimezone(ZoneInfo(config.timezone))
    except (ValueError, ZoneInfoNotFoundError):
        return str(stamp)
    return f"{local:%a} {local.day} {local:%b %H:%M}"


def _selftest(home: Path, config: Config) -> Check | None:
    """The last nightly self-test (dom.selftest): fine, or what it found broken. Nothing until one has run. It is a
    warning, never a failure: a broken feature is not a broken setup, and `dom doctor` has its own exit code."""
    from dom import selftest  # lazily: the self-test runs these checks

    if not config.selftest.enabled or (last := selftest.load(home).last) is None:
        return None
    line = selftest.headline(last, config)
    if selftest.stale(last):
        return Check("warn", "self-test", "selftest", "selftest", f"{line} {selftest.STALE_NOTE}")
    if failed := last.failed():
        return Check("warn", "self-test", "selftest", "selftest", f"{line} {selftest.names(failed)}. Run dom selftest for the details.")
    return Check("ok", "self-test", "selftest", "selftest", line)


def _video_links(config: Config) -> Check:
    """Whether watch_video can do more than read titles and captions here."""
    settings = config.video_links
    if not settings.enabled:
        return Check("ok", "video links", "video-links", "home", "Off.")
    detail = video_links.describe_tools(settings.download).removeprefix("on: ")
    if "not installed" in detail:
        return Check("warn", "video links", "video-links", "home", f"{detail[0].upper()}{detail[1:]}. See docs/guides/video-links.md.")
    return Check("ok", "video links", "video-links", "home", f"{detail[0].upper()}{detail[1:]}.")


def _oom_policy() -> Check | None:
    """The installed Linux service's OOMPolicy: an update leaves an existing unit as it was, and without `continue`
    systemd stops Dom when a download is killed for memory."""
    if sys.platform != "linux" or not (service.user_unit_folder() / "dom.service").is_file():
        return None
    if not shutil.which("systemctl"):
        return None
    command = ["systemctl", "--user", "show", "dom.service", "-p", "OOMPolicy"]
    try:
        shown = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None  # no user manager to ask, so the value is unknown
    if shown == "OOMPolicy=continue":
        return Check("ok", "service OOMPolicy", "service.oom-policy", "home", "continue.")
    return Check(
        "warn", "service OOMPolicy", "service.oom-policy", "home",
        "Not continue, so a download killed for memory stops Dom: add OOMPolicy=continue under [Service] "
        "(systemctl --user edit dom.service), then run systemctl --user daemon-reload && "
        "systemctl --user restart dom.service.",
    )


def _bot_change(home: Path) -> Check | None:
    """Chats that look as if the Telegram bot changed under them, with too little new history to be sure yet."""
    try:
        with closing(sqlite3.connect(f"{(home / 'state.db').as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            keys = [key for (key,) in db.execute("SELECT key FROM kv WHERE key GLOB ? ORDER BY key", (ERA_SUSPECT + "*",))]
    except (OSError, sqlite3.Error):
        return None
    if not keys:
        return None
    chats = ", ".join(key[len(ERA_SUSPECT):] for key in keys)
    return Check(
        "warn", "bot change", "telegram.bot-change", "telegram",
        f"Chat {chats} may have switched Telegram bots, but has too few new messages to be sure. Dom checks again at "
        "every start and sets the old messages aside once the new ones prove it.",
    )


def _unknown_config_keys(raw: dict) -> list[str]:
    """Keys in config.toml that the Config model does not define, in every table it nests, so a section added
    to the model is covered without touching this."""
    unknown: list[str] = []

    def submodel(annotation: object) -> type[BaseModel] | None:
        return annotation if isinstance(annotation, type) and issubclass(annotation, BaseModel) else None

    def walk(prefix: str, table: object, model: type[BaseModel]) -> None:
        if not isinstance(table, dict):
            return
        # config.toml spells a field by its alias when it has one ([providers] is Config.provider_setups).
        names = {field.alias or name for name, field in model.model_fields.items()}
        known = names - NOT_CONFIG_KEYS.get(model, set()) | SHORTHAND_KEYS.get(model, set())
        unknown.extend(prefix + key for key in table.keys() - known)
        for name, field in model.model_fields.items():
            name = field.alias or name
            value, annotation = table.get(name), field.annotation
            args = get_args(annotation)
            if nested := submodel(annotation):
                walk(f"{prefix}{name}.", value, nested)
            elif get_origin(annotation) in (list, tuple) and (nested := submodel(args[0])) and isinstance(value, list):
                for index, item in enumerate(value):
                    walk(f"{prefix}{name}[{index}].", item, nested)
            elif get_origin(annotation) is dict and (nested := submodel(args[1])) and isinstance(value, dict):
                for key, item in value.items():
                    walk(f"{prefix}{name}.{key}.", item, nested)

    walk("", raw, Config)
    return sorted(unknown)


def _has_misplaced_api_key(config: Config) -> bool:
    names = (
        config.desktop.api_key_env, *(host.api_key_env for host in config.desktop_hosts),
        *(endpoint.api_key_env for _, endpoint in config.model_endpoints()),
    )
    return any(
        len(name) > 64
        or any(char.islower() for char in name)
        or any(pattern.search(name) for pattern in (API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN))
        for name in names if name
    )


def _secrets(config: Config) -> Check:
    names = {
        BOT_TOKEN_ENV,
        *(endpoint.api_key_env for _, endpoint in config.model_endpoints() if endpoint.api_key_env),
        *(host.api_key_env for host in config.desktop_hosts if host.mode == "remote"),
    }
    try:
        missing = sorted(name for name in names if not (config.secret(name) or "").strip())
    except (OSError, ValueError):
        return Check("fail", "secrets", "secrets", "home", "Make .env readable as UTF-8.")
    if missing:
        labels = [name if ENV_NAME.fullmatch(name) else "<invalid environment variable name>" for name in missing]
        return Check("fail", "secrets", "secrets", "home", "Set in .env or the environment: " + ", ".join(labels) + ".")
    return Check("ok", "secrets", "secrets", "home", "Required secrets are set.")


def _config_checks(config: Config) -> list[Check]:
    owner = (
        Check("ok", "owner", "owner", "owner", "Claimed.") if config.owner_id
        else Check("warn", "owner", "owner", "owner", "Start Dom, then send /claim <code> in the bot DM. Use the code in .claim.")
    )
    try:
        ZoneInfo(config.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = Check("fail", "timezone", "timezone", "basics", "Set timezone in config.toml to an IANA timezone such as UTC.")
    else:
        zone = Check("ok", "timezone", "timezone", "basics", "Valid IANA timezone.")
    if config.web.enabled:
        try:
            Auth(config)
        except ValueError as exc:
            # Auth's own validation messages are fixed. Decoding errors can include input data.
            detail = str(exc) if str(exc).startswith("Dashboard auth") else "Check [web] and make .env readable."
            web = Check("fail", "web", "web", "dashboard", detail)
        except OSError:
            web = Check("fail", "web", "web", "dashboard", "Check [web] and make .env readable.")
        else:
            web = Check("ok", "web", "web", "dashboard", "Dashboard authentication settings are valid.")
    else:
        web = Check("ok", "web", "web", "dashboard", "Disabled.")
    return [owner, zone, web, *([_dashboard()] if config.web.enabled else []), _desktop(config)]


def _dashboard() -> Check:
    if dashboard.APP_INDEX.is_file():
        return Check("ok", "dashboard", "dashboard", "dashboard", "The app is built.")
    return Check("warn", "dashboard", "dashboard", "dashboard", dashboard.NOT_BUILT)


async def _telegram_call(http: httpx.AsyncClient, token: str, method: str, data: dict):
    # HTTPX logs request URLs at INFO. Telegram embeds the token in its URL.
    log = logging.getLogger("httpx")

    def hide_token(record: logging.LogRecord) -> bool:
        return "https://api.telegram.org/bot" not in record.getMessage()

    log.addFilter(hide_token)
    try:
        response = await http.post(
            f"https://api.telegram.org/bot{token}/{method}", json=data, follow_redirects=False,
        )
    finally:
        log.removeFilter(hide_token)
    response.raise_for_status()
    payload = response.json()
    if payload.get("ok") is not True:
        raise ValueError
    return payload["result"]


async def telegram_identity(http: httpx.AsyncClient, token: str) -> dict:
    me = await _telegram_call(http, token, "getMe", {})
    if me.get("is_bot") is not True:
        raise ValueError
    return me


async def _telegram(http: httpx.AsyncClient, token: str, owner: int | None) -> list[Check]:
    checks = []
    try:
        me = await telegram_identity(http, token)
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, AttributeError, ValueError):
        return [
            Check("fail", "Telegram getMe", "telegram.token", "telegram", "Check TELEGRAM_BOT_TOKEN and connectivity to Telegram."),
            Check("warn", "Telegram getMyCommands", "telegram.menu", "telegram", "Retry after getMe succeeds."),
            Check("warn", "Telegram privacy", "telegram.privacy", "telegram", "Retry after getMe succeeds."),
        ]
    checks.append(Check("ok", "Telegram getMe", "telegram.token", "telegram", "Bot token accepted."))
    checks.append(
        Check("ok", "Telegram privacy", "telegram.privacy", "telegram", "Privacy mode is disabled.")
        if me.get("can_read_all_group_messages") is True else
        Check("warn", "Telegram privacy", "telegram.privacy", "telegram", "For ordinary group messages, disable privacy mode in BotFather or make Dom a group admin.")
    )
    data = {"scope": {"type": "chat", "chat_id": owner}} if owner else {}
    try:
        commands = await _telegram_call(http, token, "getMyCommands", data)
        if not isinstance(commands, list):
            raise ValueError
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, AttributeError, ValueError):
        checks.append(Check("fail", "Telegram getMyCommands", "telegram.menu", "telegram", "Check the bot token, owner claim and Telegram connectivity."))
    else:
        checks.append(
            Check("warn", "Telegram getMyCommands", "telegram.menu", "telegram", "Owner command menu is empty. Restart Dom to publish it.")
            if owner and not commands else Check("ok", "Telegram getMyCommands", "telegram.menu", "telegram", "Command menu request succeeded.")
        )
    return checks


def is_zdr_refusal(response: httpx.Response) -> bool:
    """Whether a provider HTTP error indicates a zero-data-retention / data-policy refusal."""
    try:
        body = json.dumps(response.json(), ensure_ascii=False)
    except (ValueError, RecursionError):
        body = response.text
    return bool(
        re.search(r"\bzdr\b|\bdata[ -]+policy\b|\bzero[ -]+data[ -]+retention\b", body, re.IGNORECASE)
        or (response.status_code == 404 and re.search(r"\b(?:no|0)\s+endpoints\b", body, re.IGNORECASE))
    )


def _probe_hint(response: httpx.Response) -> str:
    """Classify provider errors and return the HTTP status and fixed diagnostic text."""
    if is_zdr_refusal(response):
        return (f"HTTP {response.status_code}: the provider refused it under your account's data policy "
                "(zero data retention), or the model has no active endpoints. Pick a model with a ZDR-compliant provider.")
    return f"HTTP {response.status_code}: Check the endpoint URL, model ID and key."


def _safe_id_part(raw: str, fallback: str) -> str:
    if not raw or len(raw) > 64 or any(pattern.search(raw) for pattern in (API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN)):
        return fallback
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw.strip()).strip(".-").lower()
    cleaned = re.sub(r"\.{2,}", ".", cleaned)[:40]
    return cleaned or fallback


def _unique_ids(checks: list[Check]) -> list[Check]:
    seen: dict[str, int] = {}
    unique: list[Check] = []
    for check in checks:
        count = seen.get(check.id, 0) + 1
        seen[check.id] = count
        if count == 1:
            unique.append(check)
            continue
        candidate = f"{check.id}.{count}"
        while candidate in seen:
            count += 1
            candidate = f"{check.id}.{count}"
        seen[candidate] = 1
        unique.append(Check(check.status, check.name, candidate, check.module, check.detail))
    return unique


def _model_ids(name: str) -> tuple[str, str]:
    """A model route's check name and id."""
    label = "models." + (name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.fallbacks\[\d+\])?", name) else "<custom>")
    normalized = re.sub(r"\.fallbacks\[(\d+)\]$", r".fallbacks.\1", name)
    return label, f"models.{_safe_id_part(normalized, 'custom')}"


async def _model(
    http: httpx.AsyncClient, name: str, endpoint: ProviderEndpoint, key: str | None, *,
    usage: UsageRecorder | None = None,
) -> Check:
    label, check_id = _model_ids(name)
    module = "search" if name == "search" or name.startswith("search.") else "models"
    if endpoint.api_key_env and not key:
        return Check("warn", label, check_id, module, "Set the model endpoint's secret to run its online probe.")
    try:
        if name == "triage" or name.startswith("triage."):
            if not key:
                return Check("warn", label, check_id, module, "Set api_key_env and its secret to enable the Jev client.")
            answers = await JevClient(http, key, endpoint.model, endpoint.base_url, usage=usage).decide(
                "Health check.", {"check": {
                    "type": "choice", "instructions": "Answer yes.",
                    "criteria": {"yes": "The check reached Jev.", "no": "The check did not reach Jev."},
                }},
            )
            if (answers["check"] or {}).get("choice") not in ("yes", "no"):
                raise ValueError
        elif name == "embedding" or name.startswith("embedding."):
            await EmbeddingProvider(endpoint, key, http).embed(["Health check."])
        elif (name == "search" or name.startswith("search.")) and (usage is not None or search_provider_kind(endpoint) != "openrouter"):
            await SearchClient(endpoint, key, http, usage=usage).search("test", timeout=8)
        else:
            adapter = adapter_for(endpoint.base_url)  # each service's own request: Anthropic's is not /chat/completions
            wire = adapter.request(
                endpoint.base_url, endpoint.model, None, [{"role": "user", "content": "Say OK"}], [], key, 1,
            )
            started_at = usage.now() if usage is not None and adapter.name == "deepseek" else None
            response = await http.post(wire.url, headers=wire.headers, json=wire.body, follow_redirects=False)
            if usage is not None:
                await usage.record_response(
                    response, "chat", endpoint.model, provider_address(httpx.URL(endpoint.base_url)),
                    deepseek_started_at=started_at, anthropic=adapter.name == "anthropic",
                )
            response.raise_for_status()
            if not isinstance(adapter.probe_reply(response.json(), endpoint.model), dict):
                raise ValueError
    except MissingProviderKey:
        return Check("warn", label, check_id, module, "Set the search provider's secret to run its online probe.")
    except httpx.HTTPStatusError as error:
        if (name == "search" or name.startswith("search.")) and search_provider_kind(endpoint) == "searxng" and error.response.status_code == 403:
            return Check("fail", label, check_id, module, "HTTP 403: enable JSON format (formats: [html, json]) in SearXNG settings.yml.")
        return Check("fail", label, check_id, module, _probe_hint(error.response))
    except (httpx.HTTPError, httpx.InvalidURL, JevUnavailable, KeyError, IndexError, TypeError, ValueError):
        return Check("fail", label, check_id, module, "Probe failed. Check the endpoint URL, model ID, key and connectivity.")
    return Check("ok", label, check_id, module, "Endpoint answered a small synthetic request.")


async def _spend(
    http: httpx.AsyncClient, name: str, key: str, *, required: bool = False, id_part: str | None = None,
) -> Check:
    label = f"OpenRouter spend ({name})"
    check_id, module = f"openrouter.spend.{_safe_id_part(id_part or name, 'key')}", "models"
    try:
        response = await http.get("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"})
        response.raise_for_status()
        remaining = response.json()["data"]["limit_remaining"]
        if remaining is None:
            return Check("ok", label, check_id, module, "OpenRouter reports no key spend limit.")
        if type(remaining) not in (float, int) or not math.isfinite(remaining):
            raise ValueError
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError):
        return Check("fail" if required else "warn", label, check_id, module, "Could not read remaining spend. Check the key in OpenRouter.")
    if remaining <= 0:
        return Check("warn", label, check_id, module, "No spend remaining under the key limit. Check the key in OpenRouter.")
    return Check("ok", label, check_id, module, f"${remaining:.2f} remaining under the key limit.")


HELD_BACK = "Not probed: the caller's spending limit was reached."


async def online_checks(
    config: Config, *, modules: Collection[str] | None = None, usage: UsageRecorder | None = None,
    allow: Callable[[], bool] | None = None,
) -> list[Check]:
    """The online probes: Telegram, then every model route and the OpenRouter key limits. With a `usage` recorder the
    calls are counted like any other. `allow` is asked before each model probe (a paid request, embeddings included,
    which no recorder sees); when it says no, the probe isn't made and its check says HELD_BACK. The nightly
    self-test, dom.selftest, passes both."""
    checks = []
    async with httpx.AsyncClient(timeout=8) as http:
        if modules is None or "telegram" in modules:
            token = config.secret(BOT_TOKEN_ENV)
            if token:
                checks.extend(await _telegram(http, token, config.owner_id))
            else:
                checks.append(Check("warn", "Telegram", "telegram.token", "telegram", "Set TELEGRAM_BOT_TOKEN to run the online probes."))
        openrouter_keys = {}
        for name, endpoint in config.model_endpoints():
            module = "search" if name == "search" or name.startswith("search.") else "models"
            if modules is not None and module not in modules:
                continue
            variable = endpoint.api_key_env
            key = config.secret(variable) if variable else None
            if allow is not None and not allow():
                checks.append(Check("warn", *_model_ids(name), module, HELD_BACK))
            else:
                checks.append(await _model(http, name, endpoint, key, usage=usage))
            try:
                url = httpx.URL(endpoint.base_url)
            except httpx.InvalidURL:
                continue
            if (modules is None or "models" in modules) and key and url.scheme == "https" and url.host == "openrouter.ai":
                label = variable if ENV_NAME.fullmatch(variable) else "key"
                openrouter_keys.setdefault(key, (label, _safe_id_part(variable, "key")))
        for key, (name, id_part) in openrouter_keys.items():
            checks.append(await _spend(http, name, key, id_part=id_part))
    return checks


def collect(home: Path, *, online: bool = False, modules: Collection[str] | None = None) -> list[Check]:
    """Collect read-only checks. An explicit module selection also limits online probes."""
    wanted = (lambda _module: True) if modules is None else modules.__contains__
    if not home.is_dir():
        return [Check("fail", "home", "home", "home", "Instance home does not exist or is not a directory.")] if wanted("home") else []

    home = home.resolve()
    try:
        raw = tomllib.loads((home / "config.toml").read_text())
        config = validate_config(home, raw)
    except (OSError, ValueError, TypeError, AttributeError):
        config = None
        config_check = Check("fail", "config", "config", "home", "Check that config.toml exists and has valid TOML and field values.")
    else:
        config_check = (
            Check("ok", "config", "config", "home", "config.toml parsed.") if "chat" in config.models
            else Check("fail", "config", "config", "home", "Add the required [models.chat] section to config.toml.")
        )
    checks = [config_check]
    misplaced_key = config is not None and _has_misplaced_api_key(config)
    if config is not None:
        unknown = _unknown_config_keys(raw)
        if unknown:
            labels = ", ".join(ascii(key)[1:-1] for key in unknown)
            checks.append(Check("warn", "config", "config.unknown", "home", f"Unknown keys in config.toml: {labels}."))
        checks.append(
            Check("fail", "secrets", "secrets", "home", "api_key_env looks like a secret, not a variable name")
            if misplaced_key else _secrets(config)
        )
        checks.extend(_config_checks(config))
    notes = Home(home, allow_private=True)
    if wanted("persona"):
        checks.append(_soul(notes))
    if wanted("home"):
        checks.extend((_memory(notes), _database(home)))
    if wanted("backups"):
        checks.extend((_backups(home), _disk(home)))
    if wanted("desktop"):
        checks.append(_workspace(home))
        checks.append(Check("ok", "file reader", "files.box", "desktop", box.describe()))
        if config is not None:
            checks.append(_self_work(config, home))
    if wanted("telegram") and (bot_change := _bot_change(home)) is not None:
        checks.append(bot_change)
    if wanted("home"):
        if config is not None:
            checks.append(_video_links(config))
            checks.append(_page_previews(config, home))
            if (leak := _leak_check(config, home)) is not None:
                checks.append(leak)
        if (oom_policy := _oom_policy()) is not None:
            checks.append(oom_policy)
    if wanted("selftest") and config is not None and (found := _selftest(home, config)) is not None:
        checks.append(found)
    if wanted("jobs") and config is not None and not misplaced_key:
        checks.extend((*_jobs_setup(config), *_scheduled_jobs(config, home)))
    if wanted("search") and config is not None and not misplaced_key:
        world = config.world
        if (world.news and (world.place.strip() or world.country)
                and search_ready(config) and not search_ready(config, lists_only=True)):
            checks.append(Check(
                "warn", "evening news", "search.news", "search",
                "OpenRouter web can answer searches, but evening news needs a list of headlines. "
                "Set up a search provider that returns lists or turn off news in [world].",
            ))
    if wanted("plugins"):
        checks.extend(_plugin_runner(choose_runner(
            home, None, config.desktop if config is not None else DesktopConfig(),
            config.web.port if config is not None else WebConfig().port,
        )))
    if online and config is not None and not misplaced_key:
        try:
            checks.extend(asyncio.run(online_checks(config, modules=modules)))
        except (OSError, ValueError):
            checks.append(Check("fail", "online checks", "online", "home", "Make .env readable as UTF-8 and retry."))
    return _unique_ids([check for check in checks if wanted(check.module)])


TROUBLESHOOTING = "docs/guides/troubleshooting.md"
# Every check id that docs/guides/troubleshooting.md has a section for. `openrouter.spend` and `models` are families:
# one section covers `openrouter.spend.<variable>` and every `models.<role>` without a section of its own.
DOCUMENTED_IDS = frozenset({
    "backups", "bwrap", "config", "config.unknown", "dashboard", "database", "desktop", "disk", "files.box", "gifs", "google.client",
    "google.connected", "home", "jobs.budget", "jobs.paused", "jobs.prereq", "jobs.runs", "jobs.search", "leak-check", "memory", "models",
    "models.chat", "models.search", "models.triage", "online", "openrouter.spend", "owner", "page-previews", "plugin.sandbox",
    "search.news", "secrets", "selftest", "self-work", "service.oom-policy", "soul", "studio", "stt", "t3", "telegram.bot-change",
    "telegram.menu", "telegram.privacy", "telegram.token", "timezone", "video-links", "web", "workspace",
})


def anchor_for(check_id: str) -> str | None:
    """The troubleshooting section for a check id, or None when it has none."""
    if check_id in DOCUMENTED_IDS:
        return check_id
    if check_id.startswith("openrouter.spend."):
        return "openrouter.spend"
    if check_id.startswith("models."):
        return "models"
    return None


def format_check(check: Check) -> str:
    line = f"{check.status} {check.name}: {check.detail}"
    anchor = anchor_for(check.id) if check.status != "ok" else None
    return f"{line} → {TROUBLESHOOTING}#{anchor}" if anchor else line


def run(home: Path, *, online: bool = False) -> int:
    checks = collect(home, online=online)
    for check in checks:
        print(format_check(check))
    return int(any(check.status == "fail" for check in checks))
