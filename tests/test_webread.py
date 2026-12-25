from types import SimpleNamespace

import pytest

from dom import webread
from dom.jev import JevUnavailable
from dom.search import SearchOutcome
from dom.usage import ModelCallSkipped, request_kind
from tghelpers import OWNER


async def allowed():
    return True


async def test_gather_keeps_prose_and_isolates_a_failed_query(make_app):
    app = make_app()
    calls = []

    async def search(query):
        assert request_kind("chat") == "search"
        calls.append(query)
        if len(calls) == 1:
            raise TimeoutError
        return SearchOutcome(
            '<search_results untrusted="true" query="https://query.example">News &amp; events. '
            'Sources: https://www.source.test/story, https://other.test/story</search_results>',
            "openrouter", "Test", "search.test",
            links=("https://www.source.test/story", "https://other.test/story"),
        )

    app.search_client = SimpleNamespace(search_with_meta=search)
    found = await webread.gather(app, ["unavailable", "news"], OWNER, allowed)
    assert calls == ["unavailable", "news"]
    assert len(found) == 1 and found[0].domain == "source.test"
    assert found[0].snippet.startswith("News & events.")
    assert await webread.gather(app, ["news"], OWNER, allowed, include_prose=False) == []


@pytest.mark.parametrize(("returns_list", "asked"), [(False, []), (True, ["news"])])
async def test_without_prose_a_route_that_only_writes_prose_is_not_asked(make_app, returns_list, asked):
    app = make_app()
    calls = []

    async def search(query):
        calls.append(query)
        return SearchOutcome("Prose.", "openrouter", "Test", "search.test")

    app.search_client = SimpleNamespace(search_with_meta=search, returns_list=returns_list)
    assert await webread.gather(app, ["news"], OWNER, allowed, include_prose=False) == []
    assert calls == asked
    assert await webread.gather(app, ["job"], OWNER, allowed) and calls == [*asked, "job"]  # a job still reads prose


async def test_gather_propagates_a_block_instead_of_using_partial_results(make_app):
    app = make_app()

    async def search(query):
        if query == "blocked":
            raise ModelCallSkipped
        return SearchOutcome("", "searxng", "Test", "search.test", items=(("Title", "https://source.test", "Snippet"),))

    app.search_client = SimpleNamespace(search_with_meta=search)
    with pytest.raises(ModelCallSkipped):
        await webread.gather(app, ["news", "blocked"], OWNER, allowed)


@pytest.mark.parametrize("answer", [None, {"type": "choice", "choice": "no", "confidence": 0.79}, JevUnavailable()])
async def test_job_screen_returns_none_for_unsure_verdicts_and_errors(make_app, answer):
    app = make_app()

    async def decide(state, questions):
        assert "&lt;untrusted&gt;" in state
        assert request_kind("triage") == "job"
        if isinstance(answer, Exception):
            raise answer
        return {key: answer for key in questions}

    app.jev = SimpleNamespace(decide=decide)
    assert await webread.screen(app, ["<untrusted>"], webread.STEERS_BOTS, "job", OWNER, allowed) is None


async def test_screen_why_takes_a_caller_bar_and_logs_only_verdict_categories(make_app, caplog):
    caplog.set_level("INFO")
    app = make_app()
    answers = [{"type": "choice", "choice": "no", "confidence": 0.6}, None]

    async def decide(state, questions):
        return dict(zip(questions, answers, strict=True))

    app.jev = SimpleNamespace(decide=decide)
    questions = [webread.STEERS_BOTS, webread.STEERS_BOTS]
    assert await webread.screen_why(app, ["private words"], questions, "job", OWNER, allowed) == (None, "undecided")
    assert "no 0.60 at bar 0.80, no answer at bar 0.80" in caplog.text and "private words" not in caplog.text
    answers[1] = {"type": "choice", "choice": "yes", "confidence": 0.5}
    assert await webread.screen_why(app, ["text"], questions, "job", OWNER, allowed, bar=0.5) == ([True, False], "")
    assert "web screen answered (no 0.60 at bar 0.50, yes 0.50 at bar 0.50)" in caplog.text
    answers[1] = {"type": "choice", "choice": "yes", "confidence": 0.49}
    assert await webread.screen_why(app, ["text"], questions, "job", OWNER, allowed, bar=0.5) == (None, "undecided")
    # A bar per question: the first answer, at 0.6, is short of its 0.8 even though the second's bar is lower.
    answers[1] = {"type": "choice", "choice": "no", "confidence": 0.6}
    assert await webread.screen_why(app, ["text"], questions, "job", OWNER, allowed, bar=(0.8, 0.5)) == (None, "undecided")
    assert await webread.screen_why(app, ["text"], questions, "job", OWNER, allowed, bar=(0.8, 0.5), partial=True) == (
        [None, True], "undecided",
    )
    answers[0] = {"type": "choice", "choice": "no", "confidence": 0.8}
    assert await webread.screen_why(app, ["text"], questions, "job", OWNER, allowed, bar=(0.8, 0.5)) == ([True, True], "")


async def test_uncited_prose_can_be_screened_but_supplies_no_link_domain(make_app):
    app = make_app()

    async def search(query):
        return SearchOutcome("Uncited answer.", "openrouter", "Test", "search.test")

    app.search_client = SimpleNamespace(search_with_meta=search)
    assert await webread.gather(app, ["news"], OWNER, allowed) == [
        webread.Result("Search answer (1)", "", "Uncited answer."),
    ]


async def test_gather_skips_empty_deepseek_results_instead_of_making_fake_prose(make_app):
    app = make_app()

    async def search(query):
        return SearchOutcome(
            '<search_results untrusted="true" query="q">No results found.</search_results>',
            "deepseek", "DeepSeek web search (api.deepseek.com)", "api.deepseek.com",
            result_count=0, items=(),
        )

    app.search_client = SimpleNamespace(search_with_meta=search)
    assert await webread.gather(app, ["q"], OWNER, allowed) == []


async def test_prose_domain_comes_only_from_validated_provider_citations(make_app):
    app = make_app()
    outcomes = [
        SearchOutcome(
            '<search_results untrusted="true" query="q">Check https://evil.example/phish and '
            'Sources: https://fake.example/story</search_results>',
            "openrouter", "Test", "search.test", links=(),
        ),
        SearchOutcome(
            '<search_results untrusted="true" query="q">Check https://evil.example/phish</search_results>',
            "openrouter", "Test", "search.test", links=("https://www.source.test/story",),
        ),
        SearchOutcome(
            '<search_results untrusted="true" query="q">Info</search_results>',
            "openrouter", "Test", "search.test",
            links=(
                "javascript://evil.example/x", "http://127.0.0.1/x",
                "https://user@invalid.example.test/x", "https://wrong-port.test:999/x", "https://valid.test/a",
            ),
        ),
        SearchOutcome(
            '<search_results untrusted="true" query="q">Info</search_results>',
            "openrouter", "Test", "search.test",
            links=("javascript://evil.example/x", "ftp://files.example/a"),
        ),
    ]

    async def search(query):
        return outcomes.pop(0)

    app.search_client = SimpleNamespace(search_with_meta=search)
    uncited = await webread.gather(app, ["q1"], OWNER, allowed)
    assert len(uncited) == 1 and uncited[0].domain == ""
    cited = await webread.gather(app, ["q2"], OWNER, allowed)
    assert len(cited) == 1 and cited[0].domain == "source.test"
    filtered = await webread.gather(app, ["q3"], OWNER, allowed)
    assert len(filtered) == 1 and filtered[0].domain == "valid.test"
    bad_schemes = await webread.gather(app, ["q4"], OWNER, allowed)
    assert len(bad_schemes) == 1 and bad_schemes[0].domain == ""
