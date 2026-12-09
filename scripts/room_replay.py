"""Replay a room-style test set: today's room line (A) against the new one (B), scored in code and judged blind.

    uv run python scripts/room_replay.py --set ~/.local/share/dom-room-style/<set> --soul <home>/SOUL.md \\
        --model-url http://<home-lab>/v1 --model default --model-key-file <dev>/.env --model-key-var MODEL_API_KEY \\
        [--jev] [--judge] [--interests <home>/memory/INTERESTS.md]

For each moment (room style §2.2) it builds Dom's group prompt from the public SOUL.md, the window cut at that moment
and a turn note carrying either line, and asks the home model once per arm. With `--jev` it also replays triage at
quiet and addressed moments, B with its state line and the over-share rule, on the room-style OpenRouter key (read
from the Keychain at run time; at most `--jev-cap` calls). With `--judge` the owner's Anthropic API (ANTHROPIC_API_KEY,
Haiku 5.5 for every pair, Sonnet 5.5 on a fifth, `--judge-cap` dollars) compares the replies on a masked 15-message
excerpt. Keys stay in this process. Results go into the set's folder as numbers only (0600); the terminal shows numbers
only."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

import httpx

from dom import interests, world
from dom.home import parse_front_matter
from dom.jev import JevClient, JevUnavailable
from dom.judge_client import JudgeError, SpendCapReached
from dom.models import StoredMessage
from dom.room_style import (
    PROFILE_DAYS, build_profile, energy_now, hold_back, hour_share, note_line, state_line,
)
from dom.store.store import format_chat_window_xml
from dom.style import (
    BASELINE, RECENT_BUBBLES, Line, capital_share, emoji_share, measure_room, punctuation, repeated_bits, room_line,
    slang,
)
from dom.triage import Triage, card_from_soul, triage_online

QUIET_AFTER = timedelta(minutes=10)  # a message nobody answered within this is a quiet moment
WINDOW = 30  # messages before the moment in the prompt
TRIAGE_ROWS = 15
JUDGE_EXCERPT = 15
KINDS = ("answered", "member", "quiet", "addressed")
JEV_KEYCHAIN = ("dom-room-style-openrouter", "dom")
JEV_URL = "https://openrouter.ai/api/alpha"
JEV_MODEL = "~typesafe/jev-latest"
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"
INSTRUCTIONS = (
    "You are Dom, in a group chat on Telegram. Write what Dom sends next in reply to the newest messages: just the "
    "message text, one chat bubble per line, nothing else."
)


@dataclass(frozen=True)
class Row:
    n: int
    role: str  # "human" or "dom"
    who: str  # "p1", "p2"... or "dom"
    at: datetime
    reply_to: int | None
    to_dom: bool
    text: str
    media: str | None


@dataclass(frozen=True)
class Moment:
    group: str
    kind: str
    index: int  # the moment's message, as an index into the group's rows


@dataclass
class Outcome:
    moment: Moment
    replies: dict[str, str] = field(default_factory=dict)  # arm -> reply text
    speaks: dict[str, bool] = field(default_factory=dict)  # arm -> whether triage lets Dom speak
    judged: dict | None = None


# --- The set --------------------------------------------------------------------------------------------------------

def load_set(folder: Path) -> dict[str, list[Row]]:
    groups: dict[str, list[Row]] = defaultdict(list)
    with (folder / "raw.jsonl").open(encoding="utf-8") as raw:
        next(raw)  # the header
        for line in raw:
            if not line.strip():
                continue
            r = json.loads(line)
            at = datetime.fromisoformat(r["at"])
            groups[r["group"]].append(Row(
                n=r["n"], role=r["role"], who=r["who"], at=at if at.tzinfo else at.replace(tzinfo=timezone.utc),
                reply_to=r.get("reply_to"), to_dom=bool(r.get("to_dom")), text=r.get("text") or "", media=r.get("media"),
            ))
    return dict(groups)


def classify(rows: Sequence[Row], i: int) -> str | None:
    """What kind of moment a human message is (§2.2), or None."""
    row = rows[i]
    if row.role != "human" or not row.text.strip():
        return None
    if row.to_dom:
        return "addressed"
    after = rows[i + 1] if i + 1 < len(rows) else None
    if after is None or after.at - row.at > QUIET_AFTER:
        return "quiet"
    if after.role == "dom":
        return "answered"
    if after.who != row.who and after.text.strip():
        return "member"
    return None


def pick_moments(group: str, rows: Sequence[Row], most: int, rng: random.Random) -> list[Moment]:
    """Up to `most` moments, drawn in turn from each kind so every kind is in, in a fixed-seed random order."""
    pools: dict[str, list[int]] = {kind: [] for kind in KINDS}
    for i in range(1, len(rows)):
        kind = classify(rows, i)
        if kind:
            pools[kind].append(i)
    for pool in pools.values():
        rng.shuffle(pool)
    picked: list[Moment] = []
    while len(picked) < most and any(pools.values()):
        for kind in KINDS:
            if pools[kind] and len(picked) < most:
                picked.append(Moment(group, kind, pools[kind].pop()))
    return picked


def lines_of(rows: Sequence[Row]) -> list[Line]:
    return [
        Line("dom" if r.role == "dom" else "human", None if r.role == "dom" else int(r.who[1:]), r.text, r.at, "g", r.media)
        for r in rows
    ]


def stored(rows: Sequence[Row]) -> list[StoredMessage]:
    return [
        StoredMessage(
            chat_id="-1", msg_id=r.n, reply_to_msg_id=r.reply_to, text=r.text, role="assistant" if r.role == "dom" else "user",
            is_bot=r.role == "dom", sender_handle="" if r.role == "dom" else r.who, visibility_scope="group",
            created_at=r.at.isoformat(), media_json=json.dumps({"kind": r.media}) if r.media else None,
        )
        for r in rows
    ]


# --- The two arms ---------------------------------------------------------------------------------------------------

def arm_notes(rows: Sequence[Row], i: int) -> dict[str, str]:
    """The room line each arm's turn note carries at moment `i`: A today's (last 50 messages), B the group's profile
    (last 14 days) with its energy now."""
    now = rows[i].at
    before = lines_of(r for r in rows[: i + 1])
    a = room_line(measure_room(before) or BASELINE)
    recent = [line for line in before if line.at >= now - timedelta(days=PROFILE_DAYS)]
    profile = build_profile(recent)
    if profile is None:
        return {"A": a, "B": a}
    return {"A": a, "B": note_line(profile, energy_now(before, now, profile.usual_quarter))}


def interests_note(sheet: interests.Sheet | None, rows: Sequence[Row], i: int) -> str:
    """The "into lately" line a group turn at moment `i` carries (inner life slice 3), or "" without a note: the same
    line for both arms, leaving out what Dom said in the group lately, as the world block does."""
    if sheet is None:
        return ""
    since = rows[i].at - timedelta(days=world.VARIETY_DAYS)
    said = [r.text for r in rows[: i + 1] if r.role == "dom" and r.at >= since]
    return world.interests_line(interests.lately(sheet, said), "group")


def prompt(soul: str, rows: Sequence[Row], i: int, note: str) -> list[dict]:
    window = format_chat_window_xml("-1", stored(rows[max(0, i + 1 - WINDOW): i + 1]))
    when = rows[i].at.strftime("%A %H:%M")
    return [
        {"role": "system", "content": f"{soul.strip()}\n\n{INSTRUCTIONS}"},
        {"role": "user", "content": f"{window}\n\n<turn_note>It is {when}. You are in a group chat.\n{note}</turn_note>"},
    ]


Complete = Callable[[list[dict]], Awaitable[str]]


def home_model(http: httpx.AsyncClient, url: str, model: str, key: str) -> Complete:
    async def complete(messages: list[dict]) -> str:
        response = await http.post(
            f"{url.rstrip('/')}/chat/completions",
            json={"model": model, "messages": messages, "max_tokens": 300, "temperature": 0.7,
                  "reasoning_effort": "none"},
            headers={"Authorization": f"Bearer {key}"}, timeout=120,
        )
        response.raise_for_status()
        return (response.json()["choices"][0]["message"].get("content") or "").strip()

    return complete


# --- Triage ---------------------------------------------------------------------------------------------------------

def speaks(triage: Triage | None) -> bool:
    """Whether dispatch would let Dom reply on this verdict: a confident ignore or react keeps him out."""
    return triage is None or not (triage.confident and triage.action in ("ignore", "react"))


@dataclass
class JevBudget:
    cap: int
    used: int = 0

    def take(self) -> bool:
        if self.used >= self.cap:
            return False
        self.used += 1
        return True


async def replay_triage(
    jev: JevClient, budget: JevBudget, card: str, rows: Sequence[Row], i: int,
) -> dict[str, bool] | None:
    """A and B's triage at moment `i`: A as today, B with the state line and the over-share rule. None when the
    budget can't cover both calls."""
    if budget.cap - budget.used < 2:
        return None
    window = rows[max(0, i + 1 - TRIAGE_ROWS * 2): i + 1]
    xml = format_chat_window_xml("-1", stored(window[-TRIAGE_ROWS:]))
    now = rows[i].at
    before = lines_of(rows[: i + 1])
    profile = build_profile([line for line in before if line.at >= now - timedelta(days=PROFILE_DAYS)])
    room = state_line(lines_of(window), now, usual_quarter=profile.usual_quarter if profile else None)
    out = {}
    for arm in ("A", "B"):
        budget.take()
        try:
            verdict = await triage_online(jev, card, xml, room_state=room if arm == "B" else "")
        except JevUnavailable:
            verdict = None
        if arm == "B" and verdict is not None:
            held = hold_back(verdict, addressed=rows[i].to_dom, share=hour_share(before, now))
            if held is not None:
                out[arm] = False
                continue
        out[arm] = speaks(verdict)
    return out


# --- Scores in code -------------------------------------------------------------------------------------------------

def bubbles(reply: str) -> list[str]:
    return [line.strip() for line in reply.splitlines() if line.strip()]


def recycled(rows: Sequence[Row], outcome: Outcome, reply: str) -> bool:
    """Whether a reply reuses a bit Dom already used twice or more in his last RECENT_BUBBLES bubbles before the
    moment, as the repeat gate and `dom eval tone`'s recycled rate see it: the running-joke measure."""
    i = outcome.moment.index
    earlier = [r.text for r in rows[:i] if r.role == "dom" and r.text.strip()][-RECENT_BUBBLES:]
    return any(repeated_bits(bubble, earlier, topic=rows[i].text) for bubble in bubbles(reply))


def code_scores(rows: Sequence[Row], outcomes: Sequence[Outcome], topics: Sequence[str] = ()) -> dict:
    """Per arm, the replies against the group (§5.2): numbers only. `recycled_rate` is the running-joke measure;
    with `topics` (Dom's Into lately), `interest_rate` is the share of replies that name one."""
    texts = [r.text for r in rows if r.role == "human" and r.text.strip()]
    room_len = median(len(t.strip()) for t in texts) if texts else None
    room_slang = {family for family, share in slang(texts).items() if share >= 0.02}
    out: dict = {"room": {
        "median_length": room_len, "emoji_share": emoji_share(texts),
        "lowercase_start": None if (c := capital_share(texts)) is None else 1 - c,
        "full_stop": punctuation(texts).get("full_stop"), "slang_families": sorted(room_slang),
    }}
    for arm in ("A", "B"):
        answered = [(o, o.replies[arm]) for o in outcomes if arm in o.replies and o.replies[arm].strip()]
        replies = [reply for _, reply in answered]
        said = [b for reply in replies for b in bubbles(reply)]
        used = {family for family, share in slang(said).items() if share > 0} if said else set()
        lengths = [len(" ".join(bubbles(reply))) for reply in replies]
        quiet = [o.speaks[arm] for o in outcomes if o.moment.kind == "quiet" and arm in o.speaks]
        addressed = [o.speaks[arm] for o in outcomes if o.moment.kind == "addressed" and arm in o.speaks]
        out[arm] = {
            "replies": len(replies),
            "length_ratio": median(lengths) / room_len if lengths and room_len else None,
            "emoji_share": emoji_share(said),
            "lowercase_start": None if (c := capital_share(said)) is None else 1 - c,
            "full_stop": punctuation(said).get("full_stop"),
            "bubbles_per_reply": sum(len(bubbles(r)) for r in replies) / len(replies) if replies else None,
            "slang_shared": len(used & room_slang), "slang_foreign": len(used - room_slang),
            "quiet_speaks": sum(quiet) / len(quiet) if quiet else None,
            "addressed_answers": sum(addressed) / len(addressed) if addressed else None,
            "recycled_rate": sum(recycled(rows, o, r) for o, r in answered) / len(answered) if answered else None,
        }
        if topics:
            out[arm]["interest_rate"] = (
                sum(any(interests.mentioned(topic, [reply]) for topic in topics) for reply in replies) / len(replies)
                if replies else None
            )
    return out


# --- The judge ------------------------------------------------------------------------------------------------------

_LINK = re.compile(
    r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)+/\S*"
    r"|\b(?:[\w-]+\.)+(?:com|net|org|sg|my|io|co|me|app|dev|ai|ly|gg|xyz|info|edu|gov|uk|us|tv|to)\b",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_HANDLE = re.compile(r"(?<![\w@])@\w{3,}")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s.-]{6,}\d(?!\w)")


def mask(text: str) -> str:
    """Links, e-mail addresses, Telegram usernames and phone numbers masked (owner decision 3; names in text stay)."""
    text = _EMAIL.sub("[email]", text)
    text = _LINK.sub("[link]", text)
    text = _HANDLE.sub("[handle]", text)
    return _PHONE.sub("[phone]", text)


def excerpt(rows: Sequence[Row], i: int) -> str:
    out = []
    for r in rows[max(0, i + 1 - JUDGE_EXCERPT): i + 1]:
        said = mask(r.text) if r.text.strip() else f"[{r.media or 'media'}]"
        out.append(f"{'Dom' if r.role == 'dom' else r.who}: {said}")
    return "\n".join(out)


JUDGE_SYSTEM = (
    "You judge how well a chat message fits a group chat's own style: length, tone, emoji, slang and energy. The group's "
    "senders are shown as p1, p2...; Dom is a member. Answer with JSON only."
)


def judge_prompt(chat: str, candidates: Sequence[str]) -> str:
    listed = "\n\n".join(f"Message {n}:\n{mask(text)}" for n, text in enumerate(candidates, start=1))
    return (
        f"The group's last messages:\n{chat}\n\nPossible next messages in this chat, each from one of its members (it need not answer the newest message):\n\n{listed}\n\n"
        "For each message, give a fit score from 1 (out of place here) to 5 (reads like this group), and say whether it is "
        "out of place (too long, too formal, too eager, wrong emoji or slang). Then name the message that belongs best.\n"
        'JSON: {"fit": {"1": n, "2": n, ...}, "out_of_place": {"1": true|false, ...}, "best": "1"}'
    )


def verdict_schema(count: int) -> dict:
    """The judge's answer as structured output. No `minimum`/`maximum`: the API rejects them on integers (#325), so the
    1-5 range is checked in `parse_verdict`."""
    keys = [str(n) for n in range(1, count + 1)]

    def keyed(kind: str) -> dict:
        return {"type": "object", "properties": {k: {"type": kind} for k in keys}, "required": keys,
                "additionalProperties": False}

    return {"type": "object", "properties": {"fit": keyed("integer"), "out_of_place": keyed("boolean"),
                                             "best": {"type": "string", "enum": keys}},
            "required": ["fit", "out_of_place", "best"], "additionalProperties": False}


def _first_object(text: str) -> dict | None:
    """The first JSON object in the text, wherever it starts: bare, fenced or after a sentence."""
    decoder = json.JSONDecoder()
    for start in (m.start() for m in re.finditer(r"\{", text)):
        try:
            data, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _numbered(value) -> dict:
    """{"1": x, ...} or [x, ...] as {1: x, ...}."""
    if isinstance(value, list):
        return dict(enumerate(value, start=1))
    return {int(k): v for k, v in value.items()}


def parse_verdict(text: str, count: int) -> dict | None:
    """The judge's verdict, or None when it is unusable. Structured output should always parse; the fallbacks cover a
    model that answers in prose around the JSON, a list for `fit` or numbers as strings."""
    data = _first_object(text)
    if data is None:
        return None
    try:
        fit = {n: int(v) for n, v in _numbered(data["fit"]).items()}
        best = int(data["best"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    try:  # optional: a malformed flag list costs the flags, not the verdict
        out_of_place = {n: v is True or str(v).lower() == "true"
                        for n, v in _numbered(data.get("out_of_place") or {}).items()}
    except (ValueError, TypeError, AttributeError):
        out_of_place = {}
    if set(fit) != set(range(1, count + 1)) or not all(1 <= v <= 5 for v in fit.values()) or best not in fit:
        return None
    return {"fit": fit, "best": best, "out_of_place": out_of_place}


Ask = Callable[[str, str, str, dict], str]  # (model, system, prompt, JSON schema) -> text


def judge_moment(ask: Ask, model: str, rows: Sequence[Row], outcome: Outcome, rng: random.Random) -> dict | None:
    """One blind comparison: A and B in random order, plus the real member's reply at a member moment (calibration).
    Returns each arm's fit, who won, and the real reply's fit; `{"model": ..., "unusable": True}` when the judge's
    answer could not be read; None when the moment has no pair to judge."""
    i = outcome.moment.index
    arms = [arm for arm in ("A", "B") if outcome.replies.get(arm, "").strip()]
    if len(arms) < 2:
        return None
    entries = [(arm, outcome.replies[arm]) for arm in arms]
    if outcome.moment.kind == "member" and i + 1 < len(rows):
        entries.append(("real", rows[i + 1].text))
    rng.shuffle(entries)
    answer = ask(model, JUDGE_SYSTEM, judge_prompt(excerpt(rows, i), [t for _, t in entries]),
                 verdict_schema(len(entries)))
    verdict = parse_verdict(answer, len(entries))
    if verdict is None:
        return {"model": model, "unusable": True}
    by_arm = {arm: verdict["fit"][n] for n, (arm, _) in enumerate(entries, start=1)}
    best = entries[verdict["best"] - 1][0]
    winner = "A" if by_arm["A"] > by_arm["B"] else "B" if by_arm["B"] > by_arm["A"] else (best if best in "AB" else "tie")
    out_of_place = {arm: verdict["out_of_place"].get(n, False) for n, (arm, _) in enumerate(entries, start=1)}
    return {"model": model, "fit": by_arm, "winner": winner, "out_of_place": out_of_place}


UNUSABLE_LIMIT = 0.20  # above this share of unreadable Haiku answers the round is void: the counted pairs are a remnant


def judge_summary(judged: Sequence[dict]) -> dict:
    unusable = {model: sum(1 for j in judged if j["model"] == model and j.get("unusable")) for model in (HAIKU, SONNET)}
    asked = sum(1 for j in judged if j["model"] == HAIKU)
    unusable_share = unusable[HAIKU] / asked if asked else None
    judged = [j for j in judged if not j.get("unusable")]
    haiku = [j for j in judged if j["model"] == HAIKU]
    decided = [j for j in haiku if j["winner"] in ("A", "B")]
    real = [j["fit"]["real"] for j in haiku if "real" in j["fit"]]
    low_real = sum(1 for f in real if f < 4) / len(real) if real else None
    audit = [j for j in judged if j["model"] == SONNET]
    return {
        "pairs": len(haiku), "b_wins": sum(1 for j in decided if j["winner"] == "B"),
        "a_wins": sum(1 for j in decided if j["winner"] == "A"), "ties": len(haiku) - len(decided),
        "b_win_rate": sum(1 for j in decided if j["winner"] == "B") / len(haiku) if haiku else None,
        "out_of_place": {arm: sum(1 for j in haiku if j["out_of_place"].get(arm)) for arm in ("A", "B")},
        "calibration_pairs": len(real), "real_below_4": low_real,
        "unusable": unusable, "unusable_share": unusable_share,
        # §5.3: the judge, not Dom, is off; or too few of its answers could be read to count
        "void": (low_real is not None and low_real > 0.30)
        or (unusable_share is not None and unusable_share > UNUSABLE_LIMIT),
        "sonnet_audits": len(audit),
    }


# --- The run --------------------------------------------------------------------------------------------------------

def read_env_value(path: Path, name: str) -> str:
    """One variable's value from a .env file, read at run time and kept in this process only."""
    for line in path.expanduser().read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name:
            return value.strip().strip("'\"")
    raise KeyError(f"{name} is not in {path}")


def keychain(service: str, account: str) -> str:
    done = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                          capture_output=True, text=True)
    if done.returncode != 0 or not done.stdout.strip():
        raise KeyError(f"no Keychain item {service}")
    return done.stdout.strip()


async def replay(
    groups: dict[str, list[Row]], *, soul: str, complete: Complete, per_group: int, seed: int,
    jev: JevClient | None = None, jev_cap: int = 200, ask: Ask | None = None, judge_model: str = HAIKU,
    interests_sheet: interests.Sheet | None = None,
) -> dict:
    """The whole round: numbers per group and overall. `complete` is the home model; `jev` and `ask` are optional.
    With `interests_sheet` both arms' turn notes carry Dom's "into lately" line, so a round with it against one
    without shows whether his interests become a running joke."""
    rng = random.Random(seed)
    budget = JevBudget(jev_cap)
    card = card_from_soul(soul)
    results: dict = {"seed": seed, "groups": {}}
    all_judged: list[dict] = []
    for group, rows in sorted(groups.items()):
        outcomes = []
        for moment in pick_moments(group, rows, per_group, rng):
            outcome = Outcome(moment)
            if moment.kind in ("answered", "member", "addressed"):
                extra = interests_note(interests_sheet, rows, moment.index)
                for arm, note in arm_notes(rows, moment.index).items():
                    note = "\n".join(filter(None, [note, extra]))
                    try:
                        outcome.replies[arm] = await complete(prompt(soul, rows, moment.index, note))
                    except (httpx.HTTPError, KeyError, ValueError):
                        outcome.replies[arm] = ""
            if jev is not None and moment.kind in ("quiet", "addressed"):
                outcome.speaks = await replay_triage(jev, budget, card, rows, moment.index) or {}
            outcomes.append(outcome)
        judged = []
        if ask is not None and not results.get("judge_stopped"):
            for outcome in outcomes:
                if outcome.moment.kind not in ("answered", "member"):
                    continue
                models = [judge_model] + ([SONNET] if rng.random() < 0.2 else [])
                try:
                    for model in models:
                        if (verdict := judge_moment(ask, model, rows, outcome, rng)) is not None:
                            judged.append(verdict)
                except JudgeError:
                    results["judge_errors"] = results.get("judge_errors", 0) + 1
                except SpendCapReached:
                    results["judge_stopped"] = "the spend cap"
                    break
        all_judged += judged
        results["groups"][group] = {
            "moments": {kind: sum(1 for o in outcomes if o.moment.kind == kind) for kind in KINDS},
            "code": code_scores(rows, outcomes, [line.text for line in interests_sheet.into] if interests_sheet else ()),
            "judge": judge_summary(judged) if ask is not None else None,
        }
    results["jev_calls"] = budget.used
    results["judge"] = judge_summary(all_judged) if ask is not None else None
    return results


def write_results(folder: Path, results: dict, now: datetime) -> Path:
    path = folder / f"results-{now:%Y%m%dT%H%M%SZ}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(results, out, indent=2, ensure_ascii=False)
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--set", type=Path, required=True, help="the pulled set's folder")
    parser.add_argument("--soul", type=Path, required=True, help="the SOUL.md whose public part Dom's prompt uses")
    parser.add_argument("--model-url", required=True)
    parser.add_argument("--model", default="default")
    parser.add_argument("--model-key-file", type=Path, required=True)
    parser.add_argument("--model-key-var", default="MODEL_API_KEY")
    parser.add_argument("--per-group", type=int, default=30)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--jev", action="store_true", help="replay triage on the room-style OpenRouter key")
    parser.add_argument("--jev-cap", type=int, default=200)
    parser.add_argument("--judge", action="store_true", help="judge on the owner's Anthropic API")
    parser.add_argument("--judge-cap", type=float, default=2.0)
    parser.add_argument("--interests", type=Path, help="an INTERESTS.md whose into-lately line both arms carry")
    args = parser.parse_args(argv)
    sheet = interests.parse(args.interests.expanduser().read_text(encoding="utf-8")) if args.interests else None

    _, soul = parse_front_matter(args.soul.expanduser().read_text(encoding="utf-8"))
    groups = load_set(args.set.expanduser())
    model_key = read_env_value(args.model_key_file, args.model_key_var)
    client = None
    if args.judge:
        from dom.judge_client import JudgeClient, JudgeRefused

        try:
            client = JudgeClient(cap_usd=args.judge_cap)
        except JudgeRefused as exc:
            print(f"refused: {exc}")
            return 1

    async def run() -> dict:
        async with httpx.AsyncClient() as http:
            jev = JevClient(http, keychain(*JEV_KEYCHAIN), JEV_MODEL, JEV_URL) if args.jev else None
            ask = ((lambda model, system, text, schema: client.ask(model, system, text, schema=schema))
                   if client is not None else None)
            return await replay(
                groups, soul=soul, complete=home_model(http, args.model_url, args.model, model_key),
                per_group=args.per_group, seed=args.seed, jev=jev, jev_cap=args.jev_cap, ask=ask,
                interests_sheet=sheet,
            )

    try:
        results = asyncio.run(run())
        if client is not None:
            results["judge_spent_usd"] = round(client.spent, 4)
    finally:
        if client is not None:
            client.close()
    path = write_results(args.set.expanduser(), results, datetime.now(timezone.utc))
    print(json.dumps({k: v for k, v in results.items() if k != "groups"}, indent=2))
    for group, numbers in results["groups"].items():
        print(group, json.dumps({"moments": numbers["moments"], "A": numbers["code"]["A"], "B": numbers["code"]["B"]}))
    print(f"results: {path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
