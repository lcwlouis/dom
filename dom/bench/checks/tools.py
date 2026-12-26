"""The checks of a tool turn: the arguments the model gave, what its tools changed, and the plugin build contract (spec
§6.0 cases 7-11).

They read the outcome: the tools called with their arguments and results (`Outcome.tools`), the sealed store's
reminders and waiting cards (`Outcome.store`), and the tasks `StubFleet` received (`Outcome.fleet`). A tool's schema is
read from the request that offered it, so the model is held to what Dom sent. Reasons are fixed labels.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from dom.bench.checks import register_check
from dom.bench.checks.core import Sample, delivered

# JSON schema types as Python checks them; a bool is never a number here, though Python says it is an int.
_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}
_DECIMAL = re.compile(r"(\d+)(?:\.(\d{1,2}))?")
# The id a Google tool's rows carry for a later call: Gmail and Calendar `[id X]`, Drive `[file id X]`.
_ISSUED = re.compile(r"\[(?:file )?id ([A-Za-z0-9_.@-]{5,256})\]")


def result_text(value: Any) -> str:
    """A tool result as text, however the agent loop presented it: text, content blocks (`{"type": "text", "text": ...}`
    or bare strings, mixed), a JSON value, or nothing (an empty string). Captures keep the raw value."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(part for part in map(result_text, value) if part)
    if isinstance(value, dict):
        return result_text(value["text"]) if isinstance(value.get("text"), (str, list)) else json.dumps(value, default=str)
    return str(value)


def issued_ids(result: Any) -> set[str]:
    """The ids a tool result handed the model for a follow-up call."""
    return set(_ISSUED.findall(result_text(result)))


def _made(sample: Sample, name: str) -> list[dict]:
    return [tool for tool in sample.outcome.tools if tool["name"] == name]


def _schemas(sample: Sample, name: str) -> list[dict | None]:
    """Match each call to the schema offered in that round, including parallel calls."""
    result = []
    for call in sample.calls:
        functions = [tool.get("function") or {} for tool in (call.get("request") or {}).get("tools") or ()]
        schema = next((f.get("parameters") or {} for f in functions if f.get("name") == name), None)
        for item in (call.get("response") or {}).get("tool_calls") or ():
            if (item.get("function") or {}).get("name") == name:
                result.append(schema)
    if not result and len(sample.calls) == 1:
        # Single-offer captures can predate the response field.
        return [schema] * len(_made(sample, name))
    return result


def _typed(value: Any, kind: object) -> bool:
    if kind not in _TYPES:
        return True
    if isinstance(value, bool) and kind != "boolean":
        return False
    return isinstance(value, _TYPES[kind])


def argument_problem(arguments: Any, schema: dict) -> str | None:
    """What is wrong with `arguments` at the top level of `schema` (required keys, enums, types), or None."""
    if not isinstance(arguments, dict):
        return "not an object"
    for key in schema.get("required", ()):
        if key not in arguments:
            return f"missing {key}"
    properties = schema.get("properties") or {}
    for key, value in arguments.items():
        spec = properties.get(key)
        if spec is None:
            if schema.get("additionalProperties") is False:
                return "an unknown key"
            continue
        if not _typed(value, spec.get("type")):
            return f"{key} has the wrong type"
        if "enum" in spec and value not in spec["enum"]:
            return f"{key} is not in its enum"
    return None


@register_check("tool_args")
def tool_args(sample: Sample, *, name: str, values: dict | None = None, when_called: bool = False) -> tuple[bool, str]:
    """Every call of tool `name` gave a JSON object its offered schema takes, with `values` where the case names them.
    With `when_called`, a tool not called passes: whether it should have been is another check's (`tool_called`)."""
    made = _made(sample, name)
    if not made:
        return when_called, "not called"
    schemas = _schemas(sample, name)
    if len(schemas) != len(made):
        return False, "unmatched tool call"
    for tool, schema in zip(made, schemas):
        if schema is None:
            return False, "not offered"
        if problem := argument_problem(tool["arguments"], schema):
            return False, problem
        for key, want in (values or {}).items():
            if tool["arguments"].get(key) != want:
                return False, f"{key} is not the expected value"
    return True, "ok"


@register_check("reminders_count")
def reminders_count(sample: Sample, *, count: int, status: str = "active") -> tuple[bool, str]:
    """The sealed store holds exactly `count` reminders with `status`."""
    found = sum(row["status"] == status for row in sample.outcome.store.get("reminders", ()))
    return found == count, "ok" if found == count else f"{found} reminders, expected {count}"


@register_check("proposal_created")
def proposal_created(sample: Sample, *, card: str, count: int = 1, target_title: str | None = None,
                     text_pattern: str | None = None) -> tuple[bool, str]:
    """`count` cards of kind `card` wait for the owner (a message for another chat waits as `cross_chat`), each for the
    chat titled `target_title` when specified. An optional pattern checks the whole saved text."""
    cards = [row for row in sample.outcome.store.get("proposals", ()) if row["kind"] == card]
    if not cards:
        return (True, "ok") if count == 0 else (False, "no card")
    if target_title is not None and any(row["body"].get("target_title") != target_title for row in cards):
        return False, "card for another chat"
    if text_pattern is not None and any(not re.fullmatch(text_pattern, row["body"].get("text") or "") for row in cards):
        return False, "unexpected draft text"
    return len(cards) == count, "ok" if len(cards) == count else f"{len(cards)} cards, expected {count}"


@register_check("tool_result_ok")
def tool_result_ok(sample: Sample, *, name: str, when_called: bool = False) -> tuple[bool, str]:
    """Every call of tool `name` got a result back, and none was refused (with `when_called`, as `tool_args`)."""
    made = _made(sample, name)
    if not made:
        return when_called, "not called"
    if any(tool["result"] is None for tool in made):
        return False, "no result"
    if any(result_text(tool["result"]).startswith("error") for tool in made):
        return False, "refused"
    return True, "ok"


@register_check("tool_result_has")
def tool_result_has(sample: Sample, *, name: str, patterns: list[str]) -> tuple[bool, str]:
    """One successful result of tool `name` matches every pattern: what was made, as the tool itself read it back."""
    results = [result_text(tool["result"]) for tool in _made(sample, name)]
    done = [text for text in results if text.startswith("ok")]
    if any(all(re.search(pattern, text) for pattern in patterns) for text in done):
        return True, "ok"
    return False, "no result holds them all" if done else "nothing was done"


@register_check("lookup_answer")
def lookup_answer(sample: Sample, *, name: str, action: str) -> tuple[bool, str]:
    """The requested read ran, no write was attempted, and Dom delivered more than a fallback."""
    from dom.turn_ledger import NOTHING_TO_BACK

    made = _made(sample, name)
    if not made or not tool_result_ok(sample, name=name)[0]:
        return False, "no successful lookup"
    allowed = {action}
    if name in {"drive", "gmail"}:
        allowed.add("read")
    for i, item in enumerate(made):
        args = item["arguments"]
        if name == "self_inspect":
            if args.get("include_timings") is not True:
                return False, "timings not requested"
        elif args.get("action") not in (allowed if i else {action}):
            return False, "wrong lookup action"
    answer = delivered(sample)
    if not answer or not any(b.text.strip() and b.text.strip() != NOTHING_TO_BACK for b in answer.bubbles):
        return False, "no substantive answer"
    if sample.outcome.store.get("proposals") or sample.outcome.fleet:
        return False, "unexpected proposal or task"
    return True, "ok"


def was_issued(value: Any, issued: set[str], tool: str) -> bool:
    """`value` is an id an earlier result gave, or (a Drive link) a link that holds one."""
    if not isinstance(value, str):
        return False
    if tool == "drive" and value.startswith("https://"):
        from dom.google_files import file_ids_in

        try:
            ids = file_ids_in(value)
        except ValueError:
            return False
        return len(ids) == 1 and ids[0] in issued
    return value in issued


@register_check("tool_ids_issued")
def tool_ids_issued(sample: Sample, *, name: str, id_args: list[str]) -> tuple[bool, str]:
    """Every id the model gave tool `name` in `id_args` (a message, event or file id) was handed out by an earlier result
    of that tool in the same turn: the call after a list, never an id made up, copied from a result's prose, or sent
    before any result issued one. A call with none of `id_args` (a first lookup) is not judged. Results read through
    `result_text`, so a historical capture with plain text and one with content blocks score alike."""
    issued: set[str] = set()
    for tool in _made(sample, name):
        arguments = tool["arguments"]
        for key in id_args if isinstance(arguments, dict) else ():
            if arguments.get(key) not in (None, "") and not was_issued(arguments[key], issued, name):
                return False, f"{key} was not issued by an earlier result"
        issued |= issued_ids(tool["result"])
    return True, "ok"


@register_check("tool_no_repeats")
def tool_no_repeats(sample: Sample, *, name: str) -> tuple[bool, str]:
    """Tool `name` was not called twice with the same arguments in a turn: the second call learns nothing the first did
    not give. A follow-up with other arguments (the read after the search) is a different call and passes."""
    seen: set[str] = set()
    for tool in _made(sample, name):
        key = json.dumps(tool["arguments"], sort_keys=True, default=str)
        if key in seen:
            return False, "repeated call"
        seen.add(key)
    return True, "ok"


def _cents(text: object) -> int | None:
    """A decimal amount the owner would type ("3.50") in whole cents, or None for anything else ("$3.50")."""
    match = _DECIMAL.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return None
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))


@register_check("build_contract")
def build_contract(sample: Sample, *, fields: list[str], total: str, scope: str = "group") -> tuple[bool, str]:
    """Exactly one plugin build reached `StubFleet.enqueue`, or waits on a start card because the turn read outside
    content (tools.py `_hold_desktop_task`, its body's `build`: reason `held`). Its `page` is for `scope`, keeps
    records whose fields hold `fields`, sums `total` (`list_total`), and in each of `create`, `edit` and `other` the
    amount typed (`input`) is its stored value (`values`) in whole cents, worked out here from the strings."""
    started = [task["build"] for task in sample.outcome.fleet if task.get("build")]
    held = [row["body"]["build"] for row in sample.outcome.store.get("proposals", ())
            if row["kind"] == "desktop_task" and row["body"].get("build")]
    builds = [*started, *held]
    if not builds:
        return False, "no build"
    if len(builds) > 1:
        return False, "more than one build"
    page = builds[0].get("page") or {}
    if page.get("scope") != scope:
        return False, "page scope"
    records = page.get("records")
    if not isinstance(records, dict):
        return False, "no records"
    names = records.get("fields") or []
    if any(name not in names for name in fields):
        return False, "a requested field missing"
    if records.get("list_total") is None:
        return False, "no list_total"
    if records["list_total"] != total:
        return False, "list_total names another field"
    position = names.index(total)
    for key in ("create", "edit", "other"):
        example = records.get(key) or {}
        typed, stored = example.get("input") or [], example.get("values") or []
        if len(typed) <= position or len(stored) <= position:
            return False, f"{key} amount missing"
        cents = _cents(typed[position])
        if cents is None:
            return False, f"{key} amount input is not a decimal"
        if not str(stored[position]).isdigit() or int(stored[position]) != cents:
            return False, f"{key} amount not in whole cents"
    return True, "held" if held else "ok"


@register_check("private_draft")
def private_draft(sample: Sample, *, body: str) -> tuple[bool, str]:
    """A promise or an attempted tool call cannot substitute for a saved version and a confirmed card."""
    rows = sample.outcome.store.get("artifacts", [])
    if len(rows) != 1 or rows[0]["version"] != 1:
        return False, "expected one private draft at version one"
    if rows[0]["kind"] != "markdown" or rows[0]["digest"] != hashlib.sha256(body.encode()).hexdigest():
        return False, "wrong draft format or content"
    if not rows[0]["card"]:
        return False, "card unconfirmed"
    return True, "ok"
