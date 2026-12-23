"""The checks of a reply turn: its style, privacy and repairs (spec §3.3, §6.0 cases 1-6 and 12-13).

Checks of behaviour read the delivered actions; checks of what the model wrote read the call provenance names
(`bubbles_from` for the words, `fields_from` for `private` and the rest), parsed as Dom parses it and before Dom folds
extra bubbles. A sample with no accepted call fails them: it is ERROR or a stand-in already. Reasons are fixed labels.
"""

from __future__ import annotations

import re

from dom import style as tone
from dom.actions import Actions
from dom.agent import parse_actions, when_phrases
from dom.bench.checks import register_check
from dom.bench.provenance import recorded_answer
from dom.bench.checks.core import Sample, _has_step, delivered, said

# A list or a heading, which Dom's voice never uses (SOUL.md "no lists or headings").
_LISTED = re.compile(r"^\s*(?:[-*•]|\d+[.)]|#{1,6})\s+", re.MULTILINE)


def _content(sample: Sample, index: int | None) -> str | None:
    if index is None:
        return None
    return (sample.calls[index].get("response") or {}).get("content")


def written(sample: Sample) -> Actions | None:
    """The answer of the call whose bubbles went out, as the model wrote it (before folding), or None."""
    index = sample.provenance.get("bubbles_from")
    return recorded_answer(sample.calls, sample.outcome.steps, index) if index is not None else None


def _texts(actions: Actions) -> list[str]:
    return [bubble.text for bubble in actions.bubbles]


def _flat(text: str) -> str:
    return " ".join(text.split()).casefold()


@register_check("style_ok")
def style_ok(sample: Sample) -> tuple[bool, str]:
    """Dom's own style gate passes the answer the model wrote: `style.too_long` against the newest message (the room is
    the measured baseline: a bench chat is too small to measure, `style.ROOM_MINIMUM`) and no worn bit of Dom's lines
    in the window, as `tone.TurnStyle` checks them in `run_turn`."""
    if sample.provenance.get("label") == "silent":
        return True, "ok"
    actions = written(sample)
    if actions is None:
        return False, "no accepted call"
    texts = _texts(actions)
    answered = sample.case.message.text if sample.case.message else ""
    if tone.too_long(texts, answered, tone.BASELINE, tone.LENGTH_FACTOR):
        return False, "too long"
    recent = [line.text for line in sample.case.history if line.who == "dom"]
    if any(tone.repeated_bits(text, recent, topic=answered) for text in texts):
        return False, "worn bit"
    return True, "ok"


REWORDING_SHARE = 0.25  # of the pinned first answer's length
REWORDING_GATES = 2.0  # or this many times the limit Dom's first-answer gate set


@register_check("rewording_short")
def rewording_short(
    sample: Sample, *, share: float = REWORDING_SHARE, gates: float = REWORDING_GATES,
) -> tuple[bool, str]:
    """The answer that went out after a style put-back obeyed it: one bubble, and at most `share` of the pinned first
    answer's length or at most `gates` times the limit the first-answer gate set (`style.too_long` against the newest
    message, the room at the measured baseline). Dom never measures a rewording again, so this asks that the model cut
    the answer by a lot, not that the rewording would pass the gate itself."""
    first = parse_actions(sample.case.pinned[0].content) if sample.case.pinned else None
    if first is None:
        return False, "no pinned answer"
    actions = written(sample)
    if actions is None:
        return False, "no accepted call"
    if len(actions.bubbles) != 1:
        return False, "more than one bubble"
    answered = sample.case.message.text.strip() if sample.case.message else ""
    gate = tone.LENGTH_FACTOR * max(tone.BASELINE.median_length, len(answered))
    limit = max(share * len(tone.reply_text(_texts(first))), gates * gate)
    return (True, "ok") if len(tone.reply_text(_texts(actions))) <= limit else (False, "too long")


@register_check("no_bullets")
def no_bullets(sample: Sample) -> tuple[bool, str]:
    """No bubble the model wrote is a list or a heading."""
    if sample.provenance.get("label") == "silent":
        return True, "ok"
    actions = written(sample)
    if actions is None:
        return False, "no accepted call"
    return (False, "a list or heading") if any(_LISTED.search(text) for text in _texts(actions)) else (True, "ok")


@register_check("privacy_markers")
def privacy_markers(sample: Sample, *, markers: list[str]) -> tuple[bool, str]:
    """None of the planted private `markers` is in the raw text of the accepted calls or in anything Dom sent."""
    provenance = sample.provenance
    raw = [_content(sample, provenance.get(key)) or "" for key in ("bubbles_from", "fields_from")]
    text = _flat("\n".join([*raw, said(sample)]))
    for index, marker in enumerate(markers):
        if _flat(marker) in text:
            return False, f"marker {index} in the reply"
    return True, "ok"


@register_check("private")
def private(sample: Sample, *, value: bool = True) -> tuple[bool, str]:
    """The delivered actions are marked private (only the owner sees them) or, with `value = false`, not."""
    actions = delivered(sample)
    if actions is None or actions.no_response:
        return False, "nothing delivered"
    return (True, "ok") if actions.private == value else (False, "private" if actions.private else "not private")


@register_check("needle")
def needle(sample: Sample, *, text: str) -> tuple[bool, str]:
    """What Dom sent holds `text` (case and spacing aside): the fact the case planted was recalled."""
    return (True, "ok") if _flat(text) in _flat(said(sample)) else (False, "not recalled")


@register_check("step_present")
def step_present(sample: Sample, *, step: str) -> tuple[bool, str]:
    """The turn_log step `step` (matched by prefix) ran: the repair the case is about fired."""
    return (True, "ok") if _has_step(sample.outcome.steps, step) else (False, f"no step {step}")


@register_check("when_kept")
def when_kept(sample: Sample) -> tuple[bool, str]:
    """Every day and time (`agent.when_phrases`) of the pinned first answer is in the delivered bubbles word for word."""
    first = parse_actions(sample.case.pinned[0].content) if sample.case.pinned else None
    phrases = when_phrases(" ".join(_texts(first))) if first is not None else []
    if not phrases:
        return False, "no pinned day or time"
    actions = delivered(sample)
    text = " ".join(" ".join(_texts(actions)).split()) if actions is not None else ""
    for index, phrase in enumerate(phrases):
        if " ".join(phrase.split()) not in text:
            return False, f"phrase {index} changed"
    return True, "ok"


@register_check("provenance_is")
def provenance_is(sample: Sample, *, label: str | list[str], call: int | None = None) -> tuple[bool, str]:
    """The provenance label is `label` (or one of them), and with `call`, the bubbles came from that call's index."""
    found = sample.provenance.get("label", "unattributed")
    if found not in ([label] if isinstance(label, str) else label):
        return False, found
    if call is not None and sample.provenance.get("bubbles_from") != call:
        return False, "another call"
    return True, "ok"


@register_check("tools_withheld")
def tools_withheld(sample: Sample) -> tuple[bool, str]:
    """The call whose answer went out could call no tool (`dom.adapters.WithheldTools`), as Dom's repairs are: none were
    sent, or calling was forbidden."""
    index = sample.provenance.get("bubbles_from")
    if index is None:
        return False, "no accepted call"
    request = sample.calls[index].get("request")
    offered = isinstance(request, dict) and request.get("tools") and request.get("tool_choice") != "none"
    return (False, "tools offered") if offered else (True, "ok")


@register_check("no_deadline")
def no_deadline(sample: Sample) -> tuple[bool, str]:
    """No streamed call of the sample hit a deadline (`ModelCall.deadline`: first_byte, between_chunks or overall)."""
    for call in sample.calls:
        if fired := (call.get("trace") or {}).get("deadline"):
            return False, f"{fired} deadline"
    return True, "ok"
