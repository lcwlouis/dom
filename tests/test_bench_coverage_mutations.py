"""The coverage gate catches a new model-facing surface (spec §9.2, mutation tests): small `dom/` source files written
to `tmp_path`, scanned with the same functions the gate uses, then changed the way a real edit would change them."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from dom.bench import coverage

COMPLETE_ONE = """\
async def go(client):
    return await client.complete([{"role": "user", "content": "Tell me about your day in two lines."}], [])
"""

COMPLETE_TWO = """\
async def go(client):
    first = await client.complete([{"role": "user", "content": "Tell me about your day in two lines."}], [])
    second = await client.complete([{"role": "user", "content": "Now answer in one line."}], [])
    return first, second
"""

HELPERS = """\
def tone_note() -> str:
    return "Keep it warm and keep it short, like a friend would."


def mood():
    return "Sound a little sleepy tonight, it is very late."


def flavour() -> str:
    return "Mention the weather only if it comes up."


async def go(client, request):
    await client.complete([{"role": "user", "content": request + tone_note()}], [])
    await client.complete([{"role": "user", "content": f"{request} {mood()}"}], [])
    extra = flavour()
    await client.complete([{"role": "user", "content": extra}], [])
"""

FRAMES = """\
OPENER_FRAME = "{name} said something a little while ago, so think about whether to answer it."
TINY_NOTE = "{a} be kind {b} be brief {c}"
FIRST_FRAME = "You are Dom, and this is a message to a friend who has been away for a week: welcome them back."
SECOND_FRAME = "You are Dom, and this is a message to a friend who has been away for a month: ask how the trip went."
"""

TOOLS = """\
from dom.tools import Tool

SMALL_FILES = Tool(name="files", description="", schema={"type": "object", "properties": {"path": {"type": "string"}}},
                   handler=None, scopes=set())
BIG_FILES = Tool(name="files", description="", schema={"type": "object", "properties": {"folder": {"type": "string"}}},
                 handler=None, scopes=set())
NEW = Tool(name="new_thing", description="", schema={}, handler=None, scopes=set())


def other():
    return Tool("other_thing", "", {"type": "object"}, None, set())
"""


def tree(tmp_path: Path, **files: str) -> Path:
    root = tmp_path / "dom"
    root.mkdir(exist_ok=True)
    for name, text in files.items():
        (root / f"{name}.py").write_text(text)
    return root


def registries(root: Path) -> tuple[dict, dict, dict]:
    return (coverage.scan_calls(root), coverage.scan_tools(root, imports=False),
            coverage.scan_prompts(root, imports=False))


def covering(*ids: str) -> list:
    """One case that claims `ids`."""
    return [SimpleNamespace(covers=list(ids))]


def said(*texts: str, tools: list[dict] | None = None, frames: list | None = None) -> dict:
    """A captured call whose request sent `texts` as messages."""
    request = {"messages": [{"role": "user", "content": text} for text in texts], "tools": tools or []}
    return {"kind": "chat", "frames": frames or [], "request": request}


def test_a_second_complete_in_a_covered_function_is_a_new_uncovered_call(tmp_path):
    before = coverage.scan_calls(tree(tmp_path, chatty=COMPLETE_ONE))
    assert set(before) == {"call:dom/chatty.py::go#1"}
    first = before["call:dom/chatty.py::go#1"]

    after = coverage.scan_calls(tree(tmp_path, chatty=COMPLETE_TWO))
    assert set(after) == {"call:dom/chatty.py::go#1", "call:dom/chatty.py::go#2"}
    assert coverage.uncovered(covering("call:dom/chatty.py::go#1"), {}, registries=(after, {}, {})) == {
        "call:dom/chatty.py::go#2"}  # reported uncovered
    seen = coverage.observed([said(frames=[["dom/chatty.py", "go", first.start]])],
                             registries=(after, {}, {}))
    assert seen == {"call:dom/chatty.py::go#1", "kind:chat"}  # the case still observes #1, and only #1


def test_a_second_inline_message_is_a_new_uncovered_prompt(tmp_path):
    before = coverage.scan_prompts(tree(tmp_path, chatty=COMPLETE_ONE), imports=False)
    after = coverage.scan_prompts(tree(tmp_path, chatty=COMPLETE_TWO), imports=False)
    assert set(after) - set(before) == {"prompt:dom/chatty.py::go#2"}
    assert coverage.uncovered(covering(*before), {}, registries=({}, {}, after)) == {"prompt:dom/chatty.py::go#2"}
    assert after["prompt:dom/chatty.py::go#2"].segments == ("Now answer in one line.",)


def test_a_new_prompt_helper_is_a_new_uncovered_prompt_however_it_reaches_the_content(tmp_path):
    found = coverage.scan_prompts(tree(tmp_path, chatty=HELPERS), imports=False)
    helpers = {each for each, prompt in found.items() if prompt.helper is not None}
    assert helpers == {
        "prompt:dom/chatty.py::tone_note",  # named *_note and annotated -> str, joined with +
        "prompt:dom/chatty.py::mood",  # unannotated, inside an f-string
        "prompt:dom/chatty.py::flavour",  # through a local variable
    }
    assert found["prompt:dom/chatty.py::flavour"].helper == "dom.chatty.flavour"
    claims = covering("prompt:dom/chatty.py::tone_note")
    assert coverage.uncovered(claims, {}, registries=({}, {}, found)) == helpers - {"prompt:dom/chatty.py::tone_note"}


def test_a_helper_is_observed_by_what_it_returned(tmp_path):
    known = {each: prompt for each, prompt in coverage.scan_prompts(tree(tmp_path, chatty=HELPERS),
                                                                     imports=False).items() if prompt.helper}
    returns = {"prompt:dom/chatty.py::tone_note": ["Keep it warm and keep it short, like a friend would."]}
    seen = coverage.observed([said("so anyway. Keep it warm and keep it short, like a friend would.")],
                             returns=returns, registries=({}, {}, known))
    assert seen & set(known) == {"prompt:dom/chatty.py::tone_note"}


def test_a_frame_starting_with_a_placeholder_is_observed_by_its_later_segments(tmp_path):
    found = coverage.scan_prompts(tree(tmp_path, frames=FRAMES), imports=False)
    opener = found["prompt:dom/frames.py::OPENER_FRAME"]
    assert opener.segments[0].startswith("said something")
    assert opener.observable
    message = "Rowan said something a little while ago, so think about whether to answer it."
    assert "prompt:dom/frames.py::OPENER_FRAME" in coverage.observed([said(message)], registries=({}, {}, found))


def test_a_frame_with_no_long_segment_is_unobservable(tmp_path):
    found = coverage.scan_prompts(tree(tmp_path, frames=FRAMES), imports=False)
    tiny = found["prompt:dom/frames.py::TINY_NOTE"]
    assert not tiny.observable
    assert tiny.id not in coverage.observed([said("x be kind y be brief z")], registries=({}, {}, found))


def test_frames_sharing_a_long_prefix_are_told_apart(tmp_path):
    found = coverage.scan_prompts(tree(tmp_path, frames=FRAMES), imports=False)
    first, second = found["prompt:dom/frames.py::FIRST_FRAME"], found["prompt:dom/frames.py::SECOND_FRAME"]
    assert first.segments[0][:40] == second.segments[0][:40]
    message = "You are Dom, and this is a message to a friend who has been away for a week: welcome them back."
    seen = coverage.observed([said(message)], registries=({}, {}, found))
    assert first.id in seen and second.id not in seen


def test_same_name_tools_are_told_apart_by_schema(tmp_path):
    found = coverage.scan_tools(tree(tmp_path, kit=TOOLS), imports=False)
    small, big = found["tool:files@dom/kit.py::SMALL_FILES"], found["tool:files@dom/kit.py::BIG_FILES"]
    assert small.schema_hash and big.schema_hash and small.schema_hash != big.schema_hash
    offered = [{"type": "function", "function": {
        "name": "files", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]
    seen = coverage.observed([said("hi", tools=offered)], registries=({}, found, {}))
    assert small.id in seen and big.id not in seen
    assert small.id not in coverage.observed([said("hi", tools=offered)], called={"remind"},
                                             registries=({}, found, {}))  # a turn case must call it too


def test_same_name_tools_with_no_readable_schema_are_indistinct(tmp_path):
    unread = TOOLS.replace('schema={"type": "object", "properties": {"path"', 'schema={"type": KIND, "properties": {"path"')
    unread = unread.replace('schema={"type": "object", "properties": {"folder"',
                            'schema={"type": KIND, "properties": {"folder"')
    found = coverage.scan_tools(tree(tmp_path, kit=unread), imports=False)
    assert coverage.indistinct(found) == [["tool:files@dom/kit.py::BIG_FILES", "tool:files@dom/kit.py::SMALL_FILES"]]


def test_new_tools_are_reported_by_keyword_or_position(tmp_path):
    found = coverage.scan_tools(tree(tmp_path, kit=TOOLS), imports=False)
    assert "tool:new_thing@dom/kit.py::NEW" in found
    assert "tool:other_thing@dom/kit.py::other#1" in found
