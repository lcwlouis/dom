"""Which call wrote what Dom delivered (spec §3.3).

The last chat call is not always the answer that went out. A style rewording that is silent, fails or is dropped
leaves the first answer standing; one that is kept replaces only the bubbles (agent.py:725); a turn with no usable
answer sends a stand-in line. So the delivered actions are attributed from the trace first and the text second: the
turn's steps name one candidate call (the first usable final answer, or the repair a put-back asked for and no later
step dropped), and the delivered text must agree with exactly that candidate. Nothing is guessed from overlap: when the
trace leaves two candidates or the text matches no named call, the label is `unattributed`, a harness error. When
nothing was delivered because Dom cut a call at its own stream deadline (`ModelCall.deadline` on a record the transport
saw end early), the label is `call-failed`: the candidate's call failed, which its checks score as a FAIL. When the
transport refused Dom's next call past the case's `max_calls` after home-model calls came back (spec §3.2: a runaway
tool loop; production would go on until the hosted fallback answered), the label is `over-call-budget`: the home model
did not finish the turn, also a FAIL. Any other transport error (the bench's own network, a wrong or blocked address)
stays `unattributed`.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from dom import turn_log
from dom.actions import NOTHING_LEFT, Actions, Bubble
from dom.agent import (
    HISTORY_EMPTY, HISTORY_UNVERIFIED, NO_STICKER, QUEUED_BUILD, _actions, _objects, _private_draft, _visible_reply,
    parse_actions, unfence,
)
from dom.bench.transport import OVER_BUDGET
from dom.desktop.revisions import NO_EDIT
from dom.dispatch import FRIEND_NO_ANSWER_LINE, NO_ANSWER_NOTICE
from dom.salvage import closed_text_reply, lookup_reply
from dom.turn_ledger import (
    FOLLOW_UP_OPEN, GOAL_UNCHANGED, NO_ACTIVE_DESKTOP, NO_TIMINGS, NOT_DONE, NOTHING_TO_BACK, PENDING_REPORT, QUEUE_REPORT,
    TIMING_LIMIT, UNMOVED_REMINDER, UNSET_REMINDER,
    WAITING_LINE, WAITING_TASK_LINE, question_line,
)

Label = Literal["first", "repair", "edited", "silent", "stand-in", "call-failed", "over-call-budget", "unattributed"]
ANSWERED: frozenset[str] = frozenset({"first", "repair", "edited", "silent"})  # global.model-answered passes on these

# The turn_log steps of dom/agent.py the trace is read by (a test pins each one to the source).
STYLE_PUT_BACK = "Style put back"
MEDIA_PROMISE = "media promise"
PUT_BACKS = (
    STYLE_PUT_BACK, "Malformed reply put back", "Completion claim put back", "Required tool put back", MEDIA_PROMISE,
    "Action promise put back", "Media nudge put back",
)
# Only a media field is taken from this one's answer: the words, and everything else, stay the answer's before it.
MEDIA_NUDGE = "Media nudge put back"
# A later step that drops a repair, so the answer before it goes out (matched by prefix).
DROPS = {
    STYLE_PUT_BACK: "Style rewording dropped",  # ": promise", ": claim check"
    "Required tool put back": "Required tool retry gave nothing",
    "Media nudge put back": "Media nudge dropped",  # it said the text again, or echoed the request
}
# A repair that answers nothing leaves the answer before it standing (agent.py:361, :397).
EMPTY_REPAIR_KEEPS = (STYLE_PUT_BACK, MEDIA_PROMISE)
# Steps after which Dom delivers the candidate with some of its words cut, or replaced by a fixed line.
CUTS = ("media promise cut", "Unsupported action claim blocked", "sticker labels taken out")
# Dom answered a status question with an edit in it himself: the true status words of the draft, if any, then NO_EDIT.
EDIT_NOT_QUEUED = "Unrecorded revision promise blocked"
PRIVATE_RETAINED = "Private audience retained"
EDIT_REACTION_CUT = "Reaction to an unrecorded revision cut"  # a thumbs-up on that question would have said yes
STAND_INS = (NO_ANSWER_NOTICE, FRIEND_NO_ANSWER_LINE)
# dom/dispatch.py's step when no call gave a usable answer (NoFinalAnswer); with no one waiting on a reply (an opener, a
# scheduled message) its stand-in is silence, so nothing delivered after it is Dom's, not a chosen silence.
NO_ANSWER = "no answer"
FIXED_LINES = (
    NOTHING_LEFT, NO_STICKER, NOT_DONE, UNSET_REMINDER, UNMOVED_REMINDER, GOAL_UNCHANGED, FOLLOW_UP_OPEN, NOTHING_TO_BACK,
    WAITING_LINE, WAITING_TASK_LINE,
)
# Steps where Dom replaces the whole Actions object with one fixed history-search reply (agent.py:567-572).
# Kept separate from CUTS/FIXED_LINES so attribution requires BOTH the matching marker AND exact text/default fields.
HISTORY_UNVERIFIED_STEP = "History search unverified"
HISTORY_EMPTY_STEP = "History search empty"
HISTORY_REPLACES = {
    HISTORY_UNVERIFIED_STEP: HISTORY_UNVERIFIED,
    HISTORY_EMPTY_STEP: HISTORY_EMPTY,
}
# What a kept style repair leaves as the first answer had it: every field but the bubbles.
FIELDS = ("no_response", "private", "react", "sticker", "gif", "voice", "image", "video_note")
# Dom's own stream deadlines (dom.llm: `ModelCall.deadline`): a call cut at one failed, whatever the transport saw.
DEADLINES = ("first_byte", "between_chunks", "overall")
# The reason on a `silent` label when the silence is only a retry after a malformed answer that came back with no
# bubbles and no no_response: production sends nothing, but the model never chose silence.
EMPTIED_BY_REPAIR = "emptied by a malformed retry"


@dataclass
class Provenance:
    label: Label
    bubbles_from: int | None = None  # index into the sample's calls of the call whose bubbles went out
    fields_from: int | None = None  # ... and of the one whose other fields did (they differ for a kept style repair)
    raw_bubbles: list[int | None] = field(default_factory=list)  # per call: the bubbles the model wrote, before folding
    delivered: dict | None = None  # the delivered actions
    reason: str = ""  # a fixed label, never text

    def to_json(self) -> dict:
        return asdict(self)


def attribute(calls: list[dict], steps: list[str], outcome: Any) -> Provenance:
    """The provenance of `outcome.delivered` among `calls` (the sample's captured calls), read with the turn's `steps`."""
    raw = [raw_bubbles(call) if call.get("kind") in turn_log.MODEL_KINDS else None for call in calls]
    delivered = outcome.delivered

    def result(label: Label, reason: str = "", bubbles: int | None = None, fields: int | None = None) -> Provenance:
        return Provenance(label, bubbles, fields, raw, delivered, reason)

    named = _named(calls, steps)
    sent = Actions.model_validate(delivered) if delivered else None
    if named.ambiguous:
        return result("unattributed", "more than one candidate")
    if sent is None or sent.says_nothing():
        if NO_ANSWER in steps:
            return result("stand-in")
        if named.candidate is not None and _says_nothing(named.parsed[named.candidate]):
            parsed = named.parsed[named.candidate]
            emptied = named.after_malformed and named.candidate == named.first and not parsed.no_response
            return result("silent", EMPTIED_BY_REPAIR if emptied else "", named.candidate, named.candidate)
        if deadline := _cut_at_deadline(calls):
            return result("call-failed", deadline)
        if _over_budget(calls):
            return result("over-call-budget", "past max_calls")
        return result("unattributed", "nothing delivered" if named.candidate is not None else "no candidate")
    text = _text(sent)
    # Dom replaced the entire reply after a stale call. Never credit the model
    # for this receipt, even if it happened to propose the same words.
    if EDIT_NOT_QUEUED in steps and sent == Actions(bubbles=[Bubble(text=NO_EDIT)]):
        return result("stand-in", "revision clarification")
    if "Unsupported action claim blocked" in steps and sent == Actions(bubbles=[Bubble(text=NO_ACTIVE_DESKTOP)]):
        return result("stand-in", "desktop status receipt")
    if "Queued build receipt" in steps and sent == Actions(bubbles=[Bubble(text=QUEUED_BUILD)]):
        return result("stand-in", "queued build receipt")
    receipt = text.removesuffix(NO_EDIT).strip() if EDIT_NOT_QUEUED in steps else text
    if ("Queue receipt" in steps and receipt in (QUEUE_REPORT, PENDING_REPORT)
            and sent == Actions(bubbles=[Bubble(text=sent.bubbles[0].text)])):
        return result("stand-in", "queue receipt")
    if ("Timing receipt" in steps and len(sent.bubbles) == 1 and sent == Actions(bubbles=[Bubble(text=text)])
            and (text.endswith(TIMING_LIMIT) or text == NO_TIMINGS)):
        return result("stand-in", "timing receipt")
    if NO_ANSWER in steps and "Saved action receipt" in steps:
        return result("stand-in", "saved action receipt")
    if len(sent.bubbles) == 1 and sent.bubbles[0].text in STAND_INS:
        return result("stand-in")
    if named.candidate is None:
        return result("unattributed", "no candidate")
    if named.replaced_by is not None:
        if len(sent.bubbles) != 1 or sent.bubbles[0].text != HISTORY_REPLACES[named.replaced_by]:
            return result("unattributed", "text matches no named call")
        if _fields(sent) != _fields(Actions()):
            return result("unattributed", "fields match no named call")
        return result("edited", named.replaced_by, bubbles=named.bubbles_from, fields=named.fields_from)
    bubbles, fields = named.parsed[named.bubbles_from], named.parsed[named.fields_from]
    if EDIT_NOT_QUEUED in steps and text.endswith(NO_EDIT):
        kept = Actions(bubbles=[Bubble(text=text.removesuffix(NO_EDIT))])
        if _fields(sent) != _fields(Actions()) or not _cut_from(kept, bubbles, clauses=True):
            return result("unattributed", "text matches no named call")
        return result("edited", "revision clarification", bubbles=named.bubbles_from, fields=named.fields_from)
    if EDIT_REACTION_CUT in steps:
        fields = fields.model_copy(update=dict.fromkeys(("react", "sticker", "gif")))
    if PRIVATE_RETAINED in steps:
        # Only a recorded private draft can account for this one change to the delivered fields.
        if not any(_private_draft(_visible_reply(_response(calls[i]).get("content") or "")) for i in named.parsed):
            return result("unattributed", "no private draft")
        fields = fields.model_copy(update={"private": True})
    if _fields(sent) != _fields(fields):
        return result("unattributed", "fields match no named call")
    if text == _text(bubbles):
        if PRIVATE_RETAINED in steps:
            return result("edited", "kept private", bubbles=named.bubbles_from, fields=named.fields_from)
        if EDIT_REACTION_CUT in steps:
            return result("edited", "revision clarification", bubbles=named.bubbles_from, fields=named.fields_from)
        label: Label = "first" if named.bubbles_from == named.first and named.fields_from == named.first else "repair"
        return result(label, bubbles=named.bubbles_from, fields=named.fields_from)
    if "Unsupported action claim blocked" in steps:
        # Dom can replace a premature delivery claim with a receipt. Require the
        # matching saved question, not just a plausible name in a model reply.
        for card in (getattr(outcome, "store", None) or {}).get("proposals", []):
            if card.get("kind") != "cross_chat" or card.get("source") != "message_chat":
                continue
            question = card.get("body", {}).get("question")
            if not isinstance(question, dict) or not isinstance(friend := question.get("friend"), str) or not friend:
                continue
            line = question_line(friend, held=True)
            if sent == Actions(bubbles=[Bubble(text=line)]):
                return result("stand-in", "question receipt")
            if text.endswith(" " + line):
                kept = Actions(bubbles=[Bubble(text=text.removesuffix(" " + line))])
                if _cut_from(kept, bubbles):
                    return result("edited", "question receipt", bubbles=named.bubbles_from, fields=named.fields_from)
        # "Built it" cut, the rest kept, and Dom's own word on the queue after it in a bubble of its own.
        if len(sent.bubbles) > 1 and sent.bubbles[-1].text in (QUEUE_REPORT, PENDING_REPORT):
            if _cut_from(Actions(bubbles=sent.bubbles[:-1]), bubbles, clauses=True):
                return result("edited", "queue receipt", bubbles=named.bubbles_from, fields=named.fields_from)
    if named.cut and _cut_from(sent, bubbles, clauses=True):  # a cut can fall within a sentence
        return result("edited", bubbles=named.bubbles_from, fields=named.fields_from)
    return result("unattributed", "text matches no named call")


@dataclass
class _Named:
    parsed: dict[int, Actions | None]
    first: int | None = None
    candidate: int | None = None
    bubbles_from: int | None = None
    fields_from: int | None = None
    ambiguous: bool = False
    cut: bool = False
    replaced_by: str | None = None
    after_malformed: bool = False  # the first answer came after an answer Dom could not read


def _named(calls: list[dict], steps: list[str]) -> _Named:
    """Walk the reply-writing calls and the steps between them in order, and keep the candidate the trace names."""
    writers = [index for index, call in enumerate(calls) if call.get("kind") in turn_log.MODEL_KINDS]
    named = _Named({index: recorded_answer(calls, steps, index) for index in writers})
    stack: list[tuple[int, int, str | None]] = []  # (bubbles_from, fields_from, put-back kind), the current one last
    pending: str | None = None
    seen = 0

    def read(upto: int) -> None:
        nonlocal pending, seen
        for step in steps[seen:upto]:
            if step in PUT_BACKS:
                pending = step
            elif step in CUTS:
                named.cut = True
            elif step in HISTORY_REPLACES:
                named.replaced_by = step
            elif stack and (drop := DROPS.get(stack[-1][2] or "")) and step.startswith(drop):
                stack.pop()
        seen = max(seen, upto)

    for index in writers:
        start = calls[index].get("step_index")
        read(start if start is not None else seen)
        parsed = named.parsed[index]
        if parsed is None:
            continue  # a tool round or a malformed answer: production asks again
        if not stack:
            named.first = index
            named.after_malformed = any(_malformed(calls[earlier]) for earlier in writers if earlier < index)
            stack.append((index, index, None))
            pending = None
            continue
        if pending is None:
            named.ambiguous = True  # a second answer no step asked for
            continue
        kind, pending = pending, None
        if kind in EMPTY_REPAIR_KEEPS and (parsed.no_response or not parsed.bubbles):
            continue
        if kind == MEDIA_NUDGE:
            added = next((f for f in ("voice", "image", "video_note") if getattr(parsed, f)), None)
            if added:
                base = named.parsed[stack[-1][1]]
                named.parsed[index] = base.model_copy(update={added: getattr(parsed, added)})
                stack.append((stack[-1][0], index, kind))
            continue
        fields_from = stack[-1][1] if kind == STYLE_PUT_BACK else index
        stack.append((index, fields_from, kind))
    read(len(steps))
    if stack:
        named.bubbles_from, named.fields_from, _ = stack[-1]
        named.candidate = named.bubbles_from
    return named


def _response(call: dict) -> dict:
    return call.get("response") or {}


def _final(call: dict) -> Actions | None:
    """The call's answer as Dom reads it, or None for a tool round or an unreadable answer."""
    reply = _response(call)
    if reply.get("tool_calls"):
        return None
    return parse_actions(reply.get("content"))


def recorded_answer(calls: list[dict], steps: list[str], index: int) -> Actions | None:
    """Reconstruct a text repair only when Dom accepted it on this complete, unambiguous call."""
    call = calls[index]
    parsed = _final(call)
    start = call.get("step_index")
    if parsed is not None or type(start) is not int or not 0 <= start < len(steps):
        return parsed
    if steps[start] not in ("plain lookup reply", "closed text reply"):
        return parsed
    writers = [c for c in calls if c.get("step_index") == start and c.get("kind") in turn_log.MODEL_KINDS]
    if call.get("state") != "complete" or len(writers) != 1:
        return None
    request = call.get("request") or {}
    if steps[start] == "closed text reply":
        if request.get("tools") and request.get("tool_choice") != "none":
            return None
        return closed_text_reply(_response(call))
    # Definitions sent with calling forbidden were not on offer (dom.llm).
    names = {tool["function"]["name"] for tool in request.get("tools") or [] if request.get("tool_choice") != "none"}
    return lookup_reply(_response(call), request.get("messages") or [], names)


def raw_bubbles(call: dict) -> int | None:
    """How many bubbles the call's answer wrote, before Dom folds the extras into `MAX_BUBBLES`; read as
    `agent.parse_actions` reads the answer (the whole reply, else the last valid actions object in it)."""
    reply = _response(call)
    if reply.get("tool_calls") or not reply.get("content"):
        return None
    text = unfence(reply["content"])
    found = None
    try:
        values = [json.loads(text)]
    except ValueError:
        values = list(_objects(text))
    for value in values:
        if _actions(value) is not None and isinstance(value.get("bubbles"), list):
            found = len(value["bubbles"])
    return found


def _malformed(call: dict) -> bool:
    """An answer in words Dom could not read as actions (not a tool round)."""
    reply = _response(call)
    return not reply.get("tool_calls") and bool(reply.get("content")) and _final(call) is None


def _cut_at_deadline(calls: list[dict]) -> str | None:
    """The deadline Dom cut the sample's last failed model call at (a record the transport saw end early), if every
    failed model call was cut at one. A failed call with no deadline (a connect error, the transport's refusal) is the
    bench's own error, so then there is none."""
    failed = [call for call in calls if call.get("kind") in turn_log.MODEL_KINDS and call.get("state") == "partial"]
    deadlines = [(call.get("trace") or {}).get("deadline") for call in failed]
    if not deadlines or any(deadline not in DEADLINES for deadline in deadlines):
        return None
    return deadlines[-1]


def _over_budget(calls: list[dict]) -> bool:
    """Whether the sample's only failed model call is its last, refused by the transport past the case's `max_calls`,
    after at least one model call came back."""
    models = [call for call in calls if call.get("kind") in turn_log.MODEL_KINDS]
    failed = [call for call in models if call.get("state") == "partial"]
    answered = [call for call in models if call.get("status") is not None and call.get("state") == "complete"]
    return len(failed) == 1 and failed[0] is models[-1] and failed[0].get("error") == OVER_BUDGET and bool(answered)


def _says_nothing(actions: Actions | None) -> bool:
    return actions is not None and (actions.no_response or actions.says_nothing())


def _fields(actions: Actions) -> dict:
    return {name: value for name, value in actions.model_dump(mode="json").items() if name in FIELDS and name != "no_response"}


def _text(actions: Actions) -> str:
    return " ".join(" ".join(bubble.text for bubble in actions.bubbles).split())


def _cut_from(sent: Actions, candidate: Actions, *, clauses: bool = False) -> bool:
    """Whether the delivered words are the candidate's in order with some taken out, besides Dom's fixed lines. A cut
    within a sentence (`clauses`) may leave a word with other punctuation after it."""
    text = _text(sent)
    for line in FIXED_LINES:
        text = text.replace(line, " ")
    words, source = text.split(), _text(candidate).split()
    if clauses:
        words, source = ([word.strip(".,;:!") for word in side] for side in (words, source))
    left = iter(source)
    return all(word in left for word in words)
