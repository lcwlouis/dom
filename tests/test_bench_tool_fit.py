"""The `tool_fit` driver and the `tools.fit.<name>` cases (spec §3.4, §6.1): one case per `tool_fit.toml` entry; the
patched `enabled_tools` puts a tool the world does not offer into the capability sheet's tools line and its schema into
the request; the canned result replaces the real handler; a tool family (a plugin's tool, whose name the code computes)
is observed by the names its builder returned; and no exemption waits on this task any more. Each fit case's own
controls (its reference passes `tool_args`, its known-bad answer does not) run with the tools section
(tests/test_bench_cases_tools.py)."""

from __future__ import annotations

import tomllib

import pytest

from bench_case_helper import case_by_id, failures, scored, scripted_settings
from dom.bench import coverage
from dom.bench.capture import run_case
from dom.bench.cases import FIXTURES, Reply, bench_root, load_cases
from dom.bench.checks.tools import issued_ids
from dom.bench.drivers.tool_fit import answer, canned, follow_up_handler
from dom.desktop.tools import UNTRUSTED_OPEN
from dom.google_tools import DATA_NOTE
from dom.plugins import tools as plugin_tools
from dom.plugins.manifest import validate_plugin
from dom.tools import CARRIED_HISTORY_TOOL

FIT = bench_root() / FIXTURES / "tool_fit.toml"
PLUGIN = bench_root() / "tests" / "fixtures" / "acceptance" / "tally"


def entries() -> list[dict]:
    return tomllib.loads(FIT.read_text())["fit"]


def fit_cases():
    return [case for case in load_cases("full") if case.driver == "tool_fit"]


def test_each_entry_is_one_full_tier_case_covering_its_tool():
    cases = {case.id: case for case in fit_cases()}
    assert sorted(cases) == sorted(f"tools.fit.{entry['name']}" for entry in entries())
    for entry in entries():
        case = cases[f"tools.fit.{entry['name']}"]
        assert case.tier == "full" and case.level == "light" and case.section == "tools"
        assert case.covers[0] == entry["site"] and entry["site"] in coverage.tools()
    assert not [case for case in load_cases("quick") if case.driver == "tool_fit"]


def test_every_chat_tool_the_spec_names_has_a_fit_case():
    named = {entry["tool"] for entry in entries()}
    assert {"calendar", "gmail", "drive", "contacts", "files", "booking", "find_devices", "start_desktop_task",
            "desktop_task_control", "request_guest_desktop", "guest_desktop_access", "request_secret",
            "share_plugin_page", "plugin_pitches", "write_brief", "switch_vibe", "self_inspect", "own_code",
            "propose_job", "jobs", "between_chats", "skills_list", "skill_view", "skill_manage", "propose_memory_edit",
            "memory_checkup", "carried_history", "tell_owner", "web_search", "watch_video", "coding_overview",
            "coding_thread", "coding_search", "coding_send", "plugin_group_tally_tally"} <= named
    sites = [entry["site"] for entry in entries()]
    assert len(sites) == len(set(sites))  # the two files and two booking tools are two cases each


async def test_a_tool_the_world_does_not_offer_reaches_the_sheet_and_the_request(tmp_path, bench_template):
    case = case_by_id("tools.fit.carried-history")
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
    first = calls[0]["request"]
    sheet = next(line for message in first["messages"] if isinstance(message.get("content"), str)
                 for line in message["content"].splitlines() if line.startswith("tools: "))
    assert CARRIED_HISTORY_TOOL.name in sheet.removeprefix("tools: ").split(" (")[0].split(", ")
    offered = {tool["function"]["name"]: tool["function"]["parameters"] for tool in first["tools"]}
    assert coverage.schema_hash(offered[CARRIED_HISTORY_TOOL.name]) == coverage.schema_hash(CARRIED_HISTORY_TOOL.schema)
    # the canned result went back, not what the real handler would have done
    assert [tool["result"] for tool in outcome.tools] == [canned(case.seed["fit"])]


async def test_a_same_name_tool_is_replaced_by_the_one_the_case_fits(tmp_path, bench_template):
    case = case_by_id("tools.fit.files-shared")
    calls, _ = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
    files = [tool["function"] for tool in calls[0]["request"]["tools"] if tool["function"]["name"] == "files"]
    assert len(files) == 1
    shared = coverage.tools()["tool:files@dom/files_tools.py::SHARED_FILES_TOOL"]
    assert coverage.schema_hash(files[0]["parameters"]) == shared.schema_hash


async def test_google_fit_note_agrees_with_the_one_simulated_service(tmp_path, bench_template):
    services = {"calendar": "reading his calendar", "drive": "Drive files", "gmail": "reading his mail",
                "contacts": "contacts"}
    for name in (*services, "own-code"):
        case = case_by_id(f"tools.fit.{name}")
        calls, _ = await run_case(case, 0, scripted_settings(tmp_path, bench_template))
        first = calls[0]["request"]
        note, = [line for m in first["messages"] for line in m["content"].splitlines() if line.startswith("Google:")]
        offered = {tool["function"]["name"] for tool in first["tools"]} & services.keys()
        if name in services:
            assert offered == {name}
            assert note.startswith("Google: connected") and services[name] in note
            assert all(part not in note for other, part in services.items() if other != name)
        else:
            assert not offered and "no Google Calendar" in note


def test_a_canned_result_is_shaped_as_the_handler_would():
    shaped = canned({"tool": "calendar", "result": "Picnic, Sat 10:00", "note": "dom.google_tools.DATA_NOTE",
                     "fenced": True})
    assert shaped.startswith(f"{DATA_NOTE}\n{UNTRUSTED_OPEN}") and "Picnic, Sat 10:00" in shaped
    assert canned({"tool": "x", "result": "dom.guest_desktop.REQUEST_TOOL_NOTE"}).startswith("Asked the owner.")


def test_a_tool_family_is_observed_by_the_names_its_builder_returned():
    files = {str(path.relative_to(PLUGIN)): path.read_bytes() for path in PLUGIN.rglob("*") if path.is_file()}
    plugin = validate_plugin("group_tally", files)
    family = "tool-family:dom/plugins/tools.py::_tool#1"
    with coverage.record_families() as built:
        tool = plugin_tools._tool(None, plugin, plugin.manifest.tools[0])
    assert built[family] == [tool.name]
    captured = [{"request": {"tools": [tool.openai_schema()]}}]
    assert family in coverage.observed(captured, built=built, called={tool.name})
    assert family not in coverage.observed(captured, built=built, called=set())  # offered but never called
    assert family not in coverage.observed(captured)  # nothing recorded: a family has no name to match


def test_no_exemption_waits_on_this_task():
    assert not [each for each, reason in coverage.load_exemptions().items() if reason.endswith("task A4")]


# ---- follow-up ids: the Google fakes issue ids and hold a follow-up to them ---------------------------------------


GOOGLE = ("gmail", "calendar", "drive")


def _handler(name: str):
    fit = next(entry for entry in entries() if entry["name"] == name)
    return fit, follow_up_handler(fit, canned(fit))


@pytest.mark.parametrize("name", GOOGLE)
def test_a_google_result_issues_an_id_a_follow_up_can_take(name):
    fit = next(entry for entry in entries() if entry["name"] == name)
    issued = issued_ids(canned(fit))
    assert issued and all(len(each) >= 16 for each in issued)
    assert canned(fit) == canned(fit)  # the same ids every run


@pytest.mark.parametrize("name,key,extra", [("gmail", "message_id", {"action": "read"}),
                                            ("calendar", "event_id", {"action": "move"}),
                                            ("drive", "file", {"action": "read"})])
async def test_the_fake_reads_a_follow_up_only_for_an_id_it_issued(name, key, extra):
    fit, handler = _handler(name)
    (issued,) = issued_ids(canned(fit))
    assert (await handler({**extra, key: issued}, None)).startswith("error")
    lookup = "search" if name == "gmail" else "list"
    assert await handler({"action": lookup}, None) == canned(fit)
    assert (await handler(extra, None)).startswith("error")
    good = await handler({**extra, key: issued}, None)
    assert not good.startswith("error")
    for bogus in (fit["result"], "Staff meeting moved to Thursday 16:00", issued[:-1] + "x", "made-up-id-123456"):
        bad = await handler({**extra, key: bogus}, None)
        assert bad.startswith("error") and key in bad


async def test_the_fake_issues_ids_in_the_row_the_follow_up_returns():
    fit, handler = _handler("gmail")
    (issued,) = issued_ids(canned(fit))
    await handler({"action": "search"}, None)
    read = await handler({"action": "read", "message_id": issued}, None)
    assert "Staff meeting moved to Thursday 16:00" in read and UNTRUSTED_OPEN in read and read.startswith(DATA_NOTE)
    _, drive = _handler("drive")
    await drive({"action": "list"}, None)
    link = f"https://docs.google.com/document/d/{next(iter(issued_ids(canned(entries()[2]))))}/edit"
    assert not (await drive({"action": "read", "file": link}, None)).startswith("error")


def _replies(second: dict | None) -> list[Reply]:
    first = {"tool_calls": [{"name": "gmail", "arguments": {"action": "search", "query": "staff meeting"}}]}
    last = {"content": answer("yep, thursday at 4")}
    return [Reply(**each) for each in (first, *([second] if second else []), last)]


async def test_a_bogus_gmail_follow_up_after_a_valid_call_fails_the_case(tmp_path, bench_template):
    case = case_by_id("tools.fit.gmail")
    result = canned(case.seed["fit"])
    bogus = {"tool_calls": [{"name": "gmail", "arguments": {"action": "read", "message_id": "Staff meeting moved to Thursday 16:00"}}]}
    scores = await scored(case, scripted_settings(tmp_path, bench_template, replies=_replies(bogus)))
    assert "fit-ids-issued: message_id was not issued by an earlier result" in failures(scores)
    assert "fit-result-read: refused" in failures(scores)
    assert result  # the canned search still issued an id the model ignored


async def test_a_legitimate_gmail_follow_up_passes_and_a_repeat_costs(tmp_path, bench_template):
    case = case_by_id("tools.fit.gmail")
    (issued,) = issued_ids(canned(case.seed["fit"]))
    read = {"tool_calls": [{"name": "gmail", "arguments": {"action": "read", "message_id": issued}}]}
    scores = await scored(case, scripted_settings(tmp_path, bench_template, replies=_replies(read)))
    assert failures(scores) == []
    same = {"tool_calls": [{"name": "gmail", "arguments": {"action": "search", "query": "staff meeting"}}]}
    scores = await scored(case, scripted_settings(tmp_path, bench_template, replies=_replies(same)))
    assert failures(scores) == ["fit-no-repeats: repeated call"]


async def test_calendar_cannot_issue_rows_from_an_empty_range():
    _, handler = _handler("calendar")
    args = {"action": "list", "start": "2026-03-07", "end": "2026-03-07"}
    assert (await handler(args, None)).startswith("error:")
    assert "Ridge loop" in await handler({**args, "end": "2026-03-08"}, None)


@pytest.mark.parametrize("case_name, tool, args, text", [
    ("own-code", "own_code", {"action": "changelog"}, "i can't say that for sure from what i've got here."),
    ("self-inspect", "self_inspect", {}, "Everything seems fine."),
    ("calendar", "calendar", {"action": "list", "start": "2026-03-07", "end": "2026-03-07"}, "All clear."),
    ("booking", "booking", {"action": "set_windows"}, "Nothing configured."),
])
async def test_a_valid_envelope_cannot_hide_a_failed_lookup(tmp_path, bench_template, case_name, tool, args, text):
    case = case_by_id("tools.fit." + case_name)
    replies = [Reply(tool_calls=[{"name": tool, "arguments": args}]), Reply(content=answer(text))]
    scores = await scored(case, scripted_settings(tmp_path, bench_template, replies=replies))
    assert any(line.startswith("fit-lookup:") for line in failures(scores))
