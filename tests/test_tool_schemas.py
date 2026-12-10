"""Every tool schema lists its required properties first. Some local servers constrain a call's arguments to the
schema's property order, so an optional field written first locks out a required one after it."""

import importlib
import pkgutil

import dom
from dom.tools import REMIND_TOOL, Tool, required_first


def _declared_tools() -> list[Tool]:
    found: dict[int, Tool] = {}
    for module in pkgutil.walk_packages(dom.__path__, "dom."):
        for value in vars(importlib.import_module(module.name)).values():
            items = value if isinstance(value, (list, tuple)) else (value,)
            found.update((id(item), item) for item in items if isinstance(item, Tool))
    return list(found.values())


def _out_of_order(schema: dict) -> list[str]:
    required, seen_optional, late = set(schema.get("required") or ()), False, []
    for key in schema.get("properties") or {}:
        if key not in required:
            seen_optional = True
        elif seen_optional:
            late.append(key)
    return late


def test_every_declared_tool_lists_required_properties_before_optional_ones():
    tools = _declared_tools()
    assert len(tools) > 20  # the walk found the tools
    late = {tool.name: _out_of_order(tool.schema) for tool in tools if _out_of_order(tool.schema)}
    assert late == {}


def test_the_offered_schema_puts_required_properties_first_for_any_tool():
    schema = {"type": "object", "properties": {"note": {}, "name": {}, "size": {}, "body": {}}, "required": ["body", "name"]}
    tool = Tool("plugin_tool", "x", schema, None, {"owner_dm"})
    assert list(tool.openai_schema()["function"]["parameters"]["properties"]) == ["name", "body", "note", "size"]
    assert list(schema["properties"]) == ["note", "name", "size", "body"]  # the declaration is left as it was


def test_a_reminder_is_written_text_then_when():
    keys = list(REMIND_TOOL.schema["properties"])
    assert keys[:4] == ["action", "id", "text", "when"] and keys[-1] == "goal_id"
    assert required_first(REMIND_TOOL.schema) is REMIND_TOOL.schema
