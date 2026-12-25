"""Onboarding step engine, terminal flow, module steps, and safety invariants (PR 1)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import sqlite3
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from dom import cli, doctor, setup
from dom.claim import try_claim, write_claim_code
from dom.config import WorldConfig, _read_dotenv, load_config, save_owner
from dom.home import init_home
from dom.onboarding import terminal, web as web_onboarding
from dom.onboarding.engine import WEB_SETUP, Context, SetupError, edit_config, validate_secret
from dom.onboarding.modules import CLI_MODULES, REGISTRY
from dom.onboarding.notices import STUDIO_NOTE_TAILSCALE, ZDR_RECOMMENDATION
from dom.onboarding.steps.basics import BASICS, PERSONA, SLEEP, SPEND
from dom.onboarding.steps.credentials import TELEGRAM, prepare_home
from dom.onboarding.steps.dashboard import DASHBOARD, DEFAULT_PORT, TOKEN_ENV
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
        for _ in range(1500):  # the finish can take seconds on a busy machine; this ends as soon as it is there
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

    # On the second run (still unclaimed), everything is already set: it shows that and asks only once.
    answers_second = iter(["n", "n"])  # change anything? no. run Dom here? no.
    said2: list[str] = []
    prompts2: list[str] = []

    def ask_second(prompt):
        prompts2.append(prompt)
        return next(answers_second)

    rc2 = terminal.run_setup(
        home, module=None, offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=ask_second,
        ask_secret=lambda _p: pytest.fail("already-set secret should not be re-prompted"),
        say=said2.append, tty=True,
    )
    assert rc2 == 0, "\n".join(said2)
    assert prompts2 == ["Change anything? [y/N] ", "Run Dom in this terminal? [Y/n] "]
    assert "Chat model: already set" in "\n".join(said2)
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
    pasted = iter([BOT_TOKEN, BOT_TOKEN])

    def paste_twice_then_give_up(_prompt: str) -> str:
        if (token := next(pasted, None)) is None:
            raise KeyboardInterrupt
        return token

    rc = terminal.run_setup(
        home, module="telegram", offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: None, run_bot=lambda _p: asyncio.sleep(0),
        ask=lambda _p: "", ask_secret=paste_twice_then_give_up, say=said.append, tty=True,
    )
    out = "\n".join(said)
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert rc == 130
    assert out.count("Telegram refused the check") == 2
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


def test_search_defaults_to_openrouter_and_can_return_to_it(tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    home = tmp_path / "search-default"
    init_home(home, "UTC")
    (home / ".env").write_text(f"OPENROUTER_API_KEY={OR_KEY}\n")
    ctx = ctx_for(home)
    fields = SEARCH.fields(ctx)
    assert fields[0].default == "openrouter" and [choice.value for choice in fields[0].choices][0] == "openrouter"

    async def check(values):
        async with httpx.AsyncClient(transport=httpx.MockTransport(standard_handler())) as http:
            return await SEARCH.test(ctx_for(home, http=http), values)

    assert asyncio.run(check({})).status == "ok"  # the starter route, answered by its default
    before = (home / "config.toml").read_bytes()
    assert SEARCH.apply(ctx, {}).changed is False and (home / "config.toml").read_bytes() == before
    SEARCH.apply(ctx, {"provider": "tavily", "key": TAVILY_KEY})
    assert load_config(home).models["search"].provider == "tavily"
    assert SEARCH.apply(ctx_for(home), {"provider": "openrouter"}).changed is True
    assert load_config(home).models["search"].provider in (None, "openrouter")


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
    assert SLEEP.current(ctx).detail == "sleeps 23:00-07:00"  # /setup labels the range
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
    assert set(CLI_MODULES) == {"telegram", "models", "basics", "persona", "spend", "dashboard", "backups", "search", "google", "studio", "jobs"}
    for module in REGISTRY.values():
        assert module.id
        if module.steps:
            assert module.command == f"dom setup <home> {module.id}"


@pytest.mark.parametrize("page", ["SettingsClassic.svelte", "SettingsNewLook.svelte"])
def test_every_setup_card_opens_a_real_dashboard_page(page):
    """Settings → Setup's Open button goes to `card_href`: a page the app routes (web/src/lib/nav.ts), and a Settings
    section the Settings page opens (`PAGE_SECTIONS`), never an address that falls back to Chat."""
    import re
    from urllib.parse import parse_qs, urlsplit

    web = Path(__file__).resolve().parents[1] / "web" / "src"
    pages = set(re.findall(r'href: "(/app[^"?]*)"', (web / "lib" / "nav.ts").read_text()))
    sections = re.search(r"PAGE_SECTIONS = \[([^\]]*)\]", (web / "lib" / "components" / "settings" / page).read_text())
    assert sections is not None
    settings = set(re.findall(r'"([a-z]+)"', sections.group(1)))
    for module in REGISTRY.values():
        if not module.card_href:
            continue
        link = urlsplit(module.card_href)
        assert link.path in pages, module.id
        if link.path == "/app/system":
            assert set(parse_qs(link.query).get("section", [])) <= settings and link.query, module.id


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

    # Place without coordinates is fine: the weather line stays off. A latitude without a longitude is not.
    res = asyncio.run(BASICS.test(ctx_for(home), {"timezone": "UTC", "country": "", "place": "Central", "latitude": "", "longitude": ""}))
    assert res.status == "ok"
    res = asyncio.run(BASICS.test(ctx_for(home), {"timezone": "UTC", "country": "", "place": "Central", "latitude": "1.3", "longitude": ""}))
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



# ---- review fixes ------------------------------------------------------------------------------------------------


def setup_run(home: Path, *, module: str | None = None, answers=(), pasted=(), tty: bool = True, offline: bool = True,
              run_bot=None, running=lambda _p: None, studio_path: str | None = None, studio_url: str = ""):
    """One `dom setup` with scripted answers; an answer that is an exception is raised. Returns (code, output, prompts)."""
    said: list[str] = []
    prompts: list[str] = []

    def scripted(queue):
        queue = list(queue)

        def ask(prompt: str) -> str:
            prompts.append(prompt)
            assert queue, f"unexpected prompt: {prompt}"
            value = queue.pop(0)
            if isinstance(value, BaseException):
                raise value
            return value

        return ask

    code = terminal.run_setup(
        home, module=module, offline=offline, new_claim_code=False, studio_path=studio_path, studio_url=studio_url,
        running_pid=running, run_bot=run_bot or (lambda _p: pytest.fail("must not start Dom")),
        ask=scripted(answers), ask_secret=scripted(pasted), say=said.append, tty=tty,
    )
    return code, "\n".join(said), prompts


@pytest.fixture
def fresh(tmp_path, monkeypatch) -> Path:
    clear_secret_env(monkeypatch)
    monkeypatch.setattr(terminal, "_user_systemd", lambda _p: False)
    monkeypatch.setattr(terminal, "POLL_SECONDS", 0.01)
    home = tmp_path / "home"
    init_home(home, "UTC")
    return home


def only_start(monkeypatch) -> None:
    """A first run with every question already answered: straight to starting Dom."""
    monkeypatch.setattr(terminal, "FIRST_RUN_STEPS", ())


def claimed_bot(state: dict, then):
    """A stand-in for run(): becomes ready, gets claimed, waits until setup says Dom is running, then calls `then`."""

    async def bot(home: Path) -> bool:
        state["pid"] = 4242
        assert try_claim(home, load_config(home), 555001, "private", (home / ".claim").read_text().strip())
        while not any("Dom is running in this terminal." in line for line in state["said"]):
            await asyncio.sleep(0.01)
        return await then()

    return bot


def start_here(home: Path, state: dict, run_bot) -> int:
    return terminal.run_setup(
        home, module=None, offline=False, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _p: state["pid"], run_bot=run_bot,
        ask=lambda _p: "", ask_secret=lambda _p: pytest.fail("no secrets"), say=state["said"].append, tty=True,
    )


def test_setups_own_run_logs_like_dom_run(fresh, monkeypatch):
    order: list = []
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: order.append(kwargs["level"]))

    async def fake_run(home: Path) -> bool:
        order.append("run")
        return False

    monkeypatch.setattr(cli, "run", fake_run)
    passed: dict = {}
    monkeypatch.setattr(cli.onboarding_terminal, "run_setup", lambda _home, **kwargs: passed.update(kwargs) or 0)
    assert cli.main(["setup", str(fresh)]) == 0
    assert order == []  # the wizard itself stays quiet
    asyncio.run(passed["run_bot"](fresh))
    assert order == [logging.INFO, "run"]


@pytest.mark.parametrize(("old", "new", "reason"), [
    ("[models.chat]", "[models.unused]", "needs a [models.chat] section"),
    ("[web]\nenabled = false", "[web]\nenabled = true", "Dashboard auth needs access_team"),
])
def test_foreground_run_shows_runs_own_reason(fresh, monkeypatch, old, new, reason):
    only_start(monkeypatch)
    config = (fresh / "config.toml").read_text()
    assert old in config
    (fresh / "config.toml").write_text(config.replace(old, new))
    if old == "[models.chat]":
        assert "chat" not in load_config(fresh).models
    code, out, _ = setup_run(fresh, offline=False, answers=[""], run_bot=cli.run)
    assert code == 1, out
    assert "Setup stopped: Dom could not run:" in out and reason in out


def test_foreground_error_reason_is_redacted(fresh, monkeypatch):
    only_start(monkeypatch)
    (fresh / ".env").write_text(f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\n")

    async def boom(_home: Path) -> bool:
        raise RuntimeError(f"no route to https://api.telegram.org/bot{BOT_TOKEN}/getMe")

    code, out, _ = setup_run(fresh, offline=False, answers=[""], run_bot=boom)
    assert code == 1 and "RuntimeError: no route to" in out
    assert BOT_TOKEN not in out


def test_first_run_dashboard_gets_its_own_port_and_says_how_to_open_it(fresh):
    ctx = ctx_for(fresh, first_run=True)
    port = next(f for f in DASHBOARD.fields(ctx, {"mode": "local"}) if f.name == "port")
    assert port.default == str(DEFAULT_PORT) and DEFAULT_PORT != 8080
    chosen = free_port()
    detail = DASHBOARD.apply(ctx, {"mode": "local", "port": str(chosen)}).detail
    token = _read_dotenv(fresh / ".env")[TOKEN_ENV]
    assert f"http://127.0.0.1:{chosen}/app" in detail
    assert f"dom dashboard-link {fresh}" in detail and "Bearer" not in detail
    assert token not in detail and "[redacted]" not in detail
    # A port the owner already chose is kept.
    kept = next(f for f in DASHBOARD.fields(ctx_for(fresh), {"mode": "local"}) if f.name == "port")
    assert kept.default == str(chosen)


def test_busy_dashboard_port_is_asked_again(fresh):
    with socket.create_server(("127.0.0.1", 0)) as busy:
        taken, good = busy.getsockname()[1], free_port()
        code, out, _ = setup_run(fresh, module="dashboard", answers=["local", str(taken), "local", str(good)])
    assert code == 0, out
    assert f"Port {taken} on 127.0.0.1 is unavailable" in out
    assert load_config(fresh).web.port == good


def test_studio_and_dashboard_never_share_an_address(fresh):
    def url_field():
        return next(f for f in STUDIO.fields(ctx_for(fresh), {"path": "local"}) if f.name == "url")

    assert url_field().default == "http://127.0.0.1:8080"
    DASHBOARD.apply(ctx_for(fresh), {"mode": "local", "port": str(DEFAULT_PORT)})
    result = asyncio.run(STUDIO.test(ctx_for(fresh), {"path": "local", "url": f"http://localhost:{DEFAULT_PORT}"}, offline=True))
    assert result.status == "fail" and "own dashboard" in result.detail
    # A dashboard already on the studio's usual port: the studio default no longer points at it.
    config = (fresh / "config.toml").read_text().replace(f"port = {DEFAULT_PORT}", "port = 8080")
    (fresh / "config.toml").write_text(config)
    assert url_field().default in (None, "") and "8080" in url_field().label
    # And the dashboard can't move onto a configured studio.
    port = free_port()
    STUDIO.apply(ctx_for(fresh), {"path": "local", "url": f"http://127.0.0.1:{port}"})
    result = asyncio.run(DASHBOARD.test(ctx_for(fresh), {"mode": "local", "port": str(port)}))
    assert result.status == "fail" and "media studio" in result.detail


def test_an_invalid_answer_is_shown_and_asked_again(fresh):
    code, out, prompts = setup_run(fresh, module="basics", answers=[
        "Mars/Base", "", "",  # refused by the step, which asks only for the time zone again
        "Asia/Singapore",
        "99:99", "23:00-07:00",  # then the sleep hours, asked again alone
    ])
    assert code == 0, out
    assert "IANA timezone like" in out and "Try again" in out and "HH:MM-HH:MM" in out
    assert load_config(fresh).timezone == "Asia/Singapore"
    assert 'sleep: "23:00-07:00"' in (fresh / "memory/HABITS.md").read_text()
    # An unknown choice is refused before anything that depends on it is asked.
    code, out, prompts = setup_run(fresh, module="dashboard", answers=["banana", "off"])
    assert code == 0 and "Choose one of the options for Dashboard." in out and len(prompts) == 2


def test_a_retry_can_replace_a_saved_key_the_provider_refuses(fresh, monkeypatch):
    refused, good = "sk-or-v1-" + "dead" * 8, OR_KEY

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == f"Bearer {refused}":
            return httpx.Response(401, json={})
        return standard_handler()(request)

    mock_httpx(monkeypatch, handler)
    (fresh / ".env").write_text(f"OPENROUTER_API_KEY={refused}\n")
    ui = terminal.Terminal(offline=False, ask=lambda _p: "y", ask_secret=lambda _p: good, say=lambda _t: None, tty=True)
    ui.step(ctx_for(fresh), OPENROUTER)
    assert _read_dotenv(fresh / ".env")["OPENROUTER_API_KEY"] == good


def test_retries_are_limited_without_a_terminal_and_stop_when_nothing_was_asked(fresh, monkeypatch):
    code, out, prompts = setup_run(fresh, module="persona", tty=False, answers=["x" * 61] * 3)
    assert code == 1 and len(prompts) == 3 and out.count("up to 60 characters") == 3

    def input_over(_prompt: str) -> str:
        raise EOFError

    said: list[str] = []
    ui = terminal.Terminal(offline=True, ask=input_over, ask_secret=input_over, say=said.append, tty=False)
    config = (fresh / "config.toml").read_text()
    (fresh / "config.toml").write_text('timezone = "Mars/Base"\n' + config.replace('timezone = "UTC"', ""))
    with pytest.raises(SetupError, match="IANA"):
        ui.step(ctx_for(fresh), BASICS)
    assert not any("Try again" in line for line in said)
    # A check with no questions can't be answered differently, even on a terminal.
    mock_httpx(monkeypatch, standard_handler(fail_host="openrouter.ai"))
    ui = terminal.Terminal(offline=False, ask=input_over, ask_secret=input_over, say=said.append, tty=True)
    with pytest.raises(SetupError):
        ui.step(ctx_for(fresh), JEV)


def test_an_unknown_module_in_the_summary_is_asked_again(fresh):
    save_owner(fresh, 1001)
    code, out, prompts = setup_run(fresh, answers=["nonsense", ""])
    assert code == 0 and "Choose a module that supports terminal setup." in out and len(prompts) == 2


@pytest.mark.parametrize("flags", [["--studio", "apis", "--studio-url"], ["--studio-url"]])
def test_studio_url_is_ignored_for_external_apis(fresh, monkeypatch, capsys, flags):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _="": "apis")
    monkeypatch.setattr("getpass.getpass", lambda _="": "")
    assert cli.main(["setup", str(fresh), "studio", "--offline", *flags, "http://localhost:9000"]) == 0
    out = capsys.readouterr().out
    assert "ignored" in out and "unexpected field" not in out
    studio = load_config(fresh).studio
    assert not studio.enabled and studio.base_url == "" and studio.voice_fallbacks


def local_chat_with_placeholder_key(home: Path) -> None:
    CHAT.apply(ctx_for(home), {
        "provider": "local", "url": "http://ollama:11434/v1", "model": "llama", "auth": "yes", "key": "ollama",
    })


def test_a_short_placeholder_key_may_appear_in_a_visible_address(fresh):
    local_chat_with_placeholder_key(fresh)  # typing the key "ollama" used to refuse the address that contains it
    assert load_config(fresh).models["chat"].base_url == "http://ollama:11434/v1"
    # A real saved secret pasted into a visible field is still refused.
    (fresh / ".env").write_text(f"MODEL_API_KEY=ollama\nSTUDIO_TOKEN={STUDIO_TOKEN}\n")
    result = asyncio.run(CHAT.test(ctx_for(fresh), {
        "provider": "local", "url": "http://ollama:11434/v1", "model": f"x-{STUDIO_TOKEN}", "auth": "no",
    }))
    assert result.status == "fail" and "hidden credential field" in result.detail


def test_a_default_that_would_be_redacted_is_not_offered_and_enter_keeps_it(fresh):
    local_chat_with_placeholder_key(fresh)
    (fresh / ".env").write_text((fresh / ".env").read_text() + f"OPENROUTER_API_KEY={OR_KEY}\n")
    url = next(f for f in CHAT.fields(ctx_for(fresh), {"provider": "local"}) if f.name == "url")
    assert url.default is None and url.keeps_current
    before = (fresh / "config.toml").read_bytes()
    code, out, prompts = setup_run(fresh, module="models", answers=[
        "n",  # keep the OpenRouter key (set below)
        "local", "", "", "",  # url, model, auth: Enter on each
        "n",  # keep the local key
    ])
    assert "[redacted]" not in "".join(prompts)
    assert any("Enter keeps it" in prompt for prompt in prompts)
    assert (fresh / "config.toml").read_bytes() == before, out


def test_exported_secret_without_a_terminal_is_announced_only_once_saved(fresh, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    mock_httpx(monkeypatch, standard_handler(fail_host="api.telegram.org"))
    code, out, prompts = setup_run(fresh, module="telegram", tty=False, offline=False)
    assert code == 1 and "Saved the exported" not in out and prompts == [] and not (fresh / ".env").exists()
    mock_httpx(monkeypatch, standard_handler())
    code, out, prompts = setup_run(fresh, module="telegram", tty=False, offline=False)
    assert code == 0 and prompts == []
    assert out.count("Saved the exported TELEGRAM_BOT_TOKEN to .env") == 1 and BOT_TOKEN not in out


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt(), EOFError()])
def test_interrupted_setup_exits_non_zero(fresh, interrupt):
    code, out, _ = setup_run(fresh, module="basics", answers=[interrupt])
    assert code == terminal.INTERRUPTED != 0 and "Setup interrupted" in out


@pytest.mark.parametrize("handles_signals", [True, False])
def test_ctrl_c_after_setup_finished_is_a_normal_stop(fresh, monkeypatch, handles_signals):
    only_start(monkeypatch)
    state: dict = {"pid": None, "said": []}

    async def ctrl_c() -> bool:
        stop = asyncio.Event()
        if handles_signals:  # as aiogram's polling does: the signal asks run() to return
            asyncio.get_running_loop().add_signal_handler(signal.SIGINT, stop.set)
        os.kill(os.getpid(), signal.SIGINT)  # otherwise asyncio.run's own handler cancels the run
        await asyncio.wait_for(stop.wait(), 5)
        return False

    code = start_here(fresh, state, claimed_bot(state, ctrl_c))
    out = "\n".join(state["said"])
    assert code == 0, out
    assert "Dom stopped. Start Dom again with: dom run" in out
    assert "Setup interrupted" not in out and "Setup finished for now" not in out


def test_an_error_after_setup_finished_is_not_called_a_setup_failure(fresh, monkeypatch):
    only_start(monkeypatch)
    state: dict = {"pid": None, "said": []}

    async def crash() -> bool:
        raise RuntimeError("polling died")

    assert start_here(fresh, state, claimed_bot(state, crash)) == 1
    out = "\n".join(state["said"])
    assert "Dom stopped: RuntimeError: polling died" in out and "Setup stopped" not in out


def test_a_stop_before_the_claim_is_not_a_success(fresh, monkeypatch):
    only_start(monkeypatch)

    async def stopped(_home: Path) -> bool:
        return False

    code, out, _ = setup_run(fresh, offline=False, answers=[""], run_bot=stopped)
    assert code == terminal.INTERRUPTED and "stopped before setup could finish" in out


def test_a_slow_first_start_in_the_terminal_is_not_cancelled(fresh, monkeypatch):
    only_start(monkeypatch)
    monkeypatch.setattr(terminal, "START_TIMEOUT", 0)
    state: dict = {"pid": None, "said": []}

    async def done() -> bool:
        return False

    bot = claimed_bot(state, done)

    async def slow(home: Path) -> bool:
        await asyncio.sleep(0.1)
        return await bot(home)

    assert start_here(fresh, state, slow) == 0, state["said"]


@pytest.mark.parametrize(("enabled", "answer", "starts"), [(True, "", False), (True, "y", True), (False, "", True)])
def test_a_failed_service_install_does_not_default_to_a_second_dom(fresh, monkeypatch, enabled, answer, starts):
    only_start(monkeypatch)
    monkeypatch.setattr(terminal, "_user_systemd", lambda _p: True)

    def install(_home, **_kwargs):
        raise subprocess.CalledProcessError(1, "systemctl")

    def systemctl(command, **_kwargs):
        code = 0 if enabled and "is-enabled" in command else 1
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(terminal.service, "install", install)
    monkeypatch.setattr(terminal.subprocess, "run", systemctl)
    ran: list[bool] = []

    async def bot(_home: Path) -> bool:
        ran.append(True)
        return False

    _, out, prompts = setup_run(fresh, offline=False, answers=["y", answer], run_bot=bot)
    assert bool(ran) is starts, out
    assert prompts[-1].endswith("[y/N] " if enabled else "[Y/n] ")
    assert ("second copy" in out) is enabled


def test_switching_to_access_drops_the_local_token(fresh):
    port = free_port()
    DASHBOARD.apply(ctx_for(fresh), {"mode": "local", "port": str(port)})
    assert TOKEN_ENV in _read_dotenv(fresh / ".env")
    (fresh / ".env").write_text((fresh / ".env").read_text() + f"STUDIO_TOKEN={STUDIO_TOKEN}\n")
    changes = DASHBOARD.apply(ctx_for(fresh), {
        "mode": "access", "port": str(port), "team": "exampleteam", "audience": "aud-123",
        "public_url": "https://dom.example.test", "emails": "", "bind": "127.0.0.1",
    })
    env = _read_dotenv(fresh / ".env")
    assert changes.changed and TOKEN_ENV not in env and env["STUDIO_TOKEN"] == STUDIO_TOKEN
    assert stat.S_IMODE((fresh / ".env").stat().st_mode) == 0o600


def test_any_setup_run_tightens_env_permissions(fresh):
    (fresh / ".env").write_text(f"OPENROUTER_API_KEY={OR_KEY}\n")
    (fresh / ".env").chmod(0o644)
    save_owner(fresh, 1001)
    code, _, _ = setup_run(fresh, answers=[""])  # looks at the summary and leaves
    assert code == 0 and stat.S_IMODE((fresh / ".env").stat().st_mode) == 0o600


# --- what a wrong answer says, and which question comes back ---------------------------------------------------------


def test_a_wrong_bot_token_says_what_one_looks_like():
    with pytest.raises(SetupError, match=r"1234567:AA.*digits.*colon.*35"):
        validate_secret("TELEGRAM_BOT_TOKEN", "not-a-token")


def basics_answers(*, place="Singapore", latitude="", longitude="", sleep=None):
    return ["UTC", "", place, *([latitude, longitude] if place else []), *([sleep] if sleep is not None else [])]


def test_blank_coordinates_skip_the_weather_line_and_keep_the_place(fresh):
    code, out, _ = setup_run(fresh, module="basics", answers=basics_answers() + [""])
    assert code == 0, out
    world = load_config(fresh).world
    assert world.place == "Singapore" and world.latitude is None and world.longitude is None
    assert world.configured is False  # the weather line stays off until both are set


def test_coordinates_need_each_other_and_a_place(fresh):
    with pytest.raises(ValueError, match="together"):
        WorldConfig(place="Singapore", latitude=1.29)
    with pytest.raises(ValueError):
        WorldConfig(latitude=1.29, longitude=103.85)
    assert WorldConfig(place="Singapore").configured is False


def test_a_bad_latitude_asks_only_for_the_latitude_again(fresh):
    code, out, prompts = setup_run(fresh, module="basics", answers=basics_answers(latitude="north", longitude="103.85") + ["1.29", ""])
    assert code == 0, out
    assert "Latitude is a number from -90 to 90" in out
    assert len([p for p in prompts if p.startswith("IANA timezone")]) == 1
    assert len([p for p in prompts if p.startswith("Longitude")]) == 1
    assert len([p for p in prompts if p.startswith("Latitude")]) == 2
    assert len([p for p in prompts if p.startswith("Place for the weather line")]) == 1
    world = load_config(fresh).world
    assert (world.latitude, world.longitude) == (1.29, 103.85)


def test_a_longitude_without_a_latitude_asks_only_for_the_missing_half(fresh):
    code, out, prompts = setup_run(fresh, module="basics", answers=basics_answers(longitude="103.85") + ["1.29", ""])
    assert code == 0, out
    assert "latitude too" in out.lower()
    assert len([p for p in prompts if p.startswith("Longitude")]) == 1
    assert len([p for p in prompts if p.startswith("Latitude")]) == 2
    assert load_config(fresh).world.configured


def test_a_bad_timezone_asks_only_for_the_timezone_again(fresh):
    answers = ["Mars/Base", "", "", "UTC", ""]  # tz, country, place, then the timezone again; sleep keeps its default
    code, out, prompts = setup_run(fresh, module="basics", answers=answers)
    assert code == 0, out
    assert "like Asia/Singapore" in out
    assert len([p for p in prompts if p.startswith("IANA timezone")]) == 2
    assert len([p for p in prompts if p.startswith("Place for the weather line")]) == 1


def test_a_bad_sleep_answer_asks_only_that_question_again(fresh):
    code, out, prompts = setup_run(fresh, module="basics", answers=basics_answers(place="", sleep="late") + ["23:00-07:00"])
    assert code == 0, out
    assert len([p for p in prompts if p.startswith("Dom sleeps")]) == 2
    assert len([p for p in prompts if p.startswith("IANA timezone")]) == 1


def test_the_web_wizard_saves_a_place_without_coordinates(fresh):
    result = asyncio.run(web_onboarding.run_apply(
        ctx_for(fresh, surface="web"), "timezone",
        {"timezone": "UTC", "country": "", "place": "Singapore", "latitude": "", "longitude": ""}, confirmed=False, offline=True,
    ))
    assert result["ok"] is True, result
    assert load_config(fresh).world.place == "Singapore"
    bad = asyncio.run(web_onboarding.run_apply(
        ctx_for(fresh, surface="web"), "timezone",
        {"timezone": "UTC", "country": "", "place": "Singapore", "latitude": "north", "longitude": ""}, confirmed=False, offline=True,
    ))
    assert bad["ok"] is False and "Latitude is a number" in bad["detail"]


def test_a_rerun_changes_only_what_is_picked(fresh):
    first = ["OpenRouter", "", "UTC", "", "", "", "Dom", "1.0", "0", "off"]
    code, out, _ = setup_run(fresh, answers=first + ["n"], pasted=[BOT_TOKEN, OR_KEY])
    assert code == 0, out
    code, out, prompts = setup_run(fresh, answers=["y", "Persona", "Buddy", "n", "n"], pasted=[])
    assert code == 0, out
    assert prompts[:3] == ["Change anything? [y/N] ", "Change which? Number or name, Enter to stop: ", "Name [Dom]: "]
    assert "name: Buddy" in (fresh / "SOUL.md").read_text()
    assert not any(p.startswith(("Chat provider", "IANA timezone")) for p in prompts)


def test_a_stopped_first_run_resumes_at_the_question_it_stopped_on(fresh):
    code, out, _ = setup_run(fresh, answers=["OpenRouter", "", KeyboardInterrupt()], pasted=[BOT_TOKEN, OR_KEY])
    assert code == terminal.INTERRUPTED
    code, out, prompts = setup_run(fresh, answers=["UTC", "", "", "", "Dom", "1.0", "0", "off", "n"], pasted=[])
    assert code == 0, out
    assert prompts[0].startswith("IANA timezone")
    assert not any(p.startswith(("Chat provider", "Chat model")) for p in prompts)
    assert "Chat model: already set" in out and "Telegram bot: already set" in out


def test_enter_at_change_which_goes_on_with_the_claim(fresh):
    first = ["OpenRouter", "", "UTC", "", "", "", "Dom", "1.0", "0", "off"]
    setup_run(fresh, answers=first + ["n"], pasted=[BOT_TOKEN, OR_KEY])
    code, out, prompts = setup_run(fresh, answers=["y", ""], pasted=[])  # offline: it goes on to the claim line
    assert code == 0, out
    assert [p[:13] for p in prompts] == ["Change anythi", "Change which?"] and "/claim" in out


def test_the_plugins_module_asks_the_chosen_plugin_runner(tmp_path, monkeypatch):
    home = tmp_path / "plugins-home"
    init_home(home, "UTC")
    ctx = ctx_for(home)
    plugins = REGISTRY["plugins"]

    class Runner:
        def __init__(self, reason):
            self.reason = reason

        def unavailable(self):
            return self.reason

    monkeypatch.setattr(doctor, "choose_runner", lambda *args: Runner(None))
    assert plugins.configured(ctx) is True
    monkeypatch.setattr(doctor, "choose_runner", lambda *args: Runner("No Bubblewrap or Docker here."))
    assert plugins.configured(ctx) is False


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_plugins_are_listed_on_a_mac_too_where_they_run_in_docker(tmp_path, monkeypatch, platform):
    from dataclasses import replace

    from dom.onboarding.modules import module_status
    init_home(tmp_path)
    runner = type("Runner", (), {"unavailable": lambda self: None})()
    monkeypatch.setattr(doctor, "choose_runner", lambda *args: runner)
    ctx = replace(ctx_for(tmp_path), platform=platform)
    assert module_status(REGISTRY["plugins"], ctx, []) == "done"


def test_setup_checklist_labels_models_and_explains_network_plugins(fresh):
    from dom.onboarding import status

    ctx = ctx_for(fresh, surface="web")
    models = status.row(REGISTRY["models"], ctx, [])
    assert f"Chat model: {ctx.config.models['chat'].model}" in models["detail"]
    assert f"Jev: {ctx.config.models['triage'].model}" in models["detail"]
    assert "\nJev:" in models["detail"]
    problem = doctor.Check("warn", "network plugins", "plugin.sandbox", "plugins", "Off: technical reason")
    plugins = status.row(REGISTRY["plugins"], ctx, [problem])
    assert "Plugins that need internet are off" in plugins["detail"]
    assert "technical reason" not in plugins["detail"]
    desktop = doctor.Check("warn", "self-directed work", "self-work", "desktop", "Run sudo dom desktop-setup <home> --yes")
    assert status.row(REGISTRY["desktop"], ctx, [desktop])["command"] == ""


def test_dashboard_reached_through_a_public_address_says_where(fresh):
    """F-11: /setup said "This machine only", then linked a tailnet address. With a public address and no Cloudflare
    Access it names the address too."""
    DASHBOARD.apply(ctx_for(fresh, first_run=True), {"mode": "local", "port": str(free_port())})
    assert DASHBOARD.current(ctx_for(fresh)).detail == "This machine only"
    ctx = ctx_for(fresh)
    ctx = Context(fresh, ctx.config.model_copy(update={"web": ctx.config.web.model_copy(
        update={"public_url": "https://dom.example.com"})}), lambda _p: None)
    assert DASHBOARD.current(ctx).detail == "This machine and dom.example.com"


def test_studio_resave_on_cloud_path_keeps_saved_token(fresh):
    STUDIO.apply(ctx_for(fresh), {"path": "cloud", "url": "https://gpu.example.com", "token": STUDIO_TOKEN})
    assert _read_dotenv(fresh / ".env")["STUDIO_TOKEN"] == STUDIO_TOKEN

    # Re-saving the unchanged cloud address without re-entering the token keeps the saved token.
    resaved = STUDIO.apply(ctx_for(fresh), {"path": "cloud", "url": "https://gpu.example.com"})
    assert resaved.changed is False
    assert _read_dotenv(fresh / ".env")["STUDIO_TOKEN"] == STUDIO_TOKEN

    # Changing the address without a new token is still refused.
    with pytest.raises(SetupError, match="token"):
        STUDIO.apply(ctx_for(fresh), {"path": "cloud", "url": "https://gpu-2.example.com"})
    assert load_config(fresh).studio.base_url == "https://gpu.example.com"

    # A local studio on a custom port defaults to the cloud choice on revisit and must save cleanly too.
    STUDIO.apply(ctx_for(fresh), {"path": "local", "url": "http://localhost:9000", "token": STUDIO_TOKEN})
    kept_default = STUDIO.apply(ctx_for(fresh), {"path": "cloud", "url": "http://localhost:9000"})
    assert kept_default.changed is False
    assert load_config(fresh).studio.base_url == "http://localhost:9000"

    # In `dom setup studio`, declining to replace the saved token finishes cleanly without re-asking.
    code, out, prompts = setup_run(fresh, module="studio", answers=["cloud", "http://localhost:9000", "n", "y"])
    assert code == 0, out
    assert sum("Replace it?" in prompt for prompt in prompts) == 1
    assert _read_dotenv(fresh / ".env")["STUDIO_TOKEN"] == STUDIO_TOKEN


def test_studio_resave_keeps_an_environment_only_token_out_of_dotenv(fresh, monkeypatch):
    STUDIO.apply(ctx_for(fresh), {"path": "cloud", "url": "https://gpu.example.com", "token": STUDIO_TOKEN})
    env = fresh / ".env"
    env.write_text("")
    monkeypatch.setenv("STUDIO_TOKEN", STUDIO_TOKEN)

    resaved = STUDIO.apply(ctx_for(fresh), {"path": "cloud", "url": "https://gpu.example.com"})
    assert resaved.changed is False
    assert env.read_text() == ""
