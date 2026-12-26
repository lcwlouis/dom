"""The Today page's sources API: owner-only, consent per source, and nothing kept from a read that lost its permission.

No network: Google is the MockTransport of test_today_google.py, and the other services get their own."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

import httpx
import pytest

from dom import google, today_mail, today_services
from test_google import HEADERS, connect, database_text, ready, setup  # noqa: F401  (setup is a fixture)
from test_today_google import task, today_fake  # noqa: F401  (today_fake swaps in the Tasks and calendar fake)

SOURCES, FEED = "/api/today/sources", "/api/today/feed"
ORDER = ["travel", "tasks", "calendars", "github", "home_assistant", "proxmox"]
TOKEN_A, TOKEN_B = "fictional-github-token-a", "fictional-github-token-b"
CANARY = "PRIVATE-CANARY-never-shown"
MAIL_ID = "18c1a2b3c4d5e6f7"


@pytest.fixture(autouse=True)
def services(monkeypatch):
    """The .env services answer from `handler`; every request they get is recorded."""
    for name in ("GITHUB_TOKEN", "HA_URL", "HA_TOKEN", "HA_ENTITIES", "PVE_URL", "PVE_TOKEN", "HA_CA_FILE", "PVE_CA_FILE"):
        monkeypatch.delenv(f"DOM_TODAY_{name}", raising=False)
    state = type("Services", (), {})()
    state.requests, state.handler = [], github_ok

    async def handle(request):
        state.requests.append(request)
        answer = state.handler(request)
        return await answer if asyncio.iscoroutine(answer) else answer

    monkeypatch.setattr(today_services, "_transport", lambda context: httpx.MockTransport(handle))
    return state


def github_ok(request):
    return httpx.Response(200, json={"total_count": 1, "incomplete_results": False, "items": [{
        "html_url": "https://github.com/example/kettle/pull/1", "number": 1, "title": "Fix the fictional kettle",
    }]})


def set_env(app, **values):
    path = app.home.root / ".env"
    lines = [line for line in path.read_text().splitlines() if line.partition("=")[0] not in values]
    path.write_text("".join(f"{line}\n" for line in lines) + "".join(f"{k}={v}\n" for k, v in values.items() if v))


async def listing(client) -> dict[str, dict]:
    response = await client.get(SOURCES, headers=HEADERS)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    return {row["key"]: row for row in response.json()["sources"]}


async def post(client, source: str, enabled: bool, revision: str | None = None) -> httpx.Response:
    revision = revision or (await listing(client))[source]["revision"]
    return await client.post(SOURCES, headers=HEADERS, json={"source": source, "revision": revision, "enabled": enabled})


async def feed(client, source: str, revision: str | None = None) -> httpx.Response:
    revision = revision or (await listing(client))[source]["revision"]
    return await client.get(FEED, headers=HEADERS, params={"source": source, "revision": revision})


async def show(client, source: str) -> None:
    response = await post(client, source, True)
    assert response.status_code == 200, response.text


@asynccontextmanager
async def held(fake, client, source: str, ending: str):
    """Start a feed read and hold Google's answer to the request ending `ending` while the block changes things."""
    revision = (await listing(client))[source]["revision"]
    arrived, release = asyncio.Event(), asyncio.Event()
    fake.pauses[ending] = (arrived, release)
    reading = asyncio.create_task(feed(client, source, revision))
    await asyncio.wait_for(arrived.wait(), 2)
    outcome: list[httpx.Response] = []
    try:
        yield outcome
    finally:
        release.set()
        outcome.append(await asyncio.wait_for(reading, 2))


def mail(fake) -> None:
    fake.messages = {MAIL_ID: {"id": MAIL_ID, "labelIds": ["INBOX"], "payload": {
        "mimeType": "text/plain", "headers": [{"name": "Subject", "value": "Flight confirmation"}], "body": {},
    }}}


def gmail(fake) -> list:
    return [request for request in fake.requests if request.url.host == "gmail.googleapis.com"]


def tasks_asked(fake) -> list:
    return [request for request in fake.requests if request.url.host == "tasks.googleapis.com"]


# ---- the owner only ----------------------------------------------------------------------------------------------


async def test_only_the_owner_from_this_dashboard_may_read_or_change(setup, services):
    app, fake, client = setup()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    revision = (await listing(client))["github"]["revision"]
    body = {"source": "github", "revision": revision, "enabled": True}
    query = {"source": "github", "revision": revision}
    bearer = {"Authorization": HEADERS["Authorization"]}
    assert (await client.get(SOURCES)).status_code == 403
    assert (await client.get(FEED, params=query)).status_code == 403
    assert (await client.post(SOURCES, json=body)).status_code == 403
    for site in ("cross-site", "same-site", "none"):
        headers = {**HEADERS, "Sec-Fetch-Site": site}
        assert (await client.get(SOURCES, headers=headers)).status_code == 403
        assert (await client.get(FEED, headers=headers, params=query)).status_code == 403
    assert (await client.post(SOURCES, headers=bearer, json=body)).status_code == 403  # no Origin
    assert (await client.post(SOURCES, headers={**bearer, "Origin": "https://evil.example.org"}, json=body)).status_code == 403
    assert (await client.post(SOURCES, headers=HEADERS, content=json.dumps(body))).status_code == 403  # not sent as JSON
    assert (await listing(client))["github"]["enabled"] is False and not services.requests


# ---- defaults and consent ----------------------------------------------------------------------------------------


async def test_listing_is_local_and_only_google_switched_sources_start_shown(setup, services):
    app, fake, client = await ready(setup, "gmail_read", "tasks_read")
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    before = len(fake.requests)
    response = await client.get(SOURCES, headers=HEADERS)
    assert [row["key"] for row in response.json()["sources"]] == ORDER
    assert all(set(row) == {"key", "label", "configured", "enabled", "detail", "revision"} for row in response.json()["sources"])
    rows = await listing(client)
    assert {key: (row["configured"], row["enabled"]) for key, row in rows.items()} == {
        "travel": (True, False), "tasks": (True, True), "calendars": (False, False),
        "github": (True, False), "home_assistant": (False, False), "proxmox": (False, False),
    }
    assert TOKEN_A not in response.text and len(fake.requests) == before and not services.requests


async def test_off_and_disconnected_sources_return_nothing_and_ask_nothing(setup, services):
    app, fake, client = setup()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    for source, status in (("travel", "disconnected"), ("tasks", "disconnected"), ("proxmox", "disconnected"), ("github", "off")):
        result = (await feed(client, source)).json()
        assert result["status"] == status and result["items"] == []
    app, fake, client = await ready(setup, "gmail_read")
    before = len(fake.requests)
    assert (await feed(client, "travel")).json() == {"status": "off", "detail": "Not shown on Today.", "items": []}
    assert (await feed(client, "tasks")).json()["status"] == "off"
    assert len(fake.requests) == before and not services.requests


async def test_forged_stale_or_unconfigured_requests_enable_nothing(setup, services):
    app, fake, client = setup()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    rows = await listing(client)
    good = {"source": "github", "revision": rows["github"]["revision"], "enabled": True}
    for bad in (
        {**good, "enabled": "true"}, {**good, "enabled": 1}, {**good, "binding": "x"}, {**good, "source": "mail"},
        {**good, "revision": "x"}, {"source": "github", "enabled": True},
    ):
        assert (await client.post(SOURCES, headers=HEADERS, json=bad)).status_code == 422
    assert (await client.post(SOURCES, headers=HEADERS, json={**good, "revision": "0" * 32})).status_code == 409
    assert (await client.post(SOURCES, headers=HEADERS, json={**good, "source": "proxmox"})).status_code == 409  # another's
    for source in ("travel", "tasks", "proxmox"):
        assert (await post(client, source, True)).status_code == 409
    assert (await feed(client, "github", "0" * 32)).status_code == 409
    assert (await client.get(FEED, headers=HEADERS, params={"source": "https://evil.example.org"})).status_code == 422
    assert not any(row["enabled"] for row in (await listing(client)).values()) and not services.requests


async def test_one_of_two_saves_from_the_same_revision_wins(setup, services):
    app, fake, client = setup()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    for _ in range(2):  # the first save claims the row, the next swaps it
        revision = (await listing(client))["github"]["revision"]
        codes = [r.status_code for r in await asyncio.gather(
            post(client, "github", True, revision), post(client, "github", False, revision))]
        assert sorted(codes) == [200, 409]
    revision = (await listing(client))["github"]["revision"]
    assert (await post(client, "github", True, revision)).status_code == 200
    assert (await post(client, "github", False, revision)).status_code == 409


async def test_a_service_consent_holds_only_for_the_settings_it_was_given_for(setup, services):
    app, fake, client = setup()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    await show(client, "github")
    revision = (await listing(client))["github"]["revision"]
    assert (await feed(client, "github")).json()["status"] == "ok"
    services.requests.clear()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_B)
    changed = (await listing(client))["github"]
    assert changed["configured"] is True and changed["enabled"] is False and changed["revision"] != revision
    assert (await feed(client, "github", revision)).status_code == 409
    assert (await feed(client, "github")).json()["status"] == "off" and not services.requests
    assert TOKEN_A not in database_text(app) and TOKEN_B not in database_text(app)


async def test_settings_that_differ_from_the_approved_ones_are_never_used(setup, services):
    app, fake, client = setup()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    stamp, _detail = await today_services.inspect(app, "github")
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_B)
    result = await today_services.read(app, "github", stamp=stamp)
    assert result["status"] == "failed" and result["items"] == [] and not services.requests


async def test_travel_needs_its_own_consent_for_each_connection(setup):
    app, fake, client = await ready(setup, "gmail_read")
    mail(fake)
    assert not gmail(fake)
    await show(client, "travel")
    result = (await feed(client, "travel")).json()
    assert result["status"] == "ok" and [item["title"] for item in result["items"]] == ["Flight confirmation"]
    await connect(app, fake, client)  # the same account again is still a new connection
    row = (await listing(client))["travel"]
    assert row["configured"] is True and row["enabled"] is False
    assert "Google reconnected" in row["detail"] and app.google.today_cache == {}
    await show(client, "travel")
    await app.google.set_switch("gmail_read", False)
    before = len(gmail(fake))
    assert (await feed(client, "travel")).json()["status"] == "off" and len(gmail(fake)) == before


async def test_today_preserves_google_capacity_for_owner_chat_and_approvals(setup):
    app, fake, client = await ready(setup, "gmail_read", "calendar_read", "tasks_read")
    mail(fake)
    await show(client, "travel")
    service = app.google
    service._calls.clear()
    service._calls.extend([service.clock()] * google.DASHBOARD_LIMIT)
    assert (await feed(client, "travel")).json()["status"] == "failed"
    assert (await feed(client, "tasks")).json()["status"] == "failed"
    calendar = (await client.get("/api/home/calendar?limit=20", headers=HEADERS)).json()
    assert calendar["status"] == "failed"
    assert not gmail(fake) and not tasks_asked(fake)
    ids, _ = await today_mail.google_tools.mail_ids(service, "Flight", 3)
    assert ids == [MAIL_ID] and len(gmail(fake)) == 1
    service._calls.extend([service.clock()] * (google.CALLS_PER_MINUTE - len(service._calls)))
    with pytest.raises(google.GoogleError, match="Too many Google requests"):
        await today_mail.google_tools.mail_ids(service, "Flight", 3)


async def test_expiry_and_disconnect_discard_cached_titles_even_without_a_new_read(setup, monkeypatch):
    app, fake, client = await ready(setup, "gmail_read")
    mail(fake)
    await show(client, "travel")
    loop = asyncio.get_running_loop()
    original = loop.call_later
    clear = []
    def capture(delay, callback, *args, **kwargs):
        if callback == app.google.forget_today:
            assert delay == 60
            clear.append(lambda: callback(*args))
        return original(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", capture)
    assert (await feed(client, "travel")).json()["items"]
    assert "travel" in app.google.today_cache
    clear.pop()()
    assert not app.google.today_cache
    assert (await feed(client, "travel")).json()["items"]
    await app.google.disconnect()
    assert not app.google.today_cache


async def test_hiding_a_google_source_sticks_and_leaves_google_as_it_was(setup):
    app, fake, client = await ready(setup, "tasks_read")
    fake.task_lists = {"a": ("A", [task("t", "Water plants")])}
    assert (await feed(client, "tasks")).json()["status"] == "ok"
    hidden = await post(client, "tasks", False)
    assert hidden.status_code == 200 and await app.google.available("tasks_read")
    assert app.google.today_cache == {}
    before = len(fake.requests)
    assert (await feed(client, "tasks")).json()["status"] == "off" and len(fake.requests) == before
    await app.google.set_switch("tasks_read", False)
    await app.google.set_switch("tasks_read", True)
    await connect(app, fake, client)
    assert (await listing(client))["tasks"]["enabled"] is False
    await app.store.kv_set("today:source:tasks", "not json")
    assert (await listing(client))["tasks"]["enabled"] is False


# ---- permission lost while reading -------------------------------------------------------------------------------


async def hide(app, fake, client, source):
    assert (await post(client, source, False)).status_code == 200


async def hide_and_show(app, fake, client, source):
    await hide(app, fake, client, source)
    await show(client, source)


async def switch_off_and_on(app, fake, client, source):
    name = {"travel": "gmail_read", "tasks": "tasks_read"}[source]
    await app.google.set_switch(name, False)
    await app.google.set_switch(name, True)


async def another_account(app, fake, client, source):
    fake.sub = "account-b"
    await connect(app, fake, client)


async def disconnect(app, fake, client, source):
    await app.google.disconnect()


@pytest.mark.parametrize("change", [hide, hide_and_show, switch_off_and_on, another_account, disconnect])
@pytest.mark.parametrize("source", ["travel", "tasks"])
async def test_a_google_read_that_loses_its_permission_stops_and_is_thrown_away(setup, source, change):
    app, fake, client = await ready(setup, "gmail_read", "tasks_read")
    mail(fake)
    fake.task_lists = {"a": ("A", [task("t", CANARY)])}
    if source == "travel":
        await show(client, "travel")
    ending = "/users/me/messages" if source == "travel" else "/users/@me/lists"
    fake.requests.clear()
    async with held(fake, client, source, ending) as outcome:
        await change(app, fake, client, source)
    assert outcome[0].status_code == 409 and CANARY not in outcome[0].text
    asked = gmail(fake) if source == "travel" else tasks_asked(fake)
    assert len(asked) == 1  # nothing after the request that was already out
    assert app.google.today_cache == {}


async def test_changing_the_chosen_calendars_discards_the_read(setup):
    app, fake, client = await ready(setup, "calendar_list", "calendar_read")
    listed = await client.get("/api/integrations/google/shared-calendars", headers=HEADERS)
    keys = [row["id"] for row in listed.json()["calendars"]]
    await client.post("/api/integrations/google/shared-calendars", headers=HEADERS, json={"ids": keys})
    assert (await listing(client))["calendars"]["enabled"] is True
    fake.requests.clear()
    async with held(fake, client, "calendars", "/users/me/calendarList") as outcome:
        await client.post("/api/integrations/google/shared-calendars", headers=HEADERS, json={"ids": keys[:1]})
    assert outcome[0].status_code == 409
    assert not [request for request in fake.requests if request.url.path.endswith("/events")]


@pytest.mark.parametrize("change", ["hide", "token"])
async def test_a_service_read_stops_at_the_request_after_permission_is_lost(setup, services, change):
    app, fake, client = setup()
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A)
    await show(client, "github")

    async def change_midway(request):
        services.handler = github_ok
        if change == "hide":
            await hide_and_show(app, fake, client, "github")
        else:
            set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_B)
        return github_ok(request)

    services.handler = change_midway
    response = await feed(client, "github")
    assert response.status_code == 409 and "kettle" not in response.text
    assert len(services.requests) == 1  # GitHub takes three searches: the other two were never sent
    assert services.requests[0].headers["authorization"] == f"Bearer {TOKEN_A}"


# ---- one source at a time ----------------------------------------------------------------------------------------


async def test_each_feed_reads_its_own_source_and_fails_alone(setup, services, monkeypatch, caplog):
    app, fake, client = await ready(setup, "gmail_read", "tasks_read")
    set_env(app, DOM_TODAY_GITHUB_TOKEN=TOKEN_A, DOM_TODAY_HA_URL="https://ha.example.com",
            DOM_TODAY_HA_TOKEN="fictional-ha-token", DOM_TODAY_HA_ENTITIES="sensor.kitchen,sensor.gone")
    for source in ("travel", "github", "home_assistant"):
        await show(client, source)
    fake.task_lists = {"a": ("A", [task("t", "Water plants")])}

    def handler(request):
        if request.url.host == "api.github.com":
            return httpx.Response(500, text=CANARY)
        if request.url.path.endswith("sensor.kitchen"):
            return httpx.Response(200, json={"entity_id": "sensor.kitchen", "state": "21", "attributes": {}})
        return httpx.Response(404)

    services.handler = handler

    async def broken(app, before_read):
        raise RuntimeError(CANARY)

    monkeypatch.setattr(today_mail, "read", broken)
    with caplog.at_level(logging.INFO):
        travel, github, ha, tasks = [await feed(client, key) for key in ("travel", "github", "home_assistant", "tasks")]
    assert [r.json()["status"] for r in (travel, github, ha, tasks)] == ["failed", "failed", "partial", "ok"]
    assert len(ha.json()["items"]) == 1 and len(tasks.json()["items"]) == 1 and travel.json()["items"] == []
    assert {request.url.host for request in services.requests} == {"api.github.com", "ha.example.com"}
    assert not gmail(fake)
    assert CANARY not in travel.text + github.text + caplog.text
