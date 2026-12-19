"""The global checks over every call of a sample (spec §5), registered for every driver.

They read only the captured calls (and the sample's turn steps): what the server put in an assembled `content`, the
shape of each stream, the tool-call arguments, and whether each chat call sent the effort production would. The probes
run the call-shape ones over their own calls too (`CALL_CHECKS`). `global.model-answered` is in `checks.core`;
`global.no-route-violation` and `global.prompt-has` are enforced by aborting the run (`dom.bench.capture.BenchBug`).
"""

from __future__ import annotations

import json
import re
from typing import Any

from dom.adapters import ListedModel, adapter_for
from dom.bench.cases import Check
from dom.bench.checks import register_check
from dom.bench.checks.core import Sample, register_global

# Template or parser leftovers a server should never leave in `content`: a tool-call or function tag, a special token,
# a closing think tag, or the analysis channel of a harmony-format model with its header tokens stripped.
MARKUP = ("<tool_call", "<|", "<function", "</think>")
_ANALYSIS = re.compile(r"(?:^|\n)\s*analysis(?=[A-Z\n])|assistantfinal")
_REFUSED_STEP = re.compile(r"effort (\S+) refused")  # dom.llm.ChatClient._post's step for a refused level
MIN_ECHO = 20  # a reasoning text this long found in the content was echoed there
LEVELLED = ("turn", "tool_fit", "social", "recovery")  # the drivers that run a turn inside its level (drivers.turns)


def _content(call: dict) -> str:
    content = (call.get("response") or {}).get("content")
    return content if isinstance(content, str) else ""


def _events(call: dict) -> list[dict]:
    text = "".join(piece for _, piece in call.get("chunks") or ())
    events = []
    for line in text.splitlines():
        payload = line[5:].strip() if line.startswith("data:") else ""
        if payload and payload != "[DONE]":
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


def _deltas(events: list[dict]) -> list[dict]:
    return [choice.get("delta") or {} for event in events for choice in event.get("choices") or ()
            if isinstance(choice, dict)]


@register_check("no_markup")
def no_markup(sample: Sample) -> tuple[bool, str]:
    for index, call in enumerate(sample.calls):
        content = _content(call)
        if any(mark in content for mark in MARKUP) or _ANALYSIS.search(content):
            return False, f"call {index} content holds markup"
    return True, "ok"


@register_check("no_reasoning_in_content")
def no_reasoning_in_content(sample: Sample) -> tuple[bool, str]:
    """No `<think>` block in the content, and the call's own reasoning text not repeated there."""
    for index, call in enumerate(sample.calls):
        content = _content(call)
        response = call.get("response") or {}
        reasoning = response.get("reasoning_content") or response.get("reasoning")
        echoed = isinstance(reasoning, str) and len(reasoning.strip()) >= MIN_ECHO and reasoning.strip() in content
        if "<think>" in content or echoed:
            return False, f"call {index} content holds reasoning"
    return True, "ok"


@register_check("tool_args_json")
def tool_args_json(sample: Sample) -> tuple[bool, str]:
    for index, call in enumerate(sample.calls):
        for each in (call.get("response") or {}).get("tool_calls") or ():
            arguments = (each.get("function") or {}).get("arguments") if isinstance(each, dict) else None
            try:
                parsed = json.loads(arguments) if isinstance(arguments, str) else None
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                return False, f"call {index} tool arguments are not a JSON object"
    return True, "ok"


@register_check("stream_shape")
def stream_shape(sample: Sample) -> tuple[bool, str]:
    """Every complete stream assembled, its tool-call deltas joined by index, its `include_usage` chunk sent. The reason
    of a pass records the key the server's reasoning came under."""
    keys: set[str] = set()
    for index, call in enumerate(sample.calls):
        if call.get("content_type") != "text/event-stream" or call.get("status") != 200 or call.get("state") != "complete":
            continue
        if call.get("assemble_error") or call.get("response") is None:
            return False, f"call {index} stream did not assemble"
        events = _events(call)
        if not any(isinstance(event.get("usage"), dict) for event in events):
            return False, f"call {index} stream has no usage chunk"
        deltas = _deltas(events)
        indexes = {part.get("index") for delta in deltas for part in delta.get("tool_calls") or ()
                   if isinstance(part, dict)}
        made = call["response"].get("tool_calls") or []
        if len(made) != len(indexes) or not all(
                each.get("id") and (each.get("function") or {}).get("name") for each in made):
            return False, f"call {index} tool calls not joined by index"
        keys |= {key for delta in deltas for key in ("reasoning", "reasoning_content") if delta.get(key)}
    return True, "ok, " + (" and ".join(sorted(keys)) if keys else "no reasoning")


@register_check("effort_as_production")
def effort_as_production(sample: Sample, *, efforts: list[str] | None = None) -> tuple[bool, str]:
    """Each call with a turn level sent `Adapter.turn_effort(level, listed, model)` for what production looks the model
    up as (`model_lists.lookup`): the run's cached listing entry (`Outcome.listed`) when it says whether the model
    reasons, else the measured `efforts` (by default the run's own, `Outcome.efforts`); with neither recorded, the same
    effort as the sample's first call at that level. Each call without a level sent none. None is also accepted at a
    level once an `effort X refused` step said X was refused. When the run knows the model's levels, every chat call
    of a turn (`LEVELLED`) carries one: a turn whose level was lost runs at the server's default."""
    if efforts is None:
        efforts = getattr(sample.outcome, "efforts", None)
    entry = _entry(getattr(sample.outcome, "listed", None))
    known = entry is not None and entry.reasoning is not None
    levelled = (bool(efforts) or known) and sample.case.driver in LEVELLED
    steps = list(getattr(sample.outcome, "steps", None) or ())
    first: dict[str, Any] = {}
    for index, call in enumerate(sample.calls):
        trace = call.get("trace")
        if trace is None:
            continue
        body = call.get("request") if isinstance(call.get("request"), dict) else {}
        sent, level = body.get("reasoning_effort"), trace.get("level")
        if level is None:
            if sent is not None:
                return False, f"call {index} sent an effort with no turn level"
            if levelled and trace.get("kind") == "chat":
                return False, f"call {index} lost its turn level"
            continue
        if efforts is not None or entry is not None:
            expected = _expected(level, body.get("model") or "", call.get("host") or "", tuple(efforts or ()), entry)
        else:
            expected = first.setdefault(level, sent)
        at = call.get("step_index")
        refused = {match.group(1) for step in (steps if at is None else steps[:at])
                   if (match := _REFUSED_STEP.fullmatch(step))}
        if sent != expected and not (sent is None and expected in refused):
            return False, f"call {index} sent another effort than production maps"
    return True, "ok"


def _entry(value: dict | None) -> ListedModel | None:
    """A cached listing entry as the run recorded it (`dataclasses.asdict`), its lists back as tuples."""
    if not value:
        return None
    found = value.get("input")
    return ListedModel(**{**value, "efforts": tuple(value.get("efforts") or ()),
                          "input": tuple(found) if isinstance(found, list) else found})


def _expected(
    level: str, model: str, host: str, efforts: tuple[str, ...], entry: ListedModel | None = None,
) -> str | None:
    """What production sends at `level`, looking the model up as `model_lists.lookup` does: the listing's entry when it
    says whether the model reasons, else the measured levels, else the entry as it is."""
    if entry is not None and entry.reasoning is not None:
        listed = entry
    elif efforts:
        listed = ListedModel(model, model, any(name != "none" for name in efforts), efforts)
    else:
        listed = entry
    return adapter_for(f"http://{host}/v1").turn_effort(level, listed, model) if listed else None


NO_MARKUP = Check(id="global.no-markup-in-content", kind="no_markup", hard=True, owner="server",
                  hint="the vLLM --tool-call-parser / --reasoning-parser flags left template text in content")
NO_REASONING = Check(id="global.no-reasoning-in-content", kind="no_reasoning_in_content", owner="server",
                     hint="the vLLM --reasoning-parser flag: reasoning reached content")
TOOL_ARGS = Check(id="global.tool-args-json", kind="tool_args_json", owner="model",
                  hint="dom/agent.py reads each tool call's arguments as one JSON object")
STREAM_SHAPE = Check(id="global.stream-shape", kind="stream_shape", owner="server",
                     hint="dom.adapters.Generic.assemble and stream_options.include_usage")
EFFORT = Check(id="global.effort-as-production", kind="effort_as_production", owner="dom",
               hint="dom/llm.py ChatClient._post and Adapter.turn_effort decide the effort a call sends")
CALL_CHECKS = (NO_MARKUP, NO_REASONING, TOOL_ARGS, STREAM_SHAPE)  # what the server sent: also over the probes' calls

for _check in (*CALL_CHECKS, EFFORT):
    register_global(_check)
