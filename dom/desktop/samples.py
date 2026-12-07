"""Sample pages for a network plugin's build (plugins-as-builds spec §4).

A build has no internet, so a plugin that reads the web is tested offline against samples. The build spec may name up
to three public https:// URLs (dom.projects.check_sample_url). Before the build's internet is cut, Dom's code opens
each once in the desktop's browser, which cannot reach the LAN, and saves the page's text, capped at 256 KB, to the
project's fixtures/ under a header that marks it as web text. Neither the engine nor this computer fetches anything.
A URL whose name points at no public address is not opened. A failure is noted on the receipt and never stops the build.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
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


async def fetch(client, home: Path, kind: str, name: str, urls: list[str]) -> list[dict]:
    """Open each URL once in the desktop's browser and save its text to fixtures/sample-<n>.txt in the project.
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
        if reason := await _public(host):
            entry["error"] = reason
            continue
        try:
            await client.navigate(url)
            page = await client.markdown()
        except Exception as error:  # the sandbox's words about a web page are not passed on
            log.info("Sample %d could not be opened: %s", number, type(error).__name__)
            entry["error"] = "unopened"
            continue
        text = page.get("markdown") if isinstance(page, dict) else None
        if not isinstance(text, str) or not text.strip():
            entry["error"] = "empty"
            continue
        data = text.encode("utf-8")
        kept = data[:projects.SAMPLE_BYTES].decode("utf-8", "ignore")
        path = f"{projects.SAMPLE_FOLDER}/sample-{number}.txt"
        try:
            await asyncio.to_thread(projects.save_sample, home, kind, name, path, projects.sample_header(url, day) + kept)
        except Exception as error:
            log.warning("Sample %d could not be saved: %s", number, type(error).__name__)
            entry["error"] = "unsaved"
            continue
        entry.update(path=path, bytes=len(kept.encode("utf-8")), capped=len(data) > projects.SAMPLE_BYTES)
    try:
        await client.navigate("about:blank")  # nothing of the web left open for the build
    except Exception:
        pass
    return found
