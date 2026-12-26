"""Read-only status for the dashboard's Today page: GitHub work, chosen Home Assistant sensors and Proxmox health.

The caller checks that the owner is asking and that the source is switched on. Endpoints and credentials come only from
the `DOM_TODAY_*` keys, every request is a GET to a fixed path with verified TLS, no redirects and no environment
proxies, and nothing a service says is logged or quoted back in an error. Setup: docs/guides/today-services.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from dom.secret_guard import masker

if TYPE_CHECKING:
    from dom.config import Config
    from dom.telegram.handlers import App

log = logging.getLogger(__name__)

NAMES = {"github": "GitHub", "home_assistant": "Home Assistant", "proxmox": "Proxmox"}
KEYS = tuple(NAMES)
MAX_ROWS = 8
REQUEST_TIMEOUT = 8.0
DEADLINE = 15.0  # one source, all its requests
MAX_BYTES = 2 * 1024 * 1024
MAX_SENSOR_BYTES = 64 * 1024
SENSOR_SHARE = 0.9  # of DEADLINE: the sensor loop stops itself first, so the rows already read are kept
MAX_RESOURCES = 5000

GITHUB_API = "https://api.github.com"
GITHUB_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
REVIEW_ROWS = 5  # review requests shown first; assigned work keeps the other rows when there is any
_GITHUB_LINK = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9_-]{0,38})/([A-Za-z0-9._-]{1,100})/(issues|pull)/([1-9][0-9]{0,9})"
)

_TOKEN = re.compile(r"[\x21-\x7e]{1,512}")
_PVE_TOKEN = re.compile(r"[\x21-\x3c\x3e-\x7e]{1,128}@[A-Za-z0-9._-]{1,64}![A-Za-z0-9._-]{1,128}=[0-9a-fA-F-]{36}")
_HOST = re.compile(r"[A-Za-z0-9._-]{1,253}|[0-9a-fA-F:.]{2,45}")
_ENTITY = re.compile(r"(?:sensor|binary_sensor)\.([a-z0-9_]{1,100})")
# Words in a sensor's ID that mark readings about places, people, the network or secrets (phones publish several).
_PRIVATE_WORDS = frozenset((
    "address", "alarm", "bssid", "camera", "geocoded", "gps", "imei", "ip", "latitude", "location", "longitude", "mac",
    "occupancy", "passcode", "password", "person", "presence", "secret", "serial", "ssid", "token", "tracker",
))
_PRIVATE_CLASSES = frozenset(("motion", "moving", "occupancy", "presence"))
_PLACE_ATTRIBUTES = frozenset(("latitude", "longitude", "gps_accuracy"))
_ALERT_WHEN_ON = frozenset(("battery", "carbon_monoxide", "cold", "gas", "heat", "moisture", "problem", "safety", "smoke", "tamper"))
_ADDRESS = re.compile(
    r"(?<![\w.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![\w]|\.[0-9])"  # IPv4
    r"|(?<![\w:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![\w:-])"  # MAC
    r"|(?<![\w:])(?=[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4})*::|(?:[0-9A-Fa-f]{1,4}:){4})[0-9A-Fa-f:]{3,45}(?![\w:])"  # IPv6
)
_NUMBER = re.compile(r"-?[0-9]{1,12}(?:\.[0-9]{1,12})?")
_WORDS = re.compile(r"[A-Za-z][A-Za-z _-]{0,31}")
_UNIT = re.compile(r"[^\s0-9<>:]{1,12}")
CHANGED = "This source's settings changed while it was being read. Refresh to try again."


class _Problem(Exception):
    """Why a source can't be shown, in words that are safe to display."""

    def __init__(self, status: str, detail: str, code: int = 0) -> None:
        super().__init__(detail)
        self.status, self.detail, self.code = status, detail, code


class _BadReply(_Problem):
    """One reply Dom can't use, from a server that did answer."""


@dataclass(frozen=True)
class _Settings:
    origin: str = field(repr=False)
    authorization: str = field(repr=False)
    entities: tuple[str, ...] = field(default=(), repr=False)
    context: ssl.SSLContext | None = field(default=None, repr=False)
    authority: str = field(default="", repr=False)  # a digest of the CA file trusted, if any
    stamp: str = field(default="", repr=False)  # a digest of all of the above: equal only for the same settings


# ---- Settings (local only) ----------------------------------------------------------------------------------------


def _value(config: Config, name: str) -> str:
    try:
        return (config.secret(name) or "").strip()
    except (OSError, UnicodeDecodeError):
        raise _Problem("disconnected", "Dom couldn't read its .env file.") from None


def _required(config: Config, *names: str) -> list[str]:
    values = [_value(config, name) for name in names]
    missing = [name for name, value in zip(names, values) if not value]
    if missing:
        raise _Problem("disconnected", f"Not set up: add {', '.join(missing)} to Dom's .env.")
    return values


def _token(name: str, value: str, shape: re.Pattern[str] = _TOKEN) -> str:
    if not shape.fullmatch(value):
        raise _Problem("disconnected", f"{name} doesn't look like a token. Paste it again, without quotes.")
    return value


def _origin(name: str, value: str) -> str:
    """`value` as `https://host[:port]`, and nothing more: no login, path, query or other scheme."""
    problem = _Problem("disconnected", f"{name} must be an https:// address with no path, login or query.")
    if "\\" in value or any(char.isspace() for char in value):
        raise problem
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise problem from None
    if (parts.scheme != "https" or not host or not _HOST.fullmatch(host) or "@" in parts.netloc
            or parts.path not in ("", "/") or "?" in value or "#" in value):
        raise problem
    netloc = f"[{host}]" if ":" in host else host
    return f"https://{netloc}" + (f":{port}" if port else "")


def _context(config: Config, name: str) -> tuple[ssl.SSLContext | None, str]:
    """Verification against the owner's CA file alone (and a digest of the file), or None for the public authorities."""
    value = _value(config, name)
    if not value:
        return None, ""
    path = Path(value).expanduser()
    try:
        context = ssl.create_default_context(cafile=str(path if path.is_absolute() else config.home / path))
    except (OSError, ssl.SSLError, ValueError):
        raise _Problem("disconnected", f"Dom couldn't load the certificate file named by {name}.") from None
    # Python 3.13's strict mode refuses some self-made CAs, Proxmox's among them. Chain and host name are still checked.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    try:
        trusted = (path if path.is_absolute() else config.home / path).read_bytes()
    except OSError:
        trusted = b""
    return context, hashlib.sha256(trusted).hexdigest()


def _entities(value: str) -> tuple[str, ...]:
    listed = [item.strip() for item in value.split(",") if item.strip()]
    if len(listed) > MAX_ROWS:
        raise _Problem("disconnected", f"DOM_TODAY_HA_ENTITIES may list at most {MAX_ROWS} sensors.")
    for number, entity in enumerate(listed, 1):
        match = _ENTITY.fullmatch(entity)
        if not match or _PRIVATE_WORDS.intersection(match[1].split("_")):
            raise _Problem("disconnected", (
                f"Entry {number} of DOM_TODAY_HA_ENTITIES isn't allowed. List sensor or binary_sensor IDs that don't "
                "report places, people, cameras, alarms, network details or secrets."))
    if not listed:
        raise _Problem("disconnected", "DOM_TODAY_HA_ENTITIES lists no sensors.")
    return tuple(dict.fromkeys(listed))


def _settings(config: Config, key: str) -> _Settings:
    found = _configured(config, key)
    parts = json.dumps([key, found.origin, found.authorization, found.entities, found.authority])
    return replace(found, stamp=hashlib.sha256(parts.encode()).hexdigest())


def _configured(config: Config, key: str) -> _Settings:
    if key == "github":
        (token,) = _required(config, "DOM_TODAY_GITHUB_TOKEN")
        return _Settings(GITHUB_API, f"Bearer {_token('DOM_TODAY_GITHUB_TOKEN', token)}")
    if key == "home_assistant":
        url, token, entities = _required(config, "DOM_TODAY_HA_URL", "DOM_TODAY_HA_TOKEN", "DOM_TODAY_HA_ENTITIES")
        context, authority = _context(config, "DOM_TODAY_HA_CA_FILE")
        return _Settings(
            _origin("DOM_TODAY_HA_URL", url), f"Bearer {_token('DOM_TODAY_HA_TOKEN', token)}",
            _entities(entities), context, authority,
        )
    url, token = _required(config, "DOM_TODAY_PVE_URL", "DOM_TODAY_PVE_TOKEN")
    context, authority = _context(config, "DOM_TODAY_PVE_CA_FILE")
    return _Settings(
        _origin("DOM_TODAY_PVE_URL", url), f"PVEAPIToken={_token('DOM_TODAY_PVE_TOKEN', token, _PVE_TOKEN)}",
        context=context, authority=authority,
    )


# ---- HTTP ---------------------------------------------------------------------------------------------------------


def _transport(context: ssl.SSLContext | None) -> httpx.AsyncBaseTransport:
    return httpx.AsyncHTTPTransport(verify=context or True, trust_env=False)


def _client(
    settings: _Settings, headers: dict[str, str], before_read: Callable[[], Awaitable[None]] | None = None,
) -> httpx.AsyncClient:
    async def check(request: httpx.Request) -> None:
        if before_read is not None:
            await before_read()  # raises to stop this request and every later one

    return httpx.AsyncClient(
        event_hooks={"request": [check]},
        base_url=settings.origin, transport=_transport(settings.context), timeout=REQUEST_TIMEOUT,
        follow_redirects=False, trust_env=False,
        headers={
            "Accept": "application/json", **headers, "Authorization": settings.authorization,
            "Accept-Encoding": "identity",  # so the size cap counts what will be parsed
            "User-Agent": "dom-today",
        },
    )


def _refused(name: str, code: int, headers: httpx.Headers) -> _Problem:
    if 300 <= code < 400:
        return _Problem("failed", f"{name} answered with a redirect, which Dom doesn't follow.", code)
    if code == 401:
        return _Problem("disconnected", f"{name} rejected the token.", code)
    if code == 429 or (code == 403 and ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0")):
        return _Problem("failed", f"{name} is limiting requests. Try again in a minute.", code)
    if code == 403:
        return _Problem("disconnected", f"{name} says the token may not read this.", code)
    return _Problem("failed", f"{name} answered with an error.", code)


def _certificate_failed(exc: BaseException | None) -> bool:
    for _ in range(8):
        if exc is None:
            return False
        if isinstance(exc, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


async def _get(
    client: httpx.AsyncClient, name: str, path: str, params: dict[str, str] | None = None, limit: int = MAX_BYTES,
) -> Any:
    unusable = _BadReply("failed", f"{name} sent a reply Dom couldn't use.")
    try:
        async with client.stream("GET", path, params=params) as response:
            if response.status_code != 200:
                raise _refused(name, response.status_code, response.headers)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise unusable
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise unusable
    except httpx.TimeoutException:
        raise _Problem("failed", f"{name} didn't answer in time.") from None
    except httpx.HTTPError as exc:
        if _certificate_failed(exc):
            raise _Problem("failed", f"Dom couldn't verify {name}'s certificate.") from None
        raise _Problem("failed", f"Dom couldn't reach {name}.") from None
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise unusable from None


# ---- Rows ---------------------------------------------------------------------------------------------------------


def _clean(value: object, limit: int = 200) -> str:
    """One line of someone's text: no control or direction characters, at most `limit` long."""
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(char if char.isprintable() else " " for char in value[:2000]).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _item(source: str, ident: str, title: str, detail: str, state: str, at: datetime | None = None, href: str = "") -> dict:
    return {
        "id": hashlib.sha256(f"{source}\n{ident}".encode()).hexdigest()[:24], "title": title, "detail": detail,
        "at": at.isoformat() if at else None, "end": None, "all_day": False, "href": href, "state": state,
    }


def _result(status: str, detail: str, items: list[dict] | None = None) -> dict:
    return {"status": status, "detail": detail, "items": items or []}


def _count(number: int, word: str) -> str:
    return f"{number} {word}" if number == 1 else f"{number} {word}s"


# ---- GitHub -------------------------------------------------------------------------------------------------------


def _github_row(found: object, review: bool) -> dict | None:
    if not isinstance(found, dict):
        return None
    href, number = found.get("html_url"), found.get("number")
    match = _GITHUB_LINK.fullmatch(href) if isinstance(href, str) else None
    if not match or match[2] in (".", "..") or str(number) != match[4]:
        return None
    pull = match[3] == "pull"
    if review:
        kind = "Review requested"
    else:
        kind = "Assigned pull request" if pull else "Assigned issue"
    if found.get("draft") is True:
        kind += " (draft)"
    title = _clean(found.get("title")) or "Untitled"
    detail = f"{kind} · {match[1]}/{match[2]}#{match[4]}"
    return _item("github", href, title, detail, "attention" if review else "normal", href=href)


async def _github(client: httpx.AsyncClient, settings: _Settings) -> dict:
    queries = (
        ("review", "is:open is:pr review-requested:@me archived:false"),
        ("assigned", "is:open is:issue assignee:@me archived:false"),
        ("assigned", "is:open is:pr assignee:@me archived:false"),
    )
    found: dict[str, list[tuple[str, dict]]] = {"review": [], "assigned": []}
    totals = {"review": 0, "assigned": 0}
    problems: list[_Problem] = []
    left_out = answered = 0
    for kind, query in queries:
        try:
            data = await _get(client, "GitHub", "/search/issues", {
                "q": query, "sort": "updated", "order": "desc", "per_page": str(MAX_ROWS),
            })
            items = data.get("items") if isinstance(data, dict) else None
            total = data.get("total_count") if isinstance(data, dict) else None
            if not isinstance(items, list) or type(total) is not int or total < 0:
                raise _Problem("failed", "GitHub sent a reply Dom couldn't use.")
        except _Problem as problem:
            if problem.status == "disconnected":
                raise
            problems.append(problem)
            continue
        answered += 1
        totals[kind] += total
        left_out += data.get("incomplete_results") is not False
        for raw in items[:MAX_ROWS]:
            row = _github_row(raw, kind == "review")
            if row is None:
                left_out += 1
                continue
            updated = raw.get("updated_at")
            found[kind].append((updated if isinstance(updated, str) else "", row))
    if not answered:
        raise problems[0]
    reviews = [row for _, row in found["review"]]
    seen = {row["href"] for row in reviews}
    assigned = [row for _, row in sorted(found["assigned"], key=lambda pair: pair[0], reverse=True) if row["href"] not in seen]
    first = reviews[:max(REVIEW_ROWS, MAX_ROWS - len(assigned))]
    rows = (first + assigned)[:MAX_ROWS]
    detail = f"{_count(totals['review'], 'review request')}, {totals['assigned']} assigned."
    more = len(reviews) + len(assigned) > len(rows) or any(totals[kind] > len(found[kind]) for kind in found)
    if more and not left_out:
        detail += f" Showing {len(rows)}."
    if problems:
        return _result("partial", f"{detail} Some searches failed: {problems[0].detail}", rows)
    if left_out:
        return _result("partial", f"{detail} Some results are missing.", rows)
    return _result("ok", detail, rows)


# ---- Home Assistant -----------------------------------------------------------------------------------------------


def _scrub(value: object, limit: int) -> str:
    return _ADDRESS.sub("[hidden]", _clean(value, limit))


def _reading(state: str, attributes: dict, binary: bool) -> tuple[str, str, datetime | None]:
    """The words, row state and time for one sensor. Text that isn't a number, a short word or a time is not shown."""
    if state.lower() in ("unavailable", "unknown", ""):
        return "Unavailable", "attention", None
    kind = attributes.get("device_class")
    if binary:
        if state not in ("on", "off"):
            return "Reading not shown", "normal", None
        on = state == "on"
        if kind == "connectivity":
            return ("Connected", "normal", None) if on else ("Disconnected", "attention", None)
        if kind in ("door", "garage_door", "opening", "window"):
            return "Open" if on else "Closed", "normal", None
        if kind == "lock":
            return "Unlocked" if on else "Locked", "normal", None
        if kind == "problem":
            return ("Problem", "attention", None) if on else ("OK", "normal", None)
        return "On" if on else "Off", "attention" if on and kind in _ALERT_WHEN_ON else "normal", None
    if _NUMBER.fullmatch(state):
        number = float(state)
        if not math.isfinite(number):
            return "Reading not shown", "normal", None
        words = f"{number:.2f}".rstrip("0").rstrip(".") if len(state.partition(".")[2]) > 2 else state
        unit = attributes.get("unit_of_measurement")
        if isinstance(unit, str) and _UNIT.fullmatch(unit) and unit.isprintable():
            words += unit if unit == "%" or unit.startswith("°") else f" {unit}"
        return words, "normal", None
    if kind == "timestamp" and "T" in state:
        try:
            when = datetime.fromisoformat(state)
        except ValueError:
            when = None
        if when and when.tzinfo:
            return "Time", "upcoming" if when > datetime.now(timezone.utc) else "normal", when
    if _WORDS.fullmatch(state):
        return state.replace("_", " ").capitalize(), "normal", None
    return "Reading not shown", "normal", None


def _sensor_row(data: object, entity: str, number: int) -> dict | None:
    """A row from the state and four named attributes, or None when the sensor turns out to report something private."""
    if not isinstance(data, dict) or data.get("entity_id") != entity:
        raise _BadReply("failed", "Home Assistant sent a reply Dom couldn't use.")
    state, attributes = data.get("state"), data.get("attributes")
    if not isinstance(state, str) or not isinstance(attributes, dict):
        raise _BadReply("failed", "Home Assistant sent a reply Dom couldn't use.")
    kind = attributes.get("device_class")
    if _PLACE_ATTRIBUTES.intersection(attributes) or (isinstance(kind, str) and kind in _PRIVATE_CLASSES):
        return None
    if not isinstance(kind, str):
        attributes = {**attributes, "device_class": None}
    words, tone, when = _reading(state, attributes, entity.startswith("binary_sensor."))
    title = _scrub(attributes.get("friendly_name"), 80) or f"Sensor {number}"
    return _item("home_assistant", entity, title, words, tone, at=when)


async def _home_assistant(client: httpx.AsyncClient, settings: _Settings) -> dict:
    """Sensors one at a time. A bad one is skipped; a failure that would hit them all ends the read, keeping the rows
    already read. A rejected token ends it with none."""
    rows: list[dict] = []
    missing = refused = unreadable = 0
    defect: _Problem | None = None
    failure: _Problem | None = None
    try:
        async with asyncio.timeout(DEADLINE * SENSOR_SHARE) as budget:
            for number, entity in enumerate(settings.entities, 1):
                try:
                    data = await _get(client, "Home Assistant", f"/api/states/{entity}", limit=MAX_SENSOR_BYTES)
                    row = _sensor_row(data, entity, number)
                except _Problem as problem:
                    if problem.code == 404:
                        missing += 1
                    elif isinstance(problem, _BadReply) or problem.code in (400, 500):
                        unreadable, defect = unreadable + 1, problem
                    elif problem.status == "disconnected":  # Home Assistant may ban repeated bad logins
                        raise
                    else:  # no connection, too slow, a redirect, a gateway error or a rate limit
                        failure = problem
                        break
                    continue
                if row is None:
                    refused += 1
                else:
                    rows.append(row)
    except TimeoutError:
        if not budget.expired():  # someone else's timeout, not this loop's
            raise
        failure = _Problem("failed", "Home Assistant didn't answer in time.")
    notes = []
    if missing:
        notes.append(f"{_count(missing, 'listed sensor')} not found.")
    if refused:
        notes.append(f"{_count(refused, 'listed sensor')} left out for reporting a place or presence.")
    if unreadable:
        notes.append(f"{_count(unreadable, 'listed sensor')} couldn't be read.")
    if failure:
        notes.append(failure.detail)
    elif defect and not rows:
        notes.append(defect.detail)
    if not notes:
        return _result("ok", f"{_count(len(rows), 'sensor')}.", rows)
    return _result("partial" if rows else "failed", " ".join(notes), rows)


# ---- Proxmox ------------------------------------------------------------------------------------------------------


def _uptime(seconds: int) -> str:
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {rest // 60}m" if hours else f"{rest // 60}m"


def _shortest(resources: list[dict]) -> str:
    uptimes = [item["uptime"] for item in resources if type(item.get("uptime")) is int and item["uptime"] > 0]
    return f"shortest uptime {_uptime(min(uptimes))}" if uptimes else ""


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _rows_of(data: object) -> list[dict]:
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_RESOURCES or not all(isinstance(row, dict) for row in rows):
        raise _Problem("failed", "Proxmox sent a reply Dom couldn't use.")
    return rows


async def _proxmox(client: httpx.AsyncClient, settings: _Settings) -> dict:
    """Counts only: no node, guest or storage is named. `/cluster/status` needs Sys.Audit on /, so a token that can
    see only part of the cluster is refused instead of reporting a smaller, healthy one."""
    try:
        cluster = _rows_of(await _get(client, "Proxmox", "/api2/json/cluster/status"))
        resources = _rows_of(await _get(client, "Proxmox", "/api2/json/cluster/resources"))
    except _Problem as problem:
        if problem.code == 403:
            raise _Problem("disconnected", "The Proxmox token needs the PVEAuditor role on /.") from None
        raise
    nodes = [item for item in resources if item.get("type") == "node"]
    guests = [item for item in resources if item.get("type") in ("qemu", "lxc") and not item.get("template")]
    storage = {
        ("shared", str(item.get("storage"))) if item.get("shared") else ("local", str(item.get("id"))): item
        for item in resources if item.get("type") == "storage"
    }
    if not nodes:
        raise _Problem("failed", "Proxmox reported no nodes.")
    online = [node for node in nodes if node.get("status") == "online"]
    running = [guest for guest in guests if guest.get("status") == "running"]
    stopped = sum(guest.get("status") == "stopped" for guest in guests)
    other = len(guests) - len(running) - stopped
    failed_ha = sum(item.get("hastate") in ("error", "fence", "recovery") for item in guests)
    unavailable = sum(item.get("status") != "available" for item in storage.values())
    no_quorum = any(item.get("type") == "cluster" and not item.get("quorate") for item in cluster)
    offline = len(nodes) - len(online)
    issues = offline + other + failed_ha + unavailable + no_quorum

    problems = [text for number, text in (
        (no_quorum, "no quorum"), (offline, f"{offline} offline"), (unavailable, f"{unavailable} storage unavailable"),
        (failed_ha, f"{failed_ha} failed in HA"), (other, f"{other} in an unknown or paused state"),
    ) if number]
    rows = [
        _item("proxmox", "health", _count(issues, "issue") if issues else "No issues found",
              _sentence(", ".join(problems)) if problems else "Nodes, guests and storage look healthy",
              "attention" if issues else "normal"),
        _item("proxmox", "nodes", "Nodes", " · ".join(filter(None, (f"{len(online)} of {len(nodes)} online", _shortest(online)))),
              "attention" if offline or no_quorum else "normal"),
        _item("proxmox", "guests", "Guests", " · ".join(filter(None, (
            f"{len(running)} of {len(guests)} running", f"{stopped} stopped" if stopped else "", _shortest(running)))),
              "attention" if other or failed_ha else "normal"),
    ]
    if storage:
        rows.append(_item("proxmox", "storage", "Storage", f"{len(storage) - unavailable} of {len(storage)} available",
                          "attention" if unavailable else "normal"))
    if any(type(node.get("uptime")) is not int for node in online):
        return _result("partial", "Some readings are hidden from this token. Give it PVEAuditor on /.", rows)
    return _result("ok", f"{_count(issues, 'issue')}." if issues else "Healthy.", rows)


# ---- Interface ----------------------------------------------------------------------------------------------------


_READERS: dict[str, tuple[Callable, dict[str, str]]] = {
    "github": (_github, GITHUB_HEADERS), "home_assistant": (_home_assistant, {}), "proxmox": (_proxmox, {}),
}


async def inspect(app: App, key: str) -> tuple[str, str]:
    """The stamp of `key`'s settings ("" while it is not set up) and what to say about it, from `.env` and any CA file
    alone: nothing is sent anywhere."""
    if key not in NAMES:
        raise KeyError(key)
    try:
        settings = await asyncio.to_thread(_settings, app.config, key)
    except _Problem as problem:
        return "", problem.detail
    return settings.stamp, "Set up."


async def status(app: App, key: str) -> dict:
    """Whether `key` is set up. Local only."""
    stamp, detail = await inspect(app, key)
    return {"configured": bool(stamp), "detail": detail}


async def read(
    app: App, key: str, before_read: Callable[[], Awaitable[None]] | None = None, stamp: str | None = None,
) -> dict:
    """At most `MAX_ROWS` rows for one source. The caller has checked the owner and the source's switch.

    `before_read` runs before every request and raises to stop it. `stamp` (from `inspect`) is the settings the owner
    agreed to: settings read once here that don't match it are not used."""
    reader, headers = _READERS[key]
    name = NAMES[key]
    try:
        settings = await asyncio.to_thread(_settings, app.config, key)
        if stamp is not None and settings.stamp != stamp:
            return _result("failed", CHANGED)
        mask = await masker(app)
        async with asyncio.timeout(DEADLINE), _client(settings, headers, before_read) as client:
            result = await reader(client, settings)
    except _Problem as problem:
        return _result(problem.status, problem.detail)
    except TimeoutError:
        return _result("failed", f"{name} didn't answer in time.")
    except Exception as exc:  # the exception's text could hold an address or a reply: log its type only
        log.warning("today %s read failed: %s", key, type(exc).__name__)
        return _result("failed", f"Dom couldn't read {name}.")
    for item in result["items"]:
        item["title"], item["detail"] = mask(item["title"]), mask(item["detail"])
    return result
