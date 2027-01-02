"""What turns cost and where their time goes, read from one Dom's database.

    uv run python scripts/turn_report.py ~/dom            # the last 7 days of the owner DM
    uv run python scripts/turn_report.py ~/dom --days 2 --all-chats
    uv run python scripts/turn_report.py ~/dom/state.db

It opens `state.db` read-only, so it is safe to run while Dom is running. It reads counts, token numbers, hashes,
durations and a fixed list of step names that Dom's own code writes into a turn's trace. It never reads a message's text,
and what it prints holds no chat id, name or text: a step name it does not know is not shown.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import statistics
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

# The step names Dom writes into a turn's trace for an extra call, and how this report calls them.
EXTRA_CALLS = {
    "salvaged": "salvaged by Jev",
    "malformed": "malformed answer, asked again",
    "fallback": "fallback model asked",
    "Malformed reply put back": "malformed answer put back (a required tool still undone)",
    "Style put back": "style put back",
    "Style rewording dropped: promise": "style rewording dropped",
    "Style rewording dropped: time change": "style rewording dropped",
    "Style rewording dropped: claim check": "style rewording dropped",
    "Required tool put back": "required tool put back",
    "Completion claim put back": "completion claim put back",
    "Action promise put back": "action promise put back",
    "Media nudge put back": "media nudge put back",
}
# The step names Dom writes into a turn's trace when a turn sends nothing on purpose, and how this report calls them.
QUIET_STEPS = {
    "Opener dropped: nothing real": "opener dropped by Jev: nothing real to say",
    "Opener dropped: old talk again": "opener dropped by Jev: old talk again",
    "Opener dropped: about the quiet": "opener dropped by Jev: remarked on the quiet",
    "Opener dropped: not a plan, at a quiet time": "opener dropped: not a plan, at a quiet time",
    "Opener dropped: not clearly worth it": "opener dropped by Jev: not clearly worth a group's time",
    "Opener dropped: could not check it": "opener dropped: Jev could not check it",
    "Opener dropped: asked to be quiet": "opener dropped: told to be quiet while writing it",
    "Opener dropped: a topic you turned down": "opener dropped: a topic you turned down",
    "Opener dropped: could not check it against topics you turned down": "opener dropped: turned-down topics unchecked",
}
# The step names Dom writes when the last check cuts something from an answer, and how this report calls them.
CUT_STEPS = {
    "Unsupported action claim blocked": "claimed something no tool did",
    "Unrecorded revision promise blocked": "promised a change nothing recorded",
    "media promise cut": "promised media it did not carry",
}
JEV_KINDS = ("triage", "guard")
MODEL_TIMINGS = ("model", "fallback_model")
TIMING = re.compile(r"^([a-z_]+)@(\d+)$")
MISS_BELOW = 0.2  # a chat call served under this share from the provider's cache is a miss
LONG_GAP_MS = 60_000
SLOW_TEXT_MS = 30_000
MODEL_SET_WAIT_MS = 1000  # under this much left after the recorded waits, no typing pause was added
# Timings that are not waits before the first bubble: the typing pause is what is left, and the rest come after it.
NOT_BEFORE_THE_BUBBLE = ("away_wait", "typing", "send", "after_reply")
MAX_DAYS = 36_500
SAFE_NAME = re.compile(r"^[A-Za-z0-9][\w.:@+/-]{0,79}$")


def open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def safe(name: object) -> str:
    """A model or kind name as it is printed: only a plain identifier, never free text."""
    return name if isinstance(name, str) and SAFE_NAME.match(name) else "other"


def seconds(ms: float) -> str:
    return f"{ms / 1000:.1f} s"


def p90(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def spread(values: list[float]) -> str:
    return f"median {seconds(statistics.median(values))}, 9 in 10 under {seconds(p90(values))}"


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


class Turn:
    """One turn row, reduced to numbers: no text of any kind is kept."""

    def __init__(self, row: dict):
        self.chat = row.get("chat_id")  # to compare calls within one chat; never printed
        self.duration_ms = row.get("duration_ms") or 0
        self.first_bubble_ms = row.get("first_bubble_ms")
        self.first_text_ms = self.first_bubble_ms if row.get("text_reply") and (
            type(self.first_bubble_ms) is int and self.first_bubble_ms >= 0
        ) else None
        self.build_active = row.get("build_active") if row.get("build_active") in (0, 1) else None
        try:
            phases = json.loads(row.get("phase_timings") or "{}")
        except (TypeError, ValueError):
            phases = {}
        self.phases = {
            key: value for key, value in phases.items()
            if type(value) is int and 0 <= value <= sys.maxsize
        } if isinstance(phases, dict) else {}
        self.steps: set[str] = set()
        self.timings: Counter[str] = Counter()
        for item in _json_list(row.get("trace")):
            if not isinstance(item, str):
                continue
            if (match := TIMING.match(item)) is not None:
                self.timings[match[1]] += int(match[2])
            else:
                self.steps.add(item)
        calls = [call for call in _json_list(row.get("model_calls")) if isinstance(call, dict) and not call.get("after")]
        self.calls = [call for call in calls if call.get("status") in (200, None)]
        self.failed = len(calls) - len(self.calls)  # a call that got no answer (a 429, a timeout): not a call of the turn
        self.chat_attempts = sum(call.get("kind") == "chat" for call in calls)
        self.replied = self.first_bubble_ms is not None

    def kind_calls(self, *kinds: str) -> list[dict]:
        return [call for call in self.calls if call.get("kind") in kinds]


def _json_list(raw: object) -> list:
    try:
        value = json.loads(raw) if isinstance(raw, str) else []
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _number(call: dict, key: str) -> int | None:
    value = call.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def build_report(conn: sqlite3.Connection, *, days: int, now: datetime, all_chats: bool = False) -> str:
    since = (now - timedelta(days=days)).isoformat()
    window = "last day" if days == 1 else f"last {days} days"
    out: list[str] = []
    missing: list[str] = []

    turns = _turns(conn, since, all_chats, missing)
    replied = [turn for turn in turns if turn.replied]
    out.append(
        f"Turn report: {window}, {'all chats' if all_chats else 'owner DM only'} "
        f"({plural(len(turns), 'turn')}, {len(replied)} ended in a reply)"
    )
    out.extend(_cost(conn, since, missing))
    if not turns:
        out.append(f"\nno turns in the {window}")
    else:
        has_calls = "model_calls" in columns(conn, "turns")
        if has_calls:
            out.extend(_calls_per_turn(replied))
            out.extend(_cache(turns))
        else:
            missing.append("turns.model_calls is missing (the database is older than per-call records), so the call sections are skipped")
        out.extend(_time(replied))
        out.extend(_first_useful(turns, has_calls=has_calls))
        out.extend(_effort(replied))
        out.extend(_extra_calls(replied))
        out.extend(_cuts(replied))
        out.extend(_quiet([turn for turn in turns if not turn.replied]))
    out.extend(_database(conn, missing))
    out.extend(f"\nnote: {line}" for line in dict.fromkeys(missing))
    return "\n".join(out) + "\n"


def _turns(conn: sqlite3.Connection, since: str, all_chats: bool, missing: list[str]) -> list[Turn]:
    present = columns(conn, "turns")
    if not present:
        missing.append("the turns table is missing (the database is older than the turn log)")
        return []
    wanted = [name for name in (
        "chat_id", "duration_ms", "trace", "model_calls", "first_bubble_ms", "phase_timings", "build_active",
    ) if name in present]
    # bubble_sent also records stickers and GIFs. Match the dispatcher's fixed text outcomes
    # (Actions caps replies at four bubbles) in SQLite so no outcome text enters the report.
    if "outcome" in present:
        wanted.append("(outcome = 'Replied in 1 bubble' OR outcome GLOB 'Replied in [2-9] bubbles') AS text_reply")
    query = f"SELECT {', '.join(wanted)} FROM turns WHERE at >= ?" + ("" if all_chats else " AND scope = 'owner_dm'") + " ORDER BY at, id"
    return [Turn(dict(row)) for row in conn.execute(query, (since,))]


def _phase_medians(turns: list[Turn]) -> str:
    parts = []
    for key in ("queue_wait", "generation", "tool_execution", "repair_retry", "delivery", "other", "total"):
        values = [t.phases[key + "_ms"] for t in turns if key + "_ms" in t.phases]
        if values:
            parts.append(f"{key.replace('_', ' ')} {seconds(statistics.median(values))}")
    return ", ".join(parts)


def _first_useful(turns: list[Turn], *, has_calls: bool) -> list[str]:
    """Count reactions and tool deliveries even on turns with no text bubble. Keep missing samples explicit."""
    if not any(t.phases for t in turns):
        return []
    lines = ["\nFirst useful response by build state at turn start (including reactions, away waits shown separately)"]
    states = ((0, "No build"), (1, "Build active"), (None, "Build state unknown"))
    for state, label in states:
        group = [t for t in turns if t.build_active == state and not t.timings["away_wait"]]
        if not group:
            continue
        times = [t.phases["first_useful_response_ms"] for t in group if "first_useful_response_ms" in t.phases]
        lines.append(f"  {label} ({len(times)} of {len(group)} measured): {spread(times) if times else 'unknown'}")
        beats = [t.phases["first_useful_response_ms"] for t in group
                 if "First beat: reaction" in t.steps and "first_useful_response_ms" in t.phases]
        if beats:
            lines.append(f"    First useful with a first-beat reaction (n={len(beats)}): {spread(beats)}")
        text = [t for t in group if t.first_text_ms is not None]
        samples = [t.first_text_ms for t in text]
        lines.append(f"    First text ({len(text)} of {plural(len(group), 'turn')}): {spread(samples) if samples else 'unknown'}")
        if has_calls:
            for has_chat, name in ((True, "With successful chat call"), (False, "No successful chat call recorded")):
                samples = [t.first_text_ms for t in text if bool(t.kind_calls("chat")) == has_chat]
                if samples:
                    lines.append(f"      {name} (n={len(samples)}): {spread(samples)}")
            slow = [t for t in text if t.first_text_ms > SLOW_TEXT_MS]
            if slow:
                attempts = sum(t.chat_attempts for t in slow)
                successes = [call for t in slow for call in t.kind_calls("chat")]
                fallbacks = sum(bool(call.get("fallback")) for call in successes)
                lines.append(
                    f"      Over {SLOW_TEXT_MS // 1000} s to first text (n={len(slow)}): "
                    f"{plural(attempts, 'chat attempt')}, {attempts - len(successes)} failed, "
                    f"{plural(fallbacks, 'successful fallback')}"
                )
                if medians := _phase_medians(slow):
                    lines.append("        Whole-turn medians: " + medians)
        if medians := _phase_medians(group):
            lines.append("    Whole-turn medians: " + medians)
        # The first useful action may precede the chat call itself. Group by the route the turn used,
        # without attributing the entire wait to that model or guessing intent from message length.
        routes: dict[tuple[str, str], list[int]] = {}
        for turn in group:
            chats = turn.kind_calls("chat")
            if not chats or "first_useful_response_ms" not in turn.phases:
                continue
            model = safe(chats[-1].get("model"))
            route = "fallback" if any(call.get("fallback") for call in chats) else "primary"
            routes.setdefault((model, route), []).append(turn.phases["first_useful_response_ms"])
        for (model, route), samples in sorted(routes.items()):
            lines.append(f"    First useful on {model} ({route}, n={len(samples)}): {spread(samples)}")
    away = [t for t in turns if t.timings["away_wait"]]
    if away:
        times = [t.phases["first_useful_response_ms"] for t in away if "first_useful_response_ms" in t.phases]
        lines.append(f"  With away wait ({len(times)} of {len(away)} measured): {spread(times) if times else 'unknown'}")
    return lines


def _cost(conn: sqlite3.Connection, since: str, missing: list[str]) -> list[str]:
    if not columns(conn, "usage"):
        missing.append("the usage table is missing (the database is older than usage records), so there is no cost section")
        return []
    rows = conn.execute(
        "SELECT kind, COUNT(*) AS calls, COALESCE(SUM(input_tokens), 0) AS tokens, COALESCE(SUM(cost_usd), 0) AS cost "
        "FROM usage WHERE at >= ? GROUP BY kind ORDER BY cost DESC", (since,),
    ).fetchall()
    total = sum(row["cost"] for row in rows)
    lines = ["", "Cost by kind (every chat)", f"  {'kind':<14}{'calls':>7}{'input tokens':>15}{'cost':>11}{'share':>7}"]
    for row in rows:
        share = f"{row['cost'] / total:.0%}" if total else "-"
        lines.append(f"  {safe(row['kind']):<14}{row['calls']:>7}{row['tokens']:>15,}{'$' + format(row['cost'], '.4f'):>11}{share:>7}")
    lines.append(f"  {'total':<14}{sum(row['calls'] for row in rows):>7}{'':>15}{'$' + format(total, '.4f'):>11}")
    return lines


def _calls_per_turn(replied: list[Turn]) -> list[str]:
    if not replied:
        return []
    lines = ["", f"Calls per turn ({plural(len(replied), 'turn')} that ended in a reply)"]
    chat = [len(turn.kind_calls("chat")) for turn in replied]
    spread_text = ", ".join(
        f"{plural(size, 'call')}: {plural(count, 'turn')}" for size, count in sorted(Counter(min(c, 4) for c in chat).items())
    ).replace("4 calls", "4 or more calls")
    lines.append(f"  chat calls per turn: {sum(chat) / len(replied):.1f} ({spread_text})")
    if failed := sum(turn.failed for turn in replied):
        lines.append(f"  {plural(failed, 'model call')} got no answer (a refusal or a timeout) and are left out of every number here")
    jev = [len(turn.kind_calls(*JEV_KINDS)) for turn in replied]
    lines.append(f"  Jev calls per turn: {sum(jev) / len(replied):.1f}")
    others = Counter(call.get("kind") for turn in replied for call in turn.calls if call.get("kind") not in ("chat", *JEV_KINDS))
    for kind, count in sorted(others.items(), key=lambda item: str(item[0])):
        lines.append(f"  {safe(kind)} calls per turn: {count / len(replied):.1f}")
    return lines


def _chat_calls(turns: list[Turn]) -> list[tuple[Turn, int, dict]]:
    return [(turn, index, call) for turn in turns for index, call in enumerate(turn.kind_calls("chat"))]


def _cache(turns: list[Turn]) -> list[str]:
    calls = _chat_calls(turns)
    if not calls:
        return []
    inputs = [n for _, _, call in calls if (n := _number(call, "input_tokens")) is not None]
    lines = ["", "Chat calls, tokens and the provider's cache (every turn in the window)"]
    head = f"  chat calls: {len(calls)}"
    if inputs:
        head += f", median input {statistics.median(inputs):,.0f} tokens"
    known = [(i, c) for _, _, call in calls if (i := _number(call, "input_tokens")) and (c := _number(call, "cached_tokens")) is not None]
    if known:
        head += f", {sum(c for _, c in known) / sum(i for i, _ in known):.0%} served from cache"
    lines.append(head)
    misses = [(turn, index, call) for turn, index, call in calls if _is_miss(call)]
    if known:
        lines.append(f"  {len(misses)} of {len(known)} under {MISS_BELOW:.0%} cached")
    lines.extend(_speed(calls))
    lines.extend(_miss_causes(calls, misses))
    return lines


def _is_miss(call: dict) -> bool:
    tokens, cached = _number(call, "input_tokens"), _number(call, "cached_tokens")
    return bool(tokens) and cached is not None and cached / tokens < MISS_BELOW


def _speed(calls: list[tuple[Turn, int, dict]]) -> list[str]:
    by_model: dict[str, list[dict]] = {}
    for _, _, call in calls:
        by_model.setdefault(str(call.get("model") or "unknown"), []).append(call)
    lines = ["", "Chat call speed by model"]
    for model, items in sorted(by_model.items()):
        durations = [d for call in items if (d := _number(call, "duration_ms"))]
        outputs = [o for call in items if (o := _number(call, "output_tokens"))]
        rates = [o / (d / 1000) for call in items if (d := _number(call, "duration_ms")) and (o := _number(call, "output_tokens"))]
        text = f"  {safe(model)}: {plural(len(items), 'call')}"
        if durations:
            text += f", median {seconds(statistics.median(durations))}"
        if outputs:
            text += f", {statistics.median(outputs):.0f} tokens out"
        if rates:
            text += f", {statistics.median(rates):.0f} tokens/s"
        lines.append(text)
    return lines


def _miss_causes(calls: list[tuple[Turn, int, dict]], misses: list[tuple[Turn, int, dict]]) -> list[str]:
    if not misses:
        return []
    previous: dict[int, dict | None] = {}
    last_in_chat: dict[object, dict] = {}
    for turn, _, call in calls:  # the call before, in the same chat
        previous[id(call)] = last_in_chat.get(turn.chat)
        last_in_chat[turn.chat] = call
    causes: Counter[str] = Counter()
    for _, index, call in misses:
        before = previous[id(call)]
        if before is None:
            causes["first call in the window"] += 1
        elif (call.get("model"), call.get("host")) != (before.get("model"), before.get("host")):
            causes["model or route changed"] += 1
        elif call.get("system_hash") != before.get("system_hash"):
            causes["system block changed"] += 1
        elif call.get("tools_hash") != before.get("tools_hash"):
            causes["tool list changed"] += 1
        elif call.get("user_prefix_hash") != before.get("user_prefix_hash") and call.get("user_prefix_hash") and before.get("user_prefix_hash"):
            causes["text before the chat window changed"] += 1
        elif (_number(call, "gap_ms") or 0) > LONG_GAP_MS:
            causes["over a minute since the last call"] += 1
        elif index == 0 and _number(call, "gap_ms") is None:
            causes["first call of a turn, the gap since the last call was not recorded"] += 1
        else:
            causes["same prefix, under a minute (" + ("a later call in the turn" if index else "first call of a turn") + ")"] += 1
    return ["", f"Cache misses by what changed since the call before ({len(misses)})", *(f"  {cause}: {count}" for cause, count in causes.most_common())]


def _time(replied: list[Turn]) -> list[str]:
    if not replied:
        return []
    lines = ["", f"Time ({plural(len(replied), 'turn')} that ended in a reply)", f"  whole turn: {spread([t.duration_ms for t in replied])}"]
    lines.append(f"  first bubble: {spread([t.first_bubble_ms for t in replied])}")
    model = [sum(t.timings[name] for name in MODEL_TIMINGS) for t in replied if any(t.timings[name] for name in MODEL_TIMINGS)]
    if model:
        lines.append(f"  model time: {spread(model)}")
    debounce = [t.timings["debounce"] for t in replied if t.timings["debounce"]]
    if debounce:
        lines.append(f"  debounce: median {seconds(statistics.median(debounce))}")
    waited = sum(
        1 for t in replied
        if t.first_bubble_ms - sum(ms for name, ms in t.timings.items() if name not in NOT_BEFORE_THE_BUBBLE) < MODEL_SET_WAIT_MS
    )
    lines.append(f"  no typing pause was added (the model set the wait): {waited} of {len(replied)}")
    lines.append("  (first bubble counts from the message's arrival, whole turn from when Dom started on it, model time adds every model call of the turn)")
    return lines


EFFORT_LEVELS = ("off", "light", "deep")


def _effort(replied: list[Turn]) -> list[str]:
    """Adaptive effort: the first bubble, thinking tokens and format faults by the level each turn ran at (the `level` its
    chat calls carry, with the wire effort its first one sent). Turns on a fixed effort carry no level and are left out."""
    by_level: dict[str, list[tuple[Turn, list[dict]]]] = {}
    for turn in replied:
        calls = [call for call in turn.kind_calls("chat") if call.get("level") in EFFORT_LEVELS]
        if calls:
            by_level.setdefault(calls[0]["level"], []).append((turn, calls))
    if not by_level:
        return []
    lines = ["", "Reasoning effort (turns on an auto route, by the level Jev's choice settled on)"]
    for level in EFFORT_LEVELS:
        turns = by_level.get(level)
        if not turns:
            continue
        wire = Counter(safe(calls[0].get("effort")) if calls[0].get("effort") else "nothing" for _, calls in turns)
        sent = ", ".join(f"{name} {count}" for name, count in wire.most_common())
        lines.append(f"  {level}: {plural(len(turns), 'turn')} (sent: {sent})")
        lines.append(f"    first bubble: {spread([turn.first_bubble_ms for turn, _ in turns])}")
        thinking = [sum(_number(call, "reasoning_tokens") or 0 for call in calls) for _, calls in turns
                    if any(_number(call, "reasoning_tokens") is not None for call in calls)]
        if thinking:
            lines.append(f"    thinking tokens a turn: median {statistics.median(thinking):.0f}, most {max(thinking)}")
        faults = {label: sum(1 for turn, _ in turns if step in turn.steps) for step, label in (
            ("malformed", "malformed"), ("salvaged", "salvaged"))}
        lines.append("    " + ", ".join(f"{label} {count} ({count / len(turns):.0%})" for label, count in faults.items()))
    return lines


def _extra_calls(replied: list[Turn]) -> list[str]:
    if not replied:
        return []
    lines = ["", "Extra calls"]
    for label in dict.fromkeys(EXTRA_CALLS.values()):
        steps = {step for step, name in EXTRA_CALLS.items() if name == label}
        count = sum(1 for turn in replied if steps & turn.steps)
        lines.append(f"  {label}: {count} of {plural(len(replied), 'turn')} ({count / len(replied):.0%})")
    return lines


def _cuts(replied: list[Turn]) -> list[str]:
    if not replied:
        return []
    lines = ["", "Cut from the answer before it went out"]
    for step, label in CUT_STEPS.items():
        count = sum(1 for turn in replied if step in turn.steps)
        lines.append(f"  {label}: {count} of {plural(len(replied), 'turn')} ({count / len(replied):.0%})")
    return lines


def _quiet(quiet: list[Turn]) -> list[str]:
    if not quiet:
        return []
    lines = ["", "Quiet on purpose"]
    for step, label in QUIET_STEPS.items():
        count = sum(1 for turn in quiet if step in turn.steps)
        lines.append(f"  {label}: {count} of {plural(len(quiet), 'turn')} that sent nothing")
    return lines


def _database(conn: sqlite3.Connection, missing: list[str]) -> list[str]:
    if not columns(conn, "messages"):
        missing.append("the messages table is missing")
        return []
    total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    biggest = conn.execute("SELECT COALESCE(MAX(c), 0) FROM (SELECT COUNT(*) AS c FROM messages GROUP BY chat_id)").fetchone()[0]
    return ["", "Database", f"  largest chat: {plural(biggest, 'message')} ({total} in all)"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="What turns cost and where their time goes, from one Dom's database. Read-only; prints no message text.")
    parser.add_argument("home", type=Path, help="Dom's home folder, or its state.db")
    parser.add_argument("--days", type=int, default=7, help="how many days back to look (default 7)")
    parser.add_argument("--all-chats", action="store_true", help="count every chat, not only the owner DM")
    args = parser.parse_args(argv)
    path = args.home / "state.db" if args.home.is_dir() else args.home
    if not path.is_file():
        print(f"no state.db at {args.home}", file=sys.stderr)
        return 2
    try:
        conn = open_readonly(path)
        try:
            report = build_report(conn, days=min(max(1, args.days), MAX_DAYS), now=datetime.now(timezone.utc), all_chats=args.all_chats)
        finally:
            conn.close()
    except sqlite3.DatabaseError as error:
        print(f"could not read {path.name}: {error}", file=sys.stderr)
        return 2
    print(report, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
