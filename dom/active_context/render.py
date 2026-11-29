"""Code-rendered status sentences (I3): "The owner " + an approved predicate + code-filled typed slots, the typed
availability templates and the directive lines (spec §3.1, §3.6, §6.2)."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, tzinfo

from dom.active_context.db import parse
from dom.active_context.seeds import AVAILABILITY_FOR_NOW, AVAILABILITY_TEMPLATES, COVERS, DIRECTIVE_LINES

OWNER = "The owner "


def part_of_day(local: datetime) -> str:
    """§3.1: 05:00-12:00 this morning, 12:00-17:00 this afternoon, 17:00-05:00 tonight."""
    hour = local.hour
    if 5 <= hour < 12:
        return " this morning"
    if 12 <= hour < 17:
        return " this afternoon"
    return " tonight"


def round_up(at: datetime) -> datetime:
    """Up to the next half hour: "till 8:40" reads "around 21:00"."""
    base = at.replace(second=0, microsecond=0)
    minutes = base.hour * 60 + base.minute + (1 if at.second or at.microsecond else 0)
    rounded = math.ceil(minutes / 30) * 30
    return base.replace(hour=0, minute=0) + timedelta(minutes=rounded)


def clock(at: datetime, now: datetime, tz: tzinfo) -> str:
    """The rounded time, with a weekday only when it isn't today."""
    local = round_up(at.astimezone(tz))
    today = now.astimezone(tz).date()
    return f"{local:%H:%M}" if local.date() == today else f"{local:%a %H:%M}"


def activity_sentence(line: dict, now: datetime, tz: tzinfo) -> str:
    if line.get("cover"):
        return f"{OWNER}{COVERS.get(line['cover'], COVERS['tired'])}{part_of_day(now.astimezone(tz))}."
    text = OWNER + line["predicate"]
    slot = line.get("slot")
    if slot == "part":
        text += part_of_day(now.astimezone(tz))
    elif slot == "until" and (deadline := parse(line.get("deadline"))):
        text += f", back around {clock(deadline, now, tz)}"
    return text + "."


def availability_sentence(line: dict, now: datetime, tz: tzinfo) -> str:
    state = line.get("state", "slow")
    at = parse(line.get("t"))
    if at is None:
        return AVAILABILITY_FOR_NOW[state]
    return AVAILABILITY_TEMPLATES[state].replace("{t}", clock(at, now, tz))


def line_sentence(line: dict, now: datetime, tz: tzinfo) -> str:
    return availability_sentence(line, now, tz) if line.get("pos") == "availability" else activity_sentence(line, now, tz)


def history_sentence(row: dict, rendering: str, at: datetime, tz: tzinfo) -> str:
    """A Carried-history row as the sentence a chat heard (the predicate snapshot, `{part}` at `at`)."""
    if row.get("position") == "availability":
        value = json.loads(row.get("state_json") or "{}")
        return availability_sentence({"pos": "availability", **value}, at, tz)
    if rendering == "cover" or row.get("cover"):
        return activity_sentence({"cover": row.get("cover") or "tired"}, at, tz)
    predicate = row.get("specific") if rendering == "specific" and row.get("specific") else row.get("general")
    return activity_sentence({"predicate": predicate or "is busy", "slot": row.get("slot")}, at, tz)


def short(line: dict, now: datetime, tz: tzinfo) -> str:
    """The note's short form: "out tonight", "back around 21:00", "away until around 21:00"."""
    sentence = line_sentence(line, now, tz)
    for prefix in (OWNER + "is ", OWNER + "has ", OWNER):
        if sentence.startswith(prefix):
            sentence = sentence[len(prefix):]
            break
    return sentence.rstrip(".")


def directive_line(kind: str, value: str) -> str | None:
    return DIRECTIVE_LINES.get((kind, value))
