"""The owner's Studio diagnostics: the version from health calls Dom already makes, and why it last refused a request."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from dom.config import StudioConfig
from dom.studio.client import AWAY_START, HEALTH_TTL, RENDER_PAUSE, StudioClient
from test_web_auth import POST_HEADERS
from test_web_services import API, STUDIO_TOKEN, TEST, current, dashboard, find, save  # noqa: F401  (dashboard is a fixture)

ADDRESS = "http://studio.example.test:8080"
PRIVATE = "a fictional scene the owner asked for"
LEAKY = "Traceback /Users/example/studio at 192.0.2.7 token=fictional-secret"


class FakeStudio:
    """A studio on a mock transport: `answers` maps a path to an exception or (status, JSON body)."""

    def __init__(self, health=None):
        self.clock = 100.0
        self.calls = []
        self.answers = {"/v1/health": (200, {"version": "0.15.0"} if health is None else health)}
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.client = StudioClient(StudioConfig(enabled=True, base_url=ADDRESS), STUDIO_TOKEN, self.http, lambda: self.clock)

    def respond(self, request):
        self.calls.append(request.url.path)
        answer = self.answers.get(request.url.path, (200, None))
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        if body is None and status == 200:
            mime = {"/v1/voice": "audio/ogg", "/v1/image": "image/png", "/v1/video_note": "video/mp4"}[request.url.path]
            return httpx.Response(200, content=b"fake media", headers={"content-type": mime})
        return httpx.Response(status, json=body)


@pytest.mark.parametrize(("status", "body", "reason"), [
    (503, {"error": "low-memory"}, "low_memory"),
    (503, {"error": "worker-failed"}, "worker_failed"),
    (503, {"error": "busy"}, "busy"),
    (503, {"error": LEAKY}, "unavailable"),
    (503, {"error": "low-memory", "detail": LEAKY}, "unavailable"),
    (503, ["low-memory"], "unavailable"),
    (503, {"error": "x" * 4096}, "unavailable"),
    (504, {"error": "timeout"}, "timeout"),
    (401, {"error": "unauthorized"}, "token"),
    (403, {"error": LEAKY}, "not_allowed"),
    (413, {"error": "body-too-large"}, "invalid_request"),
    (422, {"error": LEAKY}, "invalid_request"),
    (302, {"error": LEAKY}, "other"),
    (500, {"error": LEAKY}, "other"),
])
async def test_a_refusal_is_kept_as_one_allowlisted_reason(status, body, reason):
    studio = FakeStudio()
    await studio.client.refresh()
    assert studio.client.last_refusal is None
    studio.answers["/v1/image"] = (status, body)
    before = datetime.now(timezone.utc)
    assert await studio.client.image(PRIVATE, None) is None
    refusal = studio.client.last_refusal
    assert (refusal.reason, refusal.request) == (reason, "photo")
    assert before <= refusal.at <= datetime.now(timezone.utc)
    assert not any(text in repr(refusal) for text in (PRIVATE, LEAKY, ADDRESS, STUDIO_TOKEN))


async def test_each_request_names_only_its_kind_and_the_latest_refusal_stays():
    studio = FakeStudio()
    client = studio.client
    await client.refresh()
    studio.answers |= dict.fromkeys(("/v1/voice", "/v1/video_note", "/v1/portrait/secret-outfit"), (422, {"error": "invalid-request"}))
    for call, request in (
        (lambda: client.voice(PRIVATE), "voice"), (lambda: client.video(PRIVATE, False, None), "video_note"),
        (lambda: client.video(PRIVATE, True, None), "special"), (lambda: client.portrait("secret-outfit"), "portrait"),
    ):
        assert await call() is None
        assert client.last_refusal.request == request
    kept = client.last_refusal
    assert await client.image(PRIVATE, None) == b"fake media"  # a later success doesn't rewrite what was refused, or when
    assert client.last_refusal is kept


@pytest.mark.parametrize("error", [httpx.ConnectError(LEAKY), httpx.ReadTimeout(LEAKY), httpx.ReadError(LEAKY)])
async def test_a_request_the_studio_never_answered_is_not_a_refusal(error):
    studio = FakeStudio()
    await studio.client.refresh()
    studio.answers["/v1/voice"] = error
    assert await studio.client.voice(PRIVATE) is None
    assert studio.client.last_refusal is None


async def test_a_refused_health_check_is_named_and_keeps_the_probe_schedule():
    studio = FakeStudio()
    studio.answers["/v1/health"] = (401, {"error": "unauthorized"})
    await studio.client.refresh()
    assert (studio.client.last_refusal.reason, studio.client.last_refusal.request) == ("token", "health")
    assert studio.client.version_state == "waiting" and studio.client.away_since is None
    studio.clock += HEALTH_TTL
    await studio.client.refresh()
    assert studio.client.version_state == "away"
    studio.clock += AWAY_START - 1
    await studio.client.refresh()
    assert studio.calls == ["/v1/health"] * 2


@pytest.mark.parametrize("reason", ["low-memory", "worker-failed"])
async def test_naming_the_reason_leaves_the_pauses_as_they_were(reason):
    studio = FakeStudio()
    await studio.client.refresh()
    studio.answers["/v1/image"] = (503, {"error": reason})
    assert await studio.client.image(PRIVATE, None) is None
    assert not studio.client.can("photo") and studio.client.can("voice")
    assert await studio.client.image(PRIVATE, None) is None  # paused: never sent, so nothing new was refused
    assert studio.calls == ["/v1/health", "/v1/image"]
    studio.clock += RENDER_PAUSE
    assert studio.client.can("photo")


@pytest.mark.parametrize("version", [
    None, 15, ["0.15.0"], {"v": "0.15.0"}, "", "0.15", "192.0.2.7", "0.15.0\n", " 0.15.0", "0.15.0-" + STUDIO_TOKEN, LEAKY,
    "1234567.0.0", "٠.١٥.٠", "9" * 5000,
])
async def test_only_a_plain_release_number_is_shown_as_the_version(version):
    studio = FakeStudio({"version": version})
    await studio.client.refresh()
    assert studio.client.version is None and studio.client.version_state == "unreported"


@pytest.mark.parametrize("revision", ["1", "2", "1\n", "01", "10"])
async def test_only_the_first_transcription_build_has_a_four_part_version(revision):
    version = f"0.8.6.{revision}"
    studio = FakeStudio({"version": version})
    await studio.client.refresh()
    expected = (version, "reported") if revision == "1" else (None, "unreported")
    assert (studio.client.version, studio.client.version_state) == expected


async def test_the_version_follows_the_health_dom_holds():
    studio = FakeStudio()
    client = studio.client
    assert (client.version, client.version_state) == (None, "waiting")
    await client.refresh()
    assert (client.version, client.version_state) == ("0.15.0", "reported")
    studio.clock += HEALTH_TTL + 5  # due, but the maintenance loop hasn't looked yet: still what the last check said
    assert (client.version, client.version_state) == ("0.15.0", "reported")
    studio.answers["/v1/voice"] = httpx.ConnectError("gone")
    assert await client.voice(PRIVATE) is None
    assert (client.version, client.version_state) == (None, "away")
    studio.answers["/v1/health"] = (200, {"version": "0.16.0"})
    studio.clock += AWAY_START
    await client.refresh()
    assert (client.version, client.version_state) == ("0.16.0", "reported")


# ---- Settings → Services ----------------------------------------------------------------------------------------

async def switch_on(client):
    return await save(client, "studio", {"enabled": True, "base_url": ADDRESS, "token": STUDIO_TOKEN})


async def test_the_owner_sees_the_version_and_refusal_without_another_studio_call(dashboard):  # noqa: F811
    app, _, browser = dashboard
    studio = FakeStudio()
    async with browser() as client:
        await switch_on(client)
        fresh = find(await current(client), "studio")
        assert fresh["diagnostics"] == {"version": None, "version_state": "waiting", "last_refusal": None}
        app.studio = studio.client
        await app.studio.refresh()
        studio.answers["/v1/image"] = (503, {"error": "low-memory"})
        await app.studio.image(PRIVATE, None)
        calls = list(studio.calls)
        response = await client.get(API)
        shown = find(response.json(), "studio")
        for _ in range(3):
            await client.get(API)
    refusal = shown["diagnostics"].pop("last_refusal")
    assert shown["diagnostics"] == {"version": "0.15.0", "version_state": "reported"}
    assert set(refusal) == {"reason", "request", "at"} and (refusal["reason"], refusal["request"]) == ("low_memory", "photo")
    assert datetime.now(timezone.utc) - datetime.fromisoformat(refusal["at"]) < timedelta(minutes=1)
    assert studio.calls == calls and app.seen == []
    assert shown["state"] == "ok" and shown["detail"] == "Connected and ready."
    assert PRIVATE not in response.text and STUDIO_TOKEN not in response.text
    assert all(item["diagnostics"] is None for item in response.json()["services"] if item["id"] != "studio")


async def test_diagnostics_are_unavailable_when_no_studio_client_serves_the_saved_settings(dashboard):  # noqa: F811
    app, path, browser = dashboard
    async with browser() as client:
        assert find(await current(client), "studio")["diagnostics"] is None  # off
        await save(client, "studio", {"enabled": True})
        assert find(await current(client), "studio")["diagnostics"] is None  # no address
        await switch_on(client)
        studio = FakeStudio()
        await studio.client.refresh()
        app.studio = studio.client
        # config.toml changed by hand: the running client's evidence is about another address.
        path.write_text(path.read_text().replace(ADDRESS, "http://other.example.test:8080"))
        moved = find(await current(client), "studio")
        app.studio = None
        waiting = find(await current(client), "studio")
    assert moved["diagnostics"] == waiting["diagnostics"] == {
        "version": None, "version_state": "not_running", "last_refusal": None}


async def test_only_the_owner_reads_the_diagnostics(dashboard):  # noqa: F811
    app, _, browser = dashboard
    studio = FakeStudio()
    await studio.client.refresh()
    app.studio = studio.client
    async with browser(authorized=False) as client:
        refused = await client.get(API)
    assert refused.status_code in (401, 403) and "0.15.0" not in refused.text and "diagnostics" not in refused.text


@pytest.mark.parametrize(("body", "version"), [
    ({"version": "0.15.0"}, "0.15.0"), ({"version": LEAKY}, None), ({}, None), (["0.15.0"], None),
])
async def test_the_studio_test_reports_the_version_from_its_one_health_call(dashboard, body, version):  # noqa: F811
    app, _, browser = dashboard
    seen = []

    def respond(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=body)

    app.studio_http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    async with browser() as client:
        await switch_on(client)
        result = (await client.post(TEST, headers=POST_HEADERS, json={
            "revision": (await current(client))["revision"], "id": "studio"})).json()
    assert result["ok"] is True and result["detail"] == "The studio answered." and result["version"] == version
    assert seen == ["/v1/health"] and LEAKY not in json.dumps(result)
