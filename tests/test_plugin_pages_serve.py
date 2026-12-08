"""Plugin pages, stage C PR 9: the apps origin, for the owner (dom.web.plugin_pages)."""

import json
import re

import httpx
import pytest

from dom.config import PagesConfig
from dom.plugins import pages
from dom.web import plugin_pages
from dom.web.plugin_pages import Pages, create_pages_app

ORIGIN = "https://apps.example.com"
MANIFEST = """name = "tally"
description = "Keep a tally"
version = "1"
[[tools]]
name = "count"
description = "Count"
parameters = {type = "object"}
scopes = ["owner_dm", "group"]
[[tools]]
name = "secret"
description = "Group only"
parameters = {type = "object"}
scopes = ["group"]
[page]
entry = "page/index.html"
title = "Tally"
scopes = ["owner_dm", "group"]
"""
FILES = {
    "main.py": "print('hi')\n",
    "page/index.html": '<!doctype html><html lang="en"><head><title>Tally</title></head><body><main><h1>Tally</h1>'
                       '</main><script src="app.js"></script></body></html>',
    "page/app.js": "window.addEventListener('dom:ready', () => dom.call('count', {}));\n",
}


def with_pages(app, **settings):
    pages_config = PagesConfig(**{"enabled": True, "origin": ORIGIN, **settings})
    app.config = app.config.model_copy(update={"plugins": app.config.plugins.model_copy(update={"pages": pages_config})})
    return app


async def approved(app, monkeypatch, manifest=MANIFEST, files=FILES):
    ran = []

    def run(folder, tool, args, manifest, *, approved_hash, chat=None):
        ran.append((tool, args, approved_hash))
        return f"counted {len(ran)}"

    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_, **__: {"output": "ok", "self_test": True})
    monkeypatch.setattr(app.plugin_runner, "run", run)
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: True)
    await app.proposals.create("plugin", "", {"name": "tally", "description": "Keep a tally",
                                              "manifest_toml": manifest, "files": files}, "test", notify=False)
    row = next(row for row in await app.store.list_plugins() if row["name"] == "tally")
    await app.plugins.mark_reviewed("tally", row["hash"])
    assert await app.plugins.decide("tally", row["hash"], "approve") == "Approved"
    return row, ran


def client(state):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_pages_app(state)), base_url=ORIGIN)


async def opened(state, http):
    link = await state.owner_link("tally")
    assert link.startswith(f"{ORIGIN}/o/")
    shell = await http.get(link.removeprefix(ORIGIN))
    assert shell.status_code == 200
    config = json.loads(re.search(r'id="dom-config">(.*?)</script>', shell.text).group(1))
    frame = re.search(r'src="(/f/[^"]+)"', shell.text).group(1)
    return shell, config, frame


def call(http, config, body, **headers):
    return http.post("/api/call", content=json.dumps(body), headers={
        "Content-Type": "application/json", "Origin": ORIGIN, **config["headers"], **headers})


async def test_the_owner_opens_a_page_once_and_its_calls_take_the_tool_path(make_app, monkeypatch):
    app = with_pages(make_app())
    row, ran = await approved(app, monkeypatch)
    state = Pages(app)
    async with client(state) as http:
        link = await state.owner_link("tally")
        assert (await http.get(link.removeprefix(ORIGIN))).status_code == 200
        shell, config, frame = await opened(state, http)
        assert shell.headers["content-security-policy"] == pages.shell_csp(f"{ORIGIN}/f/")
        assert "set-cookie" not in shell.headers and shell.headers["referrer-policy"] == "no-referrer"
        assert config["viewer"] == {"scope": "owner_dm", "owner": True, "id": await state.viewer_id(
            "tally", app.owner_id, app.owner_id)}
        assert re.fullmatch(r"[0-9a-f]{32}", config["viewer"]["id"])
        assert (await http.get(link.removeprefix(ORIGIN))).status_code == 404  # the ticket was single-use

        document = await http.get(frame)
        assert document.status_code == 200 and "window.parent" in document.text
        policy = document.headers["content-security-policy"]
        assert policy.startswith(pages.FRAME_CSP) and f"frame-ancestors {ORIGIN}" in policy
        assert policy.endswith("sandbox allow-scripts")
        assert (await http.get(frame)).status_code == 404  # and so was the frame

        answer = await call(http, config, {"tool": "count", "args": {"n": 1}})
        assert answer.json() == {"ok": True, "result": "counted 1"}
        assert ran == [("count", {"n": 1}, row["hash"])]
        # Only its own tools offered in the owner's DM: not a group-only one, not another plugin's.
        assert (await call(http, config, {"tool": "secret"})).json()["ok"] is False
        assert (await call(http, config, {"tool": "plugin_tally_count"})).json()["ok"] is False
        too_big = await call(http, config, {"tool": "count", "args": {"x": "y" * 5000}})
        assert too_big.status_code == 413 or too_big.json()["ok"] is False
        assert len(ran) == 1


async def test_calls_need_the_session_the_shells_origin_and_json(make_app, monkeypatch):
    app = with_pages(make_app())
    _, ran = await approved(app, monkeypatch)
    state = Pages(app)
    async with client(state) as http:
        _, config, _ = await opened(state, http)
        body = {"tool": "count"}
        assert (await call(http, {"headers": {}}, body)).status_code == 404  # no session
        assert (await call(http, {"headers": {"X-Dom-Session": "guess"}}, body)).status_code == 404
        assert (await call(http, config, body, Origin="https://evil.example")).status_code == 403
        assert (await call(http, config, body, Origin="null")).status_code == 403  # the frame itself can't call
        assert (await call(http, config, body, **{"Content-Type": "text/plain"})).status_code == 415
        assert ran == []


async def test_a_session_is_held_to_thirty_calls_a_minute(make_app, monkeypatch):
    app = with_pages(make_app())
    await approved(app, monkeypatch)
    now = [1000.0]
    state = Pages(app, clock=lambda: now[0])
    async with client(state) as http:
        _, config, _ = await opened(state, http)
        for _ in range(plugin_pages.CALLS_PER_MINUTE):
            assert (await call(http, config, {"tool": "count"})).status_code == 200
        assert (await call(http, config, {"tool": "count"})).status_code == 429
        now[0] += 61
        assert (await call(http, config, {"tool": "count"})).status_code == 200
        now[0] += plugin_pages.SESSION_SECONDS
        assert (await call(http, config, {"tool": "count"})).status_code == 404  # the session ended


async def test_a_ticket_expires_and_a_changed_or_disabled_plugin_closes_its_sessions(make_app, monkeypatch):
    app = with_pages(make_app())
    row, _ = await approved(app, monkeypatch)
    now = [1000.0]
    state = Pages(app, clock=lambda: now[0])
    async with client(state) as http:
        link = await state.owner_link("tally")
        now[0] += plugin_pages.TICKET_SECONDS + 1
        assert (await http.get(link.removeprefix(ORIGIN))).status_code == 404
        _, config, frame = await opened(state, http)
        assert await app.plugins.decide("tally", row["hash"], "disable") == "Disabled"
        assert (await http.get(frame)).status_code == 404
        assert (await call(http, config, {"tool": "count"})).status_code == 404


async def test_links_need_pages_on_an_approved_page_offered_in_the_dm(make_app, monkeypatch):
    app = make_app()
    await approved(app, monkeypatch, MANIFEST.replace('scopes = ["owner_dm", "group"]\n', 'scopes = ["group"]\n', 1)
                   .replace('title = "Tally"\nscopes = ["owner_dm", "group"]', 'title = "Tally"\nscopes = ["group"]'))
    with pytest.raises(ValueError, match="off"):
        await Pages(app).owner_link("tally")
    with_pages(app)
    with pytest.raises(ValueError, match="DM"):
        await Pages(app).owner_link("tally")
    with pytest.raises(ValueError, match="approved"):
        await Pages(app).owner_link("other")


async def test_the_apps_origin_serves_nothing_else(make_app, monkeypatch):
    app = with_pages(make_app())
    await approved(app, monkeypatch)
    async with client(Pages(app)) as http:
        for path in ("/", "/api/system/plugins", "/app/", "/static/app/index.html", "/docs", "/openapi.json", "/o/",
                     "/f/x"):
            answer = await http.get(path)
            assert answer.status_code == 404 and answer.content == b"", path
            assert answer.headers["x-content-type-options"] == "nosniff"
        assert (await http.get("/api/call")).status_code == 405


@pytest.mark.parametrize("settings, why", [
    ({"enabled": False}, "off"),
    ({"origin": ""}, "origin is not set"),
    ({"origin": "https://dash.example.com"}, "hostname of its own"),
])
def test_the_listener_starts_only_on_a_hostname_of_its_own(make_app, settings, why):
    app = with_pages(make_app(), **settings)
    app.config = app.config.model_copy(update={"web": app.config.web.model_copy(
        update={"public_url": "https://dash.example.com"})})
    assert why in plugin_pages.problem(app.config)


def test_an_unknown_dashboard_hostname_is_warned_about(make_app, caplog):
    app = with_pages(make_app())
    app.config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"public_url": ""})})
    with caplog.at_level("WARNING", logger="dom.web.plugin_pages"):
        assert plugin_pages.problem(app.config) is None
    assert "can't check that plugins.pages.origin" in caplog.text


@pytest.mark.parametrize("origin", ["http://apps.example.com", "https://apps.example.com/path", "apps.example.com"])
def test_the_origin_must_be_bare_https(origin):
    with pytest.raises(ValueError):
        PagesConfig(origin=origin)
    assert PagesConfig(origin="https://apps.example.com/").origin == ORIGIN


async def test_the_dashboard_gives_the_owner_a_link_and_lists_pages(make_app, monkeypatch, browser):
    from test_plugin_tools import JSON

    app = with_pages(make_app())
    await approved(app, monkeypatch)
    async with browser(app) as dashboard:
        off = await dashboard.post("/api/system/plugins/page-link", json={"name": "tally"}, headers=JSON)
        assert off.status_code == 409  # not served in this process
        app.pages = Pages(app)
        listed = (await dashboard.get("/api/system/plugins")).json()
        assert listed["pages_on"] is True and listed["plugins"][0]["page"] is True
        link = await dashboard.post("/api/system/plugins/page-link", json={"name": "tally"}, headers=JSON)
        assert link.status_code == 200 and link.json()["url"].startswith(f"{ORIGIN}/o/")


async def test_no_slash_redirects_and_errors_stay_bare(make_app, monkeypatch):
    app = with_pages(make_app())
    await approved(app, monkeypatch)
    state = Pages(app)
    async with client(state) as http:
        answer = await http.get("/o/x/", headers={"Host": "evil.example"})
        assert answer.status_code == 404 and "location" not in answer.headers

        async def broken():
            raise RuntimeError("store down")

        _, config, _ = await opened(state, http)
        monkeypatch.setattr(app.plugins, "approved", broken)
        failed = await call(http, config, {"tool": "count"})
        assert failed.status_code == 500 and failed.content == b"" and failed.headers["cache-control"] == "no-store"


async def test_a_busy_plugin_is_answered_for_the_shell_to_try_again(make_app, monkeypatch):
    from dom.plugins.runner import PluginBusy

    app = with_pages(make_app())
    await approved(app, monkeypatch)

    def busy(*args, **kwargs):
        raise PluginBusy("plugin busy, try again")

    monkeypatch.setattr(app.plugin_runner, "run", busy)
    state = Pages(app)
    async with client(state) as http:
        _, config, _ = await opened(state, http)
        answer = await call(http, config, {"tool": "count"})
        assert answer.status_code == 503 and answer.json()["busy"] is True
    assert "body.busy === true" in pages.SHELL_SCRIPT


def test_the_port_is_refused_whatever_the_binds(make_app):
    app = with_pages(make_app(), port=8080, bind="127.0.0.1")
    app.config = app.config.model_copy(update={"web": app.config.web.model_copy(
        update={"enabled": True, "port": 8080, "bind": "0.0.0.0"})})
    assert "port" in plugin_pages.problem(app.config)


def test_the_origin_is_pinned_at_start_and_written_as_browsers_send_it(make_app):
    assert PagesConfig(origin="HTTPS://Apps.Example.com:443/").origin == ORIGIN
    app = with_pages(make_app())
    state = Pages(app)
    with_pages(app, origin="https://elsewhere.example.com")
    assert state.origin == ORIGIN
