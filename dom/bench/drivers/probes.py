"""The compatibility probes, in the dashboard's order (spec §5).

They run before any case, in fresh sealed worlds, through one recording transport to the candidate:

1. the fingerprint's `/models` listing and the isolation rule (D2), before any generation: `IsolationRefused`; then
   the same listing as Dom's dashboard fetches and caches it (`model_lists.fetch`), which the cases' worlds hold,
   since production's auto route looks a model up there before the measured levels (`model_lists.lookup`);
2. the settings Test cold (`web.model_settings._probe` with no listing and no measured levels), the run's first
   generation, with one retry as an owner pressing Test again;
3. the fingerprint's "Reply with OK.", for its prompt token count;
4. `effort.measure` and a canary level nobody serves, then (only after a passing cold Test) the levels stored as
   `_measure_levels` stores them and the measured Test. When the cold Test never passed, measure still runs once as a
   diagnostic `outside dashboard order`, reported and never seeded, so the cases run in production's state: no levels;
5. `compat.effort-stale`: under the baseline's listing (with `--baseline`) and always a controlled listing built to force
   a refusal, an off and a light turn-shaped call each; then the Test in a fresh world holding that stale listing;
6. the doctor's online probe, the image probe and the self-test picture, classed from the response each call got.

What a probe found is a row of `dom.bench.checks.compat`; `ProbeRun` also carries the levels and input types the
cases' worlds are built with, and every probe call as captured. Each probe calls production code; no prompt is built
here beyond the probes' own fixed "Reply with OK.".
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import httpx

from dom import effort, llm, model_lists, modalities, turn_log
from dom.adapters import ListedModel, adapter_for
from dom.bench import portability
from dom.bench.cases import Case
from dom.bench.checks import compat
from dom.bench.transport import BenchTransport
from dom.bench.world import World, build_world, close_world
from dom.effort import TurnEffort
from dom.llm import ChatClient, turn_effort
from dom.usage import model_request, provider_address, response_usage

if TYPE_CHECKING:
    from dom.bench.capture import Settings

CANARY_LEVEL = "bench-canary-level"  # a level no server lists: a 200 says the server takes anything
FINGERPRINT_TOKENS = 16
FINGERPRINT_TIMEOUT = 30
OK = ({"role": "user", "content": "Reply with OK."},)  # the fixed probe request the dashboard Test and measure send
STALE_LEVELS = ("off", "light")
# The probes' world: the owner's DM at a fixed hour, with nothing seeded. Built unchecked: it is no section's case.
PROBE_CASE = Case.model_construct(
    id="compat.probes", section="speed", tier="quick", driver="probe", chat="owner",
    at=datetime(2026, 3, 2, 1, 0, tzinfo=timezone.utc),
)
# The registry ids the probes exercise (spec §9), observed on their calls like a case's `covers`.
PROBE_COVERS = (
    "kind:chat",
    "kind:media",
    "call:dom/web/model_settings.py::_probe#1",
    "call:dom/effort.py::measure#1",
    "call:dom/doctor.py::_model#1",
    "call:dom/modalities.py::probe_image#1",
    "call:dom/media.py::MediaDescriber.describe_desktop#1",
    "call:dom/selftest.py::Single.complete#1",
    "prompt:dom/modalities.py::PROBE_PROMPT",
)


class IsolationRefused(Exception):
    """The run may not start (exit 3): the candidate is not isolated from the real bots, or the listing is unreadable."""


@dataclass
class ProbeRun:
    results: list[dict]  # `compat.row`s, in the order the probes ran
    checks: list[dict]  # the call-shape global checks over the probes' own calls
    calls: list[dict]  # every probe request as captured (`dom.bench.capture`), scrubbed
    efforts: tuple[str, ...] = ()  # the levels each case's world is seeded with; empty: turns send no effort
    listing: tuple[ListedModel, ...] = ()  # the endpoint's model list as Dom caches it, also seeded in each world
    inputs: tuple[str, ...] = ("text",)  # models.chat.input for the cases: image only from answered-yes
    served: dict = field(default_factory=dict)  # the fingerprint's listing: {ids, models}
    reply: dict = field(default_factory=dict)  # the fingerprint's "Reply with OK.": {prompt_tokens, model, error}


async def run_probes(
    settings: Settings, *, production_name: str = "default", baseline_levels: tuple[str, ...] | None = None,
) -> ProbeRun:
    """Every probe, in order, against `settings.base_url` through one transport from `settings.live()`. The key is read
    by the dashboard Test from `settings.key_env` in the environment, as the CLI requires. `baseline_levels`: the levels
    the baseline run measured (its manifest), for the stale listing a model kept under the same name would meet."""
    from dom.bench.capture import BenchBug, _call, scrub
    from dom.bench.checks.core import Sample, run_check
    from dom.bench.checks.global_ import CALL_CHECKS

    transport = BenchTransport({provider_address(httpx.URL(settings.base_url))}, inner=settings.live())
    http = httpx.AsyncClient(transport=transport)
    probe = _Run(settings, http, transport)
    try:
        await probe.run(production_name, baseline_levels)
    finally:
        try:
            for world in probe.worlds:
                await close_world(world)
        finally:
            await http.aclose()
    if transport.violations:
        raise BenchBug(f"{PROBE_CASE.id}: {transport.violations[0]}")
    calls = [_call(record, None, settings) for record in transport.calls]
    calls = scrub(calls, [settings.key] if settings.key else [], probe.worlds[0].app.config if probe.worlds else None)
    sample = Sample(PROBE_CASE, "probes", calls, None)
    return ProbeRun(
        results=probe.rows, checks=[run_check(check, sample) for check in CALL_CHECKS], calls=calls,
        efforts=probe.efforts, listing=probe.listing, inputs=probe.inputs, served=probe.served, reply=probe.reply,
    )


# ---- the fingerprint ------------------------------------------------------------------------------------------------


async def served_models(http: httpx.AsyncClient, base_url: str, key: str | None) -> dict:
    """GET `{base}/models` as the Generic adapter lists it: each served id with its `root` (as a hash and basename),
    `max_model_len` and `owned_by`. Unreadable: `IsolationRefused`, since isolation cannot be checked."""
    adapter = adapter_for(base_url)
    try:
        response = await http.get(
            base_url.rstrip("/") + adapter.list_path, headers=adapter.list_headers(key), follow_redirects=False,
            timeout=httpx.Timeout(model_lists.LIST_TIMEOUT),
        )
        response.raise_for_status()
        data = response.json().get("data")
    except (httpx.HTTPError, ValueError, AttributeError):
        raise IsolationRefused("the model list could not be read") from None
    if not isinstance(data, list):
        raise IsolationRefused("the model list could not be read")
    models = [_entry(entry) for entry in data if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    metadata = {
        entry["id"]: portability.extract_listing_metadata(entry, response.headers)
        for entry in data if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    return {"ids": [model["id"] for model in models], "models": models, "metadata": metadata}


async def dom_listing(http: httpx.AsyncClient, base_url: str, key: str | None) -> tuple[ListedModel, ...]:
    """The endpoint's model list as the dashboard fetches it (`model_lists.fetch`, which drops an entry holding the
    key), or none when it cannot be read: a Dom whose list was never fetched."""
    try:
        return await model_lists.fetch(http, base_url, key, secrets=())
    except model_lists.ListUnavailable:
        return ()


def _entry(entry: dict) -> dict:
    root = entry.get("root") if isinstance(entry.get("root"), str) else None
    return {
        "id": entry["id"], "root_hash": hashlib.sha256(root.encode()).hexdigest() if root else None,
        "root_name": PurePosixPath(root).name if root else None,
        "max_model_len": entry.get("max_model_len"), "owned_by": entry.get("owned_by"),
    }


async def reply_ok(http: httpx.AsyncClient, base_url: str, model: str, key: str | None) -> dict:
    """The fingerprint's generation: a fixed "Reply with OK." at the server's own effort, for its prompt token count and
    the model the response names."""
    adapter = adapter_for(base_url)
    request = adapter.request(base_url, model, None, list(OK), [], key, FINGERPRINT_TOKENS)
    try:
        response = await http.post(request.url, json=request.body, headers=request.headers, follow_redirects=False,
                                   timeout=httpx.Timeout(FINGERPRINT_TIMEOUT))
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return {"prompt_tokens": None, "model": None, "error": type(exc).__name__}
    named = payload.get("model") if isinstance(payload, dict) else None
    return {"prompt_tokens": response_usage(payload).get("prompt_tokens"), "model": named, "error": ""}


# ---- the run --------------------------------------------------------------------------------------------------------


class _Run:
    def __init__(self, settings: Settings, http: httpx.AsyncClient, transport: BenchTransport):
        self.settings, self.http, self.transport = settings, http, transport
        self.worlds: list[World] = []
        self.rows: list[dict] = []
        self.efforts: tuple[str, ...] = ()
        self.listing: tuple[ListedModel, ...] = ()
        self.inputs: tuple[str, ...] = ("text",)
        self.served: dict = {}
        self.reply: dict = {}

    async def run(self, production_name: str, baseline_levels: tuple[str, ...] | None) -> None:
        s = self.settings
        self.served = await served_models(self.http, s.base_url, s.key)
        if reason := compat.isolation(self.served["ids"], s.model, production_name):
            raise IsolationRefused(reason)
        self.listing = await dom_listing(self.http, s.base_url, s.key)
        world = await self.world("main")
        cold_ok = await self.cold_test(world)
        self.reply = await reply_ok(self.http, s.base_url, s.model, s.key)
        kept, forceable = await self.measure(world, cold_ok)
        if cold_ok:
            _, outcome, detail = await self.test(world)
            self.rows.append(compat.row(compat.SETTINGS_TEST, outcome, state="measured", detail=detail))
        controlled = compat.controlled_listing(kept) if forceable else None
        listings = ([("baseline", tuple(baseline_levels))] if baseline_levels is not None else []) + [
            ("controlled", controlled)]
        for name, listing in listings:
            await self.stale(name, listing)
        stale = tuple(baseline_levels) if baseline_levels is not None else controlled
        if stale is None:
            self.rows.append(compat.row(compat.SETTINGS_TEST, "not-forceable", state="stale"))
        else:
            _, outcome, detail = await self.test(await self.world("stale-test", stale_listing=stale))
            self.rows.append(compat.row(compat.SETTINGS_TEST, outcome, state="stale", detail=detail))
        self.rows.append(await self.doctor(world))
        image = await self.image(world)
        self.rows.append(image)
        self.rows.append(await self.picture(world))
        self.inputs = ("text", "image") if image["outcome"] == "answered-yes" else ("text",)

    async def world(self, name: str, *, stale_listing: tuple[str, ...] | None = None) -> World:
        s = self.settings
        workdir = Path(s.workdir) / PROBE_CASE.id / name
        workdir.mkdir(parents=True, exist_ok=True)
        world = await build_world(
            PROBE_CASE, s.cast, http=self.http, base_url=s.base_url, model=s.model, key_env=s.key_env, key=s.key,
            efforts=(), inputs=("text",), workdir=workdir, template=s.template, stale_listing=stale_listing,
        )
        self.worlds.append(world)
        return world

    def provider(self, world: World):
        return world.app.config.providers("chat")[0]

    def since(self, start: int) -> list:
        return self.transport.calls[start:]

    # -- the settings Test --

    async def test(self, world: World) -> tuple[bool, str, dict]:
        """One press of the dashboard's Test on the chat provider."""
        from dom.web.model_settings import _probe

        start = len(self.transport.calls)
        result = await _probe(world.app, self.http, world.app.config, self.provider(world))
        records = self.since(start)
        outcome = "pass" if result.ok else compat.test_failure(result.error, records)
        return result.ok, outcome, {"latency_ms": result.latency_ms, "requests": compat.request_rows(records)}

    async def cold_test(self, world: World) -> bool:
        ok, outcome, first = await self.test(world)
        detail = {"attempts": [first]}
        if not ok:  # the owner presses Test again
            ok, outcome, retry = await self.test(world)
            detail["attempts"].append(retry)
            outcome = "cold-slow" if ok else outcome
        self.rows.append(compat.row(compat.SETTINGS_TEST, outcome, state="cold", detail=detail))
        return ok

    # -- levels --

    async def measure(self, world: World, cold_ok: bool) -> tuple[tuple[str, ...], bool]:
        """`effort.measure` and the canary; the levels stored only after a passing cold Test. Returns the kept levels and
        whether a refusal can be forced (the canary was refused)."""
        s, provider = self.settings, self.provider(world)
        start = len(self.transport.calls)
        kept = await effort.measure(self.http, provider, s.key)
        levels = self.since(start)
        canary = await self.canary(provider)
        seeded = cold_ok and bool(kept)
        if seeded:  # as `model_settings._measure_levels` stores them
            await model_lists.remember_probe(world.app.store, provider.base_url, provider.model, kept)
            self.efforts = kept
        validated = canary not in (None, 200)
        self.rows.append(compat.row(compat.EFFORT_MEASURE, "measured", detail={
            "order": "dashboard" if cold_ok else "outside dashboard order", "seeded": seeded, "kept": list(kept),
            "levels": compat.level_rows(levels, kept),
            "map": compat.level_map(provider.base_url, provider.model, kept) if validated else None,
        }))
        outcome = "unvalidated" if canary == 200 else "indeterminate" if canary is None else "validated"
        self.rows.append(compat.row(compat.EFFORT_MEASURE, outcome, state="canary", detail={"status": canary}))
        return kept, canary != 200

    async def canary(self, provider) -> int | None:
        """One request at `CANARY_LEVEL` through the same adapter request `measure` sends."""
        adapter = adapter_for(provider.base_url)
        request = adapter.request(provider.base_url, provider.model, CANARY_LEVEL, list(OK), [], self.settings.key,
                                  effort.MEASURE_TOKENS)
        try:
            response = await self.http.post(request.url, json=request.body, headers=request.headers,
                                            follow_redirects=False, timeout=httpx.Timeout(effort.MEASURE_TIMEOUT))
        except httpx.HTTPError:
            return None
        return response.status_code

    async def stale(self, name: str, listing: tuple[str, ...] | None) -> None:
        """Under a stale listing in a fresh world's kv, an off and a light call shaped like a turn (auto, the level held
        for the call), each refused level retried once without effort as `ChatClient._post` does."""
        if listing is None:
            self.rows.append(compat.row(compat.EFFORT_STALE, "not-forceable", state=name))
            return
        world = await self.world(f"stale-{name}", stale_listing=listing)
        app = world.app
        client = ChatClient(self.provider_auto(world), self.settings.key, self.http, app.sleep, usage=app.dispatch.usage)
        for level in STALE_LEVELS:
            llm.REFUSED_EFFORTS.clear()  # each call meets the stale state as a first turn after adoption does
            await model_lists.attach(app.store, client)
            trace = turn_log.TurnTrace()
            start = len(self.transport.calls)
            answered = True
            with turn_log.track(trace), model_request("chat", app.owner_id, partial(app.dispatch.model_allowed, app.owner_id)), \
                    turn_effort(TurnEffort(level, "jev")):
                try:
                    await client.complete(list(OK), [], once=True, max_tokens=effort.MEASURE_TOKENS,
                                          timeout=effort.MEASURE_TIMEOUT)
                except Exception:
                    answered = False
            records = self.since(start)
            outcome = compat.stale_outcome(records, trace.steps, answered)
            self.rows.append(compat.row(compat.EFFORT_STALE, outcome, state=f"{name}.{level}", detail={
                "listing": list(listing), "requests": compat.request_rows(records),
            }))

    def provider_auto(self, world: World):
        """The chat provider at auto, as `routed_client` sets the chat route."""
        from dom.config import AUTO_EFFORT

        provider = self.provider(world)
        return provider if provider.reasoning_effort else provider.model_copy(update={"reasoning_effort": AUTO_EFFORT})

    # -- the doctor and pictures --

    async def doctor(self, world: World) -> dict:
        from dom import doctor

        check = await doctor._model(self.http, "chat", self.provider(world), self.settings.key)
        return compat.row(compat.DOCTOR_ONLINE, "ok" if check.status == "ok" else "fail", detail={"status": check.status})

    async def image(self, world: World) -> dict:
        """`modalities.probe_image` on a fresh media `ChatClient`, as `NativeMedia.learn` builds it."""
        client = ChatClient(self.provider(world), self.settings.key, self.http, usage=world.app.dispatch.usage,
                            kind="media")
        start = len(self.transport.calls)
        async with world.app.dispatch.sticker_media_request():
            answer = await modalities.probe_image(client)
        return self.media_row(compat.IMAGE_PROBE, start, {"answer": answer})

    async def picture(self, world: World) -> dict:
        """The self-test's picture check: `MediaDescriber(selftest.Single(...)).describe_desktop(selftest.picture())`."""
        from dom import selftest
        from dom.media import MediaDescriber

        client = ChatClient(self.provider(world), self.settings.key, self.http, usage=world.app.dispatch.usage,
                            kind="media")
        start = len(self.transport.calls)
        error = ""
        async with world.app.dispatch.sticker_media_request():
            try:
                await MediaDescriber(selftest.Single(client), None).describe_desktop(selftest.picture())
            except Exception as exc:  # a refusal or timeout: classed from the recorded call
                error = type(exc).__name__
        return self.media_row(compat.SELFTEST_PICTURE, start, {"error": error})

    def media_row(self, probe: str, start: int, detail: dict[str, Any]) -> dict:
        records = self.since(start)
        record = records[-1] if records else None
        return compat.row(probe, compat.media_outcome(record), detail={**detail, "requests": compat.request_rows(records)})
