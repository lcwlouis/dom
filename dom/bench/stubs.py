"""What stands in for the parts of Dom a bench world must not run (spec §3.1, §3.4).

`StubFleet` is the real `DesktopFleet` with its two tool-facing methods replaced: Dom sees the desktop as deployed
(its lanes, its status line), but a task he starts is only recorded. `StubJev` answers just the decisions a case names.
`stub_search` gives web search results from the case instead of the web.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from dom import projects
from dom.desktop.fleet import DesktopFleet
from dom.search import SearchOutcome

FIRST_TASK_ID = 9001  # the synthetic ids StubFleet hands out; no desktop_tasks row has them


class StubFleet(DesktopFleet):
    """The deployed desktop fleet, except that nothing starts. `enqueue` keeps `{chat_id, brief, container, build}` in
    `started` and returns a synthetic task id; `owner_task_unavailable` always says the desktop is free. A second build of a
    project is refused, as the worker refuses it: here the first one never ends."""

    def __init__(self, app: Any):
        super().__init__(app)
        self.started: list[dict[str, Any]] = []

    async def enqueue(
        self, chat_id: int, brief: str, container: str | None = None, *,
        claim: Callable[[], Awaitable[str | None]] | None = None, build: dict | None = None,
    ) -> int:
        if build is not None:
            project = projects.rel(build["kind"], build["name"])
            if any(projects.rel(task["build"]["kind"], task["build"]["name"]) == project
                   for task in self.started if task["build"]):
                raise ValueError(f"a build on {project} is already queued or running; one build at a time")
        self.started.append({"chat_id": chat_id, "brief": brief, "container": container, "build": build})
        return FIRST_TASK_ID + len(self.started) - 1

    def owner_task_unavailable(self, *, build: bool = False) -> str | None:
        return None


class StubJev:
    """Jev's decisions client for a case: `decide` answers each question the case named (`answers[name]`), and None
    for every other one, as Jev does when it has nothing to say."""

    model = "bench-stub-jev"
    host = "bench-stub-jev.invalid"
    fallback = False
    backups: tuple = ()
    usage = None

    def __init__(self, answers: dict[str, Any] | None = None):
        self.answers = dict(answers or {})
        self.asked: list[tuple[str, dict]] = []

    @property
    def keys(self) -> tuple[str, ...]:
        return ()

    async def decide(self, state: str, questions: dict) -> dict[str, dict | None]:
        self.asked.append((state, questions))
        return {name: self.answers.get(name) for name in questions}


class StubSearch:
    """A search route that answers from the case: `results[query]` is a list of `{title, url, snippet}`, and any other
    query finds nothing."""

    provider = "searxng"
    available = True

    def __init__(self, results: dict[str, list[dict[str, str]]]):
        self.results = results
        self.providers = (self,)
        self.queries: list[str] = []

    async def search_with_meta(self, query: str, *, timeout: float | None = None) -> SearchOutcome:
        self.queries.append(query)
        items = tuple((item.get("title", ""), item.get("url", ""), item.get("snippet", ""))
                      for item in self.results.get(query, ()))
        text = "\n".join(f"{title} ({url}): {snippet}" for title, url, snippet in items)
        return SearchOutcome(text, "searxng", "bench", "bench-search.invalid", result_count=len(items), items=items)

    async def search(self, query: str, *, timeout: float | None = None) -> str:
        return (await self.search_with_meta(query, timeout=timeout)).text


def stub_search(results: dict[str, list[dict[str, str]]] | None = None) -> StubSearch:
    """The search route for a case's `search` table (full-tier `news.run`)."""
    return StubSearch(dict(results or {}))
