"""Onboarding step engine, terminal flow, module steps, and safety invariants (PR 1)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sqlite3
import stat
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from dom import cli, doctor, setup
from dom.claim import try_claim, write_claim_code
from dom.config import _read_dotenv, load_config, save_owner
from dom.home import init_home
from dom.onboarding import terminal
from dom.onboarding.engine import WEB_SETUP, Context, SetupError, edit_config
from dom.onboarding.modules import CLI_MODULES, REGISTRY
from dom.onboarding.notices import STUDIO_NOTE_TAILSCALE, ZDR_RECOMMENDATION
from dom.onboarding.steps.basics import BASICS, PERSONA, SLEEP, SPEND
from dom.onboarding.steps.credentials import TELEGRAM, prepare_home
from dom.onboarding.steps.dashboard import DASHBOARD, TOKEN_ENV
from dom.onboarding.steps.integrations import BACKUPS, GOOGLE
from dom.onboarding.steps.models import CHAT, JEV, OPENROUTER, SEARCH
from dom.onboarding.steps.studio import STUDIO
from dom.store.store import migrate_database

BOT_ID_ONE = int("1234" + "5678")
BOT_ID_TWO = int("8765" + "4321")
BOT_TOKEN = f"{BOT_ID_ONE}:" + "AB" * 18
OTHER_BOT_TOKEN = f"{BOT_ID_TWO}:" + "ZY" * 18
OR_KEY = "sk-or-v1-" + "ab12" * 8
DEEPSEEK_KEY = "sk-" + "cd34" * 8
TAVILY_KEY = "tvly-" + "ef56" * 6
GOOGLE_ID = "12345" + "67890-abcdef.apps.googleusercontent.com"
GOOGLE_SECRET = "GOCSPX-" + "gh78" * 6
STUDIO_TOKEN = "studio-secret-token-value-" + "987654"
ALL_SECRETS = (BOT_TOKEN, OTHER_BOT_TOKEN, OR_KEY, DEEPSEEK_KEY, TAVILY_KEY, GOOGLE_ID, GOOGLE_SECRET, STUDIO_TOKEN)


def mock_httpx(monkeypatch, handler):
    real = httpx.AsyncClient

    def make(*args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def ctx_for(home: Path, *, running: bool = False, surface: str = "cli", first_run: bool = False,
            http: httpx.AsyncClient | None = None, confirmed: frozenset[str] = frozenset()) -> Context:
    return Context(
        home, load_config(home), lambda _p: 4242 if running else None,
        surface=surface, first_run=first_run, http=http, confirmed=confirmed,
    )


def standard_handler(*, privacy_off: bool = False, fail_host: str | None = None,
                     calls: list[tuple[str, str]] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append((request.method, str(request.url)))
        if fail_host and request.url.host == fail_host:
            return httpx.Response(401, json={"error": {"message": f"bad auth for {request.url}"}})
        if request.url.host == "api.telegram.org":
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={
                    "ok": True,
                    "result": {
                        "id": BOT_ID_ONE,
                        "is_bot": True,
                        "username": "demo_dom_bot",
                        "can_read_all_group_messages": privacy_off,
                    },
                })
            return httpx.Response(200, json={"ok": True, "result": []})
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit_remaining": 4.82}})
        if request.url.path.endswith("/decisions"):
            return httpx.Response(200, json={"answers": {"check": {"type": "choice", "choice": "yes"}}})
        if request.url.path.endswith("/v1/health"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"results": [{"title": "Example", "url": "https://example.test", "content": "ok"}]})
        if request.url.host.endswith(".cloudflareaccess.com"):
            from cryptography.hazmat.primitives.asymmetric import rsa
            from jwt.algorithms import RSAAlgorithm
            private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            jwk = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
            jwk["kid"] = "k1"
            return httpx.Response(200, json={"keys": [jwk]})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "OK"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "cost": 0.0001},
        })

    return handler


def clear_secret_env(monkeypatch):
    for var in ("TELEGRAM_BOT_TOKEN", "OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "TAVILY_API_KEY",
                "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "STUDIO_TOKEN", "DOM_DASHBOARD_TOKEN",
                "OPENROUTER_MEDIA_API_KEY", "MODEL_API_KEY", "EDITOR"):
        monkeypatch.delenv(var, raising=False)


def test_fresh_terminal_run_to_claim_and_backup_records_usage_and_redacts_secrets(
    tmp_path, monkeypatch, caplog,
):
    clear_secret_env(monkeypatch)
    caplog.set_level(logging.DEBUG)
    calls: list[tuple[str, str]] = []
    mock_httpx(monkeypatch, standard_handler(privacy_off=False, calls=calls))
    monkeypatch.setattr(terminal, "_user_systemd", lambda _p: False)
    monkeypatch.setattr(terminal, "POLL_SECONDS", 0.01)

    home = tmp_path / "fresh-home"
    port = free_port()
    running = {"pid": None}
    said: list[str] = []

    async def fake_run_bot(target: Path) -> bool:
        migrate_database(target / "state.db")
        running["pid"] = 9999
        await asyncio.sleep(0.02)
        code = (target / ".claim").read_text().strip()
        assert try_claim(target, load_config(target), 555001, "private", code)
        for _ in range(100):
            if any("Dom is running in this terminal." in line for line in said):
                break
            await asyncio.sleep(0.02)
        return False

    answers = iter([
        "OpenRouter",  # chat provider
        "",            # chat model default
        "Asia/Singapore", "", "Central", "1.35", "103.82",  # basics: tz, country (auto SG), place, lat, lon
        "23:30-07:30",  # sleep
        "Buddy",        # persona name
        "1.0", "30",    # spend caps
        "local", str(port),  # dashboard mode + port
        "y",            # run Dom in this terminal
    ])
    secrets = iter([BOT_TOKEN, OR_KEY])

    code = terminal.run_setup(
        home, module=None, offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: running["pid"], run_bot=fake_run_bot,
        ask=lambda _p: next(answers), ask_secret=lambda _p: next(secrets), say=said.append, tty=True,
    )
    output = "\n".join(said)
    logs = "\n".join(record.getMessage() for record in caplog.records)

    assert code == 0, output
    assert (home / "config.toml").is_file()
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600
    env = _read_dotenv(home / ".env")
    assert env["TELEGRAM_BOT_TOKEN"] == BOT_TOKEN
    assert env["OPENROUTER_API_KEY"] == OR_KEY
    assert len(env[TOKEN_ENV]) >= 32

    cfg = load_config(home)
    assert cfg.owner_id == 555001
    assert cfg.timezone == "Asia/Singapore"
    assert cfg.world.country == "SG"
    assert cfg.world.place == "Central"
    assert cfg.daily_spend_cap_usd == 1.0
    assert cfg.monthly_spend_cap_usd == 30.0
    assert cfg.leak_check is True
    assert not cfg.desktop_hosts
    assert cfg.web.enabled is True and cfg.web.bind == "127.0.0.1" and cfg.web.port == port
    assert 'name: Buddy' in (home / "SOUL.md").read_text()
    assert 'sleep: "23:30-07:30"' in (home / "memory/HABITS.md").read_text()
    assert not (home / ".claim").exists()

    # First backup created in sibling backups folder.
    backups = list((tmp_path / "backups").glob("dom-*.tar.gz"))
    assert len(backups) == 1
    assert "First backup:" in output
    assert "Claimed." in output
    assert ("https://t.me/" + "demo_dom_bot") in output
    assert output.count("Group privacy is on.") == 1
    assert "Singapore local pack" in output

    # Paid probe calls attributed in usage table.
    with sqlite3.connect(home / "state.db") as db:
        rows = db.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
    assert rows >= 1

    # Zero secret leakage in stdout or logs.
    for secret in (BOT_TOKEN, OR_KEY, env[TOKEN_ENV]):
        assert secret not in output
        assert secret not in logs
        assert secret not in (home / "config.toml").read_text()


def test_second_identical_run_changes_no_bytes(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    mock_httpx(monkeypatch, standard_handler(privacy_off=True))
    monkeypatch.setattr(terminal, "_user_systemd", lambda _p: False)

    home = tmp_path / "idem-home"
    port = free_port()

    def run_once(extra_secrets=()):
        answers = iter([
            "OpenRouter", "",
            "UTC", "", "",
            "23:59-07:30",
            "Dom",
            "1.0", "0",
            "local", str(port),
            "n",  # do not start Dom yet
        ])
        sec = iter(extra_secrets)
        said: list[str] = []
        rc = terminal.run_setup(
            home, module=None, offline=False, new_claim_code=False, studio_path=None, studio_url="",
            running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
            ask=lambda _p: next(answers), ask_secret=lambda _p: next(sec), say=said.append, tty=True,
        )
        assert rc == 0, "\n".join(said)
        return "\n".join(said)

    run_once([BOT_TOKEN, OR_KEY])
    tracked = ("config.toml", ".env", "SOUL.md", "memory/HABITS.md", ".claim")
    before = {name: (home / name).read_bytes() for name in tracked}

    # On the second run (still unclaimed), secrets already in .env are NOT asked again; dashboard defaults to "keep".
    answers_second = iter([
        "OpenRouter", "",
        "UTC", "", "",
        "23:59-07:30",
        "Dom",
        "1.0", "0",
        "keep",
        "n",
    ])
    said2: list[str] = []
    rc2 = terminal.run_setup(
        home, module=None, offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers_second),
        ask_secret=lambda _p: pytest.fail("already-set secret should not be re-prompted"),
        say=said2.append, tty=True,
    )
    assert rc2 == 0, "\n".join(said2)
    after = {name: (home / name).read_bytes() for name in tracked}
    assert after == before

    # Even explicitly re-choosing "local" on the same port changes no bytes.
    ctx = ctx_for(home)
    assert DASHBOARD.apply(ctx, {"mode": "local", "port": str(port)}).changed is False
    assert (home / "config.toml").read_bytes() == before["config.toml"]
    assert (home / ".env").read_bytes() == before[".env"]


def test_claimed_home_summary_and_exit_changes_no_bytes(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "claimed-home"
    init_home(home, "UTC")
    save_owner(home, 1001)
    (home / ".env").write_text(f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nOPENROUTER_API_KEY={OR_KEY}\n")
    (home / ".env").chmod(0o600)
    before = (home / "config.toml").read_bytes()

    said: list[str] = []
    rc = terminal.run_setup(
        home, module=None, offline=True, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: "", ask_secret=lambda _p: pytest.fail("should not ask"), say=said.append, tty=True,
    )
    out = "\n".join(said)
    assert rc == 0
    assert "Telegram: Set up" in out
    assert "Owner: Set up" in out
    assert (home / "config.toml").read_bytes() == before


def test_probe_error_with_token_in_url_never_leaks_and_saves_nothing(tmp_path, monkeypatch, caplog):
    clear_secret_env(monkeypatch)
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    mock_httpx(monkeypatch, standard_handler(fail_host="api.telegram.org"))

    home = tmp_path / "fail-home"
    init_home(home, "UTC")
    said: list[str] = []
    rc = terminal.run_setup(
        home, module="telegram", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: "", ask_secret=lambda _p: BOT_TOKEN, say=said.append, tty=True,
    )
    out = "\n".join(said)
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert rc == 1
    assert BOT_TOKEN not in out
    assert BOT_TOKEN not in logs
    assert not (home / ".env").exists()


def test_non_tty_secret_prompts_refuse_and_exported_env_is_accepted_without_echo(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    mock_httpx(monkeypatch, standard_handler(privacy_off=True))
    home = tmp_path / "nontty-home"
    init_home(home, "UTC")

    # Without a TTY and without exported env, secret step refuses.
    said: list[str] = []
    rc = terminal.run_setup(
        home, module="telegram", offline=True, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: "", ask_secret=lambda _p: pytest.fail("must not prompt without tty"),
        say=said.append, tty=False,
    )
    assert rc == 1
    assert "hidden terminal prompt" in "\n".join(said)
    assert not (home / ".env").exists()

    # With TELEGRAM_BOT_TOKEN exported in the environment, non-TTY accepts and saves it without echoing it.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    said.clear()
    rc = terminal.run_setup(
        home, module="telegram", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: "", ask_secret=lambda _p: pytest.fail("must not prompt when exported"),
        say=said.append, tty=False,
    )
    out = "\n".join(said)
    assert rc == 0
    assert BOT_TOKEN not in out
    assert _read_dotenv(home / ".env")["TELEGRAM_BOT_TOKEN"] == BOT_TOKEN
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600


def test_shape_checks_run_before_any_http_request_and_failed_probe_saves_nothing(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "shape-home"
    init_home(home, "UTC")
    requests_made: list[str] = []

    def no_network(request: httpx.Request) -> httpx.Response:
        requests_made.append(str(request.url))
        return httpx.Response(500)

    async def check_shapes():
        async with httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as http:
            ctx = ctx_for(home, http=http)
            # API key pasted into bot token field.
            r1 = await TELEGRAM.test(ctx, {"token": OR_KEY})
            assert r1.status == "fail" and "BotFather" in r1.detail
            # Bot token pasted into OpenRouter key field.
            r2 = await OPENROUTER.test(ctx, {"key": BOT_TOKEN})
            assert r2.status == "fail" and "bot token" in r2.detail
            # Secret pasted into a non-secret field (model ID).
            r3 = await CHAT.test(ctx, {"provider": "OpenRouter", "model": OR_KEY})
            assert r3.status == "fail" and "hidden credential field" in r3.detail
            # Non-local URL for local server.
            r4 = await CHAT.test(ctx, {"provider": "local", "url": "https://example.com/v1", "model": "llama", "auth": "no"})
            assert r4.status == "fail" and "local, private or tailnet" in r4.detail
            # Bad Google client ID shape.
            (home / "config.toml").write_text(
                (home / "config.toml").read_text().replace(
                    '[web]\nenabled = false', '[web]\nenabled = true',
                ).replace('public_url = ""', 'public_url = "https://dom.example.test"')
            )
            ctx_web = ctx_for(home, http=http)
            r5 = await GOOGLE.test(ctx_web, {"client_id": "not-google-id", "client_secret": GOOGLE_SECRET})
            assert r5.status == "fail" and ".apps.googleusercontent.com" in r5.detail

    asyncio.run(check_shapes())
    assert requests_made == []
    assert not (home / ".env").exists()


def test_bot_token_change_refused_while_running_and_requires_yes_when_bot_id_changes(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    mock_httpx(monkeypatch, standard_handler(privacy_off=True))
    home = tmp_path / "bot-change-home"
    init_home(home, "UTC")
    (home / ".env").write_text(f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\n")
    (home / ".env").chmod(0o600)

    # While running: refused with zero writes.
    said: list[str] = []
    answers = iter(["y"])
    rc = terminal.run_setup(
        home, module="telegram", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: 4242, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers), ask_secret=lambda _p: OTHER_BOT_TOKEN, say=said.append, tty=True,
    )
    assert rc == 1
    assert "Stop Dom" in "\n".join(said)
    assert _read_dotenv(home / ".env")["TELEGRAM_BOT_TOKEN"] == BOT_TOKEN

    # While stopped, declining confirmation keeps old token (offline too).
    said.clear()
    answers = iter(["y", "no"])
    rc = terminal.run_setup(
        home, module="telegram", offline=True, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers), ask_secret=lambda _p: OTHER_BOT_TOKEN, say=said.append, tty=True,
    )
    assert rc == 1
    assert _read_dotenv(home / ".env")["TELEGRAM_BOT_TOKEN"] == BOT_TOKEN

    # While stopped, typing "yes" replaces it.
    said.clear()
    answers = iter(["y", "yes"])
    rc = terminal.run_setup(
        home, module="telegram", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers), ask_secret=lambda _p: OTHER_BOT_TOKEN, say=said.append, tty=True,
    )
    assert rc == 0
    assert _read_dotenv(home / ".env")["TELEGRAM_BOT_TOKEN"] == OTHER_BOT_TOKEN


def test_claim_code_rules(tmp_path):
    home = tmp_path / "claim-home"
    assert prepare_home(home) is True
    first_code = (home / ".claim").read_text()
    assert stat.S_IMODE((home / ".claim").stat().st_mode) == 0o600

    # Re-run while unclaimed keeps the same code.
    assert prepare_home(home) is False
    assert (home / ".claim").read_text() == first_code

    # --new-claim-code while unclaimed replaces it.
    assert prepare_home(home, new_claim_code=True) is False
    second_code = (home / ".claim").read_text()
    assert len(second_code) == 8 and stat.S_IMODE((home / ".claim").stat().st_mode) == 0o600

    # After claim, .claim is gone and --new-claim-code never creates a new one.
    assert try_claim(home, load_config(home), 777, "private", second_code) is True
    assert not (home / ".claim").exists()
    assert prepare_home(home, new_claim_code=True) is False
    assert not (home / ".claim").exists()

    # Terminal --new-claim-code on a claimed home prints an explicit one-line notice.
    said: list[str] = []
    rc = terminal.run_setup(
        home, module=None, offline=True, new_claim_code=True, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: "", ask_secret=lambda _p: pytest.fail("should not ask"), say=said.append, tty=True,
    )
    assert rc == 0
    assert "already claimed; the claim code is unchanged" in "\n".join(said)
    assert not (home / ".claim").exists()


def test_zdr_notice_prints_once_for_non_openrouter_cloud_and_never_for_openrouter(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    mock_httpx(monkeypatch, standard_handler(privacy_off=True))
    home = tmp_path / "zdr-home"
    init_home(home, "UTC")
    (home / ".env").write_text(f"OPENROUTER_API_KEY={OR_KEY}\n")
    (home / ".env").chmod(0o600)

    # OpenRouter chat: no ZDR notice.
    said: list[str] = []
    answers = iter(["n", "OpenRouter", ""])
    rc = terminal.run_setup(
        home, module="models", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers), ask_secret=lambda _p: pytest.fail("unexpected secret"), say=said.append, tty=True,
    )
    assert rc == 0
    assert ZDR_RECOMMENDATION not in "\n".join(said)

    # Non-OpenRouter cloud (DeepSeek): ZDR notice prints once, key saved to .env, never printed.
    said.clear()
    answers = iter(["n", "DeepSeek", "deepseek-flash"])
    rc = terminal.run_setup(
        home, module="models", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers), ask_secret=lambda _p: DEEPSEEK_KEY, say=said.append, tty=True,
    )
    out = "\n".join(said)
    assert rc == 0
    assert out.count(ZDR_RECOMMENDATION) == 1
    assert DEEPSEEK_KEY not in out
    assert _read_dotenv(home / ".env")["DEEPSEEK_API_KEY"] == DEEPSEEK_KEY
    assert load_config(home).models["chat"].base_url == "https://api.deepseek.com"


def test_offline_mode_makes_zero_network_calls_and_marks_untested(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)

    def no_http(*args, **kwargs):
        pytest.fail("offline setup must never create an HTTP client")

    monkeypatch.setattr(httpx, "AsyncClient", no_http)
    home = tmp_path / "offline-home"
    port = free_port()
    answers = iter([
        "DeepSeek", "deepseek-flash",
        "UTC", "", "",
        "23:59-07:30",
        "Dom",
        "1.0", "0",
        "local", str(port),
    ])
    secrets = iter([BOT_TOKEN, OR_KEY, DEEPSEEK_KEY])
    said: list[str] = []
    rc = terminal.run_setup(
        home, module=None, offline=True, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers), ask_secret=lambda _p: next(secrets), say=said.append, tty=True,
    )
    out = "\n".join(said)
    assert rc == 0
    assert "untested" in out.lower()
    assert out.count(ZDR_RECOMMENDATION) == 1
    assert load_config(home).web.enabled is True
    for s in (BOT_TOKEN, OR_KEY, DEEPSEEK_KEY):
        assert s not in out


def test_dashboard_local_access_and_turn_off(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "dash-home"
    init_home(home, "UTC")

    # Busy port is rejected before saving.
    with socket.create_server(("127.0.0.1", 0)) as busy:
        busy_port = busy.getsockname()[1]
        res = asyncio.run(DASHBOARD.test(ctx_for(home), {"mode": "local", "port": str(busy_port)}))
        assert res.status == "fail" and "unavailable" in res.detail

    # Local mode enables loopback and creates a >=32 char DOM_DASHBOARD_TOKEN.
    port = free_port()
    changes = DASHBOARD.apply(ctx_for(home), {"mode": "local", "port": str(port)})
    assert changes.changed is True
    assert load_config(home).web.enabled is True
    assert len(_read_dotenv(home / ".env")[TOKEN_ENV]) >= 32

    # Cloudflare Access probe checks JWKS keys.
    async def run_access():
        async with httpx.AsyncClient(transport=httpx.MockTransport(standard_handler())) as http:
            values = {
                "mode": "access", "port": str(port), "team": "exampleteam", "audience": "aud-123",
                "public_url": "https://dom.example.test", "emails": "owner@example.test", "bind": "127.0.0.1",
            }
            result = await DASHBOARD.test(ctx_for(home, http=http), values)
            assert result.status == "ok"
            assert DASHBOARD.apply(ctx_for(home, http=http), values).changed is True

    asyncio.run(run_access())
    cfg = load_config(home)
    assert cfg.web.access_team == "exampleteam" and cfg.web.public_url == "https://dom.example.test"

    # Switching from Access to "local" preserves public_url and access_emails while clearing mutually exclusive Access auth.
    from dom.web.auth import Auth

    assert DASHBOARD.apply(ctx_for(home), {"mode": "local", "port": str(port)}).changed is True
    local_cfg = load_config(home)
    assert local_cfg.web.enabled is True
    assert local_cfg.web.bind == "127.0.0.1"
    assert local_cfg.web.port == port
    assert local_cfg.web.dev_token_env == TOKEN_ENV
    assert local_cfg.web.public_url == "https://dom.example.test"
    assert local_cfg.web.access_emails == ["owner@example.test"]
    assert local_cfg.web.access_team == "" and local_cfg.web.access_aud == ""
    Auth(local_cfg)

    # Dashboard step is restricted to cli + web_setup (never offered on the normal authenticated dashboard).
    assert DASHBOARD.surfaces == WEB_SETUP
    assert asyncio.run(DASHBOARD.test(ctx_for(home, surface="web"), {"mode": "off"})).status == "fail"
    with pytest.raises(SetupError):
        DASHBOARD.apply(ctx_for(home, surface="web"), {"mode": "off"})
    assert DASHBOARD.apply(ctx_for(home, surface="web_setup"), {"mode": "off"}).changed is True
    assert load_config(home).web.enabled is False
    # Calling off again is a byte-identical no-op.
    assert DASHBOARD.apply(ctx_for(home), {"mode": "off"}).changed is False


def test_search_module_searxng_403_hint_and_tavily_save(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "search-home"
    init_home(home, "UTC")
    (home / ".env").write_text(f"OPENROUTER_API_KEY={OR_KEY}\n")

    def searxng_403(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden")

    async def check_searxng():
        async with httpx.AsyncClient(transport=httpx.MockTransport(searxng_403)) as http:
            res = await SEARCH.test(ctx_for(home, http=http), {"provider": "searxng", "url": "http://127.0.0.1:8888"})
            assert res.status == "fail" and "formats: [html, json]" in res.detail

    asyncio.run(check_searxng())
    assert load_config(home).models["search"].provider == "openrouter"  # untouched after failed probe

    # Switch to Tavily and verify key + config written.
    async def switch_tavily():
        async with httpx.AsyncClient(transport=httpx.MockTransport(standard_handler())) as http:
            values = {"provider": "tavily", "key": TAVILY_KEY}
            res = await SEARCH.test(ctx_for(home, http=http), values)
            assert res.status == "ok"
            assert SEARCH.apply(ctx_for(home, http=http), values).changed is True

    asyncio.run(switch_tavily())
    assert load_config(home).models["search"].provider == "tavily"
    assert _read_dotenv(home / ".env")["TAVILY_API_KEY"] == TAVILY_KEY


def test_google_module_requires_https_public_url_and_cli_surface(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "google-home"
    init_home(home, "UTC")

    # Without HTTPS public_url: fails before prompting.
    said: list[str] = []
    rc = terminal.run_setup(
        home, module="google", offline=True, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: pytest.fail("must fail before asking"),
        ask_secret=lambda _p: pytest.fail("must fail before asking"),
        say=said.append, tty=True,
    )
    assert rc == 1
    assert "HTTPS public URL" in "\n".join(said)

    # Surface enforcement: web and web_setup cannot run GOOGLE; web cannot run TELEGRAM.
    with pytest.raises(SetupError):
        GOOGLE.apply(ctx_for(home, surface="web"), {"client_id": GOOGLE_ID, "client_secret": GOOGLE_SECRET})
    with pytest.raises(SetupError):
        TELEGRAM.apply(ctx_for(home, surface="web"), {"token": BOT_TOKEN})

    # Enable dashboard with HTTPS public_url, then configure Google in CLI.
    (home / "config.toml").write_text(
        (home / "config.toml").read_text()
        .replace("[web]\nenabled = false", "[web]\nenabled = true")
        .replace('public_url = ""', 'public_url = "https://dom.example.test"')
    )
    secrets = iter([GOOGLE_ID, GOOGLE_SECRET])
    said.clear()
    rc = terminal.run_setup(
        home, module="google", offline=True, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: "", ask_secret=lambda _p: next(secrets), say=said.append, tty=True,
    )
    out = "\n".join(said)
    assert rc == 0
    assert "https://dom.example.test/api/integrations/google/callback" in out
    assert GOOGLE_ID not in out and GOOGLE_SECRET not in out
    env = _read_dotenv(home / ".env")
    assert env["GOOGLE_CLIENT_ID"] == GOOGLE_ID and env["GOOGLE_CLIENT_SECRET"] == GOOGLE_SECRET
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600


def test_cli_setup_flags_init_text_and_studio_backcompat(tmp_path, monkeypatch, capsys):
    clear_secret_env(monkeypatch)
    home = tmp_path / "cli-home"

    # dom init mentions dom setup.
    assert cli.main(["init", str(home), "--timezone", "UTC"]) == 0
    init_out = capsys.readouterr().out
    assert f"dom setup {home}" in init_out

    # --studio with a non-studio module is refused.
    assert cli.main(["setup", str(home), "basics", "--studio", "apis"]) == 1
    assert "studio module" in capsys.readouterr().out

    # dom setup <home> studio --studio apis works too.
    assert cli.main(["setup", str(home), "studio", "--studio", "apis", "--offline"]) == 0
    out = capsys.readouterr().out
    assert out.count(ZDR_RECOMMENDATION) == 1
    assert not load_config(home).studio.enabled and load_config(home).studio.voice_fallbacks


def test_edit_config_detects_concurrent_change_and_sleep_handles_missing_habits(tmp_path):
    home = tmp_path / "race-home"
    init_home(home, "UTC")
    stale = load_config(home)
    save_owner(home, 123)
    with pytest.raises(SetupError, match="changed during setup"):
        edit_config(home, lambda doc: doc.__setitem__("timezone", "Asia/Singapore"), expected=stale)

    # Missing memory/HABITS.md does not crash SLEEP step.
    (home / "memory/HABITS.md").unlink()
    ctx = ctx_for(home)
    assert SLEEP.apply(ctx, {"sleep": "23:59-07:30"}).changed is False
    assert SLEEP.apply(ctx, {"sleep": "23:00-07:00"}).changed is True
    assert 'sleep: "23:00-07:00"' in (home / "memory/HABITS.md").read_text()


def test_step_fields_and_state_never_expose_secrets(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "state-home"
    init_home(home, "UTC")
    (home / ".env").write_text(
        f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nOPENROUTER_API_KEY={OR_KEY}\n"
        f"GOOGLE_CLIENT_ID={GOOGLE_ID}\nGOOGLE_CLIENT_SECRET={GOOGLE_SECRET}\n"
        f"STUDIO_TOKEN={STUDIO_TOKEN}\n"
    )
    (home / ".env").chmod(0o600)
    ctx = ctx_for(home)
    for step in (TELEGRAM, OPENROUTER, CHAT, JEV, BASICS, SLEEP, PERSONA, SPEND, DASHBOARD, BACKUPS, SEARCH, GOOGLE, STUDIO):
        state = step.current(ctx)
        fields = step.fields(ctx)
        blob = repr(state) + repr(fields)
        for secret in ALL_SECRETS:
            assert secret not in blob


def test_registry_modules_and_cli_modules_are_consistent():
    assert set(CLI_MODULES) == {"telegram", "models", "basics", "persona", "spend", "dashboard", "backups", "search", "google", "studio"}
    for module in REGISTRY.values():
        assert module.id
        if module.steps:
            assert module.command == f"dom setup <home> {module.id}"


def test_chat_zdr_refusal_and_spend_cap_block_save_and_probe(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "zdr-cap-home"
    init_home(home, "UTC")
    (home / ".env").write_text(f"OPENROUTER_API_KEY={OR_KEY}\n")
    (home / ".env").chmod(0o600)

    # ZDR refusal from OpenRouter returns ZDR hint and saves nothing.
    def zdr_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "No endpoints found matching your data policy (ZDR)"}})

    async def check_zdr():
        async with httpx.AsyncClient(transport=httpx.MockTransport(zdr_fail)) as http:
            res = await CHAT.test(ctx_for(home, http=http), {"provider": "OpenRouter", "model": "some/non-zdr-model"})
            assert res.status == "fail" and "zero data retention" in res.detail

    asyncio.run(check_zdr())
    assert load_config(home).models["chat"].model != "some/non-zdr-model"

    # Spend cap already reached stops probe before making an HTTP request.
    (home / "config.toml").write_text(
        (home / "config.toml").read_text().replace("daily_spend_cap_usd = 1.0", "daily_spend_cap_usd = 0.01")
    )
    migrate_database(home / "state.db")
    with sqlite3.connect(home / "state.db") as db:
        db.execute(
            "INSERT INTO usage (at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, cost_estimated) "
            "VALUES (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), 'chat', 'test', 'openrouter.ai', NULL, 10, 5, 0.05, 0, 0)"
        )

    called: list[str] = []

    def must_not_call(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async def check_cap():
        async with httpx.AsyncClient(transport=httpx.MockTransport(must_not_call)) as http:
            res = await CHAT.test(ctx_for(home, http=http), {"provider": "OpenRouter", "model": "deepseek/deepseek-v4.1-flash-1017"})
            assert res.status == "fail" and "spend cap" in res.detail

    asyncio.run(check_cap())
    assert called == []


def test_basics_place_coordinates_and_studio_cloud_probe_tailscale_notice(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "place-studio-home"
    init_home(home, "UTC")

    # Place without coordinates is rejected.
    res = asyncio.run(BASICS.test(ctx_for(home), {"timezone": "UTC", "country": "", "place": "Central", "latitude": "", "longitude": ""}))
    assert res.status == "fail"

    # Place with coordinates saves cleanly, and clearing place clears coordinates too.
    assert BASICS.apply(ctx_for(home), {"timezone": "UTC", "country": "SG", "place": "Central", "latitude": "1.35", "longitude": "103.82"}).changed is True
    assert load_config(home).world.configured is True
    assert BASICS.apply(ctx_for(home), {"timezone": "UTC", "country": "SG", "place": ""}).changed is True
    assert load_config(home).world.configured is False

    # Cloud studio online probe succeeds, prints Tailscale and ZDR notices once, and never leaks token.
    mock_httpx(monkeypatch, standard_handler())
    said: list[str] = []
    answers = iter(["cloud", "http://gpu.example.test:8080"])
    rc = terminal.run_setup(
        home, module="studio", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: next(answers), ask_secret=lambda _p: STUDIO_TOKEN, say=said.append, tty=True,
    )
    out = "\n".join(said)
    assert rc == 0, out
    assert out.count(ZDR_RECOMMENDATION) == 1
    assert out.count(STUDIO_NOTE_TAILSCALE) == 1
    assert STUDIO_TOKEN not in out
    assert _read_dotenv(home / ".env")["STUDIO_TOKEN"] == STUDIO_TOKEN

