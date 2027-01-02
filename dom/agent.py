"""The agent loop: call the model with tools until it returns the JSON actions object."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import TYPE_CHECKING

from pydantic import ValidationError

from dom import contextual, discretion, turn_log
from dom.tool_feedback import SKIPPED_PENDING, SKIPPED_RESULTS, RepetitionGuard, feedback
from dom.adapters import WithheldTools
from dom.actions import MAX_BUBBLES, NOTHING_LEFT, TEXT_REPLY, Actions, Bubble, RequestedAction
from dom.desktop.tools import OUTSIDE_RULE, carries_outside_content
from dom.llm import ChatBudgetExhausted, ChatClient, FallbackClient, observe_route, response_metadata
from dom.salvage import Salvaged, closed_text_reply, lookup_reply, plain_text_array
from dom.stickers import resolve_sticker, shown_labels, without_labels
from dom.studio.policy import NUDGE_WITHDRAWN
from dom import notes as notes_mod
from dom import style as tone
from dom.tools import (
    JOBS_TOOL, REMIND_REQUEST, REMIND_RESULT, REMIND_SEVERAL, STILL_MISSING_REMINDER, FileView, Taint, Tool, TurnCtx,
    missing_reminder_fields, one_time_create,
)
from dom.turn_ledger import (
    UNSET_REMINDER, Receipt, TurnLedger, backed, draft_issue, later_claim, later_issue, memory_request, verify,
)
from dom.turn_tools import TASK_TOOLS, TurnTools
from dom.usage import ModelCallSkipped

if TYPE_CHECKING:
    from dom.escalation import EscalationTurn
    from dom.intent import PendingIntent, TurnIntent

FINAL_FORMAT = f"When finished, return only the final JSON object. For plain text use {TEXT_REPLY}"
FINAL_REQUEST = f"Do not call tools. {FINAL_FORMAT}"
CORRECTION = f"Your last reply was not the required JSON object. {FINAL_REQUEST}"
TOOLS_DONE = f"(Use another tool if needed. {FINAL_FORMAT})"
HISTORY_UNVERIFIED = "i couldn't verify that with a chat search."
HISTORY_EMPTY = "i searched our chat but didn't find a match."
QUEUED_BUILD = "i've queued the build. i'll let you know how it goes."
# A tool that refuses the same way this many times in one turn will not stop on its own, so the loop ends and the
# model answers from what it has instead of burning every step.
# A tool that puts something in the chat itself (`Tool.speaks_here`), called on an opener that may not post there by
# itself now: the owner approves it first, or openers there were switched off.
ASKING_FIRST_REFUSAL = (
    "error: Not now: nothing may go to this chat before this message, and it waits for the owner's approval. "
    "Write the message without it."
)
REPEATED_REFUSAL_LIMIT = 3
REPEATED_REFUSAL = (
    "That tool refused the same way three times, so no more tool calls this turn. Say plainly what could not be "
    "done and why, in your own words; do not claim it was done."
)
# Names the chat model gives to media as if they were tools, with the final-answer field each means. Media goes out
# only as a field of the final JSON, so a call to one of these names is answered with where it belongs.
MEDIA_FIELDS = {
    "image": "image", "images": "image", "photo": "image", "photos": "image", "selfie": "image", "picture": "image",
    "sendphoto": "image", "sendimage": "image", "takephoto": "image", "takeselfie": "image", "generateimage": "image",
    "voice": "voice", "voicenote": "voice", "sendvoice": "voice", "speak": "voice", "tts": "voice",
    "videonote": "video_note", "video": "video_note", "sendvideonote": "video_note", "sendvideo": "video_note",
    "special": "video_note",
}
MEDIA_FIELD_SHAPES = {
    "image": '"image": "<scene>"',
    "voice": '"voice": "<spoken text>"',
    "video_note": '"video_note": {"text": "<spoken text>", "scene": "<where you are>"}',
    "sticker": '"sticker": "<one of the offered emoji>"',
    "gif": '"gif": "<a short search query>"',
}
# The last resort, in his register: said only when his pick still names no sticker after the repair has told him it
# does not, and he did not say so himself (R4-5).
NO_STICKER = "don't have a sticker for that lol"
MEDIA_NAMES = {"image": "photo", "voice": "voice note", "video_note": "video note", "sticker": "sticker", "gif": "GIF"}
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.I)
_THOUGHT = re.compile(r"<\s*(/?)\s*(think(?:ing)?|reasoning|scratchpad)\b[^>]*>", re.I)
Rescue = Callable[[str | None], Awaitable[Salvaged | None]]  # plain prose in, bubbles out (dom.salvage), or None
ToolRunner = Callable[[dict, dict[str, Tool], TurnCtx], Awaitable[str]]


log = logging.getLogger("dom.agent")


class NoFinalAnswer(Exception):
    """No model produced a usable final answer, so the turn has no actions (not even a deliberate silence)."""


@dataclass
class TurnRepairState:
    """Repair decisions shared by every composition of one turn."""

    put_back_used: bool = False
    media_nudge_withdrawn: bool = False
    private_reply: bool = False  # a repair can narrow the audience, never widen it
    tools_succeeded: set[str] = field(default_factory=set)  # offered tools that returned a result, not an error
    ledger: TurnLedger = field(default_factory=TurnLedger)
    taint: Taint = field(default_factory=Taint)
    file_views: dict[str, FileView] = field(default_factory=dict)  # for `FileReads.returned`
    intent: PendingIntent | None = None
    intent_for: int | None = None

    def tools_used(self) -> set[str]:
        """Every tool this turn called or got a result from, whatever became of the call: one that was refused, or only
        queued something, may still have shown the model what it read."""
        return self.tools_succeeded | {entry.tool for entry in self.ledger.entries}


def unfence(text: str | None) -> str:
    """The model's reply without a surrounding ```json fence."""
    text = (text or "").strip()
    fenced = _FENCE.match(text)
    return fenced.group(1) if fenced else text


def _visible_reply(text: str) -> str:
    """Only the suffix after a complete reasoning block can contain an answer.

    Some templates supply the opening tag themselves. Never recycle an unfinished draft
    into the next request, including through the ordinary prose rescue path.
    """
    if "<" not in text:
        return text
    stack: list[str] = []
    end = 0
    for tag in _THOUGHT.finditer(text):
        kind = tag[2].lower()
        if not tag[1]:
            stack.append(kind)
        elif stack and stack.pop() != kind:
            return ""
        end = tag.end()
    return "" if stack else text[end:].lstrip()


def model_id(value: object) -> int | None:
    """An id the model quoted back (a message or fact number): models often send `"1616"` for `1616`, so a whole-number
    string counts; anything else (a bool, a float, words) is no id."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _actions(data: object) -> Actions | None:
    if isinstance(data, dict) and data:  # at least one of no_response / react / bubbles
        try:
            return Actions.model_validate(data)
        except ValidationError:
            pass
    return None


def _objects(text: str) -> Iterator[object]:
    """The top-level JSON values embedded in text, in order."""
    decoder = json.JSONDecoder()
    at = text.find("{")
    while at != -1:
        try:
            value, end = decoder.raw_decode(text, at)
        except RecursionError:
            return
        except ValueError:
            at = text.find("{", at + 1)
            continue
        yield value
        at = text.find("{", end)


def _answer_object(text: str) -> object:
    """Accept an answer, including a labelled final or a single fenced block, never an arbitrary example in prose."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        pass
    # Some local models end a complete answer with "]]" for "]}". Only a lone "bubbles" list is read this way,
    # so a flag such as "private" can never be lost with the bracket.
    if text.endswith("]]"):
        try:
            closed = json.loads(text[:-1] + "}")
        except (ValueError, RecursionError):
            closed = None
        if isinstance(closed, dict) and closed.keys() == {"bubbles"}:
            return closed
    final = re.split(r"(?im)^\s*final(?: answer)?\s*:\s*", text)[-1]
    if final.count("```") == 2:
        prefix, block, suffix = final.split("```")
        fenced = unfence(f"```{block}```")
        # Some templates echo the same complete answer in a fence. Accept only a single text array,
        # never two competing drafts, routing metadata or extra actions.
        if final == text and not suffix.strip() and prefix.strip() == fenced:
            match = re.fullmatch(r'\{\s*"bubbles"\s*:\s*(\[.*\])\s*}', fenced, flags=re.S)
            if match and (lines := plain_text_array(match[1])):
                return {"bubbles": lines}
            return None
        if "{" in prefix or "{" in suffix:
            return None
        final = fenced
    final = final.removesuffix("</answer>").strip()
    prefix, brace, rest = final.partition("{")
    if not brace or (prefix.strip() and not prefix.endswith("\n") and not prefix.rstrip().endswith((":", "<answer>"))):
        return None
    try:
        value, end = json.JSONDecoder().raw_decode(brace + rest)
    except (ValueError, RecursionError):
        return None
    # A few templates append a separate elsewhere note after a complete answer.
    tail = (brace + rest)[end:]
    if tail.strip() and not re.fullmatch(r"\s*\n\s*elsewhere:[^{}]*", tail, flags=re.I):
        return None
    return None if value == json.loads(TEXT_REPLY) else value


def _private_draft(text: str) -> bool:
    """Keep the audience of a draft, including one that needs a format repair."""
    text = unfence(text)
    raw = _answer_object(text)
    if raw is not None:
        return Actions.marked_private(raw)
    # Truncated JSON can still have a complete privacy flag. Never interpret it as permission to deliver.
    return text.startswith("{") and re.search(r'[{,]\s*"private"\s*:\s*true\b', text) is not None


def parse_actions(text: str | None) -> Actions | None:
    """Extract only the final answer. As in prose rescue, normalize dashes before delivery."""
    found = _actions(_answer_object(unfence(_visible_reply(text or ""))))
    return None if found is None else found.without_dashes()


def _final(reply: dict) -> Actions | None:
    if reply.get("tool_calls"):
        return None
    actions = parse_actions(reply.get("content"))
    if actions and actions.says_nothing() and not (actions.no_response or actions.react):
        # A chosen emoji outside Telegram's supported set still signals deliberate silence.
        raw = _answer_object(unfence(_visible_reply(reply.get("content") or "")))
        reaction = raw.get("react") if isinstance(raw, dict) else None
        if not isinstance(reaction, str) or not any(unicodedata.category(c) == "So" for c in reaction):
            return None
    return actions


def malformed_shape(reply: dict | None) -> str:
    """Why a reply is not usable actions, by its shape only (never its text, which may quote private chats)."""
    if reply is None:
        return "no reply"
    if reply.get("tool_calls"):
        return "tool calls" if _well_formed(reply["tool_calls"]) else "malformed tool calls"
    text = unfence(reply.get("content"))
    if not text:
        return "empty"
    objects = [value for value in _objects(text) if isinstance(value, dict)]
    if not objects:
        return f"no JSON object in {len(text)} chars"
    last = objects[-1]
    try:
        Actions.model_validate(last)
    except ValidationError as error:
        problems = ", ".join(f"{'.'.join(map(str, e['loc'])) or 'reply'}:{e['type']}" for e in error.errors()[:4])
        return f"invalid actions ({problems}) keys={sorted(map(str, last))[:8]} in {len(text)} chars"
    return f"{len(objects)} objects in {len(text)} chars"


def prompt_fingerprint(messages: list[dict], schemas: list[dict]) -> str:
    """Short hashes of the prompt parts in front of the chat window, which must stay the same from turn to turn for
    the home endpoint's prefix cache to hold. When a turn's first call is slow, the part whose hash moved is why."""

    def short(value: object) -> str:
        return turn_log.prompt_hash(value, digest_size=3)

    system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
    user = next((m.get("content") or "" for m in messages if m.get("role") == "user"), "")
    head, _, window = user.partition("<chat_window")
    first = re.search(r'<msg id="([^"]*)"', window)
    return (
        f"tools={short(schemas)} system={short(system)} head={short(head)} "
        f"window_from={first.group(1) if first else '-'}"
    )


def _well_formed(calls: object) -> bool:
    return isinstance(calls, list) and all(
        isinstance(c, dict) and isinstance(c.get("function"), dict) and isinstance(c["function"].get("name"), str)
        for c in calls
    )


def _complete_arguments(function: dict, tool: Tool, *, batch: bool) -> bool:
    """Check the wire shape of the entire batch before a handler can write anything.

    Tool-specific semantics and permission checks still belong to each handler.
    """
    raw = function.get("arguments")
    if raw is None or raw == "":
        return not tool.schema.get("required")
    try:
        args = json.loads(raw) if isinstance(raw, str) else None
        return isinstance(args, dict) and (not batch or all(key in args for key in tool.schema.get("required", ())))
    except (ValueError, RecursionError):
        return False


def unavailable_tool_result(name: str) -> str:
    """What the model is told for a call to a tool that is not offered. A media action named as a tool is told where
    it belongs, since the model otherwise concludes the camera is broken."""
    field = MEDIA_FIELDS.get(re.sub(r"[^a-z]", "", name.lower()))
    if field is None:
        return "tool not available here"
    return (
        f'"{name}" is not a tool. Media are fields of your final JSON answer, not tools: if it is on offer this turn, '
        f"add {MEDIA_FIELD_SHAPES[field]} to that answer and it will be sent; if it is not on offer, say so in your own words."
    )


async def execute_tool_call(call: dict, offered: dict[str, Tool], ctx: TurnCtx) -> str:
    function = call["function"]
    tool = offered.get(function.get("name", ""))
    if tool is None:
        result = unavailable_tool_result(str(function.get("name", "")))
        turn_log.event(
            "tool", name=str(function.get("name", "")), call_id=call.get("id"), arguments=function.get("arguments"),
            result=result, offered=False, error=True, duration_ms=0,
        )
        return result
    start = monotonic()
    try:
        args = json.loads(function.get("arguments") or "{}")
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        # Read where it runs, now; only on a turn that limits it, so every other call runs its handler as before.
        if ctx.may_speak_here is not None and tool.speaks_here and not ctx.may_speak_here():
            result = ASKING_FIRST_REFUSAL
        else:
            with turn_log.timed(tool.name, phase="tool_execution"):
                result = await tool.handler(args, ctx)
    except Exception as exc:  # a failing tool is reported to the model, not fatal to the turn
        result = f"error: {exc}"
    if carries_outside_content(result):
        ctx.mark_untrusted()
    turn_log.event(
        "tool", name=tool.name, call_id=call.get("id"), arguments=function.get("arguments"), result=result,
        offered=True, error=result.startswith("error:"), duration_ms=round((monotonic() - start) * 1000),
    )
    if result.startswith("error:"):
        # The turn log keeps only the step; the journal says why, so a refused call is not mistaken for a done one.
        turn_log.step(f"{tool.name} refused")
        log.info("tool %s refused in chat %s: %s", tool.name, ctx.chat_id, result[6:].strip()[:200])
    return result


def media_promise_request(
    unkept: set[str], media_offered: frozenset[str], *, unknown_sticker: str | None = None, labels: Sequence[str] = (),
) -> str:
    """What the model is told when a bubble promises media that its fields do not carry (`unknown_sticker`: the pick
    it made that Dom has no sticker for), or shows the sticker labels that only name a pick (`labels`)."""
    now = sorted(unkept & media_offered)
    never = sorted(unkept - media_offered)
    parts = ["Your reply promises media that it does not carry, so nothing would be sent."] if unkept else []
    if unknown_sticker:
        parts.append(f'"{unknown_sticker}" is not one of your stickers. Put the closest one you have from the list in '
                     'your note in "sticker". If you send none, say in your own words, in this same answer, that you have '
                     'no sticker for that, and keep what else you were saying.')
    if labels:
        parts.append(f"Your bubbles show sticker labels ({', '.join(dict.fromkeys(labels))}). They only name a pick for "
                     'the "sticker" field and mean nothing to the reader: never write them in a bubble. Send the one you '
                     'mean in "sticker" instead of listing them.')
    if now:
        shapes = " or ".join(MEDIA_FIELD_SHAPES[field] for field in now)
        parts.append(f"To send the {' and '.join(MEDIA_NAMES[f] for f in now)}, add {shapes} to your answer; otherwise take the promise out of your bubbles.")
    if never:
        parts.append(f"You can't send a {' or '.join(MEDIA_NAMES[f] for f in never)} right now, so take that promise out of your bubbles.")
    return " ".join(parts) + " " + FINAL_REQUEST


# A day or time as an answer writes it: "today 04:35", "Mon 14 Dec 15:00", "this morning", "9am".
_WHEN = re.compile(
    rf"\b(?:(?:this|tomorrow)\s+(?:morning|afternoon|evening|night)\b|{notes_mod.CALENDAR_DATE_PATTERN}"
    rf"|{notes_mod.CALENDAR_DAY_PATTERN}\b|{notes_mod.CLOCK_TIME_PATTERN}|{notes_mod.RELATIVE_TIME_PATTERN})",
    re.IGNORECASE,
)


def _when_mentions(text: str) -> list[str]:
    """Keep the order and repeats of each run of days and times ("Mon 14 Dec 15:00")."""
    phrases: list[str] = []
    start = end = None
    for match in _WHEN.finditer(text):
        if end is not None and re.fullmatch(r"[\s,]*(?:at\s+)?", text[end:match.start()]):
            end = match.end()
            continue
        if start is not None:
            phrases.append(text[start:end].strip(" ,"))
        start, end = match.start(), match.end()
    if start is not None:
        phrases.append(text[start:end].strip(" ,"))
    return phrases


def when_phrases(text: str) -> list[str]:
    """Quote each distinct time once in the rewording prompt."""
    return list(dict.fromkeys(_when_mentions(text)))


def nudged_media_request(fields: Sequence[str]) -> str:
    """What the model is told when a good moment for media got none. Only a media field is read from its answer."""
    names = " or ".join(f"a {MEDIA_NAMES[field]}" for field in fields)
    shapes = " or ".join(MEDIA_FIELD_SHAPES[field] for field in fields)
    return (
        f"This was a good moment for {names}, and your answer has none (a sticker is not one). Your words go out as "
        f"they are, so return only what to add, as a JSON object with {shapes}. In it, say something your text doesn't. "
        'If it would feel off, return {"no_response": true}.'
    )


def style_request(notes: list[str], first: Actions | None = None) -> str:
    """What the model is told when its reply runs long or reuses a worn bit. A bit is never named: naming it primes it.
    The rewording keeps what the first answer said: tools are withheld, so a promise it added would be dropped, and the
    paid rewording with it. Its days and times are quoted back word for word (R4-4: a rewording turned "water cactus
    (today 10:00)" into "cactus water tonight")."""
    when = when_phrases(" ".join(bubble.text for bubble in first.bubbles)) if first is not None else []
    keep = (" Write every day and time exactly as your first answer did: " + ", ".join(f'"{w}"' for w in when) + "."
            if when else "")
    return (
        " ".join(n[0].upper() + n[1:] for n in notes) + " Keep what your first answer said, its facts and its point, "
        f"and change only its length or wording; add no new claim about what you did or will do.{keep} {FINAL_REQUEST}"
    )


def action_promise_request(sentence: str) -> str:
    """What the model is told when its final bubbles say it is about to do something and no tool was called."""
    return (
        f'Your reply says you are about to do something ("{sentence}") but no tool was called, and nothing runs after '
        "your answer. If one of your tools does it, call it now and then answer; if it is not something you can do "
        "now, answer again with the promise reworded or taken out. Keep any instruction or command you gave them. "
        f"{FINAL_FORMAT}"
    )


def completion_request(sentence: str, *, tools_available: bool, tools: Sequence[str] = ()) -> str:
    """What the model is told when a bubble claims a requested action done that no tool did this turn."""
    correction = (
        f'Your reply says it is done ("{sentence}"), but the tool that does it was not called successfully this turn. '
        "Only report what actually happened. "
    )
    if tools_available:
        which = f" ({', '.join(tools)})" if tools else ""
        correction += f"If the owner asked for it and your tool{which} can do it, call it now. "
    return correction + f"If you can't do it, say what is still needed. {FINAL_FORMAT}"


def later_request(sentence: str, *, tools_available: bool, waiting: str = "") -> str:
    """What the model is told when a bubble takes on something for later that nothing this turn will do. `waiting`: where
    a question it asked stands, when the promise was about that answer."""
    if waiting:
        return (
            f'Your reply promises an answer too soon ("{sentence}"). What is true: {waiting} Say that instead, and promise '
            f"nothing that does not wait on the owner's OK. {FINAL_FORMAT}"
        )
    correction = (
        f'Your reply takes on something for later ("{sentence}"), and nothing will do it: nothing runs after your '
        "answer. A reminder only sends its note at its time; it can't check, watch, chase or tell anyone else. "
    )
    if tools_available:
        correction += (
            "If one of your tools really does it and the owner asked or agreed, call it now; don't repeat a call that "
            "already ran or whose outcome is unsure. "
        )
    return correction + (
        "Otherwise take the promise out, say plainly what you can't do and offer what you can, such as a reminder. "
        f"Keep any instruction or command you gave them. {FINAL_FORMAT}"
    )


def owner_note_request(sentence: str, *, tools_available: bool) -> str:
    """What the model is told when a bubble says something was or will be passed to the owner and nothing backs it."""
    correction = (
        f'Your reply says it was or will be passed on ("{sentence}"), but no note to the owner backs that. '
    )
    if tools_available:
        correction += "If they asked you to pass it on, call tell_owner now, then say only that it is queued. "
    return correction + f"Otherwise reword it, and never say it was sent. {FINAL_FORMAT}"


def watched_request(sentence: str, *, tools_available: bool) -> str:
    """What the model is told when a bubble says it watched a video that no result this turn shows it did."""
    correction = (
        f'Your reply says you watched it ("{sentence}"), but no watch_video result this turn shows that for every video '
        "you mean. "
    )
    if tools_available:
        correction += "If you haven't tried the link yet, call watch_video with it now. "
    return correction + (
        "If you can't watch it, don't claim to or describe what is in it; say so plainly, or react only to what a "
        f"result gave you. {FINAL_FORMAT}"
    )


def picture_request(sentence: str) -> str:
    """What the model is told when a bubble says how a video looks and it never saw the picture."""
    return (
        f'Your reply says how the video looks ("{sentence}"), but no watch_video result this turn shows that you saw '
        "its picture. Don't claim or describe anything visual; go only by the captions, sound and details a result gave "
        f"you. {FINAL_FORMAT}"
    )


def tool_invocation(function: dict) -> tuple[str, str]:
    arguments = function.get("arguments") or "{}"
    try:
        arguments = json.dumps(json.loads(arguments), sort_keys=True)
    except (ValueError, TypeError, RecursionError):
        arguments = str(arguments)
    return function["name"], arguments


def _existing_results(messages: list[dict], offered: dict[str, Tool]):
    # IDs only pair results within their assistant batch. Providers may reuse them on later calls.
    functions = {}
    for message in messages:
        if message.get("role") == "assistant":
            functions = {
                str(call["id"]): function
                for call in message.get("tool_calls") or () if isinstance(call, dict) and call.get("id")
                if isinstance(function := call.get("function"), dict) and function.get("name") in offered
            }
        elif message.get("role") == "tool":
            if function := functions.pop(str(message.get("tool_call_id") or ""), None):
                yield function, str(message.get("content") or "")
        else:
            functions.clear()


async def run_turn(
    client: ChatClient | FallbackClient,
    messages: list[dict],
    tools: list[Tool],
    ctx: TurnCtx,
    max_steps: int = 6,
    rescue: Rescue | None = None,
    run_tool: ToolRunner = execute_tool_call,
    escalation: EscalationTurn | None = None,
    media_offered: frozenset[str] | None = None,
    keep_word: bool = False,
    required_tool: tuple[str, str] | None = None,
    style: tone.TurnStyle | None = None,
    media_nudge: bool = False,
    media_requested: bool = False,
    media_asked: frozenset[str] = frozenset(),
    repair_state: TurnRepairState | None = None,
    requested: tuple[RequestedAction, ...] = (),
    intent: Callable[[], Awaitable[TurnIntent]] | None = None,
    stickers: Mapping[str, Sequence[str]] | None = None,
) -> Actions:
    """Run one turn. Dom never sends raw model text: only valid actions leave this function.

    Required tools, completion claims, action promises, media promises and style share one put-back. Pass the same
    `repair_state` when composing the same turn again.

    With `media_offered` (the media fields this turn's note offers), a bubble that promises media its field does not
    carry can be put back to the model, to set the field or drop the promise. Any unkept media promise remaining
    after that chance is cut.

    With `keep_word`, final bubbles that say Dom is about to do something ("i'll add it", "let me check") on a turn
    that offered tools and called none are put back once with the tools still on offer. All drafts, including style
    or recovery drafts, go through the final ledger verification. Unsupported claims are cut or replaced.

    With `style` (a turn that answers someone), the reply keeps to D24's bubble limit, and is put back once when it
    runs long against the room and the messages answered, or reuses a phrase Dom has used a lot lately (dom.style).
    A turn that called a tool, or one the caller exempts (`check_length`), is not length-checked. The second answer's
    bubbles replace the first answer's. A rewording with an unbacked completion claim or an action promise is
    dropped and the first answer goes out.

    A reply that is not valid actions (or a turn that runs out of steps) is asked again once without
    tools, then put to the fallback model; if that fails too, NoFinalAnswer is raised so the caller can
    tell a lost reply from a chosen silence. Before that, plain prose that Jev judges a finished message is
    sent as it is (`rescue`), which saves the second model call.

    With `media_nudge` (the note named a good moment for media, dom.studio.moments), a turn that calls a tool hears,
    with the tool results, that the nudge no longer applies. The reply drops all studio fields and cuts any media
    promises. Explicitly requested media (`media_requested`) stays on the normal path.

    `media_asked` (dom.actions.asked_media) holds what was asked for that only a media field sends, a sticker or a GIF:
    a bare "here you go" in a reply that carries no media then counts as an unkept promise of it, and the ask is not a
    request for a send tool.

    `stickers` (the sendable table, `Stickers.sendable`): a "sticker" pick that isn't in it carries nothing, so a
    hand-over beside it is an unkept promise (R2-4); a bubble that shows a sticker label (📚2) is put back with the
    promise, and a label still standing goes out as its bare emoji (R3-3)."""
    if repair_state is None:
        repair_state = TurnRepairState()
    ledger = repair_state.ledger
    note_request = memory_request(ctx)
    invocation_counts: Counter[tuple[str, str]] = Counter()
    check_media_promises = media_offered is not None or media_nudge or repair_state.media_nudge_withdrawn
    toolset = TurnTools(tools, ctx)
    offered = toolset.offered

    def record(function: dict, result: str) -> Receipt:
        invocation = tool_invocation(function)
        invocation_counts[invocation] += 1
        entry = ledger.record(function, result, (*invocation, invocation_counts[invocation]))
        if entry.tool in offered and entry.outcome == "done":
            repair_state.tools_succeeded.add(entry.tool)
        return entry

    guard = RepetitionGuard()
    for function, result in _existing_results(messages, offered):
        if result not in SKIPPED_RESULTS:
            guard.observe(tool_invocation(function), record(function, result))

    required_reminder = False

    def apply(raw_requested: tuple[RequestedAction, ...], req_tool: tuple[str, str] | None) -> None:
        nonlocal required_reminder, requested, required_tool
        required_tool = req_tool
        required_reminder = (
            required_tool is not None and required_tool[0] == "remind" and "remind" in offered
            and required_tool[1].startswith(REMIND_REQUEST)
        )
        requested = tuple(
            action for action in raw_requested
            if not ((media_requested or media_asked) and action.kind == "send")
        )

    apply(requested, required_tool)
    messages = list(messages)
    trace: list[str] = []  # one entry per model call, logged once per turn
    tools_called = required_reminder and ledger.reminder_created()
    called: set[str] = set()  # every tool the model called this turn
    intent_resolved = reminder_guessed = False

    def drop_moved() -> None:
        """A reminder only the wording fallback thinks was asked for is not asked for again once this turn moved the
        one the message points at ("remind me at 6 instead"): the put-back would set a second one."""
        if reminder_guessed and contextual.only_moved(ledger, ctx):
            apply(tuple(action for action in requested if action.kind != "reminder"),
                  None if required_reminder else required_tool)

    async def resolve() -> None:
        nonlocal intent_resolved, reminder_guessed, tools_called
        if intent_resolved or intent is None:
            drop_moved()
            return
        intent_resolved = True
        verdict = await intent()
        reminder_guessed = verdict.source == "regex"
        next_required = required_tool
        if verdict.reminders and "remind" in offered:
            suffix = f" {REMIND_SEVERAL}" if verdict.reminders > 1 else ""
            next_required = ("remind", f"{REMIND_REQUEST}{suffix}")
        elif ctx.is_owner_dm() and verdict.support == "history" and "search" in offered and (
            next_required is None or next_required[0] == "web_search"
        ):
            next_required = ("search", "Search the chat with search now, even if you recall the answer. "
                             "Use relevant keywords, keep it local and report only what the results support.")
        elif next_required is None and not verdict.requested and ctx.is_owner_dm():
            if verdict.support == "planning" and "task_mode" in offered and not ctx.task_mode_active:
                next_required = ("task_mode", "For sustained planning together, call task_mode with action=start "
                                 "and a short reason, then continue the plan. Only say you switched if it worked.")
        apply(verdict.requested, next_required)
        drop_moved()
        tools_called = tools_called or (required_reminder and ledger.reminder_created())

    async def restrict_task_tools(*, plugin: bool) -> None:
        await toolset.restrict_for_task(
            plugin=plugin, note_request=note_request, resolve=resolve, wanted=lambda: (requested, required_tool),
        )

    prior_tasks = [e for e in ledger.entries if e.tool in TASK_TOOLS]
    if prior_tasks:
        await restrict_task_tools(plugin=any(e.tool == "page_capabilities" or "plugin_name" in e.facts
                                             for e in prior_tasks))
    await toolset.open()
    fingerprint = prompt_fingerprint(messages, toolset.schemas)
    log.info("prompt chat=%s %s", ctx.chat_id, fingerprint)
    turn_log.event(
        "prompt", fingerprint=fingerprint, scope=ctx.scope, messages=len(messages), tools=list(offered),
        escalation=escalation is not None,
    )

    failed_over = False  # an answer came from a fallback after the primary failed (a stalled home lab): no style round

    async def complete(
        prompt: list[dict], tools: list[dict], *, on_fallback: bool = False, repair: bool = False,
    ) -> dict:
        nonlocal failed_over
        with observe_route(client) as route, turn_log.measure_phase("repair_retry") if repair else nullcontext():
            if escalation is not None:
                reply = await escalation.complete(client, prompt, tools, on_fallback=on_fallback)
            elif on_fallback and isinstance(client, FallbackClient):
                reply = await client.complete_on_fallback(prompt, tools)
            else:
                reply = await client.complete(prompt, tools)
        # A rewording would start at the stalled primary again, even after a successful plain-response repair.
        failed_over = failed_over or route.used_fallback or route.stalled
        if isinstance(content := reply.get("content"), str):
            if "<" in content:
                content = _visible_reply(content)
                reply = {**reply, "content": content}
            if ctx.scope == "group" and not repair_state.private_reply and ("private" in content or "\\u" in content):
                repair_state.private_reply = _private_draft(content)
        return reply

    def sticker_faults(actions: Actions) -> tuple[Actions, str | None, list[str]]:
        """`actions` as the media-promise check reads them (a sticker pick Dom has no sticker for carries nothing), that
        pick, and the sticker labels the bubbles show."""
        if stickers is None:
            return actions, None, []
        unknown = actions.sticker if actions.sticker and resolve_sticker(stickers, actions.sticker) is None else None
        labels = [label for bubble in actions.bubbles for label in shown_labels(bubble.text, stickers)]
        return (actions.model_copy(update={"sticker": None}) if unknown else actions), unknown, labels

    def cut_unknown(checked: Actions, unknown: str | None) -> Actions:
        """`checked` (its unknown sticker pick already taken out) with every sentence that promises media nothing
        carries cut out. A pick still unknown when a sticker was asked for is told plainly, beside whatever else the
        reply says: the sticker is not coming, and the reader should not wait for it."""
        cut = checked.without_unkept_media_promises(media_asked)
        said_so = any("sticker" in bubble.text.casefold() for bubble in cut.bubbles)  # judged after the cut: "here's a sticker" is gone
        if unknown and "sticker" in media_asked and not said_so:
            left = [bubble for bubble in cut.bubbles if bubble.text != NOTHING_LEFT]  # the line says it better
            cut = cut.model_copy(update={"bubbles": [*left, Bubble(text=NO_STICKER)]})
        return cut

    def keep_draft_words(draft: Actions, repair: Actions) -> Actions:
        """A repair that talks only about the sticker (none, or "no cat sticker") is not the whole answer: what the
        draft said besides, and the repair does not carry on, stays before it."""
        if any("sticker" not in bubble.text.casefold() for bubble in repair.bubbles):
            return repair
        heard = notes_mod.topic_words(" ".join(bubble.text for bubble in repair.bubbles))
        lost = [
            bubble for bubble in cut_unknown(sticker_faults(draft)[0], None).bubbles
            if bubble.text != NOTHING_LEFT and (words := notes_mod.topic_words(bubble.text)) and not notes_mod.shared_words(words, heard)
        ]
        return repair.model_copy(update={"bubbles": [*lost, *repair.bubbles]}) if lost else repair

    async def succeed(actions: Actions) -> Actions:
        if stickers is not None and any(shown_labels(bubble.text, stickers) for bubble in actions.bubbles):
            turn_log.step("sticker labels taken out")
            actions = actions.model_copy(update={"bubbles": [
                bubble.model_copy(update={"text": without_labels(bubble.text, stickers)}) for bubble in actions.bubbles
            ]})
        # A stale parallel call may still be narrated as a prepared card. When
        # the build was the only effect, answer from its receipt in that case.
        if toolset.withdrawn and ledger.only_build_after_withdrawal(toolset.withdrawn):
            turn_log.step("Queued build receipt")
            actions = Actions(bubbles=[Bubble(text=QUEUED_BUILD)])
        if required_reminder and not (ledger.reminder_created() or ledger.job_proposed()):
            turn_log.step("Reminder not set")
            log.info("chat %s: reminder not set", ctx.chat_id)
        if required_tool and required_tool[0] == "search" and "search" in offered:
            # A second confident answer is still a guess if the lookup failed or returned no matches.
            reads = ledger.match("search", "run")
            if not reads:
                turn_log.step("History search unverified")
                actions = Actions(bubbles=[Bubble(text=HISTORY_UNVERIFIED)])
            elif not any(read.facts["hits"] for read in reads):
                turn_log.step("History search empty")
                actions = Actions(bubbles=[Bubble(text=HISTORY_EMPTY)])
        actions = await verify(
            actions, ledger, requested, ctx, keep_word and bool(offered or requested),
            required_reminder=required_reminder,
        )
        if ctx.scope == "group" and (repair_state.private_reply or actions.private):
            # This also covers the final receipt or a rewrite that kept only the words of a private draft.
            if not actions.private:
                turn_log.step("Private audience retained")
            actions = actions.owner_only()
        trace.append("final")
        turn_log.step("final")
        turn_log.event("actions", actions=actions.model_dump(mode="json", exclude_none=True))
        log.info("turn chat=%s scope=%s calls=%d [%s]", ctx.chat_id, ctx.scope, len(trace), " ".join(trace))
        return actions

    def capped(actions: Actions) -> Actions:
        if style is None:
            return actions
        return actions.capped(tone.bubble_limit(style.answered, MAX_BUBBLES))

    async def style_faults(actions: Actions) -> list[str]:
        """Why the reply's style is put back, as notes for the model; empty when it isn't (or can't be: P2)."""
        if style is None or repair_state.put_back_used or actions.no_response or not actions.bubbles:
            return []
        texts = [bubble.text for bubble in actions.bubbles]
        notes = []
        if style.check_length and not tools_called and tone.too_long(texts, style.answered, style.room, style.factor):
            notes.append(tone.length_request(texts, style.answered, style.room))
        bits = [bit for text in texts for bit in tone.repeated_bits(text, style.recent, topic=style.answered)]
        if bits and not (style.shared is not None and await style.shared(bits)):
            notes.append(tone.REPEAT_REQUEST)
        return notes

    def unbacked() -> tuple[RequestedAction, ...]:
        owner_text = "\n".join(ctx.owner_texts or ())
        # A card or undo preview is as far as a send can go this turn. Asking again could file a duplicate.
        # The final ledger check still cuts any claim that it went out.
        return tuple(
            action for action in requested
            if not (action.kind == "send" and ledger.filed_messages()) and not backed(ledger, action, owner_text)
        )

    def question_issue(actions: Actions) -> str | None:
        """A filed question can be described more accurately, never sent again to fix the wording."""
        if actions.no_response or not ledger.question_filed():
            return None
        return draft_issue(actions, ledger, requested, ctx, keep_word, reason_only="chat send")

    def completion_claim(actions: Actions) -> str | None:
        if actions.no_response:
            return None
        if note_request:
            if issue := draft_issue(actions, ledger, requested, ctx, keep_word, reason_only="memory"):
                return issue
        for reason in ("video", "picture"):
            if issue := draft_issue(actions, ledger, requested, ctx, keep_word, reason_only=reason):
                return issue
        return actions.completion_claim(unbacked()) or later_issue(actions, ledger, ctx)

    def actions_claim(sentence: str) -> bool:
        """Whether a sentence claims a requested action done, which is put back as that rather than as a promise."""
        return Actions(bubbles=[Bubble(text=sentence)]).completion_claim(unbacked()) is not None

    def completion_put_back(sentence: str, reply: dict | None, *, tools_available: bool) -> list[dict]:
        repair_state.put_back_used = True
        trace.append("completion claim")
        turn_log.step("Completion claim put back")
        log.info("requested action claimed done in chat %s with no tool result for it", ctx.chat_id)
        if note_request and draft_issue(Actions(bubbles=[Bubble(text=sentence)]), ledger, requested, ctx,
                                        keep_word, reason_only="memory"):
            action = "remove the note" if note_request == "remove" else "remember it"
            correction = (
                "The background memory pass handles explicit owner note requests after the chat. "
                f"Say naturally that you'll {action}. The Noted notice confirms any applied change. "
                f"{FINAL_FORMAT}"
            )
        elif draft_issue(Actions(bubbles=[Bubble(text=sentence)]), ledger, requested, ctx, keep_word,
                         reason_only="missing chat draft"):
            follow = ""
            if tools_available and "message_chat" in offered:
                toolset.retain({"message_chat"})
                toolset.refresh()
                follow = ("The owner named the recipient before the colon. If one approved chat matches, "
                          "use message_chat once with only the outgoing text after the colon. Check the result. ")
            correction = (
                f"No chat message was filed. {follow}"
                f"If the recipient is unclear, ask which chat. Otherwise state the actual status. {FINAL_FORMAT}"
            )
        elif question_issue(Actions(bubbles=[Bubble(text=sentence)])):
            states = ". ".join(feedback(e) for e in ledger.filed_messages() if "question" in e.facts)
            follow = (f"Use the remaining tools for the other requested work before answering. {FINAL_FORMAT}"
                      if tools_available else FINAL_REQUEST)
            correction = (
                f"Replace the unsent draft. {states}. Give the status in one line without announcing a correction. "
                f"Keep any other verified results. {follow}"
            )
        elif draft_issue(Actions(bubbles=[Bubble(text=sentence)]), ledger, requested, ctx, keep_word,
                         reason_only="video"):
            correction = watched_request(sentence, tools_available=tools_available and "watch_video" in offered)
        elif draft_issue(Actions(bubbles=[Bubble(text=sentence)]), ledger, requested, ctx, keep_word,
                         reason_only="picture"):
            correction = picture_request(sentence)
        elif draft_issue(Actions(bubbles=[Bubble(text=sentence)]), ledger, requested, ctx, keep_word,
                         reason_only=discretion.UNBACKED):
            correction = owner_note_request(sentence, tools_available=tools_available and "tell_owner" in offered)
        elif (not actions_claim(sentence)) and later_issue(Actions(bubbles=[Bubble(text=sentence)]), ledger, ctx):
            held = later_claim(sentence, ledger, ctx) == "later answer"
            correction = later_request(
                sentence, tools_available=tools_available, waiting=" ".join(ledger.message_lines()) if held else "")
        else:
            # "your tool can do it" alone left a chat model answering with empty JSON (#418): name the tool
            named = sorted({name for action in unbacked() for name in action.tools if name in offered})
            correction = completion_request(sentence, tools_available=tools_available, tools=named)
        return [
            {"role": "assistant", "content": (reply or {}).get("content") or ""},
            {"role": "user", "content": correction},
        ]

    async def settle(
        actions: Actions, reply: dict | None, *, restyle: bool = True,
        history: list[dict] | None = None, on_fallback: bool = False,
    ) -> Actions:
        """Check recovery answers, apply the withdrawal and use any remaining put-back for media or style."""
        turn_history = messages if history is None else history
        if sentence := question_issue(actions) or completion_claim(actions):
            if not repair_state.put_back_used:
                # Malformed-answer recovery already withdrew the tools. Keep them withdrawn for this put-back.
                nudge = completion_put_back(sentence, reply, tools_available=False)
                try:
                    fixed = _final(await complete([*turn_history, *nudge], WithheldTools(toolset.schemas), on_fallback=on_fallback, repair=True))
                except (ModelCallSkipped, ChatBudgetExhausted):
                    raise
                except Exception as exc:
                    log.warning("completion claim put-back failed in chat %s (%s)", ctx.chat_id, type(exc).__name__)
                    fixed = None
                if fixed is not None:
                    actions = fixed
        nudge_withdrawn = repair_state.media_nudge_withdrawn and not media_requested
        if nudge_withdrawn:
            actions = actions.without_studio_media()
        checked, unknown, labels = sticker_faults(actions)
        unkept = checked.unkept_media_promises(media_asked) if check_media_promises and not actions.no_response else set()
        if (unkept or labels or unknown) and (nudge_withdrawn or repair_state.put_back_used):
            if unkept or unknown:  # a pick he has no sticker for is never sent: it would go out as a bare emoji (R4-5)
                turn_log.step("media promise cut")
                actions = cut_unknown(checked, unknown)
            unkept, labels, unknown = set(), [], None  # a label left goes out as its bare emoji (`succeed`)
        if not unkept and not labels and not unknown:
            actions = capped(actions)
            notes = await style_faults(actions) if restyle and not failed_over else []
            if not notes:
                return await succeed(actions)
            return await succeed(await restyled(actions, reply, notes))
        repair_state.put_back_used = True
        trace.append("media promise")
        turn_log.step("media promise")
        log.info("media promised in chat %s without its field: %s%s", ctx.chat_id, ", ".join(sorted(unkept)),
                 " (sticker labels shown)" if labels else "")
        request = media_promise_request(
            unkept, media_offered or frozenset(), unknown_sticker=unknown, labels=labels,
        )
        nudge = [*turn_history, {"role": "assistant", "content": (reply or {}).get("content") or ""},
                 {"role": "user", "content": request}]
        try:
            fixed = _final(await complete(nudge, WithheldTools(toolset.schemas), on_fallback=on_fallback, repair=True))
        except (ModelCallSkipped, ChatBudgetExhausted):
            raise  # a spend or chat cap stops the turn, as it does in every other round
        except Exception as exc:  # the promise is a lesser fault than losing the reply
            log.warning("media promise nudge failed in chat %s (%s)", ctx.chat_id, type(exc).__name__)
            fixed = None
        # A repair that answers nothing ("no_response", or no bubble and no media) leaves the draft's words standing.
        usable = fixed is not None and not fixed.no_response and not fixed.says_nothing()
        result = capped(keep_draft_words(actions, fixed) if usable else actions)
        checked, still_unknown, _ = sticker_faults(result)
        if still_unknown or checked.unkept_media_promises(media_asked):  # one repair only: what still stands is cut out, never sent
            turn_log.step("media promise cut")
            result = cut_unknown(checked, still_unknown)
        return await succeed(result)

    async def restyled(actions: Actions, reply: dict | None, notes: list[str]) -> Actions:
        """The first answer with the bubbles of the answer to one style put-back, sent as they stand (capped, and with
        no unkept media promise). Only the wording is put back: everything else (private, voice, image, sticker, the
        reaction) stays as the first answer had it, and a second answer with no bubbles leaves the first as it was."""
        repair_state.put_back_used = True
        repeat = tone.REPEAT_REQUEST in notes
        long = any(note != tone.REPEAT_REQUEST for note in notes)
        trace.append("style")
        turn_log.step("Style put back")
        turn_log.event("style", long=long, repeat=repeat)  # never the phrase
        log.info("style put back in chat %s (long=%s repeat=%s)", ctx.chat_id, long, repeat)
        nudge = [*messages, {"role": "assistant", "content": (reply or {}).get("content") or ""},
                 {"role": "user", "content": style_request(notes, actions)}]
        try:
            fixed = _final(await complete(nudge, WithheldTools(toolset.schemas), repair=True))
        except (ModelCallSkipped, ChatBudgetExhausted):
            # the first answer is whole and already paid for: a cap reached by the optional rewording sends it as is
            log.info("style nudge stopped by a spend cap in chat %s; the first answer goes out", ctx.chat_id)
            fixed = None
        except Exception as exc:  # a long reply is a lesser fault than losing it
            log.warning("style nudge failed in chat %s (%s)", ctx.chat_id, type(exc).__name__)
            fixed = None
        if fixed is not None and (completion_claim(fixed) or (
            keep_word and offered and not tools_called and fixed.action_promise() is not None
        )):
            # The tools are withheld for rewording, so the first answer goes out.
            turn_log.step("Style rewording dropped: promise")
            log.info("style rewording in chat %s promised an action; the first answer goes out", ctx.chat_id)
            fixed = None
        if fixed is not None and fixed.bubbles and (
            _when_mentions(" ".join(b.text for b in actions.bubbles))
            != _when_mentions(" ".join(b.text for b in fixed.bubbles))
        ):
            # Even a conversational answer can carry a schedule with no tool receipts to verify it against.
            turn_log.step("Style rewording dropped: time change")
            fixed = None
        if fixed is None or fixed.no_response or not fixed.bubbles:
            result = actions
        else:
            result = actions.model_copy(update={"bubbles": capped(fixed).bubbles})
            checked = await verify(
                result, ledger, requested, ctx, keep_word and bool(offered or requested),
                required_reminder=required_reminder,
            )
            if checked.bubbles != result.bubbles:
                # The rewording got a claim wrong ("cactus water tonight"): the claim check would cut it, and the
                # content with it (R4-4). The first answer said it right, so it goes out instead.
                turn_log.step("Style rewording dropped: claim check")
                log.info("style rewording in chat %s failed the claim check; the first answer goes out", ctx.chat_id)
                result = actions
        if check_media_promises and result.unkept_media_promises(media_asked):
            turn_log.step("media promise cut")
            result = result.without_unkept_media_promises(media_asked)
        return result

    def required_tool_missing() -> bool:
        """A required tool that is offered and has not done its job this turn."""
        if required_tool is None or required_tool[0] not in offered:
            return False
        name = required_tool[0]
        if name == "remind":
            if required_reminder and ledger.job_proposed():
                return False  # scheduled work went up as a job card: a reminder too would send its text word for word
            return not (ledger.reminder_created() if required_reminder else any(
                item.facts.get("include_history") for item in ledger.match("remind", "list")
            ))
        if name == "search":
            return not ledger.match("search", "run")
        if name == "task_mode":
            return not ledger.task_mode_on(ctx.task_mode_active)
        return name not in repair_state.tools_succeeded and name not in called

    malformed_put_back = False

    def put_back_malformed(reply: dict) -> bool:
        """A malformed final while something asked for is still undone is asked again once with the tools on offer. The
        recovery below withholds them, so a model that wrote its plan ("set the reminder for 01:14") as prose could
        then only answer in words, and claimed it done with nothing behind it. Like that recovery, this is a format
        correction: it leaves the turn's one put-back for the answer (an escalated retry on another model needs it)."""
        nonlocal malformed_put_back
        undone = tuple(item for item in unbacked() if not (item.kind == "reminder" and ledger.job_proposed()))
        if malformed_put_back or not offered or not (required_tool_missing() or undone):
            return False
        malformed_put_back = True
        trace.append("malformed put back")
        turn_log.step("Malformed reply put back")
        log.info("malformed reply in chat %s with a request still undone; put back once with tools", ctx.chat_id)
        task = required_tool[1] if required_tool_missing() else (
            "What the owner asked for has not been done yet: no tool has done it this turn. If one of your tools "
            "does it, call it now; if not, or if a detail is missing, say so plainly."
        )
        messages.append({"role": "assistant", "content": reply.get("content") or ""})
        messages.append({"role": "user", "content": (
            f"Your last reply was not the required JSON object ({malformed_shape(reply)}). {task} Never say it is "
            "done, set or saved unless a tool result this turn shows it. "
            f"{FINAL_FORMAT}"
        )})
        return True

    required_first: Actions | None = None  # the answer a required-tool put-back asked again about

    def put_back_required_tool(actions: Actions | None, reply: dict | None) -> bool:
        """Give a required tool one put-back. A reminder needs a successful call, including on a recomposed turn. The
        answer put back is kept: if the retry comes back empty or fails, it goes out instead (F-3)."""
        nonlocal required_first
        if repair_state.put_back_used or not required_tool_missing():
            return False
        repair_state.put_back_used = True
        # A first answer kept for a search is a guess with no search behind it ("the rovers won it 3-1"): never kept.
        if (actions is not None and not actions.no_response and not actions.says_nothing()
                and required_tool[0] not in ("search", "web_search")):
            required_first = actions
        trace.append("required tool")
        turn_log.step("Required tool put back")
        log.info("chat %s: %s was asked for and did not complete, put back once", ctx.chat_id, required_tool[0])
        messages.append({"role": "assistant", "content": (reply or {}).get("content") or ""})
        messages.append({"role": "user", "content": required_tool[1]})
        return True

    def first_answer(why: str) -> tuple[Actions, dict | None]:
        """The answer the required-tool put-back asked again about, when the retry gave `why` instead (F-3: "remind me
        yesterday at 5pm" answered rightly, then the retry said nothing, and only 👀 went out)."""
        assert required_first is not None
        trace.append("first answer")
        turn_log.step("Required tool retry gave nothing; the first answer goes out")
        log.info("chat %s: the required-tool retry gave %s; the first answer goes out", ctx.chat_id, why)
        if required_reminder and not (ledger.reminder_created() or ledger.job_proposed()):
            # The first answer was written before any reminder was set, and none was: it says so ("you're all sorted"
            # is cut by the claim check; what is left never reads as set).
            if not required_first.bubbles:
                return required_first.model_copy(update={"bubbles": [Bubble(text=UNSET_REMINDER)]}), None
            last = required_first.bubbles[-1]
            if UNSET_REMINDER not in last.text:
                bubbles = [*required_first.bubbles[:-1], last.model_copy(update={"text": f"{last.text}\n{UNSET_REMINDER}"})]
                return required_first.model_copy(update={"bubbles": bubbles}), None
        return required_first, None

    async def put_back_untaken_nudge(actions: Actions, reply: dict | None) -> Actions:
        """At a good moment the note named (`media_nudge`), an answer with no voice note, photo or video note (a sticker
        is not one) is put back once to send it: the nudge alone left the choice to the model, which kept taking text.
        Only the media is taken from the second answer. The first answer stands as it was: a second pass that rewrote
        it swapped considered answers for short fragments that echoed the request."""
        if (not media_nudge or repair_state.media_nudge_withdrawn or repair_state.put_back_used or tools_called
                or actions.no_response or actions.private or not media_offered
                or actions.voice or actions.image or actions.video_note):
            return actions
        fields = [field for field in ("voice", "image", "video_note") if field in media_offered]
        if not fields:
            return actions
        repair_state.put_back_used = True
        trace.append("media nudge")
        turn_log.step("Media nudge put back")
        log.info("chat %s: a good moment for media and none sent; put back once", ctx.chat_id)
        request = nudged_media_request(fields)
        nudge = [*messages, {"role": "assistant", "content": (reply or {}).get("content") or ""},
                 {"role": "user", "content": request}]
        try:
            fixed = _final(await complete(nudge, WithheldTools(toolset.schemas), repair=True))
        except (ModelCallSkipped, ChatBudgetExhausted):
            fixed = None  # the first answer is whole and already paid for
        except Exception as exc:
            log.warning("media nudge failed in chat %s (%s)", ctx.chat_id, type(exc).__name__)
            fixed = None
        field = next((f for f in fields if fixed is not None and getattr(fixed, f)), None)
        if field is None:
            return actions
        added = getattr(fixed, field)
        words = added.text if field == "video_note" else added
        written = " ".join(bubble.text for bubble in actions.bubbles)
        # A voice note that fails is sent as its text, so neither an echo of the request nor the text said twice goes on.
        # A repeat drops the note, never the text: media is sent after the text and can be lost, the text can't.
        if tone.phrases(words) & tone.phrases(request) or (field != "image" and tone.says_again(words, written)):
            turn_log.step("Media nudge dropped")
            return actions
        update = {field: added, "outfit": fixed.outfit}
        if field == "image":
            update["image_place"] = fixed.image_place
        result = actions.model_copy(update=update)
        if fixed.inferred_media == field:
            result._inferred = field  # written as text there too: if it fails, the words are still never sent as text
        return result

    def put_back_action(actions: Actions, reply: dict | None) -> bool:
        """Give the model one chance to correct an unsupported completion or an unkept action promise."""
        if not repair_state.put_back_used and (sentence := completion_claim(actions)):
            messages.extend(completion_put_back(sentence, reply, tools_available=bool(offered)))
            return True
        if not keep_word or not offered or tools_called or repair_state.put_back_used or actions.no_response:
            return False
        sentence = actions.action_promise()
        if sentence is None:
            return False
        repair_state.put_back_used = True
        trace.append("action promise")
        turn_log.step("Action promise put back")
        turn_log.event("action_promise", sentence=sentence)
        log.info("action promised in chat %s with no tool call", ctx.chat_id)
        messages.append({"role": "assistant", "content": (reply or {}).get("content") or ""})
        messages.append({"role": "user", "content": action_promise_request(sentence)})
        return True

    def put_back(actions: Actions, reply: dict) -> bool:
        if ledger.question_filed():
            # Any correction, including one about a different action, must leave a filed question alone.
            remaining = {name for action in unbacked() for name in action.tools}
            if required_tool and required_tool_missing():
                remaining.add(required_tool[0])
            toolset.retain(remaining - {"message_chat"})
            toolset.refresh()
        if put_back_required_tool(actions, reply):
            return True
        if issue := question_issue(actions):
            if not offered or repair_state.put_back_used:
                return False  # settle corrects the delivery claim without tools
            messages.extend(completion_put_back(issue, reply, tools_available=True))
            return True
        if put_back_action(actions, reply):
            return True
        if not actions.no_response and not repair_state.put_back_used and not tools_called:
            sentence = draft_issue(actions, ledger, requested, ctx, keep_word and bool(offered or requested))
            if sentence:
                messages.extend(completion_put_back(sentence, reply, tools_available=bool(offered)))
                return True
        return False

    def local_observation(reply: dict, metadata: dict) -> Actions | None:
        """Without a prose judge, allow only a direct owner reply after one local diagnostic read."""
        if not (ctx.is_owner_dm() and ctx.sender_id == ctx.owner_id and ctx.reply_turn
                and ctx.owner_texts_unread and ctx.owner_texts):
            return None
        if ctx.tainted or requested or note_request or media_requested or media_asked or required_tool:
            return None
        if len(ledger.entries) != 1 or len(trace) != 1 or duplicate_rounds:
            return None
        read = ledger.entries[0]
        if read.outcome != "done" or read.mutation or (read.tool, read.action) not in {
            ("self_inspect", "run"), ("own_code", "changelog"),
        }:
            return None
        # Require an explicit normal finish and unmodified content (no stripped reasoning block).
        text = reply.get("content")
        if metadata["finish_reason"] != "stop" or not isinstance(text, str) or metadata["content_length"] != len(text):
            return None
        return lookup_reply(reply, messages, set(offered))

    refusals: Counter[tuple[str, str]] = Counter()  # (tool, refusal text) -> times seen this turn
    stuck = False
    duplicate_rounds = 0
    repairing = False
    incomplete_reminders = 0  # rounds in which a one-time create lacked its text or time, with none saved since
    correcting_reminder = False  # the next step is the one correction of the first such round
    revision = None  # the draft version revise_artifact would change, once this turn has read enough of it
    draft_saved = False
    if "artifact" in offered:
        from dom.artifact_tool import ARGUMENT_ERROR, NO_SAVE_LEFT, pinned, revision_target

        revision = await revision_target(ctx, max_steps)
    if "files" in offered:
        from dom.files_tools import bind_edit, edit_offer
    pick = None  # the one Google event or file the owner's message names, once this turn has read it
    if google := offered.keys() & {"calendar", "drive"}:
        from dom import google_pick
    for rounds_left in reversed(range(max_steps)):
        # Narrow this correction only, both what the model sees and what it may run. A compound request may
        # still need a different tool alongside the reminder.
        only_required = bool(
            repairing and required_tool and required_tool_missing()
            and (required_tool[0] in ("search", "task_mode") or (required_reminder and toolset.single_reminder))
        )
        round_tools, round_schemas = toolset.for_step(
            required_tool, only_required=only_required, revision=revision, pick=pick,
            remind_create=correcting_reminder, reminder_saved=toolset.single_reminder and ledger.reminder_created(),
            filed=toolset.filed_tools(ledger),
        )
        try:
            with response_metadata() as metadata:
                reply = await complete(messages, round_schemas, repair=repairing)
            repairing = False
        except (ModelCallSkipped, ChatBudgetExhausted):
            raise
        except Exception as exc:
            if required_first is None:
                raise
            # The required-tool put-back asked again about an answer that was whole: a retry that fails or times out
            # must not lose it (#418). It goes through the usual checks, as any first answer does.
            log.warning("required-tool retry failed in chat %s (%s)", ctx.chat_id, type(exc).__name__)
            actions, reply = first_answer("a failed call")
            return await settle(actions, reply, restyle=False)
        calls = reply.get("tool_calls")
        if calls and _well_formed(calls):
            if "artifact" in round_tools and not draft_saved:
                calls = [pinned(call, revision) for call in calls]  # the history keeps the call as the model made it
            if "files" in round_tools:
                calls = [bind_edit(call, ctx) for call in calls]
            for item in ctx.contextual:
                calls = [item.pinned(call) for call in calls]
            picked = set()  # which of these calls are changes to the picked item, as it was before any of them runs
            if pick is not None and pick.tool in round_tools:
                picked = {at for at, call in enumerate(calls) if call["function"]["name"] == pick.name}
                calls = [pick.pinned(call) if at in picked else call for at, call in enumerate(calls)]
            if any(c["function"]["name"] == "web_search" for c in calls):
                # The model may call the web before the parallel history verdict has arrived.
                await resolve()
                if required_tool and required_tool[0] == "search":
                    round_tools = {key: tool for key, tool in round_tools.items() if key != "web_search"}
            batch_names = {c["function"]["name"] for c in calls}
            if task_calls := batch_names & round_tools.keys() & TASK_TOOLS:
                # Filter even a copied tool set, before executing the first parallel call.
                await restrict_task_tools(plugin=bool(task_calls - {"start_desktop_task"}))
                round_tools = {name: tool for name, tool in round_tools.items() if name in offered}
            incomplete = any(
                not _complete_arguments(c["function"], tool, batch=len(calls) > 1)
                for c in calls if (tool := round_tools.get(c["function"]["name"])) is not None
            )
            trace.append("tools:" + ",".join(str((c.get("function") or {}).get("name")) for c in calls))
            for name in dict.fromkeys(call["function"]["name"] for call in calls):
                if name in round_tools and not incomplete:
                    turn_log.step(name)
            if incomplete:
                turn_log.step("Incomplete tool arguments")
            elif not any(call["function"]["name"] in round_tools for call in calls):
                turn_log.step("unavailable tool")
            messages.append(reply)
            if not incomplete:
                invoked = {call["function"]["name"] for call in calls} & round_tools.keys()
                tools_called = tools_called or bool(invoked)
                called.update(invoked)
            statuses = []
            skipped = 0
            reminder_incomplete = reminder_saved = False
            corrected_already = incomplete_reminders > 1
            format_refusals: set[str] = set()
            # Calls in one model response were written together. An edit can rely only on the
            # passages returned before this batch, even when a read happens to run first.
            before_reads = ctx.artifact_reads.copy() if len(calls) > 1 and "artifact" in batch_names else None
            for at, call in enumerate(calls):
                name = call["function"]["name"]
                key = tool_invocation(call["function"])
                if name not in round_tools:
                    result = await execute_tool_call(call, round_tools, ctx)
                elif incomplete:
                    result = "error: incomplete tool arguments. No calls in this batch ran. Resend complete arguments."
                    turn_log.event(
                        "tool", name=name, call_id=call.get("id"), arguments=call["function"].get("arguments"),
                        result=result, offered=True, error=True, duration_ms=0,
                    )
                elif duplicate := (SKIPPED_PENDING if name in toolset.filed_tools(ledger) else guard.skip(key)):
                    # Keep the provider's call/result pairs intact without a second
                    # execution, effect checkpoint or entry in the action ledger.
                    messages.append({"role": "tool", "tool_call_id": str(call.get("id") or ""), "content": duplicate})
                    skipped += 1
                    statuses.append("duplicate skipped, use earlier result")
                    turn_log.step("duplicate tool call skipped")
                    continue
                elif name == "remind" and toolset.single_reminder and ledger.reminder_created():
                    # A second call in the same response was written before the model saw the receipt.
                    result = "error: the one reminder requested is already saved. Use its receipt."
                elif name == "remind" and toolset.single_reminder and not one_time_create(key[1]):
                    result = "error: only one plain create is available for this request."
                elif (corrected_already and name == "remind" and one_time_create(key[1])
                      and not all(str(json.loads(key[1]).get(part) or "").strip() for part in ("text", "when"))):
                    result = STILL_MISSING_REMINDER
                    turn_log.step("Reminder still incomplete")
                else:
                    call_ctx = ctx
                    if before_reads is not None and name == "artifact" and json.loads(key[1]).get("action") == "revise":
                        call_ctx = replace(ctx, artifact_reads=before_reads)
                    if at in picked:
                        call_ctx = replace(ctx, google_pick=pick)
                    result = await run_tool(call, round_tools, call_ctx)
                entry = record(call["function"], result)
                if not incomplete and name in round_tools:
                    guard.observe(key, entry)
                draft_saved = draft_saved or (entry.tool == "artifact" and entry.mutation and entry.outcome == "done")
                if name == "remind" and name in round_tools:
                    reminder_saved = reminder_saved or (entry.action == "create" and entry.outcome == "done")
                    reminder_incomplete = reminder_incomplete or (
                        missing_reminder_fields(result) and one_time_create(key[1]))
                statuses.append(feedback(entry))
                messages.append({"role": "tool", "tool_call_id": str(call.get("id") or ""), "content": result})
                if name in round_tools and not result.startswith("error:"):
                    # A tool did something after the first answer was written ("can't do reminders right now", then
                    # the retry set one): that answer is stale, so it is never sent in place of a later one.
                    required_first = None
                if result.startswith("error:") and name in round_tools:
                    if incomplete or (name == "artifact" and result.startswith(ARGUMENT_ERROR)):
                        # An incomplete batch ran nothing. All its calls preceded the same feedback.
                        # Keep each tool result, but count one format refusal per tool per response.
                        if name in format_refusals:
                            continue
                        format_refusals.add(name)
                        if not incomplete:
                            result = ARGUMENT_ERROR  # one artifact refusal, whichever fields it names
                    key = (name, result)
                    refusals[key] += 1
                    stuck = stuck or refusals[key] >= REPEATED_REFUSAL_LIMIT
            incomplete_reminders = 0 if reminder_saved else incomplete_reminders + reminder_incomplete
            correcting_reminder = reminder_incomplete and incomplete_reminders == 1
            if task_calls or "desktop_task_control" in batch_names or (offered.get("jobs") is JOBS_TOOL and ctx.job_selection.ref):
                toolset.refresh()
            # After tool results the model tends to answer in prose, so say the format again here.
            if (toolset.single_tracker and len(calls) == 1 and batch_names == {"page_capabilities"}
                    and "draft_plugin" in offered and ctx.page_preflight.matches(ctx, monotonic()) and rounds_left):
                format_note = (
                    "One page, one proposal. Give the plugin name, a short brief, why, and the checked page in one "
                    "draft_plugin call. Wait for the result. Ask in final JSON if you need information."
                )
            else:
                format_note = "Tool outcomes in order: " + " / ".join(statuses) + ". " + TOOLS_DONE
            if ctx.tainted:
                format_note += f" {OUTSIDE_RULE}"
            if any(call["function"]["name"] == "remind" for call in calls) and "remind" in offered:
                format_note += f" {REMIND_RESULT}"
            if media_nudge and tools_called and not media_requested and not repair_state.media_nudge_withdrawn:
                repair_state.media_nudge_withdrawn = True
                turn_log.step("Media nudge withdrawn")
                format_note += f" {NUDGE_WITHDRAWN}"
            if "artifact" in batch_names & round_tools.keys():
                # One save per request. Until then a read, a failed save or a newer version can change what is pinned.
                revision = None if draft_saved else await revision_target(ctx, rounds_left)
                if revision is not None:
                    format_note += f" {NO_SAVE_LEFT if stuck or not rounds_left else revision.note}"
            if "files" in batch_names & round_tools.keys():
                results = [message["content"] for message in messages[-len(calls):]]  # one for each call, in order
                note = await edit_offer(ctx, zip((call["function"] for call in calls), results, strict=True))
                if note is not None and rounds_left and not stuck:
                    format_note += f" {note}"
            if google & batch_names & round_tools.keys():
                pick = await google_pick.picked(ctx)
                if pick is not None and rounds_left and not stuck:
                    format_note += f" {pick.note}"
            if stuck:
                format_note += f" {REPEATED_REFUSAL}"
            messages.append({"role": "user", "content": format_note})
            duplicate_rounds = duplicate_rounds + 1 if skipped == len(calls) else 0
            if duplicate_rounds >= 2:
                trace.append("repeated tool calls")
                settled = list(messages)
                reply = None
                break
            if stuck:
                trace.append("repeated refusal")
                turn_log.step("repeated refusal")
                log.info("chat %s: the same tool refusal came back %d times; ending the tool loop", ctx.chat_id, REPEATED_REFUSAL_LIMIT)
                settled = list(messages)
                reply = None
                break
            continue
        if not calls:
            await resolve()
            actions = _final(reply)
            if actions is None and rescue is None and tools_called:
                actions = local_observation(reply, metadata)
                if actions is not None:
                    turn_log.step("plain lookup reply")
                    trace.append("plain lookup reply")
            if actions is None and rescue is not None and (saved := await rescue(reply.get("content"))) is not None:
                actions = saved.actions
                trace.append("salvaged")
                turn_log.step("salvaged")
                log.info(
                    "salvaged prose reply in chat %s: %d bubbles, jev confidence %.2f",
                    ctx.chat_id, len(saved.actions.bubbles), saved.confidence,
                )
            if actions is not None:
                if put_back(actions, reply):
                    repairing = True
                    continue
                if required_first is not None and (actions.no_response or actions.says_nothing()):
                    actions, reply = first_answer("an empty answer")
                return await settle(await put_back_untaken_nudge(actions, reply), reply)
        trace.append("malformed")
        if escalation is not None:
            escalation.failed()
        turn_log.step("malformed")
        log.info("malformed reply in chat %s: %s", ctx.chat_id, malformed_shape(reply))
        if not calls:
            await resolve()
            if put_back_malformed(reply):
                repairing = True
                continue
        settled = list(messages)
        if not calls:  # malformed tool calls are kept out of the history and handled like a malformed final
            # Format repair needs only the failed visible answer. Native reasoning belongs to
            # the provider's tool continuation, never to a separate correction.
            messages.append({"role": "assistant", "content": reply.get("content") or ""})
        break
    else:
        trace.append("max_steps")
        settled = list(messages)
        reply = None

    await resolve()
    if required_first is not None and required_tool_missing():
        actions, reply = first_answer("no usable answer")
        return await settle(actions, reply, restyle=False)
    # Ask again without tools: with them offered the model may call one more instead of answering.
    # The shape of what was wrong (keys and error kinds, never text) lets the model fix that instead of repeating it.
    request = f"{CORRECTION} What was wrong: {malformed_shape(reply)}." if reply is not None else FINAL_REQUEST
    def final_history(history: list[dict], instruction: str) -> list[dict]:
        # Replace our post-tool invitation when the loop ends. Keep any safety notes attached to it.
        if history and history[-1].get("role") == "user":
            last = history[-1].get("content")
            if isinstance(last, str) and last.startswith("Tool outcomes in order: ") and TOOLS_DONE in last:
                return [*history[:-1], {"role": "user", "content": last.replace(TOOLS_DONE, instruction, 1)}]
        return [*history, {"role": "user", "content": instruction}]

    messages = final_history(messages, request)
    with response_metadata() as metadata:
        retry = await complete(messages, WithheldTools(toolset.schemas), repair=True)
    if (actions := _final(retry)) is not None:
        return await settle(actions, retry, restyle=False, history=messages)
    if (ctx.answers_owner_request() and ctx.sender_id == ctx.owner_id and not ctx.tainted
            and metadata["finish_reason"] == "stop"
            and isinstance(text := retry.get("content"), str) and metadata["content_length"] == len(text)
            and (actions := closed_text_reply(retry)) is not None):
        turn_log.step("closed text reply")
        return await settle(actions, retry, restyle=False, history=messages)
    trace.append("malformed")
    if escalation is not None:
        escalation.failed()
    turn_log.step("malformed")
    log.info("malformed retry in chat %s: %s", ctx.chat_id, malformed_shape(retry))

    has_fallback = isinstance(client, FallbackClient) and client.fallback is not None
    if has_fallback:
        turn_log.step("fallback")
        fallback_history = final_history(settled, FINAL_REQUEST)
        try:
            reply = await complete(fallback_history, WithheldTools(toolset.schemas), on_fallback=has_fallback, repair=True)
        except ModelCallSkipped:
            raise
        except Exception as exc:  # the last resort failing is reported below, not raised as a transport error
            trace.append("fallback:error")
            log.warning("fallback model could not answer in chat %s (%s)", ctx.chat_id, type(exc).__name__)
        else:
            if (actions := _final(reply)) is not None:
                trace.append("fallback")
                return await settle(actions, reply, restyle=False, history=fallback_history, on_fallback=has_fallback)
            trace.append("fallback:malformed")
            log.info("malformed fallback reply in chat %s: %s", ctx.chat_id, malformed_shape(reply))
    log.warning(
        "turn chat=%s scope=%s calls=%d [%s] -> no usable final answer", ctx.chat_id, ctx.scope, len(trace), " ".join(trace),
    )
    raise NoFinalAnswer(" ".join(trace))
