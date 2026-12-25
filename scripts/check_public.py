"""Check tracked source and docs for likely personal data without printing the values."""

from __future__ import annotations

import ipaddress
import io
import os
import re
import subprocess
import sys
import tokenize
import tomllib
from bisect import bisect_right
from collections.abc import Iterator
from itertools import accumulate
from pathlib import Path

from dom.secret_patterns import API_KEY, BEARER_TOKEN, TELEGRAM_BOT_TOKEN

CONTEXTUAL_ID = re.compile(r"""(?<![\w-])(?:chat_id|user_id|owner_id)["']?\s*[:=]\s*["']?(-?[0-9]{7})(?!\w)""")
TELEGRAM_LINK = re.compile(
    # The bare sticker share prefix (followed by a template or a quote, not a set name) names nobody.
    r"(?<![\w.-])t\.me/(?!addstickers/(?![A-Za-z0-9_]))(?:(?:\+|joinchat/)[A-Za-z0-9_-]+|[A-Za-z0-9_]{4,32})(?![\w-])",
    re.IGNORECASE,
)
IPV6 = re.compile(r"(?<![\w:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):[0-9a-f:.]+(?![\w:])", re.IGNORECASE)
PRIVATE_HOST = re.compile(
    r"(?<![\w.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:ts\.net|local|lan|internal|home\.arpa)(?![\w-]|\.[\w-])", re.IGNORECASE,
)
# A `vendor/model-...-YYYYMMDD` slug, from the slug's own start (not after a host, path or word).
DATED_SLUG = re.compile(
    r"(?<![\w./-])([a-z0-9-]+/[a-z0-9.-]+-)(20[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]))(?![\w-])"
)
TELEGRAM_ID = re.compile(r"(?<!\w)(?:-100[0-9]{10}|-?[0-9]{8,12})(?!\w)")
HANDLE = re.compile(r"(?<![\w@])@[A-Za-z0-9_]{5,32}(?!\w)")
IPV4 = re.compile(r"(?<![\w.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:/[0-9]{1,2})?(?!\w)")
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]{2,63}(?!\w)")
EXAMPLE_EMAIL_DOMAIN = re.compile(r"(?:[a-z0-9-]+\.)*example\.[a-z0-9-]+")
DOC_NETWORKS = tuple(map(ipaddress.IPv4Network, ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")))
CARRIER_NAT = ipaddress.IPv4Network("100.64.0.0/10")
# app/: built from web/, scanned there; only release tags track it. plugins/vendor/: axe-core, pinned by sha256
# (dom.plugins.pages.AXE_SHA256)
VENDORED = ("dom/web/static/novnc/", "dom/web/static/app/", "dom/plugins/vendor/")
EXCLUDED = {"uv.lock", "web/package-lock.json"}
POLICY_PATH = Path("scripts/check_public.toml")
CSS_RULES = {
    "charset", "container", "import", "keyframes", "layer", "media", "namespace", "starting", "supports",
    "property", "apply", "theme", "custom", "utility", "source", "plugin", "variant", "reference", "slot",
}
NPM_SCOPE_REST = re.compile(r"[\w.-]*/")
SVELTE_TAGS = {"render", "const", "attach", "debug"}  # Svelte template tags, written as an at sign after "{"
NGINX_NAMED_LOCATIONS = {"proxy_with_auth", "proxy_without_auth"}  # the desktop gateway's, in nginx files only
SWIFT_ATTRIBUTES = {  # written as an at sign before the name, in Swift sources only
    "autoclosure", "available", "discardableresult", "escaping", "frozen", "inlinable", "mainactor", "sendable",
    "suite", "testable", "unchecked",
}


# What a line must hold for `categories` to find anything in it, loosely: most lines hold none of these, and searching a whole
# file for them is far quicker than running every pattern above on every line. A new pattern above needs its own hint here.
HINTS = (
    re.compile("@"),  # emails, handles
    re.compile(r"[0-9]{6}"),  # Telegram IDs and bot tokens
    re.compile(r"[0-9]\.[0-9]{1,3}\.[0-9]"),  # IPv4
    re.compile(r"t\.me/", re.IGNORECASE),
    re.compile(r"bearer", re.IGNORECASE),
    re.compile(r"f[cde][0-9a-f]{2}:", re.IGNORECASE),  # IPv6
    re.compile(r"\.(?:ts\.net|local|lan|internal|home\.arpa)", re.IGNORECASE),  # private hosts
    API_KEY,
)


def hinted_lines(content: str) -> Iterator[tuple[int, str]]:
    """The numbered lines that hold a hint, in order."""
    lines = content.splitlines(keepends=True)
    starts = list(accumulate(map(len, lines), initial=0))
    numbers = set()
    for hint in HINTS:
        for match in hint.finditer(content):
            numbers.update(range(bisect_right(starts, match.start()), bisect_right(starts, match.end() - 1) + 1))
    for number in sorted(numbers):
        yield number, lines[number - 1].splitlines()[0]


def decorators(content: str) -> set[tuple[int, int]]:
    """Identify actual decorator tokens in Python without ignoring handles in strings."""
    found = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(content).readline):
            if token.type == tokenize.OP and token.string == "@" and not token.line[:token.start[1]].strip():
                found.add(token.start)
    except (IndentationError, SyntaxError, tokenize.TokenError):
        pass
    return found


def is_private_address(value: str, networks: set[str]) -> bool:
    try:
        address = ipaddress.IPv4Address(value.partition("/")[0])
    except ipaddress.AddressValueError:
        return False
    return (
        (address.is_private or address in CARRIER_NAT)
        and not (address.is_loopback or address.is_unspecified)
        and value not in networks
        and not any(address in network for network in DOC_NETWORKS)
    )


def is_private_ipv6(value: str) -> bool:
    try:
        address = ipaddress.IPv6Address(value.rstrip("."))
    except ipaddress.AddressValueError:
        return False
    return address.is_private or address.is_link_local


def categories(
    line: str, path: Path, line_number: int, python_decorators: set[tuple[int, int]], allow: dict[str, set[str]],
) -> Iterator[str]:
    # Mask emails before the other checks, including numeric GitHub noreply prefixes.
    for match in EMAIL.finditer(line):
        value = match.group().lower()
        domain = value.rsplit("@", 1)[1]
        if (
            domain != "users.noreply.github.com"
            and not EXAMPLE_EMAIL_DOMAIN.fullmatch(domain)
            and value not in allow["emails"]
        ):
            yield "email address"
    line = EMAIL.sub(lambda match: " " * len(match.group()), line)
    fixtures = path.parts[0] == "tests" or path == POLICY_PATH
    # A build date inside a vendor/model slug ("typesafe/jev-1.14-20261014") is a date, not an identifier.
    line = DATED_SLUG.sub(lambda match: match[1] + " " * len(match[2]), line)
    identifiers = [match.group() for match in TELEGRAM_ID.finditer(line)]
    identifiers.extend(match[1] for match in CONTEXTUAL_ID.finditer(line))
    # These two JSON values are Linux syscall constants, not identifiers.
    if path == Path("dom/desktop/seccomp-chromium.json") and line.strip() in {
        f'"value": {0x0e020000},', f'"value": {0xffffffff},',
    }:
        identifiers = []
    if any(not (fixtures and value in allow["test_telegram_ids"]) for value in identifiers):
        yield "Telegram ID"
    if TELEGRAM_LINK.search(line):
        yield "Telegram link"
    if TELEGRAM_BOT_TOKEN.search(line):
        yield "Telegram bot token"
    if API_KEY.search(line):
        yield "API key"
    if any(
        match[1].removesuffix(".").lower() not in allow["bearer_placeholders"]
        and not (fixtures and match[1] in allow["test_bearer_tokens"])
        for match in BEARER_TOKEN.finditer(line)
    ):
        yield "Bearer token"
    for match in HANDLE.finditer(line):
        handle = match.group().lower()
        if (line_number, match.start()) in python_decorators:
            continue
        web = path.parts[0] == "web"
        if (path.suffix in (".css", ".html") or web) and handle[1:] in CSS_RULES:
            continue
        if path.suffix == ".swift" and handle[1:] in SWIFT_ATTRIBUTES:
            continue
        if path.name.endswith((".conf", ".conf.template")) and handle[1:] in NGINX_NAMED_LOCATIONS:
            continue
        # The dashboard app's sources: npm package scopes ("scope/package" after the at sign) and Svelte tags.
        if web and (NPM_SCOPE_REST.match(line, match.end()) or (
            line[match.start() - 1:match.start()] == "{" and handle[1:] in SVELTE_TAGS
        )):
            continue
        if fixtures and handle in allow["test_handles"]:
            continue
        yield "Telegram handle"
    if any(is_private_address(match.group(), allow["generic_cidrs"]) for match in IPV4.finditer(line)):
        yield "private IPv4"
    if any(is_private_ipv6(match.group()) and not match.group().lower().startswith(tuple(allow["generic_ipv6_prefixes"]))
           for match in IPV6.finditer(line)):
        yield "private IPv6"
    if PRIVATE_HOST.search(line):
        yield "private hostname"


def read_tracked(path: Path) -> str | None:
    if path.is_symlink():
        return os.readlink(path)
    if not path.is_file():
        return None
    data = path.read_bytes()
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def main() -> int:
    root = Path(os.fsdecode(subprocess.check_output(["git", "rev-parse", "--show-toplevel"])).rstrip("\n"))
    index = subprocess.check_output(["git", "ls-files", "--cached", "-z"], cwd=root)
    with Path(__file__).with_suffix(".toml").open("rb") as file:
        allow = {key: set(values) for key, values in tomllib.load(file).items()}
    findings = scanned = 0
    for name in sorted(set(os.fsdecode(index).split("\0")) - {""}):
        if name in EXCLUDED or name.startswith(VENDORED):
            continue
        relative = Path(name)
        path_categories = sorted(set(categories(name, relative, 0, set(), allow)))
        for category in path_categories:
            print(f"[redacted tracked path]:0: {category}")
            findings += 1
        label = "[redacted tracked path]" if path_categories else name
        content = read_tracked(root / relative)
        if content is None:
            continue
        scanned += 1
        python_decorators = decorators(content) if relative.suffix == ".py" and HANDLE.search(content) else set()
        for number, line in hinted_lines(content):
            for category in sorted(set(categories(line, relative, number, python_decorators, allow))):
                print(f"{label}:{number}: {category}")
                findings += 1
    if findings:
        print(f"Public data check failed: {findings} finding(s) in {scanned} scanned tracked text files.")
        return 1
    print(f"Public data check passed ({scanned} tracked text files).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
