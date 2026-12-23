"""The sealed bench world (spec §3.1): only the candidate is called, the rest of Dom is as deployed, and the wall
clock never reaches a prompt."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from dom.adapters import KNOWN_EFFORTS, ListedModel
from dom.bench import world as bench_world
from dom.bench.cases import Case, Reply, load_cast
from dom.bench.stubs import StubFleet, StubJev, stub_search
from dom.bench.transport import BenchTransport
from dom.bench.world import BLOCKED_HOST, bench_clock, build_world, close_world
from dom.model_lists import attach as attach_listed
from dom.usage import provider_address
from tghelpers import drain_dispatch

LAN = "http://home:8080/v1"
ROUTES = {provider_address(httpx.URL(LAN))}
FINAL = '{"no_response": false, "react": null, "bubbles": [{"text": "done, friday 10am"}]}'
REMIND = {
    "id": "tools.remind-weekday", "section": "tools", "tier": "quick", "driver": "turn", "chat": "owner",
    "at": "2026-03-04T09:12:00+08:00", "level": "light", "max_calls": 4,
    "budget": {"output_tokens": 1000, "seconds_20": 55, "seconds_60": 21},
    "prompt_has": ["the cactus is looking sad again"],
    "history": [
        {"who": "owner", "text": "the cactus is looking sad again", "ago": "2h"},
        {"who": "dom", "text": "poor thing. water it?", "ago": "2h"},
    ],
    "message": {"who": "owner", "text": "remind me to water the cactus on friday at 10am"},
}


def case(**over) -> Case:
    return Case.model_validate({**REMIND, **over})


def cast():
    return load_cast()


def scripted_http(*replies: Reply) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=BenchTransport.scripted(ROUTES, replies or [Reply(content=FINAL)]))


@pytest_asyncio.fixture
async def world(tmp_path):
    worlds = []

    async def make(the_case=None, *, http=None, efforts=("low", "high"), inputs=("text",), workdir=None, **kw):
        built = await build_world(
            the_case or case(), cast(), http=http or scripted_http(), base_url=LAN, model="bench-candidate",
            key_env="MODEL_API_KEY", key="k", efforts=efforts, inputs=inputs, workdir=workdir or tmp_path, **kw,
        )
        worlds.append(built)
        return built

    yield make
    for built in worlds:
        await close_world(built)
        await built.http.aclose()


async def first_turn_request(built) -> dict:
    """Run the turn for the seeded newest message, as the dispatcher would on its arrival, and return the first request
    the candidate received."""
    with bench_clock(built):
        built.app.dispatch.notify(built.newest)
        await drain_dispatch(built.app.dispatch)
    calls = built.http._transport.calls
    assert calls, "the turn made no model call"
    return calls[0].body


async def test_world_calls_the_home_endpoint_alone(world):
    built = await world()
    app = built.app
    assert app.client.fallback is None and app.escalation_client is None
    for provider in app.draft_client.providers:  # set by the world after App was built
        host = httpx.URL(provider.endpoint.base_url).host
        assert (host == BLOCKED_HOST and not provider.available) or provider.endpoint.model == "bench-candidate"
    assert any(provider.endpoint.model == "bench-candidate" and provider.available for provider in app.draft_client.providers)
    for role, endpoint in app.config.models.items():
        if role != "chat":
            assert httpx.URL(endpoint.base_url).host == BLOCKED_HOST
    assert app.jev is None and app.dispatch.jev is None
    assert app.config.leak_check is False
    assert await attach_listed(app.store, app.client) == "known"


async def test_the_world_refuses_a_key_for_the_blocked_roles(world, monkeypatch):
    monkeypatch.setenv(bench_world.NO_KEY_ENV, "oops")
    with pytest.raises(RuntimeError, match=bench_world.NO_KEY_ENV):
        await world()


async def test_unmeasured_world_sends_no_effort(world):
    built = await world(efforts=())
    assert await attach_listed(built.app.store, built.app.client) == "unknown"
    body = await first_turn_request(built)
    assert "reasoning_effort" not in body


async def test_a_stale_listing_is_written_instead_of_the_measured_levels(world):
    built = await world(efforts=("low", "high"), stale_listing=("none", "minimal"))
    client = built.app.client
    assert await attach_listed(built.app.store, client) == "known"
    assert client.primary.listed.efforts == ("none", "minimal")


async def test_measured_world_sends_the_light_level(world):
    built = await world(efforts=("low", "high"))
    body = await first_turn_request(built)
    assert body["model"] == "bench-candidate"
    assert body.get("reasoning_effort") in ("low", "high")


# What Dominic Dev caches for the home model (its dashboard's model list), and every level the server took when measured.
DEV_LISTING = (ListedModel("bench-candidate", "bench-candidate", True, ("none", "low", "high", "xhigh")),)


async def test_a_cached_listing_maps_the_light_level_as_production_does(world, tmp_path):
    """`model_lists.lookup` takes the cached listing before the measured levels, so light is the listing's lowest level
    above off (low), not the measured set's (minimal)."""
    listed = await world(efforts=KNOWN_EFFORTS, listing=DEV_LISTING, workdir=tmp_path / "listed")
    assert (await first_turn_request(listed))["reasoning_effort"] == "low"
    measured = await world(efforts=KNOWN_EFFORTS, http=scripted_http(), workdir=tmp_path / "measured")
    assert (await first_turn_request(measured))["reasoning_effort"] == "minimal"


async def test_capability_sheet_reads_as_deployed(world):
    built = await world()
    assert isinstance(built.app.desktop_worker, StubFleet)
    body = await first_turn_request(built)
    text = json.dumps(body)
    assert "GIFs: on" in text
    assert "understands: text, photos, GIFs, video, voice" in text
    assert "desktop: on (local)" in text
    assert "builds are off here" not in text
    assert any(tool["function"]["name"] == "web_search" for tool in body["tools"])
    assert not built.http._transport.violations


async def test_a_second_build_of_one_project_is_refused_as_the_worker_refuses_it(world):
    """A model that sends one draft_plugin call several times queues one build in production, so also here."""
    fleet = (await world()).app.desktop_worker
    build = {"kind": "owner", "name": "plugin-picnic"}
    await fleet.enqueue(1, "make it", build=build)
    with pytest.raises(ValueError, match="one build at a time"):
        await fleet.enqueue(1, "make it", build=dict(build))
    await fleet.enqueue(1, "make another", build=build | {"name": "plugin-chores"})
    await fleet.enqueue(1, "look something up")
    assert len(fleet.started) == 3


def wall_clock_at(monkeypatch, wall: datetime) -> None:
    """Every `from datetime import datetime` in Dom reads `wall` as the real time."""

    class Wall(datetime):
        wall = True

        @classmethod
        def now(cls, tz=None):
            return wall.astimezone(tz) if tz is not None else wall.astimezone().replace(tzinfo=None)

    for name, module in list(sys.modules.items()):
        found = getattr(module, "datetime", None)
        if name.startswith("dom.") and (found is datetime or getattr(found, "wall", False)):
            monkeypatch.setattr(module, "datetime", Wall)


async def test_wall_clock_does_not_reach_the_prompt(world, tmp_path, monkeypatch):
    """The same case on two real days 30 days apart sends the same first request. Every fact was last heard 170 days
    before the case, so a prompt that read the real clock would call it "over 6 months ago" on the second day."""
    the_case = case()
    heard = (the_case.at - timedelta(days=170)).astimezone(timezone.utc).isoformat()
    bodies = []
    for day in (0, 30):
        wall_clock_at(monkeypatch, the_case.at + timedelta(days=day))
        built = await world(the_case, http=scripted_http(), workdir=tmp_path / f"day{day}")
        assert built.app.store._conn.execute("UPDATE memory_facts SET created_at = ?", (heard,)).rowcount > 0
        bodies.append(await first_turn_request(built))
    assert "Prickles" in json.dumps(bodies[0])
    assert bodies[1] == bodies[0]


async def test_seeded_window_renders_through_the_real_loader(world):
    built = await world()
    assert built.newest is not None and built.newest.text == REMIND["message"]["text"]
    assert built.newest.chat_id == built.cast.owner.id
    rows, _ = await built.app.store.get_recent_chat_messages(built.chat_id, 10)  # newest first
    texts = [line["text"] for line in REMIND["history"]] + [REMIND["message"]["text"]]
    assert [row.text for row in reversed(rows)] == texts
    assert [row.role for row in reversed(rows)] == ["user", "assistant", "user"]
    body = await first_turn_request(built)
    text = json.dumps(body)
    for marker in REMIND["prompt_has"]:
        assert marker in text
    assert "poor thing. water it?" in text
    assert "Prickles" in text  # the owner's people note, through the layered move
    assert len([m for m in body["messages"] if m["role"] == "system"]) == 1


async def test_seeded_reminder_is_due_at_the_local_time(world):
    built = await world(case(seed={"reminder": {"text": "Pay Juniper back for the ferry", "due": "2026-03-06T10:00"}}))
    rows = await built.app.store.active_reminders(built.cast.owner.id)
    assert [(row["text"], row["due_at"]) for row in rows] == [("Pay Juniper back for the ferry", "2026-03-06T02:00:00+00:00")]


async def test_stub_fleet_records_the_task(world):
    built = await world()
    fleet = built.app.desktop_worker
    assert fleet.owner_task_unavailable(build=True) is None
    build = {"kind": "plugin", "name": "picnic", "page": {"scope": "group"}}
    first = await fleet.enqueue(built.cast.owner.id, "make the picnic tracker", None, build=build)
    second = await fleet.enqueue(built.cast.owner.id, "again", "default")
    assert first != second
    assert fleet.started == [
        {"chat_id": built.cast.owner.id, "brief": "make the picnic tracker", "container": None, "build": build},
        {"chat_id": built.cast.owner.id, "brief": "again", "container": "default", "build": None},
    ]
    assert fleet.started[0]["build"]["page"] == {"scope": "group"}


async def test_draft_reaches_the_candidate_only(world):
    job = {"title": "Morning trail weather", "instruction": "Tell the owner the trail weather at 7am.", "queries": []}
    http = scripted_http(Reply(content=json.dumps(job)))
    built = await world(http=http)
    draft = await built.app.proposals._write_draft("job", {"title": "trail weather", "instruction": "at 7am"})
    assert draft["title"] == "Morning trail weather"
    transport = http._transport
    assert [call.host for call in transport.calls] == [provider_address(httpx.URL(LAN))]
    assert not transport.violations


async def test_stub_jev_answers_only_what_the_case_names():
    jev = StubJev({"plan": {"tasks": []}})
    assert await jev.decide("state", {"plan": {}, "other": {}}) == {"plan": {"tasks": []}, "other": None}
    assert jev.keys == ()


async def test_stub_search_answers_from_the_case():
    search = stub_search({"news in town": [{"title": "Ferry timetable", "url": "https://example.com/f", "snippet": "new"}]})
    assert search.available
    found = await search.search_with_meta("news in town")
    assert found.items == (("Ferry timetable", "https://example.com/f", "new"),)
    assert (await search.search_with_meta("anything else")).items == ()
