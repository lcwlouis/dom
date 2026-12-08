"""Sample pages for a network plugin's build (plugins-as-builds spec §4).

A build has no internet, so a plugin that reads the web is tested offline against samples. The build spec may name up
to three public https:// URLs (dom.projects.check_sample_url). Before the build's internet is cut, Dom's own isolated
Python in the build's container (SandboxClient.fetch_url) GETs each once: never the desktop's browser, so no login or
cookie goes with it, and no redirect is followed. That process resolves the name itself and connects only to an
address it checked public; the lookup here is an early refusal, never the one that counts. The response as it came, capped at 256 KB, is saved to the project's
fixtures/ under a header that marks it as web text. The engine fetches nothing, and neither does this computer; the
container cannot reach the LAN. A URL the owner's site rules do not allow, one that carries private notes, and one
whose name points at no public address are not fetched. A failure is noted on the receipt and never stops the build.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from dom import projects

log = logging.getLogger(__name__)
SECONDS = 10  # to resolve a name


async def _public(host: str) -> str | None:
    """None when every address the name has is public; else the failure's key (dom.projects.SAMPLE_FAILURES)."""
    try:
        address = ipaddress.ip_address(host)
        return None if address.is_global else "private"
    except ValueError:
        pass
    try:
        found = await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, host, 443, proto=socket.IPPROTO_TCP), SECONDS)
    except (OSError, asyncio.TimeoutError, UnicodeError):
        return "unresolved"
    addresses = {item[4][0].partition("%")[0] for item in found}
    if not addresses:
        return "unresolved"
    return None if all(ipaddress.ip_address(address).is_global for address in addresses) else "private"


def _text(found: dict) -> str:
    """The response body as text, by the charset it names (UTF-8 otherwise), cut to SAMPLE_BYTES whole characters."""
    charset = "utf-8"
    for part in str(found.get("type") or "").split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value.strip().strip('"'):
            charset = value.strip().strip('"')
    data = found["body"][:projects.SAMPLE_BYTES]
    try:
        return data.decode(charset, "ignore")
    except LookupError:
        return data.decode("utf-8", "ignore")


async def fetch(client, home: Path, kind: str, name: str, urls: list[str],
                refusal: Callable[[str], Awaitable[str | None]]) -> list[dict]:
    """Fetch each URL once from the build's container and save the response to fixtures/sample-<n>.txt in the
    project. `refusal` says why a URL may not be fetched (the owner's site rules, private notes in it), or None.
    Returns one entry per URL: its path, size and whether it was cut, or the failure's key."""
    day = datetime.now(timezone.utc).date().isoformat()
    found = []
    for number, url in enumerate(urls, start=1):
        entry: dict = {"url": url}
        found.append(entry)
        try:
            projects.check_sample_url(url)
            host = (urlsplit(url).hostname or "").rstrip(".")
        except (projects.ProjectError, ValueError):
            entry["error"] = "private"
            continue
        if reason := await refusal(url) or await _public(host):
            entry["error"] = reason
            continue
        try:
            response = await client.fetch_url(url, projects.SAMPLE_BYTES)
        except Exception as error:  # the sandbox's words about a web page are not passed on
            log.info("Sample %d could not be fetched: %s", number, type(error).__name__)
            response = {"error": "unopened"}
        if response.get("error") or not isinstance(response.get("body"), bytes):
            entry["error"] = response.get("error") if response.get("error") in projects.SAMPLE_FAILURES else "unopened"
            continue
        text = _text(response)
        if not text.strip():
            entry["error"] = "empty"
            continue
        path = f"{projects.SAMPLE_FOLDER}/sample-{number}.txt"
        try:
            await asyncio.to_thread(projects.save_sample, home, kind, name, path, projects.sample_header(url, day) + text)
        except Exception as error:
            log.warning("Sample %d could not be saved: %s", number, type(error).__name__)
            entry["error"] = "unsaved"
            continue
        entry.update(path=path, bytes=len(text.encode("utf-8")), capped=len(response["body"]) > projects.SAMPLE_BYTES)
    return found
