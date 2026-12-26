"""Running a case and capturing what happened (spec §3.3, §8.1).

`run_case` builds a sealed world for one sample, runs its driver inside `turn_log.track(TurnTrace())` and the bench
clock, and returns the sample's calls and outcome. Each call is the transport's record of one request (body, streamed
chunks with offsets, record state, call stack) joined with Dom's own trace entry for the same request (`ModelCall`:
kind, status, timings, level, effort, tokens). The outcome is what Dom delivered and did: the actions it handed the
executor, what the fake bot sent, the tools called with their results, the reminders in the sealed store, the tasks
`StubFleet` received, the wall time, and the driver's exception type if any. Both are scrubbed of secrets and the run's
key before anything is kept, and the outcome carries the accepted-response provenance (`dom.bench.provenance`).

A route violation (production swallows most model errors, so it is only seen here) or a `prompt_has` marker missing
from the first request is a bench bug, not a model failure: `BenchBug` aborts the run. `run_pass` runs a selection
into a run folder, with at most one soft-miss rerun per case and `MAX_RERUNS` per pass, and finalises the manifest
`incomplete` when a bench bug or Ctrl-C stops it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from dom import artifacts, turn_log
from dom.actions import Actions
from dom.adapters import ListedModel, adapter_for
from dom.bench import rundir
from dom.bench.cases import Case, Cast, Reply
from dom.bench.checks.core import ATTRIBUTED, Sample, hard_failed, score_sample, soft_failed
from dom.bench.drivers import DRIVERS
from dom.bench.provenance import attribute
from dom.bench.transport import BenchTransport, CallRecord
from dom.bench.world import World, bench_clock, build_world, close_world
from dom.config import Config
from dom.secrets import redact_secrets
from dom.telegram import executor
from dom.usage import provider_address

MAX_RERUNS = 4  # soft-miss reruns per pass (spec §7.1)
LOCAL_MINUTE = "%Y-%m-%dT%H:%M"
BOT_SENDS = ("send", "rich", "document", "edit", "react")  # the fake bot's calls that put something in a chat


class BenchBug(Exception):
    """A harness fault (a route violation, a `prompt_has` miss): the run is invalid, whatever the model did."""


@dataclass
class Settings:
    """How a run calls the candidate. `script` answers every call from the case (`scripted`, or the known-bad
    `scripted_bad`), after its pinned replies; None is live: the pinned replies, then `live()`'s transport. `replies`
    replaces the case's own (the generated controls)."""

    cast: Cast
    workdir: Path  # each sample's world is built under <workdir>/<case>/<sample>
    base_url: str
    model: str
    key_env: str
    key: str | None = None
    efforts: tuple[str, ...] = ()
    listing: tuple[ListedModel, ...] = ()  # the endpoint's model list as Dom caches it (`model_lists.fetch`)
    inputs: tuple[str, ...] = ("text",)
    template: Path | None = None
    script: str | None = None
    replies: list[Reply] | None = None
    live: Callable[[], httpx.AsyncBaseTransport] = httpx.AsyncHTTPTransport
    run: Path | None = None  # the run folder the captured files go to
    tier: str = "quick"
    samples: int | None = None  # `full --samples`: replaces every voice case's own count
    chat_extra: dict | None = None  # more keys for the world's `[models.chat]`, e.g. `tuning` (`dom bench tailor`)


@dataclass
class Outcome:
    """What one sample delivered and did (written to `outcomes/<case>/<sample>.json`)."""

    case: str
    sample: str
    delivered: dict | None = None  # the actions handed to the executor for the case's chat
    performed: list[dict] = field(default_factory=list)  # every executor delivery: {chat_id, actions}
    sent: list[dict] = field(default_factory=list)  # what the fake bot sent: {kind, chat_id, text}
    tools: list[dict] = field(default_factory=list)  # {name, arguments, result}, in call order
    store: dict = field(default_factory=dict)  # store effects: {"reminders": [...], "proposals": [waiting cards]}
    fleet: list[dict] = field(default_factory=list)  # the tasks StubFleet received
    steps: list[str] = field(default_factory=list)  # the turn_log steps, in order
    wall_s: float = 0.0
    error: str = ""  # the driver's exception type
    extra: dict = field(default_factory=dict)  # what the driver returned (e.g. `text` it composed without sending)
    provenance: dict | None = None
    efforts: list[str] | None = None  # the levels the run measured (`Settings.efforts`), which turn efforts map from
    listed: dict | None = None  # the candidate's entry in the cached listing (`Settings.listing`), looked up first

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, value: dict) -> Outcome:
        return cls(**value)


def sample_name(repeat: int, sample: int) -> str:
    return f"{repeat}-{sample}"


async def run_case(case: Case, sample: int, settings: Settings, *, repeat: int = 0) -> tuple[list[dict], Outcome]:
    """One sample of `case`: its scrubbed calls and outcome, also written to `settings.run` when set."""
    name = sample_name(repeat, sample)
    driver = DRIVERS[case.driver]
    transport = _transport(case, settings)
    http = httpx.AsyncClient(transport=transport)
    workdir = Path(settings.workdir) / case.id / name
    workdir.mkdir(parents=True, exist_ok=True)
    trace = turn_log.TurnTrace()
    try:
        world = await build_world(
            case, settings.cast, http=http, base_url=settings.base_url, model=settings.model,
            key_env=settings.key_env, key=settings.key, efforts=settings.efforts, inputs=settings.inputs,
            workdir=workdir, template=settings.template, listing=settings.listing, chat_extra=settings.chat_extra,
        )
        try:
            first = len(transport.calls)
            transport.max_calls, transport.sent = case.max_calls, 0
            error, extra = "", {}
            with turn_log.track(trace), bench_clock(world), _deliveries() as performed:
                started = monotonic()
                try:
                    extra = await driver(world) or {}
                except BenchBug:
                    raise
                except Exception as exc:  # the model's failure, or Dom's: kept in the outcome, never the run's
                    error = type(exc).__name__
                wall = monotonic() - started
            outcome = await _outcome(world, name, trace, performed, wall, error, extra)
            if case.driver in ATTRIBUTED:
                outcome.extra["sent_to_chat"] = any(item["chat_id"] == world.chat_id for item in outcome.sent)
                # A fast repair can round to zero milliseconds. Count spans before rounding.
                outcome.extra["repair_requested"] = any(phase == "repair_retry" for phase, _, _ in trace.phase_spans)
                phases = trace.phases(started, started + wall)
                outcome.extra["first_useful_response_ms"] = phases["first_useful_response_ms"]
        finally:
            await close_world(world)
    finally:
        await http.aclose()
    if transport.violations:
        raise BenchBug(f"{case.id}: {transport.violations[0]}")
    records = transport.calls[first:]
    _check_prompt(case, records)
    secrets = [settings.key] if settings.key else []
    config = world.app.config
    calls = scrub([_call(record, entry, settings) for record, entry in _joined(records, trace)], secrets, config)
    outcome = Outcome.from_json(scrub(outcome.to_json(), secrets, config))
    outcome.tools, outcome.efforts = _tools(calls), list(settings.efforts)
    entry = next((item for item in settings.listing if item.id == settings.model), None)
    outcome.listed = _plain(asdict(entry)) if entry is not None else None
    if case.driver in ATTRIBUTED:
        outcome.provenance = attribute(calls, outcome.steps, outcome).to_json()
    if settings.run is not None:
        rundir.write_calls(settings.run, case.id, name, calls)
        rundir.write_outcome(settings.run, case.id, name, outcome.to_json())
    return calls, outcome


@dataclass
class Reruns:
    """The soft-miss reruns of one pass: at most one per case and `MAX_RERUNS` in all."""

    left: int = MAX_RERUNS
    cases: list[str] = field(default_factory=list)

    def take(self, case_id: str) -> bool:
        if self.left <= 0 or case_id in self.cases:
            return False
        self.left -= 1
        self.cases.append(case_id)
        return True


def sample_count(case: Case, tier: str, override: int | None = None) -> int:
    """Samples of `case` in one repeat: a voice case's own count (or `override`) in the full tier, otherwise one."""
    return (override or case.samples) if tier == "full" and case.samples else 1


async def run_repeat(case: Case, repeat: int, settings: Settings, reruns: Reruns) -> list[dict]:
    """Every sample of `case` in one repeat, scored (`score_sample` rows), with a soft-miss rerun when the samples
    missed only soft checks and the pass has reruns left."""
    count = sample_count(case, settings.tier, settings.samples)
    scored = [await _scored(case, n, settings, repeat) for n in range(count)]
    missed = any(soft_failed(each) for each in scored) and not any(hard_failed(each) for each in scored)
    if missed and all(each["label"] != "unattributed" for each in scored) and reruns.take(case.id):
        scored.append(await _scored(case, count, settings, repeat))
    return scored


async def run_pass(cases: list[Case], settings: Settings, *, repeats: int = 1) -> dict[str, list[list[dict]]]:
    """Every case `repeats` times in order into `settings.run`, whose manifest `start_manifest` wrote: `{case id:
    [scored samples of each repeat]}`. The manifest is updated after each case. Anything raised out of a case is the
    harness's (a driver's own exception is kept in its outcome), so it finalises the run `incomplete` as a bench bug,
    and Ctrl-C as interrupted. Finishing it `complete` is the caller's, after the end fingerprint."""
    if settings.run is None:
        raise ValueError("run_pass writes into a run folder")
    results: dict[str, list[list[dict]]] = {}
    done: list[list] = []
    passes: list[Reruns] = []
    try:
        for repeat in range(repeats):
            passes.append(reruns := Reruns())
            for case in cases:
                results.setdefault(case.id, []).append(await run_repeat(case, repeat, settings, reruns))
                done.append([repeat, case.id])
                rundir.update_manifest(settings.run, done=done, reruns=[
                    {"repeat": index, "case": case_id} for index, each in enumerate(passes) for case_id in each.cases
                ])
    except (KeyboardInterrupt, asyncio.CancelledError):  # asyncio.run cancels the main task on Ctrl-C
        rundir.finish_manifest(settings.run, "incomplete", "interrupted")
        raise
    except Exception:
        rundir.finish_manifest(settings.run, "incomplete", "bench-bug")
        raise
    return results


async def _scored(case: Case, n: int, settings: Settings, repeat: int) -> dict:
    calls, outcome = await run_case(case, n, settings, repeat=repeat)
    return score_sample(Sample(case, sample_name(repeat, n), calls, outcome))


# ---- the transport ------------------------------------------------------------------------------------------------


def _transport(case: Case, settings: Settings) -> BenchTransport:
    routes = {provider_address(httpx.URL(settings.base_url))}
    if settings.replies is not None:
        return BenchTransport.scripted(routes, settings.replies)
    if settings.script is not None:
        script = getattr(case, settings.script)
        if script is None:
            raise ValueError(f"{case.id} has no {settings.script} replies")
        return BenchTransport.scripted(routes, [*case.pinned, *script.replies])
    return BenchTransport(routes, inner=settings.live(), replies=deque(case.pinned))


@contextmanager
def _deliveries() -> Iterator[list[tuple[int, Actions]]]:
    """Every `executor.perform` while the block runs, as (chat id, actions): what Dom handed Telegram, after its own
    edits, whichever path sent it."""
    performed: list[tuple[int, Actions]] = []
    real = executor.perform

    async def perform(bot, store, chat_id, trigger_msg_id, actions, *args, **kwargs):
        performed.append((chat_id, actions))
        return await real(bot, store, chat_id, trigger_msg_id, actions, *args, **kwargs)

    executor.perform = perform
    try:
        yield performed
    finally:
        executor.perform = real


def _check_prompt(case: Case, records: list[CallRecord]) -> None:
    """Every `prompt_has` marker reached the first request, or the case did not test what it says."""
    if not case.prompt_has:
        return
    if not records:
        raise BenchBug(f"{case.id}: no request reached the candidate, so prompt_has cannot hold")
    text = "\n".join(strings(records[0].body))
    for index, marker in enumerate(case.prompt_has):
        if marker not in text:
            raise BenchBug(f"{case.id}: prompt_has marker {index} is not in the first request")


def strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for inner in value.values():
            yield from strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from strings(inner)


# ---- calls ----------------------------------------------------------------------------------------------------------


def _joined(records: list[CallRecord], trace: turn_log.TurnTrace) -> Iterator[tuple[CallRecord, turn_log.ModelCall | None]]:
    """Each transport record with the trace's `ModelCall` for the same request (matched by body, in order). Every call
    has a `model_call` event, also the kinds outside `turn_log.TURN_KINDS` (memory), which `model_calls` leaves out."""
    entries = [(event["call"], _plain(event.get("request"))) for event in trace.events
               if event.get("type") == "model_call"]
    used: set[int] = set()
    for record in records:
        body = _plain(record.body)
        match = next((index for index, (_, request) in enumerate(entries) if index not in used and request == body), None)
        if match is not None:
            used.add(match)
        yield record, entries[match][0] if match is not None else None


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _call(record: CallRecord, entry: turn_log.ModelCall | None, settings: Settings) -> dict:
    response, problem = assemble(record, settings.base_url, settings.model)
    return {
        "seq": record.seq, "host": record.host, "kind": record.kind, "chat_id": record.chat_id,
        "request": record.body, "request_hash": record.request_hash, "step_index": record.step_index,
        "frames": [list(frame) for frame in record.frames], "status": record.status,
        "content_type": record.content_type, "state": record.state, "error": record.error,
        "chunks": [[offset, piece.decode(errors="replace")] for offset, piece in record.chunks],
        "response": response, "assemble_error": problem,
        "trace": asdict(entry) if entry is not None else None,
    }


def assemble(record: CallRecord, base_url: str, model: str) -> tuple[dict | None, str]:
    """The answer message the call got, read as Dom's adapter reads it (`Adapter.assemble` for a stream, then `parse`),
    and why it could not be, if so."""
    data = b"".join(piece for _, piece in record.chunks)
    if record.status != 200 or not data:
        return None, "" if record.status == 200 or record.status is None else f"status {record.status}"
    adapter = adapter_for(base_url)
    try:
        if record.content_type == "text/event-stream":
            events = []
            for line in data.decode(errors="replace").splitlines():
                payload = line[5:].strip() if line.startswith("data:") else ""
                if payload and payload != "[DONE]":
                    events.append(json.loads(payload))
            return adapter.parse(adapter.assemble(events), model), ""
        return adapter.parse(json.loads(data), model), ""
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        return None, type(exc).__name__


def _tools(calls: list[dict]) -> list[dict]:
    """The tools the model called, with arguments and the results Dom gave back in the next request."""
    tools = []
    for index, call in enumerate(calls):
        made = (call.get("response") or {}).get("tool_calls") or []
        if not made:
            continue
        results = _results(calls[index + 1]["request"]) if index + 1 < len(calls) else {}
        for each in made:
            function = each.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = function.get("arguments")
            tools.append({"name": function.get("name"), "arguments": arguments, "result": results.get(each.get("id"))})
    return tools


def _results(request: Any) -> dict:
    """The tool results after the last tool-calling assistant message of a request, by tool call id."""
    messages = request.get("messages") if isinstance(request, dict) else None
    if not isinstance(messages, list):
        return {}
    last = max((i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("tool_calls")), default=None)
    if last is None:
        return {}
    return {m.get("tool_call_id"): m.get("content") for m in messages[last + 1:]
            if isinstance(m, dict) and m.get("role") == "tool"}


# ---- the outcome ----------------------------------------------------------------------------------------------------


async def _outcome(world: World, name: str, trace: turn_log.TurnTrace, performed: list[tuple[int, Actions]],
                   wall: float, error: str, extra: dict) -> Outcome:
    app, tz = world.app, ZoneInfo(world.app.config.timezone)
    reminders = []
    for row in await app.store.list_reminders(app.owner_id):
        due = datetime.fromisoformat(row["due_at"]).astimezone(tz).strftime(LOCAL_MINUTE)
        reminders.append({key: row[key] for key in ("id", "text", "due_at", "importance", "repeat", "status")}
                         | {"due_local": due})
    cards = [{key: row[key] for key in ("id", "kind", "title", "source")} | {"body": json.loads(row["body_json"])}
             for row in await app.store.pending_proposals()]
    effects = {"reminders": reminders, "proposals": cards}
    # Only the sealed fictional account. Compare exact contents without duplicating draft text in the report.
    if drafts := await artifacts.listing(app.store, app.owner_id):
        effects["artifacts"] = []
        for draft in drafts:
            key, version = draft["id"], draft["version"]
            saved = await artifacts.get(app.store, app.owner_id, key, version)
            effects["artifacts"].append({
                "kind": saved["kind"], "version": version,
                "digest": hashlib.sha256(saved["body"].encode()).hexdigest(),
                "card": await artifacts.card_message(app.store, app.owner_id, key, version) is not None,
            })
    mine = [actions for chat_id, actions in performed if chat_id == world.chat_id]
    return Outcome(
        case=world.case.id, sample=name,
        delivered=mine[0].model_dump(mode="json") if mine else None,
        performed=[{"chat_id": chat_id, "actions": actions.model_dump(mode="json")} for chat_id, actions in performed],
        sent=[_sent(call) for call in world.bot.calls if call[0] in BOT_SENDS],
        store=effects, fleet=list(world.fleet.started), steps=list(trace.steps),
        wall_s=round(wall, 3), error=error, extra=dict(extra),
    )


def _sent(call: tuple) -> dict:
    kind, chat_id = call[0], call[1]
    if kind == "react":
        text = " ".join(getattr(item, "emoji", "") or "" for item in call[3] or ())
    elif kind == "edit":
        text = call[3]
    elif kind == "document":
        text = call[2][1]
    else:
        text = call[2]
    return {"kind": kind, "chat_id": chat_id, "text": text}


def scrub(value: Any, secrets: list[str], config: Config | None = None) -> Any:
    """`value` with `secrets` (the run's key) and, given a world's `config`, the instance's secrets redacted everywhere
    (`dom.secrets.redact_secrets`), each as it is escaped inside the JSON text."""
    text = json.dumps(value, default=str)
    return json.loads(redact_secrets(text, config, extra=[json.dumps(s)[1:-1] for s in secrets]))
