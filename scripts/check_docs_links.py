"""Check local links and heading anchors in the public documentation."""

from __future__ import annotations

import sys
import unicodedata
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

ROOT = Path(__file__).resolve().parents[1]
MARKDOWN = MarkdownIt("commonmark").enable("table")
KEEP_PUNCTUATION = {"-", "_"}


class HtmlLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for attr, value in attrs:
            if not value:
                continue
            if (tag, attr) in {("a", "href"), ("img", "src")}:
                self.links.append(value)
            if attr == "id" or (tag == "a" and attr == "name"):
                self.anchors.add(value)


def heading_text(tokens: list[Token]) -> str:
    return "".join(
        heading_text(token.children) if token.children else token.content
        for token in tokens
        if token.type in {"text", "code_inline", "image"}
    )


def heading_slug(text: str) -> str:
    """GitHub lowercases headings, replaces spaces and drops punctuation."""
    return "".join(
        "-" if char == " " else char
        for char in text.lower()
        if char in KEEP_PUNCTUATION or char == " " or unicodedata.category(char)[0] in "LMN"
    )


@cache
def parse_page(path: Path) -> tuple[list[tuple[int, str]], set[str]]:
    tokens = MARKDOWN.parse(path.read_text(encoding="utf-8"))
    links = []
    anchors = set()
    heading_ids: set[str] = set()
    for index, token in enumerate(tokens):
        line = token.map[0] + 1 if token.map else 1
        if token.type == "heading_open":
            base = heading_slug(heading_text(tokens[index + 1].children or []))
            slug = base
            suffix = 1
            while slug in heading_ids:
                slug = f"{base}-{suffix}"
                suffix += 1
            heading_ids.add(slug)
        elif token.type in {"inline", "html_block"}:
            html = HtmlLinks()
            for child in token.children or [token]:
                if child.type in {"html_inline", "html_block"}:
                    html.feed(child.content)
                if child.type in {"link_open", "image"}:
                    link = child.attrGet("href" if child.type == "link_open" else "src")
                    if link:
                        links.append((line, link))
            links.extend((line, link) for link in html.links)
            anchors.update(html.anchors)
    return links, anchors | heading_ids


def link_problem(root: Path, source: Path, link: str) -> str | None:
    try:
        url = urlsplit(link)
    except ValueError:
        return "invalid link"
    if url.scheme or url.netloc:
        return None
    destination = (
        (source.parent / unquote(url.path)).resolve() if url.path else source
    )
    if not destination.is_relative_to(root) or not destination.exists():
        return "missing target inside the repository"
    if not url.fragment:
        return None
    if destination.is_dir():
        destination /= "README.md"
    if destination.suffix.lower() == ".md" and destination.is_file():
        _, anchors = parse_page(destination)
        if unquote(url.fragment) in anchors:
            return None
    return "missing anchor"


def main() -> int:
    docs = ROOT / "docs"
    history = docs / "superpowers"
    sources = [
        ROOT / "README.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "SECURITY.md",
        *(path for path in sorted(docs.rglob("*.md")) if not path.is_relative_to(history)),
    ]
    failures = []
    for source in sources:
        links, _ = parse_page(source)
        for line, link in links:
            if problem := link_problem(ROOT, source, link):
                failures.append(f"{source.relative_to(ROOT)}:{line}: {link}: {problem}")
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    print(f"Documentation links passed ({len(sources)} pages).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
