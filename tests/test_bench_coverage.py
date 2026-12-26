"""The coverage gate (spec §9.2): every model-facing surface of `dom/` is covered by a bench case or exempt with a
reason; no claim or exemption names an id that does not exist, and none is stale; none is still pending on the full
tier, which covers what it claims; and the registries find what the code holds today. Each case's claims are checked
as observed by its section's sync test (tests/bench_case_helper.py), the probes' claims here."""

from __future__ import annotations

import inspect

import pytest

import bench_case_helper
from bench_case_helper import check_case
from dom.bench import cli, coverage
from dom.bench.cases import load_cases
from dom.bench.drivers import probes
from dom.llm import ChatClient, FallbackClient
from test_bench_probes import Server, run


def test_every_model_facing_surface_is_covered_or_exempt():
    missing = coverage.uncovered(load_cases("full"), coverage.load_exemptions())
    assert not missing, "add a bench case or an exemption with a reason: " + ", ".join(sorted(missing))


def test_no_stale_or_short_exemption():
    exempt, known = coverage.load_exemptions(), set(coverage.registry())
    claimed = coverage.claimed(load_cases("full"))
    assert not claimed - known, f"covers names unknown ids: {sorted(claimed - known)}"
    assert not set(exempt) - known, f"exempt names unknown ids: {sorted(set(exempt) - known)}"
    assert not claimed & set(exempt), f"covered and exempt (delete the exemption): {sorted(claimed & set(exempt))}"
    short = sorted(each for each, reason in exempt.items() if len(reason) < coverage.MIN_REASON)
    assert not short, f"an exemption needs a reason of {coverage.MIN_REASON} characters: {short}"


def test_no_exemption_is_pending_on_the_full_tier():
    pending = sorted(each for each, reason in coverage.load_exemptions().items() if "full tier" in reason)
    assert not pending, f"the full tier is built: cover these with a case or give a lasting reason: {pending}"


def test_an_unobservable_prompt_is_exempt_and_an_ambiguous_one_is_exempt_but_one():
    exempt, found = coverage.load_exemptions(), coverage.prompts()
    unobservable = sorted(each for each, prompt in found.items() if not prompt.observable and each not in exempt)
    assert not unobservable, f"no static segment of {coverage.OBSERVABLE} characters, so exempt it: {unobservable}"
    for group in coverage.ambiguous(found):
        assert len([each for each in group if each not in exempt]) <= 1, f"ambiguous: merge or exempt one of {group}"


def test_same_name_tools_are_told_apart():
    assert coverage.indistinct(coverage.tools()) == [], "same-name tools with no schema hash: make one readable"


def test_cases_registry_flag_prints_the_ids(capsys):
    assert cli.main(["bench", "cases", "--registry"]) == 0
    printed = capsys.readouterr().out.split()
    assert printed == coverage.registry()
    assert {"kind:chat", "tool:remind@dom/tools.py::REMIND_TOOL", "desktop-tool:browse"} <= set(printed)


def test_client_methods_are_pinned():
    public = {name for cls in (ChatClient, FallbackClient)
              for name, value in vars(cls).items() if inspect.iscoroutinefunction(value) and not name.startswith("_")}
    assert public == set(coverage.CLIENT_METHODS), "a model-call method changed: update coverage.CLIENT_METHODS"


def test_unknown_model_request_kind_is_caught(tmp_path):
    (root := tmp_path / "dom").mkdir()
    (root / "chatty.py").write_text(
        "from dom.usage import model_request\n\n"
        "async def go(client):\n"
        "    with model_request('chat', 1, None):\n"
        "        await client.complete([], [])\n"
        "    with model_request('gossip', 1, None):\n"
        "        await client.complete([], [])\n"
    )
    assert coverage.unknown_kinds(root) == ["dom/chatty.py:6 gossip"]
    assert coverage.unknown_kinds() == []


def test_known_ids_today():
    assert any(i.startswith("call:dom/reminders.py::Reminders._in_character#") for i in coverage.calls())
    assert any(i.startswith("call:dom/web/shared.py::soul_chat.ask#") for i in coverage.calls())
    assert len([i for i in coverage.tools() if i.startswith("tool:files@")]) == 2
    assert {"prompt:dom/agent.py::style_request", "prompt:dom/agent.py::media_promise_request"} <= set(coverage.prompts())
    files = [site.schema_hash for each, site in coverage.tools().items() if each.startswith("tool:files@")]
    assert None not in files and len(set(files)) == 2  # told apart by schema
    booking = [site.schema_hash for each, site in coverage.tools().items() if each.startswith("tool:booking@")]
    assert len(booking) == 2 and None not in booking and len(set(booking)) == 2  # schemas read in their module
    assert {f"tool:coding_{name}@dom/t3/tools.py::TOOLS" for name in ("overview", "thread", "search", "send")} <= set(
        coverage.tools())
    assert "tool-family:dom/plugins/tools.py::_tool#1" in coverage.tools()  # a plugin's tool: its name is computed
    assert set(coverage.kinds()) >= {"kind:chat", "kind:memory", "kind:assistant", "kind:job"}


def test_a_stack_line_maps_to_one_call():
    calls = coverage.calls()
    complete = calls["call:dom/agent.py::run_turn.complete#3"]
    assert coverage.call_at("dom/agent.py", "run_turn.complete", complete.start, calls) == complete.id
    measure = calls["call:dom/effort.py::measure#1"]  # the request it built is posted lines later
    assert measure.builds
    assert coverage.call_at("dom/effort.py", "measure", measure.end + 3, calls) == measure.id
    assert coverage.call_at("dom/agent.py", "run_turn", 1, calls) is None


async def test_the_probes_observe_what_they_cover(tmp_path, bench_template, monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "bench-key")
    with coverage.record_helpers() as returns:
        result = await run(tmp_path, bench_template, Server())
    unseen = set(probes.PROBE_COVERS) - coverage.observed(result.calls, returns=returns)
    assert not unseen, f"the probes claim ids they never observed: {sorted(unseen)}"


async def test_a_claim_the_case_never_observes_fails_its_sync_test(tmp_path, bench_template, monkeypatch):
    case = bench_case_helper.case_by_id("chat.owner-banter-off")
    claims = ["call:dom/agent.py::run_turn.complete#1", "prompt:dom/agent.py::style_request",
              "tool:remind@dom/tools.py::REMIND_TOOL"]  # the escalation call, a repair helper, a tool offered not called
    wrong = case.model_copy(update={"covers": [*case.covers, *claims]})
    monkeypatch.setattr(bench_case_helper, "case_by_id", lambda _: wrong)
    with pytest.raises(AssertionError, match="never observed") as raised:
        await check_case(case.id, tmp_path, bench_template)
    assert all(claim in str(raised.value) for claim in claims)


def test_one_time_reminder_coverage_requires_the_exact_create_schema_and_a_call():
    from dom.tools import REMIND_TOOL, reminder_create_schema

    tool = reminder_create_schema(REMIND_TOOL.openai_schema())
    calls = [{"request": {"tools": [tool]}}]
    site = "tool:remind@dom/tools.py::REMIND_TOOL"
    assert site in coverage.observed(calls, called={"remind"})
    assert site not in coverage.observed(calls, called=set())
    tool["function"]["parameters"]["required"].remove("when")
    assert site not in coverage.observed(calls, called={"remind"})


def test_streamed_draft_coverage_requires_the_exact_wire_schema():
    from dom.plugins.draft_stream import streamable
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL

    tool = streamable(DRAFT_PLUGIN_TOOL.openai_schema())
    calls = [{"request": {"tools": [tool]}}]
    site = "tool:draft_plugin@dom/plugins/tools.py::DRAFT_PLUGIN_TOOL"
    assert site in coverage.observed(calls, called={"draft_plugin"})
    assert site not in coverage.observed(calls, called=set())
    tool["function"]["parameters"]["properties"]["page"]["description"] = "different"
    assert site not in coverage.observed(calls, called={"draft_plugin"})
