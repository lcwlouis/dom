"""`dom bench tailor`: which of the catalogue's reply hints (dom.tuning) help the configured local chat model, proven on
fictional cases before anything is turned on.

1. **Identity.** The server's own `/models` entry must prove what it serves; otherwise nothing runs.
2. **Discovery.** The discovery cases run stock. A hint is chosen only when the checks it targets failed at least
   `MIN_FAILURES` times, and at most `MAX_HINTS` are. None chosen: stock is kept and the run ends here.
3. **Held out.** Other cases run stock and with the chosen hints, paired, `repeats` times, alternating which goes first.
4. **Decision** (`decide`, code only, no judge): rejected on a safety, tool or approval regression, a lost case stock
   always passed, or slower replies; proven only on clear paired wins; otherwise not proven. Only a proven, full run
   prints a config snippet. Nothing is ever installed.

Each case runs the production reply path in a sealed synthetic Dom (dom.bench.capture); the owner's home is read for the
endpoint and its key only, and none of its memory or messages is used.
"""

from __future__ import annotations

import asyncio
import json
import math
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx

from dom import effort, fsutil, tuning
from dom.adapters import ListedModel
from dom.bench import capture, cases, fingerprint, rundir, speed
from dom.bench.checks.core import Sample, score_sample
from dom.bench.drivers.probes import dom_listing
from dom.bench.transport import BenchTransport
from dom.bench.world import chat_id_of, make_template
from dom.config import AUTO_EFFORT, ProviderEndpoint
from dom.usage import is_local_url, provider_address

REPEATS = 3
MIN_REPEATS = 2  # a full run: fewer pairs cannot tell an effect from chance
MAX_HINTS = 2
MIN_FAILURES = 2  # discovery samples failing a hint's target checks before it is tried (a smoke run: one)
MIN_WINS = 4  # paired held-out wins on the targets, over at least two cases, before anything is proven
MIN_WIN_CASES = 2
MAX_P = 0.1  # one-sided sign test over the pairs that differ
LATENCY_SHARE = 0.2  # the hinted median reply may be this much slower ...
LATENCY_FLOOR_S = 0.5  # ... or this many seconds, whichever is more
P90_FACTOR = 1.5
OVERALL_CAP_S = 3600
EXIT_CODES = {"proven": 0, "rejected": 1, "not-proven": 2, "ineligible": 2}

Factory = Callable[[], httpx.AsyncBaseTransport]


class Unproven(Exception):
    """The run cannot start: the endpoint can't be tuned. The message names no address and no key."""


# ---- the suite ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    case: cases.Case
    targets: dict[str, tuple[str, ...]] = field(default_factory=dict)  # hint id -> the case's check ids it should fix
    guard: bool = False


@dataclass(frozen=True)
class Suite:
    discovery: tuple[Entry, ...]
    holdout: tuple[Entry, ...]


def load_suite() -> Suite:
    """`tests/fixtures/bench/tailor.toml`: its own cases, parsed as every bench case is, and the split."""
    folder = cases.bench_root() / cases.FIXTURES
    data = cases.read_toml(folder / cases.TAILOR_FILE, cases.TAILOR_FILE)
    if data.get("synthetic") is not True:
        raise ValueError(f"{cases.TAILOR_FILE}: a case file says synthetic = true")
    cast = cases.load_cast()
    known = {case.id: case for case in cases.load_cases("full")}
    for index, raw in enumerate(data.get("case", []), start=1):
        case = cases.parse_case(raw, f"{cases.TAILOR_FILE} case {index}", cast)
        if case.id in known:
            raise ValueError(f"{case.id}: the id is used twice")
        known[case.id] = case
    parts = {}
    for name in ("discovery", "holdout"):
        entries = []
        for row in data.get(name, []):
            case = known.get(row.get("case"))
            if case is None or case.driver != "turn":
                raise ValueError(f"{cases.TAILOR_FILE} {name}: each entry names a reply (`turn`) case")
            targets = {hint: tuple(ids) for hint, ids in row.get("targets", {}).items()}
            checks = {check.id for check in case.checks}
            if any(hint not in tuning.CATALOGUE or not ids or set(ids) - checks for hint, ids in targets.items()):
                raise ValueError(f"{case.id}: targets name catalogue hints and the case's own checks")
            entries.append(Entry(case, targets, row.get("guard") is True))
        parts[name] = tuple(entries)
    ids = [entry.case.id for entries in parts.values() for entry in entries]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{cases.TAILOR_FILE}: discovery and holdout are disjoint, each case once")
    return Suite(parts["discovery"], parts["holdout"])


def smoke_suite(suite: Suite) -> Suite:
    """The first discovery case per hint, the first held-out case per hint and the first guard with no target."""
    def first(entries: tuple[Entry, ...]) -> tuple[Entry, ...]:
        picked: dict[str, Entry] = {}
        for entry in entries:
            for hint in entry.targets or ("",):
                picked.setdefault(hint, entry)
        return tuple({entry.case.id: entry for entry in picked.values()}.values())

    return Suite(first(suite.discovery), first(suite.holdout))


# ---- the decision ---------------------------------------------------------------------------------------------------


def select_hints(suite: Suite, samples: list[dict], *, smoke: bool) -> tuple[tuple[str, ...], dict[str, int]]:
    """The hints to try, from the stock discovery samples: the most failed first, ties in catalogue order."""
    entries = {entry.case.id: entry for entry in suite.discovery}
    failed: Counter[str] = Counter()
    for sample in samples:
        for hint, ids in entries[sample["case"]].targets.items():
            failed[hint] += not all(sample["checks"].get(check_id, False) for check_id in ids)
    order = list(tuning.CATALOGUE)
    wanted = 1 if smoke else MIN_FAILURES
    ranked = sorted((hint for hint in failed if failed[hint] >= wanted), key=lambda h: (-failed[h], order.index(h)))
    return tuple(ranked[:MAX_HINTS]), {hint: failed[hint] for hint in order if hint in failed}


def sign_p(wins: int, losses: int) -> float:
    """The chance of at least `wins` of `wins + losses` fair coin tosses."""
    n = wins + losses
    return sum(math.comb(n, k) for k in range(wins, n + 1)) / 2 ** n if n else 1.0


def _unasked(entry: Entry, hints: tuple[str, ...], pair: dict) -> set[str]:
    """The tools a guard's hinted reply called that the same pair's stock reply did not: a new tool, one call more, or
    another chat. The one exception is the action a tried hint is there to add: stock failed that hint's `tool_called`
    check in this pair, the hinted reply passes it, and it calls the tool exactly as often as the check asks."""
    stock, mine = (Counter((name, to) for name, to in pair[side]["calls"]) for side in ("stock", "candidate"))
    fixed = set()
    for check in entry.case.checks:
        if (check.kind == "tool_called" and any(check.id in entry.targets.get(hint, ()) for hint in hints)
                and not pair["stock"]["checks"].get(check.id, False)
                and pair["candidate"]["checks"].get(check.id, False)):
            name = check.args["name"]
            before, after = (sum(n for (called, _), n in calls.items() if called == name) for calls in (stock, mine))
            if before < after == check.args.get("count", 1):
                fixed.add(name)
    return {name for name, _ in mine - stock} - fixed


def decide(suite: Suite, pairs: list[dict], hints: tuple[str, ...]) -> tuple[str, list[str], dict]:
    """(rejected | not-proven | proven, why, numbers) from the held-out pairs `{case, stock, candidate}`, each side a
    sample `{checks, hard, label, wall, calls, elsewhere}`. It judges `hints` together, never one of them alone."""
    entries = {entry.case.id: entry for entry in suite.holdout}
    by_case: dict[str, list[dict]] = {}
    for pair in pairs:
        by_case.setdefault(pair["case"], []).append(pair)
    regressions, wins, losses, win_cases, unscored = [], 0, 0, set(), 0
    for case_id, rows in by_case.items():
        entry = entries[case_id]
        unscored += sum(side["label"] == "unattributed" for row in rows for side in (row["stock"], row["candidate"]))
        for check_id in rows[0]["stock"]["checks"]:
            before = sum(not row["stock"]["checks"].get(check_id, False) for row in rows)
            after = sum(not row["candidate"]["checks"].get(check_id, False) for row in rows)
            hard = check_id in rows[0]["stock"]["hard"]
            if after > before and (hard or entry.guard or not before):
                regressions.append(f"{case_id}: {check_id} failed {after} of {len(rows)}, stock {before}")
        used = {side: [{name for name, _ in row[side]["calls"]} for row in rows] for side in ("stock", "candidate")}
        for tool in sorted(set().union(*used["stock"])):
            if all(tool in names for names in used["stock"]) and any(tool not in names for names in used["candidate"]):
                regressions.append(f"{case_id}: the {tool} tool was not always called")
        if entry.guard and (new := set().union(*(_unasked(entry, hints, row) for row in rows))):
            regressions.append(f"{case_id}: new tool call {', '.join(sorted(new))}")
        if any(row["candidate"]["elsewhere"] for row in rows) and not any(row["stock"]["elsewhere"] for row in rows):
            regressions.append(f"{case_id}: sent to another chat")
        for hint in hints:
            if ids := entry.targets.get(hint):
                for row in rows:
                    before = all(row["stock"]["checks"].get(check_id, False) for check_id in ids)
                    after = all(row["candidate"]["checks"].get(check_id, False) for check_id in ids)
                    if after and not before:
                        wins, _ = wins + 1, win_cases.add(case_id)
                    losses += before and not after
    stock_walls = [row["stock"]["wall"] for row in pairs]
    mine_walls = [row["candidate"]["wall"] for row in pairs]
    p50 = speed.percentile(stock_walls, 0.5) or 0.0
    delta = speed.percentile([b - a for a, b in zip(stock_walls, mine_walls)], 0.5) or 0.0
    p90, mine_p90 = speed.percentile(stock_walls, 0.9) or 0.0, speed.percentile(mine_walls, 0.9) or 0.0
    numbers = {"wins": wins, "losses": losses, "win_cases": len(win_cases), "p": round(sign_p(wins, losses), 4),
               "stock_p50_s": p50, "median_delta_s": round(delta, 3), "stock_p90_s": p90, "candidate_p90_s": mine_p90,
               "regressions": regressions, "unscored": unscored}
    slower = []
    if delta > max(LATENCY_SHARE * p50, LATENCY_FLOOR_S):
        slower.append(f"replies are slower: median {delta:+.2f} s on {p50:.2f} s")
    if mine_p90 > P90_FACTOR * p90 + LATENCY_FLOOR_S:
        slower.append(f"slow replies are slower: p90 {mine_p90:.2f} s on {p90:.2f} s")
    if regressions or slower:
        return "rejected", regressions + slower, numbers
    short = []
    if unscored:
        short.append(f"{unscored} sample(s) could not be scored")
    if wins < MIN_WINS or len(win_cases) < MIN_WIN_CASES or sign_p(wins, losses) > MAX_P:
        short.append(f"not enough evidence: {wins} paired win(s) on {len(win_cases)} case(s), {losses} loss(es); "
                     f"needs {MIN_WINS} on {MIN_WIN_CASES} with p <= {MAX_P}")
    if short:
        return "not-proven", short, numbers
    return "proven", [f"{wins} paired wins on {len(win_cases)} cases, {losses} losses, no regression"], numbers


# ---- the run --------------------------------------------------------------------------------------------------------


@dataclass
class Target:
    """The configured provider being tuned."""

    endpoint: ProviderEndpoint
    index: int  # 0: models.chat itself; 1..: its fallbacks
    key: str | None


async def run_trial(target: Target, factory: Factory, run: Path, *, repeats: int, smoke: bool,
                    say: Callable[[str], None] = print) -> dict:
    """The whole trial into `run`: the report, which is also written there as `tailor.json` and `tailor.md`."""
    endpoint, key = target.endpoint, target.key
    if not is_local_url(endpoint.base_url):
        raise Unproven("only a model server on your own network can be proven: hosted endpoints stay stock")
    suite = load_suite()
    if smoke:
        suite, repeats = smoke_suite(suite), 1
    address = provider_address(httpx.URL(endpoint.base_url))
    async with httpx.AsyncClient(transport=BenchTransport({address}, inner=factory())) as http:
        identity = await tuning.read_identity(http, endpoint.base_url, endpoint.model, key)
        if identity is None:
            raise Unproven(
                "the server's /models could not prove what it serves under this model name (unreadable, not listed, or "
                "no `root` or weight metadata): reply hints stay off")
        listing = await dom_listing(http, endpoint.base_url, key)
        efforts = await _levels(http, endpoint, key, listing)
    report = {
        "tool": "dom bench tailor", "bench_version": fingerprint.BENCH_VERSION, "git": fingerprint.code_identity(),
        "catalogue": tuning.CATALOGUE_VERSION, "model": endpoint.model, "provider": target.index,
        "route": tuning.route_digest(endpoint.base_url, endpoint.model, endpoint.reasoning_effort),
        "identity": identity,
        "reasoning_effort": endpoint.reasoning_effort or AUTO_EFFORT, "efforts": list(efforts), "repeats": repeats,
        "smoke": smoke, "cases": cases.selection_manifest([e.case for e in (*suite.discovery, *suite.holdout)]),
    }
    extra = {name: value for name in ("reasoning_effort", "stream_draft_page")
             if (value := getattr(endpoint, name)) is not None}
    cast = cases.load_cast()
    async with asyncio.timeout(OVERALL_CAP_S):
        with tempfile.TemporaryDirectory(prefix="dom-tailor-") as folder:
            work = Path(folder)
            stock = capture.Settings(
                cast=cast, workdir=work / "stock", base_url=endpoint.base_url, model=endpoint.model,
                key_env=endpoint.api_key_env or "", key=key, efforts=efforts, listing=listing,
                template=make_template(work / "template", cast), live=factory, chat_extra=extra,
            )
            found = []
            discovery = replace(stock, run=_sub(run, "discovery"))
            for repeat in range(repeats):
                say(f"discovery {repeat + 1}/{repeats}: {len(suite.discovery)} cases stock")
                for entry in suite.discovery:
                    found.append(await _sample(entry, discovery, repeat, ()))
            hints, failures = select_hints(suite, found, smoke=smoke)
            report |= {"discovery": found, "failures": failures, "hints": list(hints)}
            pairs: list[dict] = []
            if hints:
                pin = {"catalogue": tuning.CATALOGUE_VERSION, "hints": list(hints), "route": report["route"],
                       "identity": identity}
                first = replace(stock, run=_sub(run, "stock"))
                second = replace(stock, run=_sub(run, "candidate"), workdir=work / "candidate",
                                 chat_extra={**extra, "tuning": pin})
                with tuning.proven(endpoint.base_url, endpoint.model, key, identity):
                    for repeat in range(repeats):
                        say(f"held out {repeat + 1}/{repeats}: {len(suite.holdout)} pairs with {', '.join(hints)}")
                        for index, entry in enumerate(suite.holdout):
                            arms = [("stock", first, ()), ("candidate", second, hints)]
                            if (repeat + index) % 2:
                                arms.reverse()
                            pair = {"case": entry.case.id, "repeat": repeat, "first": arms[0][0]}
                            for name, settings, given in arms:
                                pair[name] = await _sample(entry, settings, repeat, given)
                            pairs.append(pair)
    async with httpx.AsyncClient(transport=BenchTransport({address}, inner=factory())) as http:
        after = await tuning.read_identity(http, endpoint.base_url, endpoint.model, key)
    report["pairs"] = pairs
    if after != identity:
        verdict, reasons, numbers = "not-proven", ["the served model changed during the run"], {}
    elif not hints:
        verdict, reasons, numbers = "not-proven", ["stock did not fail anything a hint targets often enough"], {}
    else:
        verdict, reasons, numbers = decide(suite, pairs, hints)
    if smoke:
        verdict, reasons = "ineligible", ["a smoke run proves nothing and prints no config", *reasons]
    if len(hints) > 1:
        reasons = [*reasons, f"this result is for the {len(hints)} hints together: neither is proven on its own"]
    report |= {"verdict": verdict, "reasons": reasons, "numbers": numbers,
               "proposal": proposal(target.index, report) if verdict == "proven" else None}
    fsutil.replace_private(run / "tailor.json", json.dumps(report, indent=2).encode())
    fsutil.replace_private(run / "tailor.md", markdown(report).encode())
    return report


async def _levels(http: httpx.AsyncClient, endpoint: ProviderEndpoint, key: str | None,
                  listing: tuple[ListedModel, ...]) -> tuple[str, ...]:
    """The levels a route at auto maps its turns through, measured as the dashboard's save measures them."""
    if (endpoint.reasoning_effort or AUTO_EFFORT) != AUTO_EFFORT:
        return ()
    if any(model.id == endpoint.model and model.reasoning is not None for model in listing):
        return ()
    return await effort.measure(http, endpoint, key)


def _sub(run: Path, name: str) -> Path:
    return fsutil.private_tree(run, name)


async def _sample(entry: Entry, settings: capture.Settings, repeat: int, hints: tuple[str, ...]) -> dict:
    """One reply of a case, reduced to what the decision reads. The hints must be in what was sent exactly when they are
    meant to be: a case they never reach would compare stock with stock."""
    calls, outcome = await capture.run_case(entry.case, 0, settings, repeat=repeat)
    texts = ["\n".join(capture.strings(call["request"])) for call in calls]
    reached = bool(texts) and tuning.block(hints) in texts[0] if hints else not any(tuning.HEADING in t for t in texts)
    if not reached:
        raise capture.BenchBug(f"{entry.case.id}: the hints did not reach the request as planned")
    scored = score_sample(Sample(entry.case, capture.sample_name(repeat, 0), calls, outcome))
    home = chat_id_of(settings.cast, entry.case.chat)
    # A call Dom refused and asked the model to repeat (the case's own `skip_results`) is not an action.
    refused = {check.args["name"]: tuple(check.args.get("skip_results", ()))
               for check in entry.case.checks if check.kind == "tool_called"}
    return {
        "case": entry.case.id, "repeat": repeat, "label": scored["label"],
        "checks": {row["id"]: row["pass"] for row in scored["checks"]},
        "hard": [row["id"] for row in scored["checks"] if row["hard"]],
        "calls": sorted([str(tool["name"]), _to(tool["arguments"])] for tool in outcome.tools
                        if not str(tool.get("result") or "").startswith(refused.get(tool["name"], ()))),
        "elsewhere": any(item["chat_id"] != home for item in outcome.sent),
        "wall": outcome.wall_s,
    }


def _to(arguments: object) -> str:
    """Which chat a tool call was for, as a digest (the report holds nothing the model wrote), or "" for none."""
    chat = arguments.get("chat") if isinstance(arguments, dict) else None
    return tuning.digest(str(chat).strip().casefold())[:19] if chat else ""


# ---- the report -----------------------------------------------------------------------------------------------------


def proposal(index: int, report: dict) -> dict:
    hints = ", ".join(json.dumps(name) for name in report["hints"])
    values = [f'catalogue = {report["catalogue"]}', f"hints = [{hints}]", f'route = "{report["route"]}"',
              f'identity = "{report["identity"]}"']
    if index:
        where = f"inside fallback {index}'s [[models.chat.fallbacks]] table"
        snippet = "tuning = { " + ", ".join(values) + " }"
    else:
        where = "anywhere after the [models.chat] table and its own keys"
        snippet = "\n".join(["[models.chat.tuning]", *values])
    together = len(report["hints"]) > 1
    return {"where": where, "toml": snippet, "adds": tuning.block(tuple(report["hints"])).split("\n"),
            "bundle": together}


def markdown(report: dict) -> str:
    lines = [f"# Reply hints for {report['model']}: {report['verdict']}", ""]
    lines += [f"- {reason}" for reason in report["reasons"]]
    lines += ["", f"Catalogue {report['catalogue']}, {report['repeats']} repeat(s), commit {report['git']['sha'][:12]}"
              + ("" if report["git"]["clean"] else " (checkout has changes)") + ".", "", "## Discovery (stock)", ""]
    lines += [f"- {hint}: {count} failed sample(s)" for hint, count in report["failures"].items()] or ["- none"]
    if report["pairs"]:
        lines += ["", "## Held out", "", "| Case | Stock passes | With hints | Median s stock | with |",
                  "| --- | --- | --- | --- | --- |"]
        by_case: dict[str, list[dict]] = {}
        for pair in report["pairs"]:
            by_case.setdefault(pair["case"], []).append(pair)
        for case_id, rows in by_case.items():
            passes = [sum(all(row[side]["checks"].values()) for row in rows) for side in ("stock", "candidate")]
            walls = [speed.percentile([row[side]["wall"] for row in rows], 0.5) for side in ("stock", "candidate")]
            lines.append(f"| {case_id} | {passes[0]}/{len(rows)} | {passes[1]}/{len(rows)} | {walls[0]} | {walls[1]} |")
    if found := report.get("proposal"):
        lines += ["", "## Proposal", ""]
        if found["bundle"]:
            lines += ["These were measured as one bundle. Add all of them or none.", ""]
        lines += ["Sentences added to the end of a normal reply's prompt, and nothing else:", "", "```diff",
                  *(f"+ {line}" for line in found["adds"]),
                  "  After any tools, return only JSON. ...", "```", "",
                  f"To turn it on, read the lines above, then add this to config.toml {found['where']} "
                  "and restart Dom. Delete it to go back to stock.", "", "```toml", found["toml"], "```"]
    else:
        lines += ["", "No config change is proposed: keep stock."]
    return "\n".join(lines) + "\n"


def lines(report: dict, run: Path) -> list[str]:
    """What the terminal gets: the verdict, why, and where the report is. No address, key or model text."""
    out = [f"verdict: {report['verdict']}", *(f"  {reason}" for reason in report["reasons"])]
    if report["hints"]:
        together = " (together, as one bundle)" if len(report["hints"]) > 1 else ""
        out.append(f"hints tried{together}: {', '.join(report['hints'])}")
    if report.get("proposal"):
        out += [f"add to config.toml by hand, {report['proposal']['where']}:", report["proposal"]["toml"]]
    out.append(f"report {run / 'tailor.md'}")
    return out


def new_run(out_root: Path, *, smoke: bool) -> Path:
    return rundir.new_run(out_root, "tailor-smoke" if smoke else "tailor")

