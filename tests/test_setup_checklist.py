"""Settings → Setup's API, the wizard's steps inside the running dashboard, and /setup in the owner's DM (onboarding PR 3)."""

from __future__ import annotations

import json
import sqlite3
import stat

import httpx
import pytest

import dom.onboarding.status as setup_status
import dom.onboarding.web as steps_web
from dom.config import Config, _read_dotenv, load_config, set_dotenv_many
from dom.telegram import handlers
from dom.google import STATE_KEY
from dom.home import init_home
from dom.onboarding.engine import edit_config
from dom.store.store import migrate_database
from dom.web.app import create_app
from dom.web.auth import Auth

from test_onboarding import BOT_TOKEN, OR_KEY, clear_secret_env, mock_httpx, standard_handler
from test_web_auth import ORIGIN, TOKEN
from tghelpers import FRIEND, OWNER, tg

JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}
FETCH = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def dashboard_home(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    init_home(tmp_path)
    migrate_database(tmp_path / "state.db")
    setup_status.forget()
    steps_web.PROBES.clear()
    return tmp_path


@pytest.fixture
def dashboard(make_app, tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    home = tmp_path
    init_home(home)
    migrate_database(home / "state.db")
    set_dotenv_many(home, {"TELEGRAM_BOT_TOKEN": BOT_TOKEN, "OPENROUTER_API_KEY": OR_KEY}, private=True)
    app = make_app()
    app.config = load_config(home)
    web = create_app(app, Auth(Config(home=home, web={"dev_token_env": "DOM_TEST_TOKEN"})))
    setup_status.forget()
    steps_web.PROBES.clear()

    def browser():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN, headers={"Authorization": f"Bearer {TOKEN}"})

    return app, home, browser


async def test_the_checklist_needs_auth_groups_rows_and_never_shows_a_secret(dashboard):
    app, home, browser = dashboard
    async with browser() as client:
        anonymous = httpx.AsyncClient(transport=client._transport, base_url=ORIGIN)
        assert (await anonymous.get("/api/setup", headers=FETCH)).status_code == 403
        assert (await anonymous.post("/api/setup/test", json={}, headers=JSON)).status_code == 403
        body = (await client.get("/api/setup", headers=FETCH)).json()
    text = json.dumps(body)
    assert BOT_TOKEN not in text and OR_KEY not in text
    by_id = {row["id"]: row for row in body["rows"]}
    assert by_id["telegram"]["status"] == "done" and by_id["telegram"]["tier"] == "required"
    # The bot token is never written from the dashboard: the row names the command to run on the host.
    assert by_id["telegram"]["set_up"] == "" and by_id["telegram"]["command"] == "dom setup <home> telegram"
    assert by_id["models"]["set_up"] == "/app/setup/models"
    assert by_id["google"]["status"] == "not_set_up" and by_id["google"]["set_up"] == "/app/setup/google"
    assert by_id["owner"]["status"] in ("done", "attention", "not_set_up")
    assert {row["tier"] for row in body["rows"]} == {"required", "recommended", "optional"}
    assert body["required_failing"] == sum(row["tier"] == "required" and row["status"] == "attention" for row in body["rows"])


async def test_a_failing_required_check_marks_the_row_and_counts(dashboard):
    app, home, browser = dashboard
    set_dotenv_many(home, {"OPENROUTER_API_KEY": None}, private=True)
    setup_status.forget()
    async with browser() as client:
        body = (await client.get("/api/setup", headers=FETCH)).json()
    models = next(row for row in body["rows"] if row["id"] == "models")
    assert models["status"] in ("attention", "not_set_up")


async def test_online_checks_run_per_module_and_at_most_every_thirty_seconds(dashboard, monkeypatch):
    app, home, browser = dashboard
    calls = []
    mock_httpx(monkeypatch, standard_handler(calls=calls))
    async with browser() as client:
        first = await client.post("/api/setup/test", json={"module": "telegram"}, headers=JSON)
        assert first.status_code == 200 and first.json()["checks"]
        count = len(calls)
        assert count and BOT_TOKEN not in first.text
        again = await client.post("/api/setup/test", json={"module": "telegram"}, headers=JSON)
        assert again.json() == first.json() and len(calls) == count  # reused, not asked again
        assert (await client.post("/api/setup/test", json={"module": "nope"}, headers=JSON)).status_code == 404
        assert (await client.post("/api/setup/test", json={}, headers=JSON)).status_code == 404


async def test_steps_in_the_dashboard_carry_no_secret_and_host_only_steps_give_the_command(dashboard):
    app, home, browser = dashboard
    async with browser() as client:
        models = (await client.get("/api/onboarding/steps?module=models", headers=FETCH)).json()
        telegram = (await client.get("/api/onboarding/steps?module=telegram", headers=FETCH)).json()["steps"][0]
        dashboard_step = (await client.get("/api/onboarding/steps?module=dashboard", headers=FETCH)).json()["steps"][0]
        google = (await client.get("/api/onboarding/steps?module=google", headers=FETCH)).json()["steps"][0]
    assert BOT_TOKEN not in json.dumps(models) and OR_KEY not in json.dumps(models)
    assert all(step["available"] for step in models["steps"])
    assert not telegram["available"] and telegram["fields"] == [] and telegram["command"] == "dom setup <home> telegram"
    assert not dashboard_step["available"] and dashboard_step["command"]  # the dashboard doesn't reconfigure its own door
    assert google["available"] and [field["kind"] for field in google["fields"]] == ["secret", "secret"]


async def test_saving_a_key_in_the_dashboard_says_to_restart_and_never_echoes_it(dashboard, monkeypatch, caplog):
    app, home, browser = dashboard
    mock_httpx(monkeypatch, standard_handler())
    async with browser() as client:
        step = (await client.get("/api/onboarding/steps?module=search", headers=FETCH)).json()["steps"][0]
        assert step["available"]
        response = await client.post(
            "/api/onboarding/apply", json={"step": "models.search", "values": {"provider": "OpenRouter"}}, headers=JSON,
        )
        again = await client.post(
            "/api/onboarding/apply", json={"step": "models.search", "values": {"provider": "OpenRouter"}}, headers=JSON,
        )
    assert response.status_code == 200, response.text
    assert OR_KEY not in response.text and again.json()["restart_needed"] is False  # nothing changed the second time
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600


async def test_google_client_is_written_only_while_google_is_disconnected(dashboard, monkeypatch):
    app, home, browser = dashboard
    edit_config(home, lambda document: document["web"].update(enabled=True, public_url="https://dom.example.org"))
    mock_httpx(monkeypatch, standard_handler())
    client_id = "12345" + "67890-abcdef.apps.googleusercontent.com"
    values = {"client_id": client_id, "client_secret": "GOCSPX-" + "gh78" * 6}
    async with browser() as client:
        saved = await client.post("/api/onboarding/apply", json={"step": "google.client", "values": values}, headers=JSON)
        assert saved.json()["ok"] is True, saved.text
        assert _read_dotenv(home / ".env")["GOOGLE_CLIENT_ID"] == client_id
        with sqlite3.connect(home / "state.db") as db:
            db.execute("INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, '2026-12-01')", (STATE_KEY, json.dumps({"status": "connected", "scopes": []})))
        swapped = await client.post(
            "/api/onboarding/apply", json={"step": "google.client", "values": values | {"client_id": "99999" + "00000-zzz.apps.googleusercontent.com"}}, headers=JSON,
        )
    assert swapped.json()["ok"] is False and "Disconnect Google first" in swapped.json()["detail"]
    assert _read_dotenv(home / ".env")["GOOGLE_CLIENT_ID"] == client_id  # unchanged


async def test_a_host_only_step_has_no_fields_even_by_the_fields_route_and_a_persona_save_needs_no_restart(dashboard):
    app, home, browser = dashboard
    async with browser() as client:
        fields = await client.post("/api/onboarding/fields", json={"step": "telegram.token", "values": {}}, headers=JSON)
        assert fields.json() == {"fields": []}
        refused = await client.post("/api/onboarding/apply", json={"step": "telegram.token", "values": {}}, headers=JSON)
        assert refused.json()["ok"] is False and refused.json()["restart_needed"] is False
        saved = await client.post("/api/onboarding/apply", json={"step": "soul", "values": {"name": "Rowan"}}, headers=JSON)
        assert saved.json()["ok"] is True and saved.json()["changed"] is True and saved.json()["restart_needed"] is False


async def test_google_client_is_locked_in_every_state_but_disconnected_and_when_state_is_unreadable(dashboard, monkeypatch):
    app, home, browser = dashboard
    edit_config(home, lambda document: document["web"].update(enabled=True, public_url="https://dom.example.org"))
    values = {"client_id": "12345" + "67890-abcdef.apps.googleusercontent.com", "client_secret": "GOCSPX-" + "gh78" * 6}
    async with browser() as client:
        with sqlite3.connect(home / "state.db") as db:
            db.execute("INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, '2026-12-01')", (STATE_KEY, json.dumps({"status": "needs_reconnect", "scopes": []})))
        locked = await client.post("/api/onboarding/apply", json={"step": "google.client", "values": values}, headers=JSON)
        assert locked.json()["ok"] is False and "Disconnect Google first" in locked.json()["detail"]
        import dom.onboarding.steps.integrations as integrations

        def broken(*_args):
            raise sqlite3.OperationalError("locked")

        monkeypatch.setattr(integrations, "read_kv", broken)
        unreadable = await client.post("/api/onboarding/apply", json={"step": "google.client", "values": values}, headers=JSON)
    assert unreadable.json()["ok"] is False and "Could not read Google's state" in unreadable.json()["detail"]
    assert "GOOGLE_CLIENT_ID" not in _read_dotenv(home / ".env")


def test_online_checks_are_not_asked_again_inside_their_interval_even_after_a_save(dashboard_home, monkeypatch):
    home = dashboard_home
    from dom.onboarding import web as steps_web

    calls = []
    real = setup_status.doctor.collect

    def counted(*args, **kwargs):
        calls.append(kwargs.get("modules"))
        return real(*args, **kwargs)

    monkeypatch.setattr(setup_status.doctor, "collect", counted)
    ctx = steps_web.context(home, "web", lambda _home: None)
    setup_status.online(ctx, "owner")
    setup_status.forget()  # a save happened
    setup_status.online(ctx, "owner")
    assert len(calls) == 1


async def test_wizard_writes_need_a_same_origin_json_post(dashboard):
    app, home, browser = dashboard
    async with browser() as client:
        body = {"step": "models.search", "values": {}}
        assert (await client.post("/api/onboarding/apply", json=body)).status_code == 403
        assert (await client.post("/api/onboarding/apply", json=body, headers={"Origin": "https://evil.example"})).status_code == 403
        assert (await client.post("/api/onboarding/apply", content=b"x", headers={"Origin": ORIGIN})).status_code == 403
        assert (await client.post("/api/onboarding/apply", json={"step": "nope", "values": {}}, headers=JSON)).status_code == 400
        huge = await client.post("/api/onboarding/apply", content=b'{"step":"' + b"x" * 40000 + b'"}', headers=JSON)
        assert huge.status_code == 400  # refused unread, not parsed


async def test_the_key_editor_refuses_the_configured_dashboard_token(dashboard):
    app, home, browser = dashboard
    set_dotenv_many(home, {"DOM_DASHBOARD_TOKEN": "t" * 40}, private=True)
    edit_config(home, lambda document: document["web"].update(enabled=True, dev_token_env="DOM_DASHBOARD_TOKEN"))
    app.config = load_config(home)
    async with browser() as client:
        refused = await client.post("/api/providers/keys", json={"name": "DOM_DASHBOARD_TOKEN", "value": "x" * 40}, headers=JSON)
        listed = (await client.get("/api/providers/keys")).json()
    assert refused.status_code == 422 and "protected" in refused.json()["detail"]
    assert "DOM_DASHBOARD_TOKEN" not in [key["name"] for key in listed["keys"]]
    assert _read_dotenv(home / ".env")["DOM_DASHBOARD_TOKEN"] == "t" * 40


# --- /setup in the owner's DM -------------------------------------------------------------------------------------


async def test_setup_card_is_owner_only_redacts_and_closes_itself(make_app, tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path
    init_home(home)
    set_dotenv_many(home, {"TELEGRAM_BOT_TOKEN": BOT_TOKEN, "OPENROUTER_API_KEY": OR_KEY}, private=True)
    setup_status.forget()
    app = make_app()
    app.config = load_config(home).model_copy(update={"owner_id": OWNER})
    await handlers.handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, text="/setup", chat_type="private"))
    assert not app.bot.of("send", FRIEND)  # a stranger is ignored
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/setup"))
    sent = app.bot.of("send", OWNER)[-1]
    assert "Required" in sent[2] and "Telegram" in sent[2] and "dom setup <home>" in sent[2]
    assert BOT_TOKEN not in sent[2] and OR_KEY not in sent[2]
    buttons = [button.text for row in sent[3]["reply_markup"].inline_keyboard for button in row]
    assert buttons == ["✕ Close"]
    before = len(app.bot.of("send", OWNER))
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text=f"/setup {OR_KEY}", msg_id=2))
    refused = app.bot.of("send", OWNER)[before:][-1]
    assert "Never paste keys here" in refused[2] and OR_KEY not in refused[2]
    # Not a key-shaped one either: anything after /setup is refused, and the transcript never keeps it.
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/setup GOCSPX-" + "gh78" * 6, msg_id=3))
    with sqlite3.connect(home / "state.db") as db:
        stored = [row[0] for row in db.execute("SELECT text FROM messages WHERE is_command = 1")]
    assert "/setup" in stored and not any("GOCSPX" in text or OR_KEY in text for text in stored)
    assert "Never paste keys here" in app.bot.of("send", OWNER)[-1][2]


# --- the wizard's live probes are limited like the checklist's Check button ------------------------------------------


KEY_A, KEY_B = "sk-or-v1-" + "a" * 40, "sk-or-v1-" + "b" * 40


def probes_of(calls):
    return [url for method, url in calls if url.endswith("/key")]


async def test_a_wizard_probe_is_not_repeated_within_the_interval(dashboard, monkeypatch):
    app, home, browser = dashboard
    calls: list = []
    mock_httpx(monkeypatch, standard_handler(calls=calls))
    body = {"step": "openrouter.key", "values": {"key": KEY_A}}
    async with browser() as client:
        first = await client.post("/api/onboarding/test", json=body, headers=JSON)
        again = await client.post("/api/onboarding/test", json=body, headers=JSON)
        saved = await client.post("/api/onboarding/apply", json=body, headers=JSON)
    assert first.status_code == again.status_code == saved.status_code == 200
    assert first.json() == again.json() and saved.json()["ok"] is True
    assert len(probes_of(calls)) == 1  # one paid check for the test, the repeat, and the save of the same values
    assert _read_dotenv(home / ".env")["OPENROUTER_API_KEY"] == KEY_A


async def test_changed_values_are_never_saved_on_an_earlier_answer_and_wait_for_the_interval(dashboard, monkeypatch):
    app, home, browser = dashboard
    calls: list = []
    mock_httpx(monkeypatch, standard_handler(calls=calls))
    tested = {"step": "openrouter.key", "values": {"key": KEY_A}}
    changed = {"step": "openrouter.key", "values": {"key": KEY_B}}
    async with browser() as client:
        assert (await client.post("/api/onboarding/test", json=tested, headers=JSON)).status_code == 200
        refused = await client.post("/api/onboarding/apply", json=changed, headers=JSON)
        assert refused.status_code == 429 and int(refused.headers["Retry-After"]) > 0
        assert "again" in refused.json()["detail"].lower() and KEY_B not in refused.text
        assert (await client.post("/api/onboarding/test", json=changed, headers=JSON)).status_code == 429
    assert len(probes_of(calls)) == 1  # the changed key was not even tried
    assert _read_dotenv(home / ".env")["OPENROUTER_API_KEY"] == OR_KEY  # and not saved untested


async def test_a_probe_may_run_again_after_the_interval_and_other_steps_are_not_held_up(dashboard, monkeypatch):
    app, home, browser = dashboard
    clock = [1000.0]
    monkeypatch.setattr(steps_web.PROBES, "_clock", lambda: clock[0])
    calls: list = []
    mock_httpx(monkeypatch, standard_handler(calls=calls))
    async with browser() as client:
        assert (await client.post("/api/onboarding/test", json={"step": "openrouter.key", "values": {"key": KEY_A}}, headers=JSON)).status_code == 200
        other = await client.post("/api/onboarding/test", json={"step": "models.triage", "values": {}}, headers=JSON)
        assert other.status_code == 200  # another step of the same module has its own interval
        clock[0] += setup_status.ONLINE_INTERVAL + 1
        later = await client.post("/api/onboarding/apply", json={"step": "openrouter.key", "values": {"key": KEY_B}}, headers=JSON)
    assert later.status_code == 200 and later.json()["ok"] is True
    assert len(probes_of(calls)) == 2
    assert _read_dotenv(home / ".env")["OPENROUTER_API_KEY"] == KEY_B


async def test_the_telegram_card_and_the_dashboard_checklist_show_the_same_list(dashboard):
    """D16: /setup and Settings → Setup both come from setup_status.rows, so a row is on both or on neither."""
    app, home, browser = dashboard
    app.config = app.config.model_copy(update={"owner_id": OWNER})
    async with browser() as client:
        rows = (await client.get("/api/setup", headers=FETCH)).json()["rows"]
    await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/setup"))
    card = app.bot.of("send", OWNER)[-1][2].splitlines()
    glyphs = {"done": "✓", "attention": "!", "not_set_up": "·", "unavailable": "–"}
    expected = [  # the dashboard groups its rows by tier too, in this order
        f"{glyphs[row['status']]} {row['title']}: {row['detail']}".rstrip(": ")
        for tier in ("required", "recommended", "optional") for row in rows if row["tier"] == tier
    ]
    assert "\n".join(line for line in card if line not in ("Required", "Recommended", "Optional") and not line.startswith("Change any of it")) == "\n".join(expected)


async def test_quick_checklist_defers_only_a_cold_plugin_check(dashboard, monkeypatch):
    _, _, browser = dashboard
    calls = []
    collect = setup_status.doctor.collect

    def record(home, *, modules):
        if modules == {"plugins"}:
            calls.append("sandbox")
            return [setup_status.doctor.Check("fail", "plugin sandbox", "plugin.sandbox", "plugins", "Probe failed")]
        return collect(home, modules=modules)

    monkeypatch.setattr(setup_status.doctor, "collect", record)
    async with browser() as client:
        quick = (await client.get("/api/setup?quick=true", headers=FETCH)).json()
        assert not calls and quick["plugins_pending"]
        full = (await client.get("/api/setup", headers=FETCH)).json()
        assert calls == ["sandbox"]
        assert quick["rows"] == [row for row in full["rows"] if row["id"] != "plugins"]
        assert quick["required_failing"] == full["required_failing"]
        assert next(row for row in full["rows"] if row["id"] == "plugins")["status"] == "attention"
        assert (await client.get("/api/setup?quick=true", headers=FETCH)).json() == full
        setup_status.forget()
        assert (await client.get("/api/setup?quick=true", headers=FETCH)).json()["plugins_pending"]
        assert calls == ["sandbox"]
