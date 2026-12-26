"""The coverage gate's registries (spec §9): every model-facing surface of `dom/`, found in the code, and what a case
observed of it.

Five registries, built by AST plus a few imports:

- chat tools, `tool:<name>@<path>::<symbol>`: every `Tool(...)` keyed by place, with the sha256 of its schema when
  the schema can be read (a module constant imported, or a literal); `dom.t3.tools.TOOLS` by import; a name the code
  computes is a `tool-family:<path>::<qualname>`;
- desktop tools, `desktop-tool:<name>`: the keys of `dom.desktop.tools._TOOLS`;
- model calls, `call:<path>::<qualname>#<k>`: every call to a model-call method (`CLIENT_METHODS`), `run_turn(`,
  `._compose_turn(`, an adapter's `.request(` or `effort.measure(`, numbered in source order within its function, with
  its line span, so a recorded call stack line maps to one id;
- kinds, `kind:<kind>`: `dom.usage.Kind`;
- prompt texts, `prompt:<path>::<owner>`: module str constants named like prompts (`PROMPT_NAME`), each str used
  directly as a message's `content` (`<qualname>#<k>`), and prompt helpers, the module functions whose str return
  reaches a message's content (`<function>`). Constants and inline texts keep their static segments, the literal runs
  between placeholders.

A case claims ids in `covers`; the CI sync test (tests/bench_case_helper.py) runs each case scripted and checks every
claim with `observed`. What no case covers is exempt in `coverage.toml` with a reason.
"""

from __future__ import annotations

import ast
import functools
import gc
import hashlib
import importlib
import json
import re
import sys
import tomllib
import typing
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DOM = Path(__file__).resolve().parents[1]
EXEMPTIONS = Path(__file__).with_name("coverage.toml")
CLIENT_METHODS = ("complete", "complete_on_fallback")  # the public coroutine methods of ChatClient and FallbackClient
TURN_CALLS = ("run_turn", "_compose_turn")
MIN_REASON = 20  # characters an exemption's reason needs
MIN_SEGMENT = 8  # static segments shorter than this are not looked for
OBSERVABLE = 16  # a prompt text whose longest static segment is shorter cannot be observed
# Spec §9.1 (a), plus a bare `NOTE` (dom/openers.py's opener note).
PROMPT_NAME = re.compile(
    r"FRAME|FRAME_\w+|\w+_FRAME|\w*SYSTEM_PROMPT|\w+_PROMPT|NOTE|\w+_NOTE|\w+_REQUEST|\w+_RULE|\w+_INSTRUCTION"
)
HELPER_NAME = re.compile(r"\w+_(?:request|note|prompt)")
PLACEHOLDER = re.compile(r"\{[^{}\n]*\}|[{}]|%(?:\(\w+\))?[sdrf]")


@dataclass(frozen=True)
class Call:
    id: str
    path: str
    owner: str  # the enclosing function's qualname ("" at module level)
    start: int
    end: int
    builds: bool  # an adapter's `.request(`: it builds the wire request the function posts after it


@dataclass(frozen=True)
class ToolSite:
    id: str
    name: str
    schema_hash: str | None  # None: the schema is built at run time, so the name alone tells it apart


@dataclass(frozen=True)
class Prompt:
    id: str
    segments: tuple[str, ...]  # the static segments; empty for a helper
    helper: str | None = None  # a prompt helper's dotted name ("dom.agent.style_request")

    @property
    def observable(self) -> bool:
        return self.helper is not None or max(map(len, self.segments), default=0) >= OBSERVABLE


# ---- the source -------------------------------------------------------------------------------------------------


def sources(root: Path = DOM) -> list[tuple[str, ast.Module]]:
    """Every module under `root` (a folder named `dom`) but the bench itself, as (path from root's parent, tree)."""
    return _own_sources() if root == DOM else _parse(root)


@functools.cache
def _own_sources() -> list[tuple[str, ast.Module]]:
    """Dom's own modules, parsed once for the three scans of `_scanned`, which then lets the trees go: they are large."""
    return _parse(DOM)


def _parse(root: Path) -> list[tuple[str, ast.Module]]:
    found = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root.parent).as_posix()
        if relative.startswith(f"{root.name}/bench/"):
            continue
        found.append((relative, ast.parse(path.read_text(), relative)))
    return found


def _walk(node: ast.AST, owner: tuple[str, ...] = ()) -> Iterator[tuple[ast.AST, tuple[str, ...]]]:
    """Every node under `node` with the qualname parts of the code object it runs in, as a call stack names it."""
    for child in ast.iter_child_nodes(node):
        yield child, owner
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inner = (*owner, child.name)
        elif isinstance(child, ast.Lambda):
            inner = (*owner, "<lambda>")
        elif isinstance(child, ast.GeneratorExp):
            inner = (*owner, "<genexpr>")
        else:
            inner = owner
        yield from _walk(child, inner)


def _ordered(nodes: Iterable[tuple[ast.AST, tuple[str, ...]]]) -> list[tuple[ast.AST, tuple[str, ...]]]:
    return sorted(nodes, key=lambda item: (item[0].lineno, item[0].col_offset))


def _module(path: str) -> str:
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


# ---- model calls ------------------------------------------------------------------------------------------------


def _model_call(node: ast.Call) -> str | None:
    """"call" for a call that sends a model request, "build" for an adapter's `.request(`, else None."""
    func = node.func
    if isinstance(func, ast.Name):
        return "call" if func.id == "run_turn" else None
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in CLIENT_METHODS or func.attr in TURN_CALLS:
        return "call"
    if func.attr == "measure" and isinstance(func.value, ast.Name) and func.value.id == "effort":
        return "call"
    if func.attr == "request" and _adapter(func.value):
        return "build"
    return None


def _adapter(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return "adapter" in node.id
    if isinstance(node, ast.Attribute):
        return "adapter" in node.attr
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "adapter_for"


def scan_calls(root: Path = DOM) -> dict[str, Call]:
    found: dict[str, Call] = {}
    for path, tree in sources(root):
        counts: dict[str, int] = {}
        for node, owner in _ordered((n, o) for n, o in _walk(tree) if isinstance(n, ast.Call)):
            kind = _model_call(node)
            if kind is None:
                continue
            name = ".".join(owner)
            counts[name] = counts.get(name, 0) + 1
            call_id = f"call:{path}::{name or '<module>'}#{counts[name]}"
            found[call_id] = Call(call_id, path, name, node.lineno, node.end_lineno or node.lineno, kind == "build")
    return found


def call_at(frame_path: str, qualname: str, line: int, calls: dict[str, Call]) -> str | None:
    """The call id a recorded stack frame is at: the innermost call whose span holds the line, else the last adapter
    `.request(` before it (the function posts the request it built)."""
    mine = [call for call in calls.values() if call.path == frame_path and call.owner == qualname]
    holding = [call for call in mine if call.start <= line <= call.end]
    if holding:
        return min(holding, key=lambda call: call.end - call.start).id
    built = [call for call in mine if call.builds and call.start <= line]
    return max(built, key=lambda call: call.start).id if built else None


# ---- kinds --------------------------------------------------------------------------------------------------------


def known_kinds() -> tuple[str, ...]:
    from dom.usage import Kind

    return typing.get_args(Kind)


def unknown_kinds(root: Path = DOM) -> list[str]:
    """Every literal first argument of `model_request(` that `dom.usage.Kind` does not hold, as "path:line kind"."""
    known = set(known_kinds())
    found = []
    for path, tree in sources(root):
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            first = node.args[0]
            if name == "model_request" and isinstance(first, ast.Constant) and isinstance(first.value, str):
                if first.value not in known:
                    found.append(f"{path}:{node.lineno} {first.value}")
    return found


# ---- chat tools ---------------------------------------------------------------------------------------------------


def schema_hash(schema: Any) -> str:
    return hashlib.sha256(json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def scan_tools(root: Path = DOM, *, imports: bool = True) -> dict[str, ToolSite]:
    """Every `Tool(...)` under `root`. With `imports`, a module constant's tool is imported for its schema hash and a
    name given as a module constant is resolved; `dom.t3.tools.TOOLS` is read by import."""
    found: dict[str, ToolSite] = {}
    for path, tree in sources(root):
        module = _module(path)
        symbols = {id(stmt.value): stmt.targets[0].id for stmt in tree.body
                   if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)}
        counts: dict[str, int] = {}
        for node, owner in _ordered((n, o) for n, o in _walk(tree) if _is_tool(n)):
            name = _tool_name(node, module if imports else None)
            symbol = symbols.get(id(node))
            place = symbol or ".".join(owner) or "<module>"
            if symbol is None:
                counts[place] = counts.get(place, 0) + 1
                place = f"{place}#{counts[place]}"
            if name is None:
                if path == f"{root.name}/t3/tools.py" and imports:
                    continue  # the coding tools: read from `TOOLS` below
                family = f"tool-family:{path}::{place}"
                found[family] = ToolSite(family, "", None)
                continue
            digest = _literal_hash(node, path, module if imports else None)
            if digest is None and symbol is not None and imports:
                digest = schema_hash(getattr(importlib.import_module(module), symbol).schema)
            tool_id = f"tool:{name}@{path}::{place}"
            found[tool_id] = ToolSite(tool_id, name, digest)
    if imports and root == DOM:
        from dom.t3.tools import TOOLS

        for tool in TOOLS:
            tool_id = f"tool:{tool.name}@dom/t3/tools.py::TOOLS"
            found[tool_id] = ToolSite(tool_id, tool.name, schema_hash(tool.schema))
    return found


def _is_tool(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "Tool") or (isinstance(func, ast.Attribute) and func.attr == "Tool")


def _tool_name(node: ast.Call, module: str | None) -> str | None:
    given = next((kw.value for kw in node.keywords if kw.arg == "name"), node.args[0] if node.args else None)
    if isinstance(given, ast.Constant) and isinstance(given.value, str):
        return given.value
    if isinstance(given, ast.Name) and module is not None:
        value = getattr(importlib.import_module(module), given.id, None)
        return value if isinstance(value, str) else None
    return None


def _literal_hash(node: ast.Call, path: str, module: str | None) -> str | None:
    """The hash of a `Tool(...)`'s schema: a literal, or, with `module`, an expression of that module's constants
    (`dom/booking.py` builds its schemas from `_WINDOW` and the like); None when it needs a function's locals."""
    given = next((kw.value for kw in node.keywords if kw.arg == "schema"), node.args[2] if len(node.args) > 2 else None)
    if given is None:
        return None
    try:
        return schema_hash(ast.literal_eval(given))
    except ValueError:
        if module is None:
            return None
    try:
        return schema_hash(eval(compile(ast.Expression(given), path, "eval"), vars(importlib.import_module(module))))
    except Exception:  # a schema built from the function's own arguments or locals: only its name is known
        return None


def indistinct(found: dict[str, ToolSite]) -> list[list[str]]:
    """Groups of same-name tools with no schema hash: an offered schema would observe them all at once."""
    by_name: dict[str, list[str]] = {}
    for site in found.values():
        if site.name and site.schema_hash is None:
            by_name.setdefault(site.name, []).append(site.id)
    return [sorted(ids) for ids in by_name.values() if len(ids) > 1]


# ---- prompt texts -------------------------------------------------------------------------------------------------


def _parts(node: ast.expr) -> list[str | None] | None:
    """A str expression's literal runs, with None where a placeholder goes; None when it is not a str expression."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return [value.value if isinstance(value, ast.Constant) else None for value in node.values]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _parts(node.left), _parts(node.right)
        if left is None and right is None:
            return None
        return [*(left or [None]), *(right or [None])]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _parts(node.left)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _parts(node.func.value)
    return None


def segments(parts: list[str | None]) -> tuple[str, ...]:
    """The static segments of a str expression's parts: the literal runs between placeholders, stripped."""
    runs, text = [], ""
    for part in [*parts, None]:
        if part is not None:
            text += part
            continue
        runs.extend(piece.strip() for piece in PLACEHOLDER.split(text))
        text = ""
    return tuple(run for run in runs if run)


def _imports(tree: ast.Module) -> dict[str, str]:
    """Local name → dotted target, for the module's top-level imports from `dom` (`dom/` has no relative imports)."""
    names: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and not stmt.level:
            for alias in stmt.names:
                names[alias.asname or alias.name] = f"{stmt.module}.{alias.name}"
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    names[alias.asname] = alias.name
    return {local: target for local, target in names.items() if target.split(".")[0] == "dom"}


def _content_calls(node: ast.expr) -> Iterator[ast.Call]:
    """The calls whose str result reaches a content expression directly, in a `+` join or an f-string."""
    if isinstance(node, ast.Call):
        yield node
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        yield from _content_calls(node.left)
        yield from _content_calls(node.right)
    elif isinstance(node, ast.JoinedStr):
        for value in node.values:
            if isinstance(value, ast.FormattedValue):
                yield from _content_calls(value.value)


def _messages(tree: ast.Module) -> Iterator[tuple[ast.Dict, ast.expr, tuple[str, ...]]]:
    """Every `{"role": ..., "content": ...}` dict, with its content and the qualname parts it is in."""
    for node, owner in _walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = {key.value: value for key, value in zip(node.keys, node.values)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)}
        if "role" in keys and "content" in keys:
            yield node, keys["content"], owner


def _function_at(tree: ast.Module, owner: tuple[str, ...]) -> ast.AST:
    scope: ast.AST = tree
    for name in owner:
        scope = next((n for n in ast.iter_child_nodes(scope)
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name), scope)
    return scope


def _assigned_calls(scope: ast.AST, name: str) -> Iterator[ast.Call]:
    for node in ast.walk(scope):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets) and node.value is not None:
                yield from _content_calls(node.value)


def _returns_str(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if func.returns is not None:
        return isinstance(func.returns, ast.Name) and func.returns.id == "str" or (
            isinstance(func.returns, ast.Constant) and func.returns.value == "str")
    values = [node.value for node in ast.walk(func) if isinstance(node, ast.Return) and node.value is not None]
    return bool(values) and all(_parts(value) is not None for value in values)


def scan_prompts(root: Path = DOM, *, imports: bool = True) -> dict[str, Prompt]:
    """Every prompt text under `root`. With `imports`, a constant's segments come from its value as imported (a
    module f-string or a join of other constants reads as sent), else from its source."""
    found: dict[str, Prompt] = {}
    trees = dict(sources(root))
    functions = {(_module(path), stmt.name): (path, stmt) for path, tree in trees.items() for stmt in tree.body
                 if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def helper(path: str, call: ast.Call, local: dict[str, str]) -> None:
        func, target = call.func, None
        if isinstance(func, ast.Name):
            target = (_module(path), func.id) if (_module(path), func.id) in functions else None
            if target is None and func.id in local:
                target = tuple(local[func.id].rsplit(".", 1))
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in local:
            target = (local[func.value.id], func.attr)
        if target in functions and _returns_str(functions[target][1]):
            add_helper(*target)

    def add_helper(module: str, name: str) -> None:
        path = functions[(module, name)][0]
        prompt_id = f"prompt:{path}::{name}"
        found[prompt_id] = Prompt(prompt_id, (), f"{module}.{name}")

    for path, tree in trees.items():
        for stmt in tree.body:
            target, value = None, None
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                target, value = stmt.targets[0].id, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                target, value = stmt.target.id, stmt.value
            if target and PROMPT_NAME.fullmatch(target):
                parts = _parts(value)
                if imports:
                    imported = getattr(importlib.import_module(_module(path)), target, None)
                    parts = [imported] if isinstance(imported, str) else parts
                if parts is not None and (pieces := segments(parts)):
                    found[f"prompt:{path}::{target}"] = Prompt(f"prompt:{path}::{target}", pieces)
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and HELPER_NAME.fullmatch(stmt.name):
                if isinstance(stmt.returns, ast.Name) and stmt.returns.id == "str":
                    add_helper(_module(path), stmt.name)
        local = _imports(tree)
        counts: dict[str, int] = {}
        for node, content, owner in sorted(_messages(tree), key=lambda item: (item[0].lineno, item[0].col_offset)):
            if (parts := _parts(content)) is not None and (pieces := segments(parts)):
                name = ".".join(owner) or "<module>"
                counts[name] = counts.get(name, 0) + 1
                prompt_id = f"prompt:{path}::{name}#{counts[name]}"
                found[prompt_id] = Prompt(prompt_id, pieces)
            calls = list(_content_calls(content))
            if isinstance(content, ast.Name):
                calls.extend(_assigned_calls(_function_at(tree, owner), content.id))
            for call in calls:
                helper(path, call, local)
    return found


def ambiguous(prompts: dict[str, Prompt]) -> list[list[str]]:
    """Groups of prompt texts whose static segments are identical: a message would observe them all at once."""
    by_segments: dict[tuple[str, ...], list[str]] = {}
    for prompt in prompts.values():
        if prompt.segments:
            by_segments.setdefault(prompt.segments, []).append(prompt.id)
    return [sorted(ids) for ids in by_segments.values() if len(ids) > 1]


# ---- the registries -----------------------------------------------------------------------------------------------


@functools.cache
def _scanned() -> tuple[dict[str, Call], dict[str, ToolSite], dict[str, Prompt]]:
    """The three scans of Dom's own source, over one parse of it. The garbage collector waits: nothing here is garbage yet,
    and it would go through millions of nodes again and again."""
    collecting = gc.isenabled()
    gc.disable()
    try:
        return scan_calls(), scan_tools(), scan_prompts()
    finally:
        _own_sources.cache_clear()
        if collecting:
            gc.enable()


def calls() -> dict[str, Call]:
    return _scanned()[0]


def tools() -> dict[str, ToolSite]:
    return _scanned()[1]


@functools.cache
def desktop_tools() -> tuple[str, ...]:
    from dom.desktop.tools import _TOOLS

    return tuple(f"desktop-tool:{name}" for name in _TOOLS)


def kinds() -> tuple[str, ...]:
    return tuple(f"kind:{kind}" for kind in known_kinds())


def prompts() -> dict[str, Prompt]:
    return _scanned()[2]


def registry(registries: tuple[dict, dict, dict] | None = None) -> list[str]:
    """Every registry id, sorted; with `registries` (calls, tools and prompts scanned from another root, as `observed`
    takes them), only theirs."""
    if registries is not None:
        return sorted({each for found in registries for each in found})
    return sorted({*calls(), *tools(), *desktop_tools(), *kinds(), *prompts()})


# ---- claims and exemptions ----------------------------------------------------------------------------------------


def load_exemptions(path: Path = EXEMPTIONS) -> dict[str, str]:
    """`[[exempt]]` entries, each `ids = [...]` with one `reason`: {id: reason}. An id listed twice is refused."""
    found: dict[str, str] = {}
    for entry in tomllib.loads(path.read_text())["exempt"]:
        for exempt_id in entry["ids"]:
            if exempt_id in found:
                raise ValueError(f"{exempt_id} is exempt twice")
            found[exempt_id] = entry["reason"]
    return found


def claimed(cases: Iterable) -> set[str]:
    """Every id some case covers, and the probes' own (`dom.bench.drivers.probes.PROBE_COVERS`)."""
    from dom.bench.drivers.probes import PROBE_COVERS

    return {*PROBE_COVERS, *(claim for case in cases for claim in case.covers)}


def uncovered(cases: Iterable, exemptions: dict[str, str], *,
              registries: tuple[dict, dict, dict] | None = None) -> set[str]:
    return set(registry(registries)) - claimed(cases) - set(exemptions)


# ---- what a case observed -----------------------------------------------------------------------------------------


def sent_messages(captured: Iterable[dict]) -> list[str]:
    """The text of every message of every captured request."""
    texts = []
    for call in captured:
        request = call.get("request")
        for message in request.get("messages", []) if isinstance(request, dict) else []:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                texts.extend(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return texts


def holds(pieces: tuple[str, ...], text: str) -> bool:
    """Whether every static segment of at least `MIN_SEGMENT` characters is in `text`, in order."""
    at = 0
    for piece in pieces:
        if len(piece) < MIN_SEGMENT:
            continue
        found = text.find(piece, at)
        if found < 0:
            return False
        at = found + len(piece)
    return True


def offered(captured: Iterable[dict]) -> set[tuple[str, str]]:
    """(name, schema hash) of every tool offered in a captured request."""
    found = set()
    for call in captured:
        request = call.get("request")
        for tool in request.get("tools") or [] if isinstance(request, dict) else []:
            function = tool.get("function") if isinstance(tool, dict) else None
            if isinstance(function, dict) and isinstance(function.get("name"), str):
                found.add((function["name"], schema_hash(function.get("parameters"))))
    return found


def draft_wire_formats() -> dict[str, str]:
    """Recognise only exact wire shapes generated by the current draft tool."""
    from dom.plugins.draft_stream import streamable
    from dom.plugins.tools import (
        DRAFT_PLUGIN_TOOL, IMAGE_TYPES, STATE_TYPES, checked_draft_schema, draft_before_page_check,
    )
    from dom.projects import PAGE_SPEC_SCOPES

    variants = [("", DRAFT_PLUGIN_TOOL.openai_schema()), ("_preview", draft_before_page_check())]
    variants.extend(("_checked", checked_draft_schema(scope, state, image))
                    for scope in PAGE_SPEC_SCOPES for state in STATE_TYPES for image in IMAGE_TYPES)
    variants.append(("_checked", checked_draft_schema("group", "records", "none", money_total=True)))
    formats = {}
    for suffix, tool in variants:
        formats[schema_hash(tool["function"]["parameters"])] = "object" + suffix
        formats[schema_hash(streamable(tool)["function"]["parameters"])] = "streamed_string" + suffix
    return formats


def observed(captured: list[dict], *, returns: dict[str, list[str]] | None = None, called: set[str] | None = None,
             registries: tuple[dict, dict, dict] | None = None, built: dict[str, list[str]] | None = None) -> set[str]:
    """The registry ids a case's captured calls show: call ids on a recorded stack, the kinds, the tools offered (and
    called, when `called` is given: a turn case), a tool family by the names its builder returned (`built`, from
    `record_families`), the prompt texts whose segments all reached one message, and the prompt helpers (`returns`,
    from `record_helpers`) one of whose returns did."""
    known_calls, known_tools, known_prompts = registries or (calls(), tools(), prompts())
    found: set[str] = set()
    for call in captured:
        for path, qualname, line in call.get("frames") or []:
            if (call_id := call_at(path, qualname, line, known_calls)) is not None:
                found.add(call_id)
        for kind in (call.get("kind"), (call.get("trace") or {}).get("kind")):
            if kind:
                found.add(f"kind:{kind}")
    shown = offered(captured)
    # A single create uses the same tool with a reduced schema. Count only the exact generated contract.
    if any(name == "remind" for name, _ in shown):
        from dom.tools import REMIND_TOOL, reminder_create_schema

        single = reminder_create_schema(REMIND_TOOL.openai_schema())
        if ("remind", schema_hash(single["function"]["parameters"])) in shown:
            shown.add(("remind", schema_hash(REMIND_TOOL.schema)))
    if any(name == "message_chat" for name, _ in shown):
        from dom.tools import MESSAGE_CHAT, plain_message_schema, question_schema

        variants = (make(MESSAGE_CHAT.openai_schema()) for make in (question_schema, plain_message_schema))
        if any(("message_chat", schema_hash(v["function"]["parameters"])) in shown for v in variants):
            shown.add(("message_chat", schema_hash(MESSAGE_CHAT.schema)))
    # A preview alone never demonstrates the page contract.
    if any(name == "draft_plugin" for name, _ in shown):
        from dom.plugins.tools import DRAFT_PLUGIN_TOOL

        if any(("draft_plugin", digest) in shown and not fmt.endswith("_preview")
               for digest, fmt in draft_wire_formats().items()):
            shown.add(("draft_plugin", schema_hash(DRAFT_PLUGIN_TOOL.schema)))
    for site in known_tools.values():
        names = {site.name} if site.name else set((built or {}).get(site.id, ()))
        if called is not None:
            names &= called
        if any(name in names and site.schema_hash in (None, digest) for name, digest in shown):
            found.add(site.id)
    texts = sent_messages(captured)
    for prompt in known_prompts.values():
        if prompt.helper is not None:
            said = [each.strip() for each in (returns or {}).get(prompt.id, ()) if each.strip()]
            if any(each in text for each in said for text in texts):
                found.add(prompt.id)
        elif prompt.observable and any(holds(prompt.segments, text) for text in texts):
            found.add(prompt.id)
    return found


@contextmanager
def record_helpers(registered: dict[str, Prompt] | None = None) -> Iterator[dict[str, list[str]]]:
    """Wrap every registered prompt helper, wherever `dom` bound it, to record what it returned while the block runs:
    {prompt id: [returns]}."""
    returns: dict[str, list[str]] = {}
    patched: list[tuple[Any, str, Any]] = []
    for prompt in (registered or prompts()).values():
        if prompt.helper is None:
            continue
        module_name, _, name = prompt.helper.rpartition(".")
        original = getattr(importlib.import_module(module_name), name)
        _patch(name, original, _recording(original, returns.setdefault(prompt.id, [])), patched)
    try:
        yield returns
    finally:
        _unpatch(patched)


@contextmanager
def record_families(registered: dict[str, ToolSite] | None = None) -> Iterator[dict[str, list[str]]]:
    """Wrap the module function holding each tool-family site, wherever `dom` bound it, to record the names of the
    tools it built while the block runs: {family id: [names]}. A family has no name of its own, so `observed` matches
    it by these."""
    built: dict[str, list[str]] = {}
    patched: list[tuple[Any, str, Any]] = []
    for site in (registered or tools()).values():
        if site.name:
            continue
        path, _, place = site.id.removeprefix("tool-family:").partition("::")
        name = place.partition("#")[0]
        original = getattr(importlib.import_module(_module(path)), name, None) if "." not in name else None
        if callable(original):
            _patch(name, original, _building(original, built.setdefault(site.id, [])), patched)
    try:
        yield built
    finally:
        _unpatch(patched)


def _patch(name: str, original: Any, wrapper: Any, patched: list[tuple[Any, str, Any]]) -> None:
    """Bind `wrapper` in place of `original` under `name` in every `dom` module that holds it."""
    for module in list(sys.modules.values()):
        if getattr(module, "__name__", "").split(".")[0] == "dom" and getattr(module, name, None) is original:
            patched.append((module, name, original))
            setattr(module, name, wrapper)


def _unpatch(patched: list[tuple[Any, str, Any]]) -> None:
    for module, name, original in reversed(patched):
        setattr(module, name, original)


def _building(original: Any, into: list[str]) -> Any:
    @functools.wraps(original)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        value = original(*args, **kwargs)
        for tool in value if isinstance(value, list | tuple) else [value]:
            if isinstance(getattr(tool, "name", None), str):
                into.append(tool.name)
        return value

    return wrapper


def _recording(original: Any, into: list[str]) -> Any:
    @functools.wraps(original)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        value = original(*args, **kwargs)
        if isinstance(value, str):
            into.append(value)
        return value

    return wrapper
