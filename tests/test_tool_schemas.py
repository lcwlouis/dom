"""Every tool schema lists its required properties first. Some local servers constrain a call's arguments to the
schema's property order, so an optional field written first locks out a required one after it."""

import importlib
import json
import pkgutil

import dom
from dom.plugins.draft_stream import streamable
from dom.plugins.tools import DRAFT_PLUGIN_TOOL, draft_before_page_check
from dom.tools import REMIND_TOOL, Tool, enabled_tools, required_first


def _wire_bytes(schemas):
    return len(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode())


async def test_builtin_catalogue_wire_budgets(make_app):
    """Measure compact UTF-8 on an empty account, before plugins and approved chat titles add variable text."""
    app = make_app()
    for scope, count, budget in (("owner_dm", 22, 16_250), ("friend_dm", 6, 2_650), ("group", 6, 2_650)):
        offered = await enabled_tools(app, scope)
        # Dropping tools must not be a way to meet the budget.
        assert len({tool.name for tool in offered}) == len(offered) == count
        schemas = [tool.openai_schema() for tool in offered]
        assert _wire_bytes(schemas) <= budget, (scope, _wire_bytes(schemas))


def test_optional_plugin_draft_fits_both_page_encodings():
    schema = DRAFT_PLUGIN_TOOL.openai_schema()
    assert _wire_bytes(schema) <= 5_000
    assert _wire_bytes(streamable(schema)) <= 5_600


def test_draft_preview_omits_detailed_examples_in_both_encodings():
    full = DRAFT_PLUGIN_TOOL.openai_schema()
    preview = draft_before_page_check()
    for encode in (lambda t: t, streamable):
        small, large = encode(preview), encode(full)
        assert _wire_bytes(small) < _wire_bytes(large) / 3
        assert "page_capabilities" in json.dumps(small)
        assert "list_total" not in json.dumps(small)
        assert "list_total" in json.dumps(large)
        params = small["function"]["parameters"]
        assert params["required"] == ["name", "brief"]
        assert list(params["properties"]) == list(full["function"]["parameters"]["properties"])
    assert full == DRAFT_PLUGIN_TOOL.openai_schema()


def test_compact_descriptions_keep_evidence_requirements():
    tools = {tool.name: tool.description.lower() for tool in _declared_tools()}
    assert "last_fired" in tools["remind"] and "unconfirmed" in tools["remind"]
    assert "no extra instructions or motives" in tools["message_chat"]
    assert "approval" in tools["message_chat"] and "never claim sent until confirmed" in tools["message_chat"]
    assert "only when the receipt confirms" in tools["start_desktop_task"]
    assert "approval" in tools["start_desktop_task"] and "handoff" in tools["start_desktop_task"]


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
