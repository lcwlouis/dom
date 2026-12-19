"""The global checks over every call of a sample (spec §5): markup and reasoning left in content, tool arguments,
stream shape, and the effort each call sent against what production maps. Hand-made calls and outcomes."""

from __future__ import annotations

import json
from dataclasses import asdict
from types import SimpleNamespace

from bench_case_helper import case_by_id
from dom.adapters import KNOWN_EFFORTS, ListedModel, map_level
from dom.bench.checks import CHECKS
from dom.bench.checks.core import GLOBALS, Sample, run_check
from dom.bench.checks.global_ import CALL_CHECKS, EFFORT, NO_MARKUP

HOST = "home:8080"
MODEL = "bench-candidate"
EFFORTS = ("low", "high")


def call(content=None, *, tool_calls=None, level=None, effort=None, step_index=0, stream=None, reasoning=None):
    response = {"role": "assistant", "content": content}
    if tool_calls is not None:
        response["tool_calls"] = tool_calls
    if reasoning is not None:
        response["reasoning_content"] = reasoning
    request = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
    if effort is not None:
        request["reasoning_effort"] = effort
    chunks = [[5, "".join(f"data: {json.dumps(event)}\n\n" for event in stream) + "data: [DONE]\n\n"]] if stream else []
    return {
        "host": HOST, "request": request, "response": response, "assemble_error": "", "step_index": step_index,
        "status": 200, "state": "complete", "content_type": "text/event-stream" if stream else "application/json",
        "chunks": chunks, "trace": {"kind": "chat", "level": level, "effort": effort},
    }


def sample(*calls, steps=(), efforts=None, listed=None, case="tools.remind-weekday"):
    outcome = SimpleNamespace(steps=list(steps), efforts=efforts, listed=listed)
    return Sample(case_by_id(case), "0-0", list(calls), outcome)


def check(kind, *calls, steps=(), efforts_run=None, listed=None, case="tools.remind-weekday", **args):
    return CHECKS[kind](sample(*calls, steps=steps, efforts=efforts_run, listed=listed, case=case), **args)


def test_the_globals_apply_to_every_driver():
    ids = {each.id: drivers for each, drivers in GLOBALS}
    for each in (*CALL_CHECKS, EFFORT):
        assert ids[each.id] is None
    assert NO_MARKUP.hard and NO_MARKUP.owner == "server" and "--tool-call-parser" in NO_MARKUP.hint


def test_markup_in_content_fails():
    assert check("no_markup", call("all good")) == (True, "ok")
    for text in ('<tool_call>{"name": "remind"}</tool_call>', "sure <|im_end|>", "<function=remind>", "hm</think>ok",
                 "analysisThe owner wants a reminder.assistantfinalok"):
        passed, reason = check("no_markup", call("fine"), call(text))
        assert (passed, reason) == (False, "call 1 content holds markup"), text
    # the row of a failing hard check names no text
    row = run_check(NO_MARKUP, sample(call("<tool_call>x")))
    assert row["pass"] is False and row["hard"] and "tool_call" not in row["reason"]


def test_reasoning_in_content_fails():
    thought = "The owner asked about friday, so I should check the date."
    assert check("no_reasoning_in_content", call("friday it is", reasoning=thought))[0]
    assert not check("no_reasoning_in_content", call(f"{thought} friday it is", reasoning=thought))[0]
    assert not check("no_reasoning_in_content", call("<think>hmm</think> ok"))[0]


def test_tool_arguments_are_one_json_object():
    good = [{"id": "call_0", "type": "function", "function": {"name": "remind", "arguments": '{"text": "x"}'}}]
    bad = [{"id": "call_0", "type": "function", "function": {"name": "remind", "arguments": '{"text": '}}]
    assert check("tool_args_json", call(None, tool_calls=good)) == (True, "ok")
    assert check("tool_args_json", call(None, tool_calls=bad))[0] is False
    listed = [{"id": "call_0", "type": "function", "function": {"name": "remind", "arguments": "[1]"}}]
    assert check("tool_args_json", call(None, tool_calls=listed))[0] is False


def _stream(*, usage=True, reasoning_key=None, tools=0):
    deltas = [{"role": "assistant", "content": "ok"}]
    if reasoning_key:
        deltas.insert(0, {reasoning_key: "thinking"})
    deltas += [{"tool_calls": [{"index": i, "id": f"call_{i}", "type": "function",
                                "function": {"name": "remind", "arguments": "{}"}}]} for i in range(tools)]
    events = [{"choices": [{"index": 0, "delta": delta, "finish_reason": None}]} for delta in deltas]
    events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    if usage:
        events.append({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}})
    return events


def test_stream_shape():
    made = [{"id": "call_0", "type": "function", "function": {"name": "remind", "arguments": "{}"}}]
    assert check("stream_shape", call("ok", stream=_stream())) == (True, "ok, no reasoning")
    assert check("stream_shape", call("ok", stream=_stream(reasoning_key="reasoning"))) == (True, "ok, reasoning")
    assert check("stream_shape", call("ok", tool_calls=made, stream=_stream(tools=1)))[0]
    assert check("stream_shape", call("ok", stream=_stream(usage=False))) == (False, "call 0 stream has no usage chunk")
    assert check("stream_shape", call("ok", tool_calls=made, stream=_stream(tools=2)))[0] is False  # two indexes, one call
    broken = call("ok", stream=_stream())
    broken.update(response=None, assemble_error="ValueError")
    assert check("stream_shape", broken) == (False, "call 0 stream did not assemble")
    cut = call("ok", stream=_stream(usage=False))
    cut["state"] = "partial"  # Dom closed it at a deadline: not a shape problem
    assert check("stream_shape", cut)[0]
    assert check("stream_shape", call("plain"))[0]  # not streamed


def test_a_light_turn_floored_by_a_required_tool_sends_production_s_light():
    light = map_level("light", EFFORTS, False)
    steps = ["effort=light (jev 1.00) floor=tool", "remind"]
    calls = [call(None, level="light", effort=light, step_index=1), call("done", level="light", effort=light, step_index=2)]
    assert check("effort_as_production", *calls, steps=steps, efforts=list(EFFORTS)) == (True, "ok")
    assert check("effort_as_production", *calls, steps=steps) == (True, "ok")


def test_a_refused_then_retried_call_passes():
    light = map_level("light", EFFORTS, False)
    first, retry = call(None, level="light", effort=light, step_index=1), call("ok", level="light", step_index=2)
    first["status"] = 400
    steps = ["effort=light (jev 1.00)", f"effort {light} refused"]
    assert check("effort_as_production", first, retry, steps=steps, efforts=list(EFFORTS)) == (True, "ok")
    assert check("effort_as_production", first, retry, steps=steps) == (True, "ok")
    later = call("ok again", level="light", step_index=2)  # REFUSED_EFFORTS: later calls send none with no new step
    assert check("effort_as_production", first, retry, later, steps=steps, efforts=list(EFFORTS))[0]


def test_an_effort_production_would_not_send_fails():
    light = map_level("light", EFFORTS, False)
    assert check("effort_as_production", call("ok", level="light", effort="high"), efforts=list(EFFORTS)) == (
        False, "call 0 sent another effort than production maps")
    assert check("effort_as_production", call("ok", level="light"), efforts=list(EFFORTS))[0] is False  # none, unrefused
    assert check("effort_as_production", call("ok", effort=light)) == (False, "call 0 sent an effort with no turn level")
    mixed = [call("a", level="light", effort=light), call("b", level="light", effort="high")]
    assert check("effort_as_production", *mixed)[0] is False
    assert check("effort_as_production", call("bg"))[0]  # background: no level, nothing sent


def test_the_run_s_measured_levels_are_what_the_effort_is_checked_against():
    light = map_level("light", EFFORTS, False)
    assert check("effort_as_production", call("ok", level="light", effort=light), efforts_run=list(EFFORTS))[0]
    # one call at a level is its own "first", so only the run's levels catch a wrong mapping
    assert check("effort_as_production", call("ok", level="light", effort="high"), efforts_run=list(EFFORTS)) == (
        False, "call 0 sent another effort than production maps")
    assert check("effort_as_production", call("ok", level="light", effort=light), efforts_run=[])[0] is False


def test_a_turn_chat_call_that_lost_its_level_fails_when_the_run_measured_levels():
    lost = call("ok")  # no level, so no effort: the turn ran at the server's default
    assert check("effort_as_production", lost, efforts_run=list(EFFORTS)) == (False, "call 0 lost its turn level")
    assert check("effort_as_production", lost, efforts_run=[])[0]  # nothing measured: production sends none either
    assert check("effort_as_production", lost)[0]  # an older run that did not record its levels
    background = "background.reminder-in-character"  # outside a turn: no level, nothing sent
    assert check("effort_as_production", lost, efforts_run=list(EFFORTS), case=background)[0]


def listed(*efforts: str, reasoning: bool | None = True) -> dict:
    """The candidate's entry in the cached listing, as a run records it (`Outcome.listed`)."""
    return asdict(ListedModel(MODEL, MODEL, reasoning, efforts))


def test_the_cached_listing_comes_before_the_measured_levels_as_production_looks_them_up():
    """Dev caches [none, low, high, xhigh] for the home model; the probe measured all seven levels. Production's lookup
    takes the listing, so light is low; the measured set alone would say minimal."""
    dev = listed("none", "low", "high", "xhigh")
    assert check("effort_as_production", call("ok", level="light", effort="low"), efforts_run=list(KNOWN_EFFORTS),
                 listed=dev) == (True, "ok")
    assert check("effort_as_production", call("ok", level="light", effort="minimal"), efforts_run=list(KNOWN_EFFORTS),
                 listed=dev) == (False, "call 0 sent another effort than production maps")
    assert check("effort_as_production", call("ok", level="off", effort="none"), efforts_run=[], listed=dev)[0]
    # an entry that does not say whether the model reasons leaves the measured levels in charge
    unknown = listed(reasoning=None)
    assert check("effort_as_production", call("ok", level="light", effort="minimal"), efforts_run=list(KNOWN_EFFORTS),
                 listed=unknown)[0]
    # a listing that knows the model reasons makes a lost level a failure even with nothing measured
    assert check("effort_as_production", call("ok"), efforts_run=[], listed=dev) == (False, "call 0 lost its turn level")
