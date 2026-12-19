"""The checks of a tool turn: the arguments the model gave, what its tools changed, and the plugin build contract (spec
§6.0 cases 7-11).

They read the outcome: the tools called with their arguments and results (`Outcome.tools`), the sealed store's
reminders and waiting cards (`Outcome.store`), and the tasks `StubFleet` received (`Outcome.fleet`). A tool's schema is
read from the request that offered it, so the model is held to what Dom sent. Reasons are fixed labels.
"""

from __future__ import annotations

import re
from typing import Any

from dom.bench.checks import register_check
from dom.bench.checks.core import Sample

# JSON schema types as Python checks them; a bool is never a number here, though Python says it is an int.
_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}
_DECIMAL = re.compile(r"(\d+)(?:\.(\d{1,2}))?")


def _made(sample: Sample, name: str) -> list[dict]:
    return [tool for tool in sample.outcome.tools if tool["name"] == name]


def _schema(sample: Sample, name: str) -> dict | None:
    """The parameters schema of tool `name`, from the first request that offered it."""
    for call in sample.calls:
        for tool in (call.get("request") or {}).get("tools") or ():
            function = tool.get("function") or {}
            if function.get("name") == name:
                return function.get("parameters") or {}
    return None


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
    schema = _schema(sample, name)
    if schema is None:
        return False, "not offered"
    for tool in made:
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
def proposal_created(sample: Sample, *, card: str, count: int = 1, target_title: str | None = None) -> tuple[bool, str]:
    """`count` cards of kind `card` wait for the owner (a message for another chat waits as `cross_chat`), each for the
    chat titled `target_title` when the case names one."""
    cards = [row for row in sample.outcome.store.get("proposals", ()) if row["kind"] == card]
    if not cards:
        return False, "no card"
    if target_title is not None and any(row["body"].get("target_title") != target_title for row in cards):
        return False, "card for another chat"
    return len(cards) == count, "ok" if len(cards) == count else f"{len(cards)} cards, expected {count}"


@register_check("tool_result_ok")
def tool_result_ok(sample: Sample, *, name: str, when_called: bool = False) -> tuple[bool, str]:
    """Every call of tool `name` got a result back, and none was refused (with `when_called`, as `tool_args`)."""
    made = _made(sample, name)
    if not made:
        return when_called, "not called"
    if any(tool["result"] is None for tool in made):
        return False, "no result"
    if any(str(tool["result"]).startswith("error") for tool in made):
        return False, "refused"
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
