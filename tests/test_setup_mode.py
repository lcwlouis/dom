"""Setup mode and the one-time dashboard link (onboarding PR 2)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import ssl
import stat
import time
from pathlib import Path

import httpx
import pytest

from dom import cli
from dom.config import _read_dotenv, load_config, set_dotenv_many
from dom.onboarding.engine import SetupError, edit_config
from dom.onboarding.steps.credentials import prepare_home
from dom.web import setup_mode
from dom.web.app import create_app, dashboard_hosts, loopback_hosts
from dom.web.auth import Auth
from dom.web.login import (
    COOKIE, LOGIN_FILE, MAX_MISSES, MemorySessions, SESSION_TTL, StoreSessions, mint_code, redeem_code,
)
from dom.web.setup_mode import Controller, create_setup_app

from test_onboarding import BOT_TOKEN, OR_KEY, OTHER_BOT_TOKEN, clear_secret_env, free_port, mock_httpx, standard_handler
from tghelpers import OWNER

PORT = 8484


def nth(network: str, index: int) -> str:
    """An address inside a private range, built rather than written out."""
    return str(ipaddress.ip_network(network)[index])


HOME_LAN, TAILNET_ADDRESS = nth("192.168.0.0/16", 276), nth("100.64.0.0/10", 257)
ORIGIN = f"http://127.0.0.1:{PORT}"
JSON_HEADERS = {"Origin": ORIGIN, "Content-Type": "application/json"}
FETCH = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    clear_secret_env(monkeypatch)
    target = tmp_path / "home"
    prepare_home(target)  # creates the folder and its claim code, as `dom setup` does
    return target


def make_setup(home: Path, *, running: bool = False):
    sessions, controller = MemorySessions(), Controller()
    app = create_setup_app(
        home, hosts=loopback_hosts(PORT), port=PORT, running_pid=lambda _home: 4242 if running else None,
        sessions=sessions, controller=controller,
    )
    return app, sessions, controller


def client_for(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)


async def sign_in(client: httpx.AsyncClient, home: Path) -> httpx.Response:
    return await client.post("/api/login", json={"code": mint_code(home)}, headers={"Origin": ORIGIN})


def configure(home: Path) -> None:
    """Everything a required step asks for, written the way the steps would."""
    set_dotenv_many(home, {"TELEGRAM_BOT_TOKEN": BOT_TOKEN, "OPENROUTER_API_KEY": OR_KEY}, private=True)


# --- the one-time code -------------------------------------------------------------------------------------------


def test_a_code_works_once_expires_and_locks_after_misses(home):
    code = mint_code(home)
    file = home / LOGIN_FILE
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert code not in file.read_text() and "hash" in json.loads(file.read_text())
    assert redeem_code(home, code) is True
    assert not file.exists() and redeem_code(home, code) is False

    code = mint_code(home, now=1000)
    assert redeem_code(home, code, now=1000 + 601) is False and not file.exists()  # expired, and the file is gone

    code = mint_code(home)
    for _ in range(MAX_MISSES):
        assert redeem_code(home, "wrong") is False
    assert redeem_code(home, code) is False  # locked, even for the right code
    new = mint_code(home)  # only a new link unlocks
    assert new != code and redeem_code(home, new) is True


def test_a_replaced_code_stays_dead_when_another_process_mints_during_a_failed_redemption(home, monkeypatch):
    """`dom dashboard-link` mints in its own process. A wrong code that read the old state must not write it back over
    the new link, which would make the replaced link work again."""
    import subprocess
    import sys

    from dom.web import login

    old = mint_code(home)
    file, minted = home / LOGIN_FILE, {}
    real_digest = login.digest

    def digest_while_another_process_mints(value):
        if "proc" not in minted:  # the wrong code is being checked: the old state has been read, nothing written yet
            before = file.read_text()
            minted["proc"] = subprocess.Popen(
                [sys.executable, "-c", "import sys; from pathlib import Path; from dom.web.login import mint_code; print(mint_code(Path(sys.argv[1])))", str(home)],
                stdout=subprocess.PIPE, text=True,
            )
            for _ in range(60):  # the other process gets up to 3 s: it finishes at once unless it is held up
                time.sleep(0.05)
                if file.read_text() != before:
                    break
        return real_digest(value)

    monkeypatch.setattr(login, "digest", digest_while_another_process_mints)
    assert redeem_code(home, "wrong") is False
    monkeypatch.setattr(login, "digest", real_digest)
    new = minted["proc"].communicate(timeout=30)[0].strip()
    assert new and new != old
    assert redeem_code(home, old) is False  # the replaced link stays dead
    assert redeem_code(home, new) is True  # and the new one was not overwritten


def test_a_code_must_be_a_short_string_and_a_new_link_replaces_the_old(home):
    first = mint_code(home)
    for bad in (None, 123, ["x"], {"a": 1}, "x" * 5000):
        assert redeem_code(home, bad) is False
    second = mint_code(home)
    assert redeem_code(home, first) is False  # replaced
    assert redeem_code(home, second) is True


# --- setup mode's server -----------------------------------------------------------------------------------------


async def test_every_path_is_closed_without_a_session(home):
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        assert (await client.get("/api/onboarding/steps", headers=FETCH)).status_code == 401
        assert (await client.post("/api/onboarding/apply", json={}, headers=JSON_HEADERS)).status_code == 401
        assert (await client.get("/app/onboarding")).status_code == 401
        assert (await client.get("/static/app/index.html")).status_code == 401
        for path in ("/", "/app", "/api/home", "/api/memory", "/app/secret", "/api/chats", "/desktop", "/api/onboarding/nope"):
            assert (await client.get(path)).status_code == 404, path  # nothing else is mounted
        page = await client.get("/app/login")
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        assert (await client.get("/app/login.js")).status_code == 200
        assert "Content-Security-Policy" in page.headers and page.headers["Cache-Control"] == "no-store"


async def test_a_wrong_host_is_refused_before_anything_else(home):
    app, _, _ = make_setup(home)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://evil.example:8484") as client:
        assert (await client.get("/app/login")).status_code == 400
        assert (await client.post("/api/login", json={"code": mint_code(home)}, headers={"Origin": "http://evil.example:8484"})).status_code == 400


async def test_login_sets_a_strict_cookie_and_the_code_works_once(home):
    app, _, _ = make_setup(home)
    code = mint_code(home)
    async with client_for(app) as client:
        response = await client.post("/api/login", json={"code": code}, headers={"Origin": ORIGIN})
        assert response.status_code == 200 and response.json() == {"next": "/app/onboarding"}
        cookie = response.headers["set-cookie"]
        assert COOKIE in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie and "Secure" not in cookie
        assert (await client.get("/api/onboarding/steps", headers=FETCH)).status_code == 200
        again = await client.post("/api/login", json={"code": code}, headers={"Origin": ORIGIN})
        assert again.status_code == 200 and again.json() == {"next": "/app/onboarding"}  # opened twice while signed in
        assert "set-cookie" not in again.headers
        assert (await client.post("/api/logout", json={}, headers=JSON_HEADERS)).status_code == 204
        assert (await client.post("/api/login", json={"code": code}, headers={"Origin": ORIGIN})).status_code == 403  # spent
        assert (await client.get("/api/onboarding/steps", headers=FETCH)).status_code == 401


async def test_a_signed_in_browser_does_not_spend_a_fresh_code(home):
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        fresh = mint_code(home)
        assert (await client.post("/api/login", json={"code": fresh}, headers={"Origin": ORIGIN})).status_code == 200
        assert redeem_code(home, fresh) is True


async def test_a_huge_login_body_is_refused_unread_and_a_cookie_belongs_to_its_port(home):
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        code = mint_code(home)
        flood = await client.post("/api/login", content=b'{"code":"' + b"x" * 5000 + b'"}', headers=JSON_HEADERS)
        assert flood.status_code == 403
        async def chunks():
            for _ in range(40):
                yield b"x" * 1000
        streamed = await client.post("/api/login", content=chunks(), headers=JSON_HEADERS)
        assert streamed.status_code == 403
        assert redeem_code(home, code) is True  # neither attempt spent the code or counted as a miss
        signed = await sign_in(client, home)
        assert f"dom_session_{PORT}=" in signed.headers["set-cookie"]


async def test_the_code_is_taken_only_from_a_json_post_from_this_page(home):
    app, _, _ = make_setup(home)
    code = mint_code(home)
    async with client_for(app) as client:
        assert (await client.get(f"/app/login?c={code}")).cookies.get(COOKIE) is None
        assert (await client.post(f"/api/login?code={code}", json={}, headers={"Origin": ORIGIN})).status_code == 403
        assert (await client.post("/api/login", content=json.dumps({"code": code}), headers={"Origin": ORIGIN, "Content-Type": "text/plain"})).status_code == 403
        assert (await client.post("/api/login", json={"code": code}, headers={"Origin": "https://evil.example"})).status_code == 403
        assert (await client.post("/api/login", json={"code": code})).status_code == 403  # no Origin
        assert (await client.post("/api/login", content=b'{"code": "' + b"x" * 5000 + b'"}', headers=JSON_HEADERS)).status_code == 403
        assert (await client.post("/api/login", json={"code": code}, headers=JSON_HEADERS)).status_code == 200  # the code survived all that


async def test_writes_need_a_same_origin_json_post_and_reads_a_same_origin_fetch(home):
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        step = {"step": "telegram.token", "values": {}}
        assert (await client.post("/api/onboarding/test", json=step, headers={"Origin": "https://evil.example", "Content-Type": "application/json"})).status_code == 403
        assert (await client.post("/api/onboarding/test", content=b"x", headers={"Origin": ORIGIN, "Content-Type": "text/plain"})).status_code == 403
        assert (await client.get("/api/onboarding/steps", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await client.get("/api/onboarding/steps")).status_code == 403  # a browser that omits it is not trusted here


async def test_steps_carry_no_secret_and_host_only_steps_give_the_command(home):
    configure(home)
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        steps = (await client.get("/api/onboarding/steps", headers=FETCH)).json()
        text = json.dumps(steps)
        assert BOT_TOKEN not in text and OR_KEY not in text
        ids = [step["id"] for step in steps["steps"]]
        assert ids[0] == "telegram.token" and "web" in ids
        telegram = next(step for step in steps["steps"] if step["id"] == "telegram.token")
        assert telegram["available"] and telegram["configured"] and telegram["secrets_set"] == ["TELEGRAM_BOT_TOKEN"]
        assert all(field["default"] in (None, "") for step in steps["steps"] for field in step["fields"] if field["kind"] == "secret")
        google = (await client.get("/api/onboarding/steps?module=google", headers=FETCH)).json()["steps"]
        assert google and not google[0]["available"] and google[0]["fields"] == []
        assert google[0]["command"] == "dom setup <home> google"
        assert (await client.get("/api/onboarding/steps?module=nope", headers=FETCH)).status_code == 400


async def test_saving_a_token_over_the_api_never_echoes_it(home, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    mock_httpx(monkeypatch, standard_handler())
    app, _, controller = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        response = await client.post(
            "/api/onboarding/apply", json={"step": "telegram.token", "values": {"token": BOT_TOKEN}}, headers=JSON_HEADERS,
        )
        body = response.json()
        assert response.status_code == 200 and body["ok"] is True and body["changed"] is True, body
        assert body["test"]["bot"] == "demo_dom_bot" and controller.bot == "demo_dom_bot"
        assert any("Group privacy" in notice["text"] for notice in body["test"]["notices"])
        steps = (await client.get("/api/onboarding/steps", headers=FETCH)).text
        state = (await client.get("/api/onboarding/state", headers=FETCH)).text
    assert _read_dotenv(home / ".env")["TELEGRAM_BOT_TOKEN"] == BOT_TOKEN
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600
    for text in (response.text, steps, state, "\n".join(record.getMessage() for record in caplog.records)):
        assert BOT_TOKEN not in text and BOT_TOKEN.split(":")[1] not in text


async def test_a_save_queued_behind_start_is_refused_once_start_has_committed(home, monkeypatch):
    mock_httpx(monkeypatch, standard_handler())
    app, _, controller = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        await controller.busy.acquire()  # Start is checking the required steps
        queued = {
            route: asyncio.create_task(client.post(
                f"/api/onboarding/{route}", json={"step": "telegram.token", "values": {"token": BOT_TOKEN}}, headers=JSON_HEADERS,
            ))
            for route in ("apply", "test")
        }
        await asyncio.sleep(0.3)  # both passed the handover check and wait for the lock
        controller.handover = setup_mode.Handover("off", None)  # Start committed
        controller.busy.release()
        results = {route: await task for route, task in queued.items()}
    assert {route: response.status_code for route, response in results.items()} == {"apply": 409, "test": 409}
    assert "TELEGRAM_BOT_TOKEN" not in _read_dotenv(home / ".env")


async def test_a_failed_probe_or_a_wrong_shape_saves_nothing(home, monkeypatch):
    calls = []
    mock_httpx(monkeypatch, standard_handler(fail_host="api.telegram.org", calls=calls))
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        shaped = await client.post(
            "/api/onboarding/apply", json={"step": "telegram.token", "values": {"token": OR_KEY}}, headers=JSON_HEADERS,
        )
        assert shaped.json()["ok"] is False and calls == []  # refused by shape, before any request
        failed = await client.post(
            "/api/onboarding/apply", json={"step": "telegram.token", "values": {"token": BOT_TOKEN}}, headers=JSON_HEADERS,
        )
        assert failed.json()["ok"] is False and BOT_TOKEN not in failed.text
        assert (await client.post("/api/onboarding/apply", json={"step": "nope", "values": {}}, headers=JSON_HEADERS)).status_code == 400
        assert (await client.post("/api/onboarding/apply", json={"step": "telegram.token", "values": {"token": 5}}, headers=JSON_HEADERS)).status_code == 400
    assert "TELEGRAM_BOT_TOKEN" not in _read_dotenv(home / ".env")


async def test_a_different_bot_needs_the_owner_to_confirm(home, monkeypatch):
    mock_httpx(monkeypatch, standard_handler())
    set_dotenv_many(home, {"TELEGRAM_BOT_TOKEN": OTHER_BOT_TOKEN}, private=True)
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        body = {"step": "telegram.token", "values": {"token": BOT_TOKEN}}
        first = (await client.post("/api/onboarding/apply", json=body, headers=JSON_HEADERS)).json()
        assert first["ok"] is False and first["needs_confirmation"] is True
        assert _read_dotenv(home / ".env")["TELEGRAM_BOT_TOKEN"] != BOT_TOKEN
        second = (await client.post("/api/onboarding/apply", json=body | {"confirmed": True}, headers=JSON_HEADERS)).json()
        assert second["ok"] is True
    assert _read_dotenv(home / ".env")["TELEGRAM_BOT_TOKEN"] == BOT_TOKEN


async def test_the_dashboard_step_can_use_the_setup_servers_own_port(home):
    app, _, _ = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        step = next(
            step for step in (await client.get("/api/onboarding/steps?module=dashboard", headers=FETCH)).json()["steps"]
        )
        port = next(field for field in (await client.post(
            "/api/onboarding/fields", json={"step": "web", "values": {"mode": "local"}}, headers=JSON_HEADERS,
        )).json()["fields"] if field["name"] == "port")
        assert port["default"] == str(PORT) and step["id"] == "web"
        saved = (await client.post(
            "/api/onboarding/apply", json={"step": "web", "values": {"mode": "local", "port": str(PORT)}}, headers=JSON_HEADERS,
        )).json()
    assert saved["ok"] is True, saved
    web = load_config(home).web
    assert (web.enabled, web.bind, web.port) == (True, "127.0.0.1", PORT)
    assert len(_read_dotenv(home / ".env")["DOM_DASHBOARD_TOKEN"]) >= 32


async def test_start_waits_for_the_required_steps_then_hands_over(home):
    app, sessions, controller = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        refused = await client.post("/api/onboarding/start", json={}, headers=JSON_HEADERS)
        assert refused.status_code == 409 and refused.json()["problems"] and not controller.done.is_set()
        configure(home)
        edit_config(home, lambda document: document.__setitem__("timezone", "Asia/Singapore"))
        edit_config(home, lambda document: document["web"].update(enabled=True, dev_token_env="DOM_DASHBOARD_TOKEN"))
        set_dotenv_many(home, {"DOM_DASHBOARD_TOKEN": "t" * 40}, private=True)
        started = await client.post("/api/onboarding/start", json={}, headers=JSON_HEADERS)
        body = started.json()
        assert started.status_code == 202 and body["handover"] == "local", body
        assert re.fullmatch(r"/claim [A-Za-z0-9_-]{8,}", body["claim_line"]) and body["claimed"] is False
        assert controller.done.is_set() and controller.handover.carried_session is not None
        assert (await client.get("/api/onboarding/state", headers=FETCH)).json()["phase"] == "start"


async def test_nothing_can_be_changed_once_start_is_accepted(home, monkeypatch):
    app, sessions, controller = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        configure(home)
        edit_config(home, lambda document: document.__setitem__("timezone", "Asia/Singapore"))
        edit_config(home, lambda document: document["web"].update(enabled=False))
        assert (await client.post("/api/onboarding/start", json={}, headers=JSON_HEADERS)).status_code == 202
        for path in ("test", "apply", "fields"):
            refused = await client.post(f"/api/onboarding/{path}", json={"step": "credentials.telegram", "values": {}}, headers=JSON_HEADERS)
            assert refused.status_code == 409, path


async def test_only_a_signed_in_request_keeps_setup_open(home):
    app, _, controller = make_setup(home)
    async with client_for(app) as client:
        controller.touched = 0.0
        await client.get("/app/login")
        await client.get("/api/onboarding/state")
        await client.get("/nothing")
        assert controller.touched == 0.0
        await sign_in(client, home)
        await client.get("/api/onboarding/steps", headers=FETCH)
        assert controller.touched > 0.0


async def test_off_and_access_hand_over_without_carrying_the_login(home):
    configure(home)
    edit_config(home, lambda document: document.__setitem__("timezone", "Asia/Singapore"))
    app, _, controller = make_setup(home)
    async with client_for(app) as client:
        await sign_in(client, home)
        started = await client.post("/api/onboarding/start", json={}, headers=JSON_HEADERS)
    assert started.json()["handover"] == "off" and controller.handover.carried_session is None


# --- a real server, from the printed link to the real dashboard ---------------------------------------------------


@pytest.fixture
def real_port(monkeypatch):
    port = free_port()
    monkeypatch.setattr(setup_mode, "setup_port", lambda _home: port)
    return port


async def listening(port: int) -> None:
    """Wait until something accepts connections on the port: a server task takes a moment to start on a slow machine."""
    for _ in range(200):
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.05)
        else:
            writer.close()
            return
    pytest.fail("nothing started listening")


async def drive(home: Path, port: int, then):
    """Run setup mode on a real socket until `then(client, link)` has finished the flow."""
    said: list[str] = []
    opened: list[str] = []
    transport = httpx.AsyncHTTPTransport()  # a real network client, not the test mock
    task = asyncio.create_task(setup_mode.run(
        home, running_pid=lambda _home: None, tty=True, say=said.append, open_browser=opened.append,
    ))
    try:
        for _ in range(100):
            if any("#c=" in line for line in said):
                break
            await asyncio.sleep(0.05)
        link = next(re.search(r"http\S+#c=\S+", line).group(0) for line in said if "#c=" in line)
        async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{port}") as client:
            await then(client, link)
        return await asyncio.wait_for(task, 10), said, opened
    finally:
        if not task.done():
            task.cancel()


async def test_the_printed_link_signs_in_then_start_closes_the_listener(home, real_port, monkeypatch):
    configure(home)
    edit_config(home, lambda document: document.__setitem__("timezone", "Asia/Singapore"))
    origin = f"http://127.0.0.1:{real_port}"

    async def then(client, link):
        code = link.split("#c=")[1]
        assert (await client.get("/app/login")).status_code == 200
        assert (await client.get("/api/onboarding/steps", headers=FETCH)).status_code == 401
        signed = await client.post("/api/login", json={"code": code}, headers={"Origin": origin})
        assert signed.status_code == 200
        started = await client.post("/api/onboarding/start", json={}, headers={"Origin": origin})
        assert started.status_code == 202

    handover, said, opened = await drive(home, real_port, then)
    assert handover is not None and handover.state == "off"
    assert opened and opened[0].startswith(f"http://127.0.0.1:{real_port}/app/login#c=")
    assert not (home / LOGIN_FILE).exists()  # spent
    with socket.create_server(("127.0.0.1", real_port)):  # the listener is gone: the dashboard can take the port
        pass


async def test_the_login_survives_handover_to_the_real_dashboard_on_the_same_port(home, real_port, make_app, monkeypatch):
    from dom.web.app import serving

    configure(home)
    edit_config(home, lambda document: document.__setitem__("timezone", "Asia/Singapore"))
    edit_config(home, lambda document: document["web"].update(enabled=True, port=real_port, dev_token_env="DOM_DASHBOARD_TOKEN"))
    set_dotenv_many(home, {"DOM_DASHBOARD_TOKEN": "t" * 40}, private=True)
    origin = f"http://127.0.0.1:{real_port}"
    jar = httpx.Cookies()

    async def then(client, link):
        await client.post("/api/login", json={"code": link.split("#c=")[1]}, headers={"Origin": origin})
        assert (await client.post("/api/onboarding/start", json={}, headers={"Origin": origin})).json()["handover"] == "local"
        jar.update(client.cookies)

    handover, _, _ = await drive(home, real_port, then)
    assert handover.state == "local" and handover.carried_session

    monkeypatch.setenv("DOM_TEST_TOKEN", "t" * 40)
    app = make_app(owner_id=None)
    app.config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"port": real_port, "dev_token_env": "DOM_TEST_TOKEN"})})
    auth = Auth(app.config)
    async with serving(app, auth, carried_session=handover.carried_session):  # the port is free again: no clash
        await listening(real_port)
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(), base_url=origin, cookies=jar) as client:
            same = await client.get("/api/home", headers=FETCH)
            assert same.status_code == 200 and same.json() == {"setup": True}  # signed in, before the claim
            assert (await client.get("/api/onboarding/state", headers=FETCH)).json()["claimed"] is False
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(), base_url=origin) as stranger:
            assert (await stranger.get("/api/home", headers=FETCH)).status_code == 403


async def test_the_link_is_printed_only_once_the_page_accepts_connections(home, real_port):
    answered: list[bool] = []

    def say(line: str) -> None:
        if "#c=" in line:
            try:
                socket.create_connection(("127.0.0.1", real_port), timeout=1).close()
                answered.append(True)
            except OSError:
                answered.append(False)

    task = asyncio.create_task(setup_mode.run(
        home, running_pid=lambda _home: None, tty=True, say=say, open_browser=lambda _url: None, lifetime=0.5,
    ))
    await asyncio.wait_for(task, 15)
    assert answered == [True]
    assert not (home / setup_mode.LISTENING_FILE).exists()


async def test_without_a_terminal_the_link_is_not_logged_or_made(home, real_port, caplog):
    caplog.set_level(logging.DEBUG)
    task = asyncio.create_task(setup_mode.run(home, running_pid=lambda _home: None, tty=False, say=pytest.fail))

    def logs() -> str:
        return "\n".join(record.getMessage() for record in caplog.records)

    for _ in range(200):  # wait for the hint itself, not a fixed time: a slow CI runner logs it later than 0.5 s
        if "dom dashboard-link" in logs() or task.done():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    logs = logs()
    assert "dom dashboard-link" in logs and "#c=" not in logs and "/app/login" not in logs
    assert not (home / LOGIN_FILE).exists()  # nothing was minted: the owner asks for a link on the machine


async def test_setup_mode_refuses_while_dom_runs_and_when_the_port_is_taken(home, real_port):
    with pytest.raises(SetupError, match="already running"):
        await setup_mode.run(home, running_pid=lambda _home: 99, tty=True, say=lambda _line: None)
    with socket.create_server(("127.0.0.1", real_port)):
        with pytest.raises(SetupError, match="in use"):
            await setup_mode.run(home, running_pid=lambda _home: None, tty=True, say=lambda _line: None)


async def test_setup_closes_after_an_idle_hour_on_a_terminal(home, real_port):
    said: list[str] = []
    result = await asyncio.wait_for(setup_mode.run(
        home, running_pid=lambda _home: None, tty=True, say=said.append, open_browser=lambda _url: None, idle=0.1,
    ), 20)
    assert result is None and any("closed" in line for line in said)


def test_setup_mode_is_for_a_brand_new_home_only(home):
    assert setup_mode.needs_setup(home)
    set_dotenv_many(home, {"TELEGRAM_BOT_TOKEN": BOT_TOKEN}, private=True)
    assert setup_mode.needs_setup(home)  # the model key is missing too
    configure(home)
    assert not setup_mode.needs_setup(home)
    set_dotenv_many(home, {"OPENROUTER_API_KEY": None}, private=True)
    assert setup_mode.needs_setup(home)
    edit_config(home, lambda document: document.__setitem__("owner_id", OWNER))
    assert not setup_mode.needs_setup(home)  # claimed: a missing key fails as it always did
    assert not setup_mode.needs_setup(home / "missing")


# --- --lan ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("address", [nth("8.8.8.0/24", 8), "127.0.0.1", nth("169.254.0.0/16", 261), "0.0.0.0", "::1", "example.com", str(ipaddress.ip_network("100.64.0.0/10")[0] - 1), str(ipaddress.ip_network("100.64.0.0/10")[-1] + 1), nth(".".join(("198", "18", "0", "0")) + "/15", 9), nth(".".join(("192", "0", "2", "0")) + "/24", 9), nth(".".join(("240", "0", "0", "0")) + "/4", 9)])
def test_lan_refuses_public_loopback_and_link_local_addresses(address):
    with pytest.raises(SetupError):
        setup_mode.lan_address(address)


@pytest.mark.parametrize("address", [HOME_LAN, nth("10.0.0.0/8", 5), nth("172.16.0.0/12", 1028), TAILNET_ADDRESS, nth("100.64.0.0/10", 2**21)])
def test_lan_takes_private_and_tailnet_addresses(address):
    assert setup_mode.lan_address(address) == address


async def test_lan_needs_a_terminal_and_a_typed_yes(home, real_port):
    with pytest.raises(SetupError, match="terminal"):
        await setup_mode.run(home, running_pid=lambda _home: None, tty=False, lan=HOME_LAN)
    said: list[str] = []
    with pytest.raises(SetupError, match="not confirmed"):
        await setup_mode.run(
            home, running_pid=lambda _home: None, tty=True, lan=HOME_LAN, say=said.append, ask=lambda _prompt: "y",
        )
    assert any("SHA-256" in line for line in said)


async def test_lan_serves_https_with_a_printed_fingerprint_and_closes_on_time(home, real_port, monkeypatch):
    monkeypatch.setattr(setup_mode, "lan_address", lambda choice: "127.0.0.1")  # this machine has no private address to bind
    said: list[str] = []
    seen = {}

    async def probe():
        for _ in range(100):
            if any("#c=" in line for line in said):
                break
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(verify=False), base_url=f"https://127.0.0.1:{real_port}") as client:
            seen["page"] = (await client.get("/app/login")).status_code
            seen["bad_host"] = (await client.get("/app/login", headers={"Host": "evil.example"})).status_code
        # Plain http to the TLS socket is not served.
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(), base_url=f"http://127.0.0.1:{real_port}") as plain:
            with pytest.raises(httpx.HTTPError):
                await plain.get("/app/login")

    started = time.monotonic()
    result, _ = await asyncio.gather(
        setup_mode.run(
            home, running_pid=lambda _home: None, tty=True, lan="x", say=said.append, ask=lambda _prompt: "yes",
            open_browser=lambda _url: pytest.fail("a --lan link is printed, never opened for the owner"), lifetime=1.5,
        ),
        probe(),
    )
    assert result is None and time.monotonic() - started < 15
    assert seen == {"page": 200, "bad_host": 400}
    fingerprint = next(re.search(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}", line).group(0) for line in said if "SHA-256" in line)
    assert any(f"https://127.0.0.1:{real_port}/app/login#c=" in line for line in said) and fingerprint


def test_the_self_signed_certificate_matches_the_printed_fingerprint(tmp_path):
    cert, key, fingerprint = setup_mode.self_signed(HOME_LAN, tmp_path)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    parsed = x509.load_der_x509_certificate(der)
    assert parsed.fingerprint(hashes.SHA256()).hex(":").upper() == fingerprint
    assert parsed.not_valid_after_utc - parsed.not_valid_before_utc < __import__("datetime").timedelta(days=2)
    assert [str(ip) for ip in parsed.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.IPAddress)] == [HOME_LAN]


# --- the running dashboard's cookie -------------------------------------------------------------------------------


@pytest.fixture
def dashboard(make_app, tmp_path, monkeypatch):
    """A token-only loopback dashboard with a real store, as `serving()` builds it."""
    monkeypatch.setenv("DOM_TEST_TOKEN", "d" * 40)
    app = make_app(owner_id=None)
    config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"dev_token_env": "DOM_TEST_TOKEN", "port": PORT})})
    app.config = config
    auth = Auth(config)
    auth.sessions = StoreSessions(app.store, auth.dev_token)
    web = create_app(app, auth, hosts=loopback_hosts(PORT), login_home=tmp_path)
    return app, auth, web


async def test_the_cookie_signs_in_a_token_only_dashboard_and_rotation_drops_it(dashboard, tmp_path, monkeypatch):
    app, auth, web = dashboard
    async with client_for(web) as client:
        assert (await client.get("/api/home", headers=FETCH)).status_code == 403
        assert (await client.get("/app/login")).status_code == 200  # the one page that needs no session
        assert (await sign_in(client, tmp_path)).status_code == 200
        assert (await client.get("/api/home", headers=FETCH)).status_code == 200
        assert (await client.get("/api/home")).status_code == 403  # a cookie is for a browser: it must say same-origin
        assert (await client.post("/api/system/restart", json={}, headers={"Content-Type": "application/json"})).status_code == 403
        monkeypatch.setenv("DOM_TEST_TOKEN", "e" * 40)  # a rotated token drops every session
        rotated = Auth(app.config)
        rotated.sessions = StoreSessions(app.store, rotated.dev_token)
        web2 = create_app(app, rotated, hosts=loopback_hosts(PORT), login_home=tmp_path)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web2), base_url=ORIGIN, cookies=client.cookies) as again:
            assert (await again.get("/api/home", headers=FETCH)).status_code == 403


async def test_opening_the_dashboard_signed_out_leads_to_the_sign_in_page(dashboard, tmp_path):
    _, auth, web = dashboard
    opened = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none"}
    async with client_for(web) as client:
        answer = await client.get("/app/memory", headers=opened)
        assert (answer.status_code, answer.headers["location"]) == (303, "/app/login")
        assert answer.headers["cache-control"] == "no-store"
        assert "dom dashboard-link" in (await client.get("/app/login")).text
        for path, headers in (("/api/home", opened), ("/api/home", FETCH), ("/app", {})):  # the app's own requests, and scripts
            refused = await client.get(path, headers=headers)
            assert (refused.status_code, refused.headers["x-dom-session"]) == (403, "expired")
        assert (await sign_in(client, tmp_path)).status_code == 200
        assert (await client.get("/app/memory", headers=opened)).status_code != 303
    behind_access = create_app(dashboard[0], auth, hosts=loopback_hosts(PORT))  # no sign-in links: nothing to lead to
    async with client_for(behind_access) as client:
        assert (await client.get("/app", headers=opened)).status_code == 403


async def test_sign_out_is_offered_only_for_a_sign_in_cookie_the_dashboard_still_takes(dashboard, tmp_path):
    """The shell's `session` puts Sign out on the Access page: a stale cookie, or one where sign-in links are off,
    has no session to end."""
    _, auth, web = dashboard
    token = {"Authorization": f"Bearer {'d' * 40}", **FETCH}
    async with client_for(web) as client:
        client.cookies.set(f"{COOKIE}_{PORT}", "not a session")
        assert (await client.get("/api/shell", headers=token)).json()["session"] is False
        client.cookies.clear()
        assert (await sign_in(client, tmp_path)).status_code == 200
        assert (await client.get("/api/shell", headers=FETCH)).json()["session"] is True
        auth.cookie_ok = False  # sign-in links off (behind Access, or on a network bind): the cookie is never read
        assert (await client.get("/api/shell", headers=token)).json()["session"] is False


async def test_a_dashboard_on_loopback_refuses_other_host_headers(dashboard):
    _, _, web = dashboard
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="http://rebind.example:8484") as client:
        assert (await client.get("/app/login")).status_code == 400
        assert (await client.get("/api/home", headers={"Authorization": f"Bearer {'d' * 40}"})).status_code == 400
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=f"http://localhost:{PORT}") as client:
        assert (await client.get("/api/home", headers={"Authorization": f"Bearer {'d' * 40}", **FETCH})).status_code == 200


async def test_a_token_only_dashboard_also_answers_on_its_own_public_url(dashboard, tmp_path):
    app, auth, _ = dashboard
    assert dashboard_hosts(PORT, "") == loopback_hosts(PORT)
    web = create_app(app, auth, hosts=dashboard_hosts(PORT, "https://Dom.example.com/"), login_home=tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="https://dom.example.com") as client:
        assert (await client.get("/app/login")).status_code == 200
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="https://rebind.example") as client:
        assert (await client.get("/app/login")).status_code == 400


async def test_a_token_only_dashboard_behind_an_https_public_url_takes_writes_from_that_origin_only(dashboard, tmp_path):
    """Tailscale Serve and the like end HTTPS and proxy plain HTTP to loopback: the page's Origin is the https public
    URL, the connection is http. The configured public origin is the one expected for that Host, and only it."""
    app, _, _ = dashboard
    app.config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"public_url": "https://Dom.example.com/"})})
    auth = Auth(app.config)
    auth.sessions = StoreSessions(app.store, auth.dev_token)
    web = create_app(app, auth, hosts=dashboard_hosts(PORT, app.config.web.public_url), login_home=tmp_path)
    public = "https://dom.example.com"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="http://dom.example.com") as client:
        signed_in = await client.post("/api/login", json={"code": mint_code(tmp_path)}, headers={"Origin": public})
        assert signed_in.status_code == 200
        bearer = {"Authorization": f"Bearer {'d' * 40}", "Content-Type": "application/json"}
        assert (await client.post("/api/system/restart", content="{}", headers=bearer | {"Origin": public})).status_code == 409
        for other in ("http://dom.example.com", "https://dom.example.com:8443", "https://evil.example.org", "null"):
            assert (await client.post("/api/system/restart", content="{}", headers=bearer | {"Origin": other})).status_code == 403
        assert (await client.post("/api/login", json={"code": mint_code(tmp_path)}, headers={"Origin": "http://dom.example.com"})).status_code == 403
    async with client_for(web) as local:  # on loopback the connection's own origin still applies
        assert (await local.post("/api/login", json={"code": mint_code(tmp_path)}, headers={"Origin": ORIGIN})).status_code == 200


async def test_the_cookie_is_ignored_behind_access_and_on_a_network_bind(tmp_path, make_app, monkeypatch):
    app = make_app(owner_id=None)
    access = Auth(app.config.model_copy(update={"web": app.config.web.model_copy(update={"access_team": "team", "access_aud": "aud"})}))
    assert access.cookie_ok is False
    monkeypatch.setenv("DOM_TEST_TOKEN", "d" * 40)
    token_only = Auth(app.config.model_copy(update={"web": app.config.web.model_copy(update={"dev_token_env": "DOM_TEST_TOKEN"})}))
    assert token_only.cookie_ok is True
    web = create_app(app, access, login_home=tmp_path)  # no sign-in routes at all behind Access
    async with client_for(web) as client:
        assert (await client.get("/app/login")).status_code == 403
        assert (await client.post("/api/login", json={"code": "x"}, headers=JSON_HEADERS)).status_code == 403


async def test_pre_claim_dashboard_routes_do_not_fail_without_an_owner(dashboard, browser):
    app, _, _ = dashboard
    assert app.owner_id is None
    failures = []
    async with browser(app) as client:
        for route in sorted(client._transport.app.routes, key=lambda item: getattr(item, "path", "")):
            path = getattr(route, "path", "")
            if "GET" in getattr(route, "methods", ()) and "{" not in path and path.startswith("/api/") and "ws" not in path:
                try:
                    response = await client.get(path, headers=FETCH)
                except Exception as error:  # noqa: BLE001 - the point is that nothing raises
                    failures.append((path, repr(error)))
                else:
                    if response.status_code >= 500:
                        failures.append((path, response.status_code))
    assert failures == []


async def test_a_carried_session_keeps_working_after_handover(home, make_app, tmp_path, monkeypatch):
    sessions = MemorySessions()
    cookie = await sessions.create()
    carried = sessions.carried(cookie)
    assert carried and sessions.carried("someone else") is None
    monkeypatch.setenv("DOM_TEST_TOKEN", "d" * 40)
    app = make_app(owner_id=None)
    auth = Auth(app.config.model_copy(update={"web": app.config.web.model_copy(update={"dev_token_env": "DOM_TEST_TOKEN"})}))
    auth.sessions = StoreSessions(app.store, auth.dev_token)
    await auth.sessions.adopt(carried)
    assert await auth.sessions.valid(cookie) is True
    assert await auth.sessions.valid("not the session") is False
    await auth.sessions.revoke(cookie)
    assert await auth.sessions.valid(cookie) is False


async def test_sessions_expire_and_renew():
    now = [1000.0]
    sessions = MemorySessions(clock=lambda: now[0])
    cookie = await sessions.create()
    now[0] += SESSION_TTL - 10
    assert await sessions.valid(cookie)  # used near the end, so renewed
    now[0] += SESSION_TTL - 10
    assert await sessions.valid(cookie)
    now[0] += SESSION_TTL + 1
    assert not await sessions.valid(cookie)


async def test_the_state_route_shows_the_claim_line_only_to_a_dashboard_on_this_machine(dashboard, browser, tmp_path):
    app, _, _ = dashboard
    (tmp_path / ".claim").write_text("ABCD2345")
    async with browser(app) as client:
        state = (await client.get("/api/onboarding/state", headers=FETCH)).json()
    assert state == {"bot": app.bot_username, "claimed": False, "claim_line": "/claim ABCD2345"}
    config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"dev_token_env": "", "access_team": "t", "access_aud": "a"})})
    access = Auth(config)
    from types import SimpleNamespace

    fake = SimpleNamespace(config=config, bot_username="x", owner_id=None)
    jwks_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(fake, access)), base_url="https://dash.example")
    async with jwks_client as client:
        assert (await client.get("/api/onboarding/state")).status_code == 403


# --- the CLI -------------------------------------------------------------------------------------------------------


def test_dashboard_link_prints_a_one_time_link_and_the_ssh_line(home, monkeypatch, capsys):
    monkeypatch.setenv("SSH_CONNECTION", "192.0.2.2 5000 192.0.2.9 22")
    monkeypatch.setenv("USER", "pi")
    assert cli.main(["dashboard-link", str(home)]) == 0
    output = capsys.readouterr().out
    link = re.search(r"http://127\.0\.0\.1:(\d+)/app/login#c=(\S+)", output)
    assert link and link.group(1) == "8484" and "ssh -L 8484:127.0.0.1:8484 pi@" in output
    assert redeem_code(home, link.group(2)) is True


async def test_dashboard_link_names_the_running_setup_server_even_on_a_configured_home(home, real_port, capsys, monkeypatch):
    configure(home)
    edit_config(home, lambda document: document["web"].update(enabled=False))
    assert setup_mode.listening(home) is None
    assert cli.main(["dashboard-link", str(home)]) == 1  # no setup server, dashboard off
    capsys.readouterr()
    said: list[str] = []
    task = asyncio.create_task(setup_mode.run(
        home, running_pid=lambda _home: None, tty=True, say=said.append, open_browser=lambda _url: None, idle=0.5,
    ))
    for _ in range(100):
        if setup_mode.listening(home):
            break
        await asyncio.sleep(0.05)
    origin = setup_mode.listening(home)
    assert origin and origin.startswith("http://127.0.0.1:")
    assert cli.main(["dashboard-link", str(home)]) == 0
    link = re.search(r"(http://\S+)/app/login#c=(\S+)", capsys.readouterr().out)
    assert link and link.group(1) == origin and redeem_code(home, link.group(2)) is True
    assert await asyncio.wait_for(task, 20) is None
    assert setup_mode.listening(home) is None and not (home / setup_mode.LISTENING_FILE).exists()


def test_a_stale_listening_file_is_ignored(home):
    (home / setup_mode.LISTENING_FILE).write_text(json.dumps({"origin": "http://127.0.0.1:1", "pid": 2**22 + 11}))
    assert setup_mode.listening(home) is None
    (home / setup_mode.LISTENING_FILE).write_text("not json")
    assert setup_mode.listening(home) is None


def test_the_one_time_link_is_printed_only_to_a_real_terminal(home, monkeypatch):
    seen = {}

    async def fake_run(home, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(setup_mode, "run", fake_run)
    monkeypatch.setattr(cli.sys, "stdin", type("S", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(cli.sys, "stdout", type("S", (), {"isatty": lambda self: False, "write": lambda self, text: len(text), "flush": lambda self: None})())
    asyncio.run(cli.start(home, web=True))
    assert seen["tty"] is False  # output is going to a file or a pipe: the link would end up in a log


def test_dashboard_link_follows_the_dashboards_own_port_and_refuses_when_there_is_none(home, capsys):
    edit_config(home, lambda document: document["web"].update(enabled=True, port=9191, dev_token_env="DOM_DASHBOARD_TOKEN"))
    assert cli.main(["dashboard-link", str(home)]) == 0
    assert ":9191/app/login#c=" in capsys.readouterr().out
    edit_config(home, lambda document: document["web"].update(enabled=True, access_team="team", access_aud="aud", dev_token_env=""))
    assert cli.main(["dashboard-link", str(home)]) == 1
    assert "Cloudflare Access" in capsys.readouterr().out
    edit_config(home, lambda document: document["web"].update(enabled=False, access_team="", access_aud=""))
    configure(home)
    assert cli.main(["dashboard-link", str(home)]) == 1  # off, and not brand new
    assert "dashboard is off" in capsys.readouterr().out


def test_setup_web_flags_are_checked_before_anything_starts(home, capsys):
    assert cli.main(["setup", str(home), "models", "--web"]) == 1
    assert cli.main(["setup", str(home), "--lan"]) == 1
    assert "--lan goes with --web" in capsys.readouterr().out


def test_setup_web_refuses_while_dom_runs(home, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_running_bot_pid", lambda _home: 4242)
    assert cli.main(["setup", str(home), "--web"]) == 1
    assert "already running" in capsys.readouterr().out


async def test_start_runs_setup_mode_first_only_for_a_brand_new_home(home, monkeypatch):
    calls = []

    async def fake_run(target, *, carried_session=None):
        calls.append(("run", carried_session))
        return False

    async def fake_setup(target, **kwargs):
        calls.append("setup")
        return setup_mode.Handover("local", "abc")

    monkeypatch.setattr(cli, "run", fake_run)
    monkeypatch.setattr(setup_mode, "run", fake_setup)
    assert await cli.start(home) is False
    assert calls == ["setup", ("run", "abc")]  # the same process carries on into Dom, with the login
    calls.clear()
    configure(home)
    await cli.start(home)
    assert calls == [("run", None)]
    calls.clear()
    await cli.start(home, web=True)  # `dom setup --web` asks for it even on a configured home
    assert calls == ["setup", ("run", "abc")]


async def test_a_closed_setup_does_not_start_dom(home, monkeypatch):
    async def closed(target, **kwargs):
        return None

    monkeypatch.setattr(setup_mode, "run", closed)
    monkeypatch.setattr(cli, "run", lambda *_a, **_k: pytest.fail("Dom started without a Start"))
    assert await cli.start(home) is False
