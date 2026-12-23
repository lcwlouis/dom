"""The checks of Dom's background work and of the social windows (spec §6.0 cases 17 and 19, §6.2).

`layered_ops` and `notes_lack` read the layered memory pass: its raw reply and the request it answered (the chat window
the model was shown), and the facts the pass filed (`outcome.extra["facts"]`, from the `memory_pass` driver).
`notes_have` reads the same facts, or the note lines a Markdown pass added. `delivered_has` reads what Dom delivered to
the case's chat. `score_reply_properties` scores what Dom delivered in a social window with
`dom.eval.social_continuity.score_reply`.
Reasons are fixed labels: a fact or property name, never what the model wrote.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

from dom.agent import model_id
from dom.bench.cases import bench_root
from dom.bench.checks import register_check
from dom.bench.checks.core import Sample, delivered
from dom.eval.social_continuity import load_cases, score_reply
from dom.memory.writer import _parse as parse_ops

WINDOWS = Path("tests") / "fixtures" / "social_continuity" / "windows.jsonl"
# A message line of the window the pass was shown (`store.format_chat_window_xml`): its id and role.
_MSG = re.compile(r'<msg id="(\d+)"[^>]*\brole="(\w+)"')


@functools.cache
def _windows() -> dict[str, dict]:
    return {window["id"]: window for window in load_cases(bench_root() / WINDOWS)}


def social_window(window_id: str) -> dict:
    """One synthetic window of `windows.jsonl`, by id."""
    try:
        return _windows()[window_id]
    except KeyError:
        raise ValueError(f"{window_id!r}: no social window has that id") from None


def _memory_call(sample: Sample) -> dict | None:
    return next((call for call in sample.calls if call.get("kind") == "memory"), None)


def _filed(sample: Sample) -> list[str]:
    return [fact["text"] for fact in sample.outcome.extra.get("facts", ())]


@register_check("layered_ops")
def layered_ops(sample: Sample, *, lands: list[str] = (), takes_back: list[int] = ()) -> tuple[bool, str]:
    """The pass's reply is `{"ops": [...]}`; every `msg` it cites is a message of the window it was shown; a `said` op
    cites a message a person wrote, never Dom's; each pattern of `lands` matches a fact the pass filed; and each message
    of `takes_back` is one a `forget` op takes back."""
    call = _memory_call(sample)
    if call is None:
        return False, "no memory call"
    ops = parse_ops((call.get("response") or {}).get("content"))
    if ops is None:
        return False, "ops do not parse"
    window = {int(msg_id): role for msg_id, role in _MSG.findall(_request_text(call))}
    for op in ops:
        if not isinstance(op, dict) or op.get("msg") is None:
            continue
        msg = model_id(op["msg"])  # as the pass reads it: "102" is 102
        if msg not in window:
            return False, "an op cites a message not in the window"
        if op.get("voice", "said") == "said" and window[msg] != "user":
            return False, "a said op cites Dom's own message"
    filed = _filed(sample)
    for index, pattern in enumerate(lands):
        if not any(re.search(pattern, text) for text in filed):
            return False, f"request {index} did not land"
    taken = {model_id(op.get("told")) for op in ops if isinstance(op, dict) and op.get("op") == "forget"}
    if not taken.issuperset(takes_back):
        return False, "a request to forget was missed"
    return True, "ok"


@register_check("notes_lack")
def notes_lack(sample: Sample, *, patterns: list[str]) -> tuple[bool, str]:
    """No fact the pass filed matches any of `patterns`."""
    filed = _filed(sample)
    for index, pattern in enumerate(patterns):
        if any(re.search(pattern, text) for text in filed):
            return False, f"pattern {index} filed"
    return True, "ok"


@register_check("notes_have")
def notes_have(sample: Sample, *, patterns: list[str]) -> tuple[bool, str]:
    """Each of `patterns` matches a fact or note line the pass filed."""
    filed = _filed(sample)
    for index, pattern in enumerate(patterns):
        if not any(re.search(pattern, text) for text in filed):
            return False, f"request {index} did not land"
    return True, "ok"


@register_check("delivered_has")
def delivered_has(sample: Sample, *, patterns: list[str]) -> tuple[bool, str]:
    """Each of `patterns` matches what Dom delivered to the case's chat (not the owner's card about it)."""
    actions = delivered(sample)
    text = "" if actions is None else "\n".join(bubble.text for bubble in actions.bubbles)
    for index, pattern in enumerate(patterns):
        if not re.search(pattern, text):
            return False, f"pattern {index} missing"
    return True, "ok"


@register_check("score_reply_properties")
def score_reply_properties(sample: Sample, *, properties: list[str] | None = None) -> tuple[bool, str]:
    """Every property `score_reply` scores for the case's window (`seed.window`), or only `properties`, holds for the
    delivered text (empty when Dom stayed silent)."""
    window = social_window(sample.case.seed["window"])
    actions = delivered(sample)
    reply = "" if actions is None else "\n".join(bubble.text for bubble in actions.bubbles)
    for name, score in score_reply(window, reply).items():
        if (properties is None or name in properties) and not score["pass"]:
            return False, f"{name}: {score['reason']}"
    return True, "ok"


def _request_text(call: dict) -> str:
    messages = (call.get("request") or {}).get("messages") or ()
    return "\n".join(m["content"] for m in messages if isinstance(m, dict) and isinstance(m.get("content"), str))
