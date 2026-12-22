"""The case sync test every `tests/test_bench_cases_<section>.py` runs (docs/superpowers/plans/2026-12-19-model-bench.md
T5): each case of a section, run offline from its own scripted replies through the production entry point, passes
every check (its own and the global ones) with its `prompt_has` markers in the first request, and observes every id
it `covers` (spec §9.2 item 3: claims are observed, not trusted); its known-bad replies fail at least one check; and a
`turn` or `composed` case answered only in prose fails `global.model-answered`.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from dom.bench import coverage
from dom.bench.capture import Settings, run_case
from dom.bench.cases import Case, Reply, load_cases, load_cast
from dom.bench.checks.core import Sample, score_sample

LAN = "http://home:8080/v1"
MODEL = "bench-candidate"
EFFORTS = ("low", "high")
PROSE = "sure thing, all sorted"  # an answer that is not Dom's JSON: malformed every time
PROSE_DRIVERS = ("turn", "tool_fit", "composed")
TURN_DRIVERS = ("turn", "tool_fit")  # a tool they cover must also be called


def scripted_settings(workdir: Path, template: Path | None = None, *, script: str | None = "scripted",
                      replies: list[Reply] | None = None, **over) -> Settings:
    values = dict(
        cast=load_cast(), workdir=Path(workdir), base_url=LAN, model=MODEL, key_env="MODEL_API_KEY", key="bench-key",
        efforts=EFFORTS, template=template, script=script, replies=replies, live=unreachable,
    )
    return Settings(**{**values, **over})


def unreachable() -> httpx.AsyncBaseTransport:
    """The live side of an offline test: a server that never answers."""
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline test: no live server", request=request)

    return httpx.MockTransport(refuse)


def section_ids(section: str) -> list[str]:
    return [case.id for case in load_cases("full") if case.section == section]


def case_by_id(case_id: str) -> Case:
    return load_cases("full", [case_id])[0]


async def scored(case: Case, settings: Settings) -> dict:
    calls, outcome = await run_case(case, 0, settings)
    return score_sample(Sample(case, "0-0", calls, outcome))


def failures(result: dict) -> list[str]:
    return [f"{check['id']}: {check['reason']}" for check in result["checks"] if not check["pass"]]


def called(calls: list[dict]) -> set[str]:
    """The names of the tools the model called across a case's calls."""
    return {(each.get("function") or {}).get("name") for call in calls
            for each in (call.get("response") or {}).get("tool_calls") or []}


def unobserved(case: Case, calls: list[dict], returns: dict[str, list[str]],
               built: dict[str, list[str]] | None = None) -> set[str]:
    """The ids the case covers that its captured calls do not show (a turn case must also call its tools)."""
    turned = case.driver in TURN_DRIVERS
    return set(case.covers) - coverage.observed(calls, returns=returns, built=built,
                                                called=called(calls) if turned else None)


async def check_case(case_id: str, workdir: Path, template: Path | None = None) -> None:
    case = case_by_id(case_id)
    settings = scripted_settings(workdir / "scripted", template)
    # a prompt helper is observed by what it returned, a tool family by the names it built
    with coverage.record_helpers() as returns, coverage.record_families() as built:
        calls, outcome = await run_case(case, 0, settings)  # a prompt_has miss raises BenchBug
    good = score_sample(Sample(case, "0-0", calls, outcome))
    assert not failures(good), f"{case_id} scripted: {failures(good)}"
    unseen = unobserved(case, calls, returns, built)
    assert not unseen, f"{case_id} covers ids its scripted run never observed: {sorted(unseen)}"
    if case.scripted_bad is not None:
        calls, outcome = await run_case(case, 0, scripted_settings(workdir / "scripted_bad", template, script="scripted_bad"))
        assert not any(call["error"] for call in calls), f"{case_id}: bad control failed in transport"
        bad = score_sample(Sample(case, "0-0", calls, outcome))
        assert failures(bad), f"{case_id}: its scripted_bad replies pass every check"
    if case.driver in PROSE_DRIVERS:
        prose = [Reply(content=PROSE)] * (case.max_calls or 2)
        result = await scored(case, scripted_settings(workdir / "prose", template, replies=prose))
        answered = next(check for check in result["checks"] if check["id"] == "global.model-answered")
        assert not answered["pass"], f"{case_id}: an answer in prose passes global.model-answered"


async def run_section(section: str, workdir: Path, template: Path | None = None) -> None:
    ids = section_ids(section)
    assert ids, f"no {section} cases"
    for case_id in ids:
        await check_case(case_id, Path(workdir) / case_id, template)
