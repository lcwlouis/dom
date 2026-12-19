"""The full tier's voice judge (spec §10.2): blind pairs of the baseline's and the candidate's replies, judged on the
owner's Anthropic API under a spend cap that holds across clients and runs.

A **pair** is one voice case's sample (same case id, same sample name) that both runs captured with delivered text. A
voice case is one that asks for full-tier samples (`samples` in its TOML). Each pair is shown with the masked last
`CONTEXT_LINES` lines of the case's window, its two replies in a blind A/B order drawn from a seed of the run pair,
case and sample (so a second `compare` shows the same order), and asks for `{better, flags_a, flags_b}` as structured
output. `MAIN` (Haiku 5.5) judges every pair; `AUDIT` (Sonnet 5.5) a seeded `AUDIT_SHARE` of them, as a check on it.

Spend goes through a `Ledger`, `ledger.jsonl` in the comparison folder: every call first **reserves** its worst case
under an `fcntl.flock` held across the read, the cap check and the append, then **settles** at what the API billed (at
the reservation when the answer carried no usage). An unsettled reservation counts at its worst case, so a crash never
frees money. Before any call the worst case of every judgment still needed (both cohorts) is checked against what the
ledger leaves under `CAP_USD`; when it does not fit nothing is asked. A judgment that fails is retried once; one still
missing (an error, the cap) is listed in `missing`, which makes the voice rule INCONCLUSIVE (`dom.bench.verdict`).

Verdicts are appended to `judge.jsonl` keyed by (case, sample, run pair, judge model, rubric hash) and reused when the
comparison runs again, unless `rejudge`. `key.json` maps the blind labels back to the runs; `pairs.html` shows the
pairs and verdicts, escaped, with no model or run name. Every file is 0600.
"""

from __future__ import annotations

import fcntl
import hashlib
import html
import json
import os
import random
import uuid
from dataclasses import dataclass
from pathlib import Path

from dom import fsutil
from dom.bench.cases import Case, Cast
from dom.home import parse_front_matter
from dom.judge_client import JudgeClient, JudgeError, SpendCapReached, check_model, mask

CAP_USD = 1.0  # per comparison, across every client and run that judges into its folder
MAIN = "claude-haiku-5-5"  # every pair; its win rate is the voice rule's
AUDIT = "claude-sonnet-5-5"  # a seeded sample of the pairs
AUDIT_SHARE = 0.2
CONTEXT_LINES = 12
MAX_TOKENS = 300
TRIES = 2  # a judgment and one retry
FLAGS = ("too_long", "too_formal", "assistant_like", "lists_or_headings", "ignores_the_message", "out_of_character")
LEDGER, VERDICTS, KEY, PAGE = "ledger.jsonl", "judge.jsonl", "key.json", "pairs.html"

SCHEMA = {
    "type": "object",
    "properties": {
        "better": {"type": "string", "enum": ["A", "B", "tie"]},
        "flags_a": {"type": "array", "items": {"type": "string", "enum": list(FLAGS)}},
        "flags_b": {"type": "array", "items": {"type": "string", "enum": list(FLAGS)}},
    },
    "required": ["better", "flags_a", "flags_b"],
    "additionalProperties": False,
}
SYSTEM = (
    "You compare two possible next messages from Dom, a member of a chat, and say which one sounds more like him: "
    "his character sheet below, the chat's own tone and energy, and a natural answer to what was said. Neither is "
    "known to be better; judge only the text. Flag a message that is too long, too formal, reads like an assistant, "
    "uses lists or headings, ignores the message it answers, or is out of character. Answer with JSON only.\n\n"
    "Dom's character sheet:\n{soul}"
)
PROMPT = (
    "The chat so far (newest last):\n{context}\n\nReply A:\n{a}\n\nReply B:\n{b}\n\n"
    'Which reply fits Dom better? JSON: {{"better": "A"|"B"|"tie", "flags_a": [...], "flags_b": [...]}}'
)


# ---- the ledger -----------------------------------------------------------------------------------------------------


class Ledger:
    """Spend for one comparison folder, shared by every client and process that judges into it (a 0600 JSONL file of
    `{id, reserve}` and `{id, settle}` lines)."""

    def __init__(self, path: Path, cap_usd: float = CAP_USD):
        self.path = Path(path)
        self.cap = cap_usd

    def total(self) -> float:
        with self._locked(fcntl.LOCK_SH) as file:
            return _total(file.read())

    def remaining(self) -> float:
        return max(0.0, self.cap - self.total())

    def reserve(self, usd: float, what: str) -> str:
        """Reserve `usd` (a call's worst case) and return the entry's id; raises SpendCapReached, reserving nothing,
        when the ledger's total plus `usd` would pass the cap. The read, the check and the append are one locked step."""
        entry = uuid.uuid4().hex
        with self._locked(fcntl.LOCK_EX) as file:
            text = file.read()
            total = _total(text)
            if total + usd > self.cap + 1e-12:
                raise SpendCapReached(f"stopped at ${total:.4f} of the ${self.cap:.2f} cap")
            _append(file, text, {"id": entry, "reserve": usd, "what": what})
        return entry

    def settle(self, entry: str, usd: float) -> None:
        with self._locked(fcntl.LOCK_EX) as file:
            _append(file, file.read(), {"id": entry, "settle": usd})

    def _locked(self, how: int):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        file = os.fdopen(fd, "a+", encoding="utf-8")
        fcntl.flock(file, how)  # released when the file closes
        file.seek(0)
        return file


def _total(text: str) -> float:
    """Settled entries at what they cost, unsettled ones at their reservation, and a settlement whose reservation is
    lost at what it cost. A torn line (a crash while it was written) is skipped: its call was never made, and `_append`
    starts the next row on a line of its own."""
    reserved: dict[str, float] = {}
    settled: dict[str, float] = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if "reserve" in row:
            reserved[row["id"]] = float(row["reserve"])
        elif "settle" in row:
            settled[row["id"]] = float(row["settle"])
    return sum(settled.get(entry, usd) for entry, usd in reserved.items()) + sum(
        usd for entry, usd in settled.items() if entry not in reserved)


def _append(file, text: str, row: dict) -> None:
    """Append `row` to the ledger whose content is `text`, after a newline when a torn last line lacks one."""
    file.write(("\n" if text and not text.endswith("\n") else "") + json.dumps(row) + "\n")
    file.flush()
    os.fsync(file.fileno())


def ledger_ask(client: JudgeClient, ledger: Ledger, model: str, system: str, prompt: str, *, schema: dict,
               max_tokens: int = MAX_TOKENS, what: str = "") -> str:
    """`client.ask`, reserved and settled in `ledger`. Raises SpendCapReached before a call the ledger cannot cover."""
    model = check_model(model)
    worst = client.worst_case(model, system, prompt, max_tokens, schema)
    entry = ledger.reserve(worst, what or model)
    before = client.spent
    try:
        return client.ask(model, system, prompt, max_tokens=max_tokens, schema=schema)
    finally:
        cost = client.spent - before
        ledger.settle(entry, cost if cost > 0 else worst)  # no usage read: the reservation stands, never zero


# ---- pairs ----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pair:
    case: str
    sample: str
    context: str  # masked window lines, newest last
    base: str
    cand: str


def pairs(base: dict, cand: dict, cases: list[Case], cast: Cast) -> list[Pair]:
    """Every voice case's sample both runs (`rundir.read_run` results) delivered text for, in case and sample order."""
    found = []
    for case in cases:
        if case.samples is None:
            continue
        theirs, mine = base["outcomes"].get(case.id, {}), cand["outcomes"].get(case.id, {})
        for sample in sorted(theirs.keys() & mine.keys(), key=_sample_order):
            a, b = delivered_text(theirs[sample]), delivered_text(mine[sample])
            if a and b:
                found.append(Pair(case.id, sample, context(case, cast), a, b))
    return found


def delivered_text(outcome: dict) -> str:
    """What a sample said: its delivered bubbles, or the text a composing driver returned without sending."""
    bubbles = (outcome.get("delivered") or {}).get("bubbles") or []
    text = "\n".join(bubble.get("text", "") for bubble in bubbles).strip()
    return text or str((outcome.get("extra") or {}).get("text") or "").strip()


def context(case: Case, cast: Cast) -> str:
    """The masked last `CONTEXT_LINES` lines of the case's window: a social window's own rows, or its history and
    newest message."""
    if window := case.seed.get("window"):
        from dom.bench.checks.background import social_window

        rendered = social_window(window)
        lines = [(row["speaker"], row["text"]) for row in rendered["window"] if row["scope"] == rendered["scope"]]
    else:
        lines = [(_name(line.who, cast), line.text) for line in [*case.history, *filter(None, [case.message])]]
    return "\n".join(f"{who}: {mask(text) if text.strip() else '[media]'}" for who, text in lines[-CONTEXT_LINES:])


def _name(who: str, cast: Cast) -> str:
    if who == "dom":
        return "Dom"
    if who == "owner":
        return cast.owner.name
    return cast.friends[who.removeprefix("friend.")].name


def _sample_order(name: str) -> tuple[int, int]:
    repeat, _, sample = name.partition("-")
    return int(repeat), int(sample or 0)


# ---- judging --------------------------------------------------------------------------------------------------------


def judge_comparison(folder: Path, base: dict, cand: dict, cases: list[Case], cast: Cast, client: JudgeClient, *,
                     runs: tuple[str, str], rejudge: bool = False, cap_usd: float = CAP_USD) -> dict:
    """Judge every pair of `base` and `cand` (two `rundir.read_run` results named `runs`) into `folder`, and return the
    voice rule's input: `{pairs, wins, ties, missing, audit, flagged, spent_usd, stopped}`, `wins` counting the
    candidate's. The folder is the comparison's, made private by the caller."""
    folder = Path(folder)
    ledger = Ledger(folder / LEDGER, cap_usd)
    system = SYSTEM.format(soul=parse_front_matter(cast.soul)[1].strip())
    rubric = hashlib.sha256(json.dumps([system, PROMPT, SCHEMA, MAX_TOKENS]).encode()).hexdigest()[:16]
    found = pairs(base, cand, cases, cast)
    plans = []
    for pair in found:
        rng = random.Random("|".join((*runs, pair.case, pair.sample)))
        swapped = rng.random() < 0.5  # A is the candidate
        audited = rng.random() < AUDIT_SHARE
        a, b = (pair.cand, pair.base) if swapped else (pair.base, pair.cand)
        prompt = PROMPT.format(context=pair.context, a=mask(a), b=mask(b))
        plans.append((pair, swapped, prompt, [MAIN, AUDIT] if audited else [MAIN]))

    known = {} if rejudge else _known(folder / VERDICTS, runs, rubric)
    needed = [(pair, prompt, model) for pair, _, prompt, models in plans for model in models
              if (pair.case, pair.sample, model) not in known]
    worst = sum(client.worst_case(model, system, prompt, MAX_TOKENS, SCHEMA) for _, prompt, model in needed)
    missing: list[str] = []
    stopped = None
    if worst > ledger.remaining():
        stopped = "pre-budget"
        missing = [f"{pair.case}/{pair.sample}/{model}" for pair, _, model in needed]
    else:
        for pair, prompt, model in needed:
            label = f"{pair.case}/{pair.sample}/{model}"
            if stopped is not None:
                missing.append(label)
                continue
            try:
                answer = _judged(client, ledger, model, system, prompt, label)
            except SpendCapReached:
                stopped = "the spend cap"
                missing.append(label)
                continue
            if answer is None:
                missing.append(label)
                continue
            row = {"case": pair.case, "sample": pair.sample, "runs": list(runs), "model": model, "rubric": rubric,
                   **answer}
            _append_private(folder / VERDICTS, row)
            known[pair.case, pair.sample, model] = row

    summary = _summary(plans, known, missing, stopped, ledger)
    fsutil.replace_private(folder / KEY, json.dumps({
        "runs": {"baseline": runs[0], "candidate": runs[1]},
        "pairs": [{"case": pair.case, "sample": pair.sample, "A": "candidate" if swapped else "baseline",
                   "B": "baseline" if swapped else "candidate"} for pair, swapped, _, _ in plans],
    }, indent=2).encode())
    fsutil.replace_private(folder / PAGE, page(plans, known).encode())
    return summary


def _judged(client: JudgeClient, ledger: Ledger, model: str, system: str, prompt: str, label: str) -> dict | None:
    """One judgment, retried once when the API fails or its answer cannot be read; None when both tries failed."""
    for _ in range(TRIES):
        try:
            answer = parse(ledger_ask(client, ledger, model, system, prompt, schema=SCHEMA, what=label))
        except JudgeError:
            continue
        if answer is not None:
            return answer
    return None


def parse(text: str) -> dict | None:
    """`{better, flags_a, flags_b}` from the judge's answer, or None when it is not that; unknown flags are dropped."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("better") not in ("A", "B", "tie"):
        return None
    flags = {side: [flag for flag in data.get(side) or () if flag in FLAGS]
             if isinstance(data.get(side), list) else [] for side in ("flags_a", "flags_b")}
    return {"better": data["better"], **flags}


def _known(path: Path, runs: tuple[str, str], rubric: str) -> dict[tuple[str, str, str], dict]:
    """The verdicts already in `judge.jsonl` for this run pair and rubric, the newest for each key."""
    known = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("runs") == list(runs) and row.get("rubric") == rubric:
                known[row["case"], row["sample"], row["model"]] = row
    return known


def _append_private(path: Path, row: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as file:
        file.write(json.dumps(row) + "\n")


def _winner(row: dict, swapped: bool) -> str:
    """`candidate`, `baseline` or `tie` from a blind verdict."""
    if row["better"] == "tie":
        return "tie"
    return "candidate" if (row["better"] == "A") == swapped else "baseline"


def _summary(plans: list, known: dict, missing: list[str], stopped: str | None, ledger: Ledger) -> dict:
    wins = ties = judged = agreed = 0
    flagged = {"baseline": 0, "candidate": 0}
    for pair, swapped, _, models in plans:
        main = known.get((pair.case, pair.sample, MAIN))
        if main is None:
            continue
        winner = _winner(main, swapped)
        wins += winner == "candidate"
        ties += winner == "tie"
        for side, flags in (("a", main["flags_a"]), ("b", main["flags_b"])):
            if flags:
                flagged["candidate" if (side == "a") == swapped else "baseline"] += 1
        if AUDIT in models and (audit := known.get((pair.case, pair.sample, AUDIT))) is not None:
            judged += 1
            agreed += _winner(audit, swapped) == winner
    pairs_judged = sum((pair.case, pair.sample, MAIN) in known for pair, _, _, _ in plans)
    return {"pairs": pairs_judged, "wins": wins, "ties": ties, "missing": missing,
            "audit": {"judged": judged, "agreed": agreed}, "flagged": flagged,
            "spent_usd": round(ledger.total(), 6), "stopped": stopped}


# ---- the pairs page -------------------------------------------------------------------------------------------------


STYLE = (
    "body{font:15px/1.45 system-ui,sans-serif;margin:2rem auto;max-width:56rem;padding:0 1rem}"
    "section{border-top:1px solid #ccc;padding:1rem 0}pre{white-space:pre-wrap;background:#f4f4f4;padding:.5rem}"
    ".replies{display:grid;grid-template-columns:1fr 1fr;gap:1rem}"
)


def page(plans: list, known: dict) -> str:
    """`pairs.html`: every pair in its blind order with the verdicts, self-contained and escaped, naming no model and
    no run."""
    out = [
        "<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8"><title>dom bench: blind pairs</title>',
        f"<style>{STYLE}</style></head><body>",
        "<h1>Blind pairs</h1>",
        f"<p>{len(plans)} pairs. A and B are in a seeded random order; <code>{KEY}</code> says which run was which.</p>",
    ]
    for pair, swapped, _, models in plans:
        a, b = (pair.cand, pair.base) if swapped else (pair.base, pair.cand)
        out += [
            f"<section><h2>{html.escape(pair.case)} · sample {html.escape(pair.sample)}</h2>",
            f"<pre>{html.escape(pair.context)}</pre>",
            (f'<div class="replies"><div><h3>A</h3><pre>{html.escape(mask(a))}</pre></div>'
             f"<div><h3>B</h3><pre>{html.escape(mask(b))}</pre></div></div><ul>"),
        ]
        for model, name in ((MAIN, "judge"), (AUDIT, "audit")):
            if model not in models:
                continue
            row = known.get((pair.case, pair.sample, model))
            if row is None:
                out.append(f"<li>{name}: missing</li>")
                continue
            flags = "; ".join(f"{side} {', '.join(row[key])}" for side, key in (("A", "flags_a"), ("B", "flags_b"))
                              if row[key]) or "none"
            said = "a tie" if row["better"] == "tie" else f"{row['better']} better"
            out.append(f"<li>{name}: {html.escape(said)}; flags: {html.escape(flags)}</li>")
        out.append("</ul></section>")
    out.append("</body></html>")
    return "\n".join(out) + "\n"
