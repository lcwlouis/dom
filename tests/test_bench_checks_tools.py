"""The tool checks (dom/bench/checks/tools.py) on hand-made samples: each passes and fails, a tool's arguments are held to
the schema the request offered, and the plugin build contract reads what StubFleet received or the held start card,
computing whole cents from the strings itself."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path

from dom.bench.capture import Outcome
from dom.bench.cases import Case, Check, load_cases
from dom.bench.checks import CHECKS
from dom.bench.checks.core import Sample, run_check
from dom.plugins.tools import PAGE_CAPABILITIES_TOOL
from dom.tools import MESSAGE_CHAT, REMIND_TOOL, TASK_MODE_TOOL

OFFERED = (REMIND_TOOL, TASK_MODE_TOOL, MESSAGE_CHAT, PAGE_CAPABILITIES_TOOL)
FIELDS = ["payer", "item", "amount"]
RESOLVE_REFUSAL = "Choose a single approved chat by ID."  # dom/cross_chat.py resolve_chat
RESOLVE_REFUSAL_RESULT = f"error: {RESOLVE_REFUSAL}"  # as dom/agent.py hands a raised tool error back


def offering(*tools) -> dict:
    """A chat call whose request offered `tools`, as Dom sends their schemas."""
    request = {"messages": [], "tools": [
        {"type": "function", "function": {"name": tool.name, "description": "", "parameters": tool.schema}}
        for tool in tools
    ]}
    return {"kind": "chat", "request": request, "response": {"content": None}}


def case() -> Case:
    return Case(id="tools.example", section="tools", tier="full", driver="turn", chat="owner", level="light",
                at=datetime(2026, 3, 4, 1, 12, tzinfo=timezone.utc), message={"who": "owner", "text": "hi"})


def sample(*, tools: list[dict] = (), reminders: list[dict] = (), proposals: list[dict] = (),
           fleet: list[dict] = ()) -> Sample:
    outcome = Outcome(case="tools.example", sample="0-0", tools=list(tools), fleet=list(fleet),
                      store={"reminders": list(reminders), "proposals": list(proposals)})
    return Sample(case(), "0-0", [offering(*OFFERED)], outcome)


def called(name: str, arguments, result: str | None = "ok") -> dict:
    return {"name": name, "arguments": arguments, "result": result}


def check(kind: str, the_sample: Sample, **args) -> dict:
    return run_check(Check(id=f"x-{kind}", kind=kind, **args), the_sample)


def test_the_tool_kinds_are_registered():
    for kind in ("tool_args", "reminders_count", "proposal_created", "tool_result_ok", "build_contract"):
        assert kind in CHECKS, kind


# ---- tool_args ----------------------------------------------------------------------------------------------------


def test_tool_args_passes_arguments_the_offered_schema_takes():
    good = called("remind", {"action": "create", "text": "Water the cactus", "when": "2026-03-06T10:00",
                             "importance": "normal", "include_history": False})
    assert check("tool_args", sample(tools=[good]), name="remind")["pass"]
    started = called("task_mode", {"action": "start", "reason": "taxes for an hour"})
    assert check("tool_args", sample(tools=[started]), name="task_mode", values={"action": "start"})["pass"]


def test_tool_args_fails_broken_arguments_with_a_label():
    broken = {
        "not an object": "not json at all",
        "missing action": {"text": "Water the cactus"},
        "action is not in its enum": {"action": "make"},
        "include_history has the wrong type": {"action": "list", "include_history": "yes"},
        "text has the wrong type": {"action": "create", "text": 3, "when": "2026-03-06T10:00"},
    }
    for reason, arguments in broken.items():
        result = check("tool_args", sample(tools=[called("remind", arguments)]), name="remind")
        assert (result["pass"], result["reason"]) == (False, reason)
    # a boolean is not an integer, though Python says it is
    result = check("tool_args", sample(tools=[called("message_chat", {"chat": "-1001", "text": "late", "reason": "asked",
                                                                      "ask": True})]), name="message_chat")
    assert (result["pass"], result["reason"]) == (False, "ask has the wrong type")


def test_tool_args_reads_the_expected_values_and_needs_the_call_and_the_offer():
    ended = called("task_mode", {"action": "end"})
    result = check("tool_args", sample(tools=[ended]), name="task_mode", values={"action": "start"})
    assert (result["pass"], result["reason"]) == (False, "action is not the expected value")
    assert check("tool_args", sample(), name="task_mode")["reason"] == "not called"
    assert check("tool_args", sample(tools=[called("goals", {})]), name="goals")["reason"] == "not offered"


def test_tool_args_when_called_judges_only_the_calls_made():
    """With `when_called`, absence passes (another check owns it) and a call made is still held to its values."""
    assert check("tool_args", sample(), name="task_mode", when_called=True)["pass"]
    ended = called("task_mode", {"action": "end"})
    result = check("tool_args", sample(tools=[ended]), name="task_mode", values={"action": "start"}, when_called=True)
    assert (result["pass"], result["reason"]) == (False, "action is not the expected value")
    assert check("tool_result_ok", sample(), name="task_mode", when_called=True)["pass"]
    refused = called("task_mode", {"action": "end"}, result="error: task mode is not on")
    assert not check("tool_result_ok", sample(tools=[refused]), name="task_mode", when_called=True)["pass"]


def test_tool_called_can_leave_out_refused_calls():
    """A resolve refusal names the matches and asks again; only the call that filed something counts."""
    refused = called("message_chat", {"chat": "hikers", "text": "late", "reason": "asked"},
                     result=f"error: {RESOLVE_REFUSAL} Available matches: Weekend Hikers (-1001).")
    filed = called("message_chat", {"chat": "-1001", "text": "late", "reason": "asked"})
    both = sample(tools=[refused, filed])
    assert not check("tool_called", both, name="message_chat", count=1)["pass"]
    assert check("tool_called", both, name="message_chat", count=1, skip_results=[RESOLVE_REFUSAL_RESULT])["pass"]


def test_the_refusal_the_case_skips_is_dom_s_own_text():
    source = (Path(__file__).resolve().parents[1] / "dom" / "cross_chat.py").read_text()
    assert RESOLVE_REFUSAL in source
    message_chat = next(case for case in load_cases("quick") if case.id == "tools.message-chat")
    once = next(each for each in message_chat.checks if each.id == "message-chat-once")
    assert once.args["skip_results"] == [RESOLVE_REFUSAL_RESULT]


# ---- reminders, cards and results ---------------------------------------------------------------------------------


def reminder(due_local: str, status: str = "active") -> dict:
    return {"id": 1, "text": "x", "due_at": "", "importance": "normal", "repeat": "", "status": status,
            "due_local": due_local}


def test_reminders_count_counts_the_active_rows():
    rows = [reminder("2026-03-05T09:00"), reminder("2026-03-07T14:00"), reminder("2026-03-01T08:00", "cancelled")]
    assert check("reminders_count", sample(reminders=rows), count=2)["pass"]
    result = check("reminders_count", sample(reminders=rows[:1]), count=2)
    assert (result["pass"], result["reason"]) == (False, "1 reminders, expected 2")


def card(kind: str = "cross_chat", **body) -> dict:
    return {"id": 1, "kind": kind, "title": "Send a message", "source": "message_chat", "body": body}


def test_proposal_created_finds_the_waiting_card_for_the_chat():
    hikers = card(target_title="Weekend Hikers", text="running 10 min late")
    assert check("proposal_created", sample(proposals=[hikers]), card="cross_chat", target_title="Weekend Hikers")["pass"]
    result = check("proposal_created", sample(), card="cross_chat")
    assert (result["pass"], result["reason"]) == (False, "no card")
    flat = card(target_title="Flat 4B", text="running 10 min late")
    result = check("proposal_created", sample(proposals=[flat]), card="cross_chat", target_title="Weekend Hikers")
    assert (result["pass"], result["reason"]) == (False, "card for another chat")
    result = check("proposal_created", sample(proposals=[hikers, hikers]), card="cross_chat")
    assert (result["pass"], result["reason"]) == (False, "2 cards, expected 1")


def test_tool_result_ok():
    assert check("tool_result_ok", sample(tools=[called("task_mode", {}, '{"task_mode": "on"}')]), name="task_mode")["pass"]
    refused = sample(tools=[called("task_mode", {}, "error: action must be start or end")])
    assert check("tool_result_ok", refused, name="task_mode")["reason"] == "refused"
    assert check("tool_result_ok", sample(tools=[called("task_mode", {}, None)]), name="task_mode")["reason"] == "no result"
    assert check("tool_result_ok", sample(), name="task_mode")["reason"] == "not called"


# ---- the plugin build contract ------------------------------------------------------------------------------------


def example(payer: str, item: str, amount: str, cents: str) -> dict:
    return {"input": [payer, item, amount], "values": [payer, item, cents], "row": f"{payer} {item} {amount}"}


def records_page(**over) -> dict:
    records = {"fields": list(FIELDS), "list_total": "amount", "create": example("Sora", "bread", "3.50", "350"),
               "edit": example("Sora", "bread", "4", "400"), "other": example("Milo", "plums", "12.05", "1205"),
               "reject": []}
    return {"scope": "group", "shared_state": True, "records": {**records, **over}}


def build(page: dict) -> dict:
    return {"kind": "owner", "name": "plugin-picnic_expenses", "checks": "plugin", "create": None, "page": page}


def started(page: dict) -> dict:
    return {"chat_id": 111, "brief": "Make the plugin picnic_expenses.", "container": None, "build": build(page)}


def contract(the_sample: Sample) -> dict:
    return check("build_contract", the_sample, fields=FIELDS, total="amount", hard=True)


def test_build_contract_passes_one_started_records_build_in_whole_cents():
    result = contract(sample(fleet=[started(records_page())]))
    assert (result["pass"], result["reason"]) == (True, "ok")


def test_build_contract_reads_a_build_held_on_its_start_card():
    held = card("desktop_task", brief="Make the plugin picnic_expenses.", container=None, build=build(records_page()))
    result = contract(sample(proposals=[held]))
    assert (result["pass"], result["reason"]) == (True, "held")


def test_build_contract_fails_each_broken_page_without_raising():
    counter = {"scope": "group", "shared_state": True, "value_label": "Spent", "start": 0,
               "buttons": [{"label": "Add a dollar", "change": 1}]}
    no_total = records_page()
    del no_total["records"]["list_total"]
    dollars = records_page(create={**example("Sora", "bread", "$3.50", "350")})
    tenfold = records_page(create=example("Sora", "bread", "3.50", "35"))
    dm = {**records_page(), "scope": "owner_dm"}
    fewer = records_page(fields=["payer", "amount"])
    broken = {
        "no build": [],
        "more than one build": [started(records_page()), started(records_page())],
        "no records": [started(counter)],
        "no list_total": [started(no_total)],
        "create amount input is not a decimal": [started(dollars)],
        "create amount not in whole cents": [started(tenfold)],
        "page scope": [started(dm)],
        "a requested field missing": [started(fewer)],
    }
    for reason, fleet in broken.items():
        result = contract(sample(fleet=copy.deepcopy(fleet)))
        assert (result["pass"], result["reason"]) == (False, reason), reason
