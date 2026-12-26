"""`dom bench` (spec §11.2): probe, quick, full, score, compare, cases and tailor (`dom.bench.tailor`).

A run goes in the order of spec §5 and §7.1: the checks that need no network (the out root, the key, the checkout's
identity, the cases), a run folder whose manifest says `running`, the probes (the fingerprint's listing and its
isolation rule first, the cold settings Test as the first generation), the timing pilot (`probe` only), every selected
case in file order once per `--repeat`, for `full` the navigation course and the simulator (`dom.bench.full`, unless
`--no-nav` / `--no-sim`), and the end fingerprint. Only then is the manifest `complete`; Ctrl-C, a bench
bug, the overall cap, a lost endpoint or a changed fingerprint leave it `incomplete` with the reason, and `compare`
gives no verdict on it. The run is scored from its captured files into `scores.json` and `report.md`. `compare` on full
runs also runs the voice judge (`dom.bench.judge`, on `ANTHROPIC_API_KEY`) unless `--no-judge`, and only when the runs
can get a verdict.

The terminal gets counts, rates, seconds and case ids. Anything unexpected prints only its type, the case it happened
in and the run folder; the scrubbed traceback goes to `error.txt` in the run. Every exit of a run whose `--model` is not
the production name prints the swap-back step (spec §12 step 7). Tests pass `http_factory`, the transport every live
call goes through, to run a command end to end offline.

This module is imported by `dom/cli.py` for its parser, so it imports the bench itself only inside the commands.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any

import httpx

DEFAULT_OUT_ROOT = "~/.local/share/dom-bench"
EXIT_REFUSED = 3  # no result: refused, incomplete, or no verdict
EXIT_INTERRUPTED = 130
SCRIPTED_URL = "http://home:8080/v1"  # `cases --check` runs offline: the scripted transport answers this address
SCRIPTED_MODEL = "bench-candidate"
SCRIPTED_KEY_ENV = "DOM_BENCH_SCRIPTED_KEY"
SCRIPTED_KEY = "scripted-key"  # a stand-in: Dom calls no endpoint that has no key
PILOT_TOKENS = 300
PILOT_PROMPT_TOKENS = 6_000
PILOT_ASK = "Retell the notes above as one short story of about two hundred words."
SWAP_BACK = (
    "Swap back (spec §12 step 7): serve the production model on the home lab as {name!r} again, with the exact launch "
    "command you noted, then check it with `uv run dom bench probe --model {name} ... --baseline <baseline run>` and "
    "restore both bots (steps 8 and 9)."
)

Factory = Callable[[], httpx.AsyncBaseTransport]


class Refused(Exception):
    """The command will not run (exit 3). The message names no URL and no key."""


class OverallCap(Exception):
    """The run passed its overall cap (spec §7.1)."""


class EndpointLost(Exception):
    """The end fingerprint could not read the listing."""


# ---- the parser -----------------------------------------------------------------------------------------------------


def add_parser(sub: Any) -> None:
    """`dom bench ...`, under `dom/cli.py`'s subcommands."""
    bench = sub.add_parser("bench", help="can a local chat model replace the home model (synthetic, offline scoring)")
    commands = bench.add_subparsers(dest="bench_command", required=True)
    probe = commands.add_parser("probe", help="the fingerprint, isolation check, compatibility probes and timing pilot")
    _endpoint(probe)
    probe.add_argument("--label", default="probe", help="names the run folder (default probe)")
    for tier, text in (("quick", "the probes and the quick cases, scored in code"),
                       ("full", "quick plus the full-tier cases")):
        run = commands.add_parser(tier, help=text)
        _endpoint(run)
        run.add_argument("--label", required=True, help="names the run folder, e.g. the model and its quant")
        run.add_argument("--repeat", type=int, default=1, help="run every case this many times (baseline: 2)")
        run.add_argument("--cases", nargs="+", metavar="ID", help="only these case ids")
        if tier == "full":
            run.add_argument("--samples", type=int, help="samples per voice case")
            run.add_argument("--no-nav", action="store_true", help="skip the desktop navigation course (no full GO)")
            run.add_argument("--no-sim", action="store_true", help="skip the between-chats simulator (no full GO)")
    score = commands.add_parser("score", help="rescore a run offline from its captured files")
    score.add_argument("run", type=Path)
    compare = commands.add_parser("compare", help="GO / NO-GO / INCONCLUSIVE for a candidate run against a baseline")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("candidate", type=Path)
    compare.add_argument("--no-judge", action="store_true", help="no voice judge (a full comparison cannot be GO)")
    compare.add_argument("--rejudge", action="store_true", help="judge every pair afresh")
    compare.add_argument("--same-model", action="store_true", help="allow one model on both sides (a noise check)")
    compare.add_argument("--reveal", action="store_true", help="print which blind label was which run")
    compare.add_argument("--decode-floor", type=float, metavar="TOK_S",
                         help="judge speed by the candidate's decode p50 against this floor, not by turn time")
    cases = commands.add_parser("cases", help="list the cases; run some scripted and offline; print registry ids")
    cases.add_argument("--check", nargs="+", metavar="ID", help="run these cases on their scripted replies")
    cases.add_argument("--registry", action="store_true", help="print the coverage registry's ids")
    tailor = commands.add_parser("tailor", help="measure which reply hints help the configured local chat model")
    tailor.add_argument("home", type=Path, help="the Dom home whose [models.chat] is tried (read only, never changed)")
    tailor.add_argument("--provider", type=int, default=0, help="0: models.chat itself (default); 1..: its fallbacks")
    tailor.add_argument("--repeat", type=int, default=3, help="paired held-out runs per case (default 3, at least 2)")
    tailor.add_argument("--smoke", action="store_true", help="one pass over a few cases: proves nothing, no config")
    tailor.add_argument("--out-root", default=DEFAULT_OUT_ROOT,
                        help=f"where run folders go (default {DEFAULT_OUT_ROOT})")


def _endpoint(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-url", required=True, help="the home chat endpoint, e.g. http://<home-lab>:8080/v1")
    parser.add_argument("--model", required=True, help="the served model name to test")
    parser.add_argument("--key-env", required=True, help="the environment variable holding the endpoint's key")
    parser.add_argument("--production-name", default="default", help="the name the real bots ask for (default default)")
    parser.add_argument("--baseline", type=Path, help="the baseline run folder, for its levels and fingerprint")
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT,
                        help=f"where run folders go (default {DEFAULT_OUT_ROOT})")


def parse(argv: list[str]) -> argparse.Namespace:
    """`argv` as `dom` parses it, from `bench` on."""
    parser = argparse.ArgumentParser(prog="dom")
    add_parser(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(argv)


def main(argv: list[str] | argparse.Namespace, *, http_factory: Factory | None = None, nav_runner=None,
         sim_runner=None, judge_factory: Callable[[], Any] | None = None) -> int:
    """`nav_runner` and `sim_runner` stand in for the full tier's components (`dom.bench.full`), and `judge_factory`
    for the voice judge's `JudgeClient`, in tests."""
    args = argv if isinstance(argv, argparse.Namespace) else parse(argv)
    command = args.bench_command
    try:
        if command in ("probe", "quick", "full"):
            return run_command(args, http_factory or httpx.AsyncHTTPTransport, nav_runner=nav_runner,
                               sim_runner=sim_runner)
        if command == "tailor":
            return tailor_command(args, http_factory or httpx.AsyncHTTPTransport)
        if command == "score":
            return score_command(args)
        if command == "compare":
            return compare_command(args, judge_factory=judge_factory)
        return cases_command(args)
    except Refused as exc:
        print(f"dom bench {command}: refused: {exc}")
        return EXIT_REFUSED
    except Exception as exc:  # never a URL, a key or what the model wrote: the type only
        print(f"dom bench {command} failed: {type(exc).__name__}")
        return EXIT_REFUSED


# ---- probe, quick and full ------------------------------------------------------------------------------------------


@dataclass
class Job:
    tier: str  # probe, quick or full
    args: argparse.Namespace
    key: str
    cast: Any
    selected: list
    repeats: int
    factory: Factory
    run: Path | None = None
    baseline: dict | None = None
    nav_runner: Any = None  # the full tier's components (`dom.bench.full`); None: the real ones
    sim_runner: Any = None


def run_command(args: argparse.Namespace, factory: Factory, *, nav_runner=None, sim_runner=None) -> int:
    tier = args.bench_command
    try:
        try:
            job = _prepare(args, tier, factory)
            job.nav_runner, job.sim_runner = nav_runner, sim_runner
        except Refused as exc:
            print(f"dom bench {tier}: refused: {exc}")
            return EXIT_REFUSED
        return _run(job)
    finally:
        if args.model != args.production_name:
            print(SWAP_BACK.format(name=args.production_name))


def _prepare(args: argparse.Namespace, tier: str, factory: Factory) -> Job:
    """Everything that needs no network, before a run folder exists."""
    from dom import fsutil
    from dom.bench import budget, cases, fingerprint, rundir

    root = Path(args.out_root).expanduser()
    try:
        fsutil.check_target(root)
    except fsutil.UnsafeTarget:
        raise Refused("--out-root must be private, outside git work trees, iCloud, Desktop and Documents") from None
    key = _key(args.key_env)
    try:
        identity = fingerprint.code_identity()
        cast = cases.load_cast()
        selected = [] if tier == "probe" else cases.load_cases(tier, args.cases)
    except RuntimeError as exc:
        raise Refused(str(exc)) from None
    except ValueError as exc:
        raise Refused(f"the cases do not load: {exc}") from None
    repeats = getattr(args, "repeat", 1)
    if repeats < 1:
        raise Refused("--repeat is at least 1")
    if getattr(args, "samples", None) is not None and args.samples < 1:
        raise Refused("--samples is at least 1")
    baseline = None
    if args.baseline is not None:
        try:
            baseline = rundir.read_manifest(args.baseline)
        except (OSError, ValueError):
            raise Refused("--baseline is not a run folder") from None
    job = Job(tier, args, key, cast, selected, repeats, factory, baseline=baseline)
    minutes = budget.predict(selected, budget.Rates(), repeats=repeats, tier=tier, samples=_samples(job)) \
        if selected else None
    if minutes is not None and minutes > budget.WARN_MINUTES:
        print(f"predicted {minutes:g} minutes at {budget.Rates().decode:g} tok/s, past {budget.WARN_MINUTES}: "
              "narrow the run with --cases")
    run = rundir.new_run(root, args.label)
    rundir.start_manifest(run, **_fields(job, identity, minutes))
    job.run = run
    print(f"run {run}")
    return job


def _key(name: str) -> str:
    from dom.bench.world import NO_KEY_ENV

    if os.environ.get(NO_KEY_ENV):
        raise Refused(f"{NO_KEY_ENV} is set: unset it, the bench's blocked roles must have no key")
    value = os.environ.get(name, "")
    if not value:
        raise Refused(f"{name} is empty: export the endpoint's key in it (--key-env names the variable)")
    return value


def _fields(job: Job, identity: dict, minutes: float | None) -> dict:
    from dom.bench import capture, cases, fingerprint

    args, full = job.args, job.tier == "full"
    requested = {"nav": full and not args.no_nav, "sim": full and not args.no_sim}
    return {
        "label": args.label, "tier": job.tier, "repeats": job.repeats, "git": identity,
        "bench_version": fingerprint.BENCH_VERSION, "selection": cases.selection_manifest(job.selected),
        "components": {"probes": True, "cases": job.tier != "probe", "nav": False, "sim": False},  # set as they run
        "requested": requested,
        "sample_policy": {"samples": _samples(job), "reruns": capture.MAX_RERUNS},
        "base_url": args.base_url, "model": args.model, "production_name": args.production_name,
        "key_env": args.key_env, "baseline": args.baseline.name if args.baseline else None,
        "budget": {"predicted_minutes": minutes, "overall_cap_s": _cap(job)},
    }


def _samples(job: Job) -> int | None:
    """`full --samples`, or None when it changes no selected case's count (so equal sampling is one policy)."""
    from dom.bench import capture

    wanted = job.args.samples if job.tier == "full" else None
    changed = any(capture.sample_count(case, "full", wanted) != capture.sample_count(case, "full")
                  for case in job.selected)
    return wanted if changed else None


def _cap(job: Job) -> float:
    from dom import llm
    from dom.bench import budget

    if job.tier == "probe":
        return sum(budget.PROBE_CAPS.values()) + llm.TIMEOUT_SECONDS  # the probes and the pilot
    cap = budget.overall_cap(job.selected, repeats=job.repeats, tier=job.tier, samples=_samples(job))
    if job.tier == "full":
        from dom.bench import full

        cap += full.component_cap(job.cast, nav=not job.args.no_nav, sim=not job.args.no_sim)
    return cap


def _run(job: Job) -> int:
    from dom.bench import rundir, verdict
    from dom.bench.drivers import probes

    run = job.run
    code = 0
    try:
        asyncio.run(_execute(job))
    except probes.IsolationRefused as exc:
        rundir.finish_manifest(run, "incomplete", "isolation")
        print(f"dom bench {job.tier}: refused: {exc}")
        code = EXIT_REFUSED
    except KeyboardInterrupt:
        rundir.finish_manifest(run, "incomplete", "interrupted")
        print(f"dom bench {job.tier}: interrupted; run {run}")
        code = EXIT_INTERRUPTED
    except (OverallCap, EndpointLost) as exc:
        reason = "overall-cap" if isinstance(exc, OverallCap) else "endpoint-lost"
        rundir.finish_manifest(run, "incomplete", reason)
        print(f"dom bench {job.tier}: stopped ({reason}); run {run}")
        code = EXIT_REFUSED
    except Exception as exc:  # a bench bug or a harness fault: the type, the case and the run only
        where = _where(job)
        rundir.finish_manifest(run, "incomplete", "bench-bug")
        _write_error(run, job.key)
        print(f"dom bench {job.tier} failed: {type(exc).__name__} in {where}; run {run}")
        code = EXIT_REFUSED
    if "probes" not in rundir.read_manifest(run):  # refused or stopped before the probes: nothing to score
        return code
    from dom.bench.report import run_lines

    scores = _score(run, job.selected)
    for line in run_lines(run.name, scores):
        print(line)
    if code == 0 and scores["status"] != "complete":
        code = EXIT_REFUSED
    elif code == 0 and verdict.hard_failures(scores):
        code = 1
    return code


async def _execute(job: Job) -> None:
    from dom.bench import capture, fingerprint, rundir
    from dom.bench.drivers import probes
    from dom.bench.world import make_template

    args, run = job.args, job.run
    with tempfile.TemporaryDirectory(prefix="dom-bench-") as folder:
        work = Path(folder)
        settings = capture.Settings(
            cast=job.cast, workdir=work / "worlds", base_url=args.base_url, model=args.model, key_env=args.key_env,
            key=job.key, template=make_template(work / "template", job.cast), live=job.factory, run=run,
            tier="full" if job.tier == "full" else "quick", samples=_samples(job),
        )
        levels = tuple((job.baseline or {}).get("efforts") or ()) or None
        try:
            async with asyncio.timeout(_cap(job)) as limit:
                found = await probes.run_probes(settings, production_name=args.production_name, baseline_levels=levels)
                rundir.write_calls(run, probes.PROBE_CASE.id, "probes", found.calls)
                start = fingerprint.model_fingerprint(found.served, found.reply, args.model)
                serving = (found.served.get("metadata") or {}).get(args.model) or {}
                rundir.update_manifest(run, probes=found.results, probe_checks=found.checks,
                                       efforts=list(found.efforts), inputs=list(found.inputs),
                                       listing=[asdict(entry) for entry in found.listing],
                                       serving=capture.scrub(serving, [settings.key] if settings.key else []),
                                       fingerprint={"start": start, "end": None})
                baseline = fingerprint.start_fingerprint(job.baseline) if job.baseline is not None else None
                if fingerprint.same_model(start, baseline):
                    print("warning: the model's fingerprint equals the baseline's: the swap did not happen")
                settings.efforts, settings.inputs, settings.listing = found.efforts, found.inputs, found.listing
                if job.tier == "probe":
                    pilot = await _pilot(settings)
                    rundir.update_manifest(run, pilot=pilot)
                    print(f"pilot: prefill {_rate(pilot['prefill'])} tok/s, decode {_rate(pilot['decode'])} tok/s; "
                          f"quick predicted {pilot['quick_minutes']:g} minutes")
                if job.selected:
                    await capture.run_pass(job.selected, settings, repeats=job.repeats)
                if job.tier == "full":
                    await _components(job, settings)
                end = await _end_fingerprint(settings)
        except TimeoutError:
            if limit.expired():
                raise OverallCap from None
            raise
        rundir.update_manifest(run, fingerprint={"start": start, "end": end})
        if end != start:
            print("the model's fingerprint changed during the run: it is invalid")
            rundir.finish_manifest(run, "incomplete", "fingerprint-changed")
        else:
            rundir.finish_manifest(run, "complete")


async def _components(job: Job, settings) -> None:
    """The full tier's navigation course and simulator (`dom.bench.full`), unless `--no-nav` / `--no-sim`, into the
    manifest: each one's summary, which ran, and why one that was asked for did not."""
    from dom.bench import full, rundir

    args = job.args
    found = await full.run_components(settings, nav=not args.no_nav, sim=not args.no_sim,
                                      nav_runner=job.nav_runner, sim_runner=job.sim_runner)
    components = {**rundir.read_manifest(job.run)["components"], **found["ran"]}
    rundir.update_manifest(job.run, components=components, component_errors=found["errors"], **found["results"])


async def _end_fingerprint(settings) -> dict:
    from dom.bench import fingerprint, rundir
    from dom.bench.capture import BenchBug, _call, scrub
    from dom.bench.drivers import probes
    from dom.bench.transport import BenchTransport
    from dom.usage import provider_address

    transport = BenchTransport({provider_address(httpx.URL(settings.base_url))}, inner=settings.live())
    async with httpx.AsyncClient(transport=transport) as http:
        try:
            served = await probes.served_models(http, settings.base_url, settings.key)
        except probes.IsolationRefused:
            raise EndpointLost from None
        reply = await probes.reply_ok(http, settings.base_url, settings.model, settings.key)
    if transport.violations:
        raise BenchBug(f"{probes.PROBE_CASE.id}: {transport.violations[0]}")
    calls = [_call(record, None, settings) for record in transport.calls]
    rundir.write_calls(settings.run, "compat.fingerprint", "end", scrub(calls, [settings.key] if settings.key else []))
    return fingerprint.model_fingerprint(served, reply, settings.model)


async def _pilot(settings) -> dict:
    """One fixed prompt of about `PILOT_PROMPT_TOKENS` for an answer of up to `PILOT_TOKENS`, through Dom's own
    `ChatClient` at the server's default effort: prefill and decode rates from Dom's trace of it (spec §7.1), and the
    quick run predicted at them."""
    from dom import turn_log
    from dom.bench import budget, rundir
    from dom.bench.capture import BenchBug, _call, scrub
    from dom.bench.cases import load_cases
    from dom.bench.drivers import probes
    from dom.bench.transport import BenchTransport
    from dom.bench.world import build_world, close_world
    from dom.llm import ChatClient
    from dom.usage import model_request, provider_address

    transport = BenchTransport({provider_address(httpx.URL(settings.base_url))}, inner=settings.live())
    trace = turn_log.TurnTrace()
    error = ""
    async with httpx.AsyncClient(transport=transport) as http:
        world = await build_world(
            probes.PROBE_CASE, settings.cast, http=http, base_url=settings.base_url, model=settings.model,
            key_env=settings.key_env, key=settings.key, efforts=(), inputs=("text",),
            workdir=Path(settings.workdir) / "pilot", template=settings.template,
        )
        try:
            app = world.app
            client = ChatClient(app.config.providers("chat")[0], settings.key, http, app.sleep,
                                usage=app.dispatch.usage)
            prompt = [{"role": "user", "content": pilot_prompt(settings.cast)}]
            with turn_log.track(trace), model_request("chat", app.owner_id,
                                                      partial(app.dispatch.model_allowed, app.owner_id)):
                try:
                    await client.complete(prompt, [], once=True, max_tokens=PILOT_TOKENS)
                except Exception as exc:  # a slow or refusing server: the rates are unknown
                    error = type(exc).__name__
        finally:
            await close_world(world)
    if transport.violations:
        raise BenchBug(f"compat.pilot: {transport.violations[0]}")
    calls = [_call(record, None, settings) for record in transport.calls]
    rundir.write_calls(settings.run, "compat.pilot", "pilot", scrub(calls, [settings.key] if settings.key else []))
    prefill, decode = pilot_rates(trace.model_calls[-1] if trace.model_calls else None)
    rates = budget.Rates(prefill or budget.ASSUMED_PREFILL, decode or budget.Rates().decode)
    return {"prefill": prefill, "decode": decode, "error": error,
            "quick_minutes": budget.predict(load_cases("quick"), rates)}


def pilot_prompt(cast) -> str:
    """The cast's own notes, repeated to about `PILOT_PROMPT_TOKENS`, then the ask."""
    from dom.llm import BYTES_PER_TOKEN

    notes = "\n\n".join(text.strip() for text in (cast.soul, cast.user_md, cast.private_notes, cast.memory_md,
                                                  cast.habits_md) if text.strip())
    size = PILOT_PROMPT_TOKENS * BYTES_PER_TOKEN
    filler = (notes + "\n\n") * (size // (len(notes) + 2) + 1)
    return filler[:size] + "\n\n" + PILOT_ASK


def pilot_rates(call) -> tuple[float | None, float | None]:
    """(prefill, decode) tokens a second from Dom's `ModelCall`: the prompt over the wait for the first token, and
    the output over the time after it (a plain body has no first token: decode over the whole call)."""
    if call is None:
        return None, None
    first = call.first_byte_ms
    prefill = call.input_tokens / (first / 1000) if first and call.input_tokens else None
    decoding = call.duration_ms - (first or 0)
    decode = call.output_tokens / (decoding / 1000) if call.output_tokens and decoding > 0 else None
    return (round(prefill, 1) if prefill else None), (round(decode, 1) if decode else None)


def _where(job: Job) -> str:
    """The case a failed run was in: the probes, the next case its manifest had not done, the full tier's components,
    or the end fingerprint."""
    from dom.bench import rundir
    from dom.bench.drivers import probes

    manifest = rundir.read_manifest(job.run)
    if "probes" not in manifest:
        return probes.PROBE_CASE.id
    order = [case.id for _ in range(job.repeats) for case in job.selected]
    done = len(manifest.get("done") or ())
    if done < len(order):
        return order[done]
    return "full.components" if job.tier == "full" and "component_errors" not in manifest else "compat.fingerprint"


def _write_error(run: Path, key: str) -> None:
    from dom import fsutil
    from dom.secrets import redact_secrets

    fsutil.replace_private(run / "error.txt", redact_secrets(traceback.format_exc(), None, extra=[key]).encode())


def _rate(value: float | None) -> str:
    return "-" if value is None else f"{value:g}"


# ---- tailor ---------------------------------------------------------------------------------------------------------


def tailor_command(args: argparse.Namespace, factory: Factory) -> int:
    from dom import fsutil
    from dom.bench import tailor
    from dom.bench.world import NO_KEY_ENV
    from dom.config import load_config

    if args.repeat < tailor.MIN_REPEATS and not args.smoke:
        raise Refused(f"--repeat is at least {tailor.MIN_REPEATS}")
    root = Path(args.out_root).expanduser()
    try:
        fsutil.check_target(root)
    except fsutil.UnsafeTarget:
        raise Refused("--out-root must be private, outside git work trees, iCloud, Desktop and Documents") from None
    if os.environ.get(NO_KEY_ENV):
        raise Refused(f"{NO_KEY_ENV} is set: unset it, the bench's blocked roles must have no key")
    try:
        config = load_config(args.home.expanduser())
    except (OSError, ValueError):
        raise Refused("the home's config.toml could not be read") from None
    providers = config.providers("chat")
    if not 0 <= args.provider < len(providers):
        raise Refused(f"models.chat has {len(providers)} provider(s): --provider is 0 to {len(providers) - 1}")
    endpoint = providers[args.provider]
    key = config.secret(endpoint.api_key_env) if endpoint.api_key_env else None
    if endpoint.api_key_env and not key:
        raise Refused("the provider's key variable has no value in the home's .env or the environment")
    run = tailor.new_run(root, smoke=args.smoke)
    print(f"run {run}")
    try:
        report = asyncio.run(tailor.run_trial(
            tailor.Target(endpoint, args.provider, key), factory, run, repeats=args.repeat, smoke=args.smoke))
    except tailor.Unproven as exc:
        raise Refused(str(exc)) from None
    except KeyboardInterrupt:
        print("dom bench tailor: interrupted; keep stock")
        return EXIT_INTERRUPTED
    for line in tailor.lines(report, run):
        print(line)
    return tailor.EXIT_CODES[report["verdict"]]


# ---- score and compare ----------------------------------------------------------------------------------------------


def score_command(args: argparse.Namespace) -> int:
    from dom.bench import cases, report

    run = args.run
    manifest = _manifest(run)
    selected = _cases_of(manifest)
    stored = [list(each) for each in manifest.get("selection", ())]
    if [list(each) for each in cases.selection_manifest(selected)] != stored:
        print("note: the cases or the constants they name changed since this run; scored with today's checks")
    for line in report.run_lines(run.name, _score(run, selected)):
        print(line)
    return 0


def compare_command(args: argparse.Namespace, *, judge_factory: Callable[[], Any] | None = None) -> int:
    from dom import fsutil
    from dom.bench import fingerprint, report, verdict

    base_run, cand_run = args.baseline, args.candidate
    base, cand = _manifest(base_run), _manifest(cand_run)
    problems = fingerprint.identity_problems(base, cand, same_model_ok=args.same_model)
    folder = fsutil.private_tree(fsutil.prepare(cand_run.parent), f"compare-{base_run.name}-vs-{cand_run.name}")
    base_scores, cand_scores = _scores(base_run, base), _scores(cand_run, cand)
    result = verdict.compare(base_scores, cand_scores, judge=None, decode_floor=args.decode_floor)
    full = "full" in (base.get("tier"), cand.get("tier"))
    if full and not args.no_judge and not problems and result.outcome != "DIAGNOSTIC":  # no spend without a verdict
        judged = _judge(folder, base_run, cand_run, cand, args.rejudge, judge_factory)
        result = verdict.compare(base_scores, cand_scores, judge=judged, decode_floor=args.decode_floor)
    if problems:
        result.reasons = problems + (result.reasons if result.outcome == "DIAGNOSTIC" else [])
        result.outcome = "DIAGNOSTIC"
    if args.reveal:
        from dom.bench.judge import KEY

        key = folder / KEY
        print(key.read_text() if key.is_file() else "nothing to reveal: no pairs were judged")
    fsutil.replace_private(folder / "verdict.md", report.verdict_report(
        base_run.name, cand_run.name, result, no_judge=args.no_judge).encode())
    fsutil.replace_private(folder / "verdict.json", json.dumps(verdict.as_json(result), indent=2).encode())
    for line in report.verdict_lines(result):
        print(line)
    print(f"verdict {folder / 'verdict.md'}")
    return result.exit_code


def _judge(folder: Path, base_run: Path, cand_run: Path, cand: dict, rejudge: bool,
           judge_factory: Callable[[], Any] | None) -> dict | None:
    """The voice judge over both runs' captured samples (spec §10.2), into the comparison folder: its summary, or None
    when it cannot run (no `ANTHROPIC_API_KEY`), which leaves the full verdict INCONCLUSIVE."""
    from dom.bench import judge, rundir
    from dom.bench.cases import load_cast
    from dom.judge_client import JudgeClient, JudgeRefused

    try:
        client = judge_factory() if judge_factory is not None else JudgeClient(cap_usd=judge.CAP_USD)
    except JudgeRefused as exc:
        print(f"judge: not run ({exc})")
        return None
    with client:
        summary = judge.judge_comparison(folder, rundir.read_run(base_run), rundir.read_run(cand_run),
                                         _cases_of(cand), load_cast(), client, runs=(base_run.name, cand_run.name),
                                         rejudge=rejudge)
    print(f"judge: {summary['pairs']} pairs, {len(summary['missing'])} missing, ${summary['spent_usd']:.4f}"
          + (f", stopped at {summary['stopped']}" if summary["stopped"] else ""))
    return summary


def _manifest(run: Path) -> dict:
    from dom.bench import rundir

    try:
        return rundir.read_manifest(run)
    except (OSError, ValueError):
        raise Refused(f"{run.name} is not a run folder") from None


def _cases_of(manifest: dict) -> list:
    """The cases a run selected, loaded from the checkout as they are today."""
    from dom.bench.cases import load_cases

    ids = [case_id for case_id, _ in manifest.get("selection", ())]
    return load_cases("full", ids) if ids else []


def _scores(run: Path, manifest: dict) -> dict:
    """The run's `scores.json`, scored from its captured files when it has none."""
    path = run / "scores.json"
    if path.is_file():
        return json.loads(path.read_text())
    return _score(run, _cases_of(manifest))


def _score(run: Path, selected: list) -> dict:
    """Score a run from its captured files only, and write `scores.json` and `report.md`."""
    from dom import fsutil
    from dom.bench import report, rundir, verdict

    found = rundir.read_run(run)
    scores = verdict.score_run(found, selected)
    fsutil.replace_private(run / "scores.json", json.dumps(scores, indent=2).encode())
    fsutil.replace_private(run / "report.md", report.run_report(run.name, found["manifest"], scores, selected).encode())
    return scores


# ---- cases ----------------------------------------------------------------------------------------------------------


def cases_command(args: argparse.Namespace) -> int:
    from dom.bench.cases import load_cases

    if args.registry:
        from dom.bench import coverage  # lands with the coverage gate (plan task C1)

        for registry_id in coverage.registry():
            print(registry_id)
        return 0
    try:
        selected = load_cases("full", args.check)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    if not args.check:
        for case in selected:
            print(f"{case.id}  {case.section}  {case.tier}  {case.driver}")
        return 0
    failed = asyncio.run(_check_cases(selected))
    return 1 if failed else 0


async def _check_cases(selected: list) -> list[str]:
    """Each case on its own scripted replies, offline: PASS, or the checks it failed."""
    from dom.bench.capture import Settings, run_case
    from dom.bench.cases import load_cast
    from dom.bench.checks.core import Sample, score_sample
    from dom.bench.world import make_template

    failed = []
    cast = load_cast()
    with tempfile.TemporaryDirectory(prefix="dom-bench-cases-") as folder:
        work = Path(folder)
        settings = Settings(cast=cast, workdir=work / "worlds", base_url=SCRIPTED_URL, model=SCRIPTED_MODEL,
                            key_env=SCRIPTED_KEY_ENV, key=SCRIPTED_KEY, template=make_template(work / "template", cast),
                            script="scripted", live=_unreachable)
        for case in selected:
            calls, outcome = await run_case(case, 0, settings)
            scored = score_sample(Sample(case, "0-0", calls, outcome))
            missed = [check["id"] for check in scored["checks"] if not check["pass"]]
            print(f"{case.id}: " + (f"FAIL ({', '.join(missed)})" if missed else "PASS"))
            if missed:
                failed.append(case.id)
    return failed


def _unreachable() -> httpx.AsyncBaseTransport:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("scripted: no live server", request=request)

    return httpx.MockTransport(refuse)
