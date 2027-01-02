import json
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from dom import doctor, guard
from dom.cli import main
from dom.home import MAX_SOUL, init_home
from dom.store.store import TARGET_VERSION, migrate_database

BOT_TOKEN = "12345:test-telegram-secret"
MODEL_KEY = "test-provider-secret"
REAL_SELF_TEST = doctor.PluginRunner.self_test


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    init_home(root, "UTC")
    (root / ".env").write_text(f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nOPENROUTER_API_KEY={MODEL_KEY}\n")
    config = root / "config.toml"
    config.write_text("owner_id = 12345\n" + config.read_text())
    migrate_database(root / "state.db")
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / f"dom-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.tar.gz").touch()
    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda path: SimpleNamespace(free=3_000_000_000))
    monkeypatch.setattr(doctor.PluginRunner, "self_test", lambda self: True)
    monkeypatch.setattr(doctor, "choose_runner", lambda home, store, settings, port: bubblewrap(home))
    return root


def bubblewrap(home, *, present=True):
    runner = doctor.PluginRunner(home=home)
    runner.unavailable = lambda: None if present else "Plugins need Linux and bubblewrap at /usr/bin/bwrap."
    return runner


def change_config(home, old, new):
    config = home / "config.toml"
    config.write_text(config.read_text().replace(old, new))


def test_headlines_need_a_result_list_even_when_ordinary_search_is_ready(home):
    def warnings():
        return [c for c in doctor.collect(home, modules={"search"}) if c.id == "search.news"]

    assert not warnings()  # no location
    config = home / "config.toml"
    config.write_text(config.read_text() + '\n[world]\ncountry = "SG"\nnews = true\n')
    [check] = warnings()
    assert check.status == "warn" and "headlines" in check.detail and "OpenRouter" in check.detail
    assert "SG" not in check.detail and MODEL_KEY not in check.detail
    assert not any(c.id == check.id for c in doctor.collect(home, modules={"jobs"}))
    change_config(home, "news = true", "news = false")
    assert not warnings()
    change_config(home, "news = false", "news = true")
    change_config(home, "[models.search]", '[models.search]\nfallbacks = [{provider="searxng", base_url="http://127.0.0.1:8080"}]')
    assert not warnings()


def test_offline_healthy_and_never_requests_http(home, monkeypatch, capsys):
    def no_http(*args, **kwargs):
        pytest.fail("offline doctor must not create an HTTP client")

    monkeypatch.setattr(doctor.httpx, "AsyncClient", no_http)
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    for label in ("config", "secrets", "owner", "timezone", "SOUL.md", "memory", "state.db",
                  "backups", "disk", "web", "desktop", "plugin runner", "plugin sandbox"):
        assert f"ok {label}:" in out
    assert "warn config:" not in out
    assert BOT_TOKEN not in out and MODEL_KEY not in out


@pytest.mark.parametrize(("old", "new", "label", "status", "hint"), [
    ('timezone = "UTC"', 'timezone = [', "config", "fail", "config.toml"),
    ('timezone = "UTC"', 'timezone = ["hidden-value"]', "config", "fail", "config.toml"),
    ('timezone = "UTC"', 'timezone = "Unusable/Timezone"', "timezone", "fail", "IANA"),
    ("owner_id = 12345\n", "", "owner", "warn", "/claim"),
    ("[models.chat]", "[models.unused]", "config", "fail", "[models.chat]"),
    ("[web]\nenabled = false", "[web]\nenabled = true", "web", "fail", "access_team"),
    ('mode = "off"', 'mode = "local"', "desktop", "fail", "lan_probes"),
    ('mode = "off"', 'mode = "remote"', "desktop", "fail", "URL"),
])
def test_config_diagnostics(home, capsys, old, new, label, status, hint):
    change_config(home, old, new)
    code = main(["doctor", str(home)])
    out = capsys.readouterr().out
    assert code == int(status == "fail")
    assert f"{status} {label}:" in out and hint in out
    assert "hidden-value" not in out


def test_missing_secrets_lists_names_only(home, monkeypatch, capsys):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    (home / ".env").unlink()
    assert main(["doctor", str(home)]) == 1
    out = capsys.readouterr().out
    assert "TELEGRAM_BOT_TOKEN" in out and "OPENROUTER_API_KEY" in out


@pytest.mark.parametrize(("relative", "value"), [
    ("private/NOTES.md", "x" * 2201),
    ("memory/people/100.md", "x" * 1001),
])
def test_oversized_notes_are_a_warning(home, capsys, relative, value):
    # Imported notes often start over their limit and Dom trims them; that is not a broken install.
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)
    main(["doctor", str(home)])
    assert "warn memory:" in capsys.readouterr().out


def test_memory_limits_ignore_tags_and_allow_room_note_growth(home):
    chat = home / "memory/chats/100.md"
    chat.parent.mkdir(parents=True, exist_ok=True)
    chat.write_text("\n".join("- {chat 12345} " + "x" * 30 for _ in range(25)))
    project = home / "memory/projects/example.md"
    project.parent.mkdir(parents=True, exist_ok=True)
    project.write_text("x" * 1500)
    assert doctor._memory(doctor.Home(home, allow_private=True)).status == "ok"


@pytest.mark.parametrize(("relative", "value", "label"), [
    ("SOUL.md", None, "SOUL.md"),
    ("SOUL.md", "x" * (MAX_SOUL + 1), "SOUL.md"),
    ("state.db", "not a database", "state.db"),
])
def test_invalid_files(home, capsys, relative, value, label):
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if value is None:
        path.unlink()
    else:
        path.write_text(value)
    assert main(["doctor", str(home)]) == 1
    assert f"fail {label}:" in capsys.readouterr().out


def test_wrong_db_version_is_reported_without_migrating(home, capsys):
    with sqlite3.connect(home / "state.db") as connection:
        connection.execute(f"PRAGMA user_version={TARGET_VERSION - 1}")
    assert main(["doctor", str(home)]) == 1
    assert f"expected {TARGET_VERSION}" in capsys.readouterr().out
    with sqlite3.connect(home / "state.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (TARGET_VERSION - 1,)


def test_a_newer_db_after_a_rollback_is_a_warning_with_the_next_step(home, capsys):
    with sqlite3.connect(home / "state.db") as connection:
        connection.execute(f"PRAGMA user_version={TARGET_VERSION + 1}")
    main(["doctor", str(home)])
    out = capsys.readouterr().out
    assert "fail state.db" not in out
    assert f"warn state.db: Schema version {TARGET_VERSION + 1} is newer than this release's {TARGET_VERSION}" in out
    assert "restore the pre-update archive" in out


def test_missing_db_is_a_first_run_warning_and_is_not_created(home, capsys):
    (home / "state.db").unlink()
    assert main(["doctor", str(home)]) == 0
    assert "warn state.db:" in capsys.readouterr().out
    assert not (home / "state.db").exists()


@pytest.mark.parametrize(("free", "status", "code"), [
    (2_000_000_000, "ok", 0), (500_000_000, "warn", 0), (499_999_999, "fail", 1),
])
def test_disk_thresholds_and_old_backup(home, monkeypatch, capsys, free, status, code):
    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    archive = next((home.parent / "backups").iterdir())
    os.utime(archive, (0, 0))
    assert main(["doctor", str(home)]) == code
    out = capsys.readouterr().out
    assert f"{status} disk:" in out and "warn backups:" in out


def test_web_dev_token_reuses_auth_and_does_not_print_token(home, capsys):
    change_config(home, "[web]\nenabled = false", "[web]\nenabled = true")
    change_config(home, 'dev_token_env = ""', 'dev_token_env = "DASHBOARD_KEY"')
    token = "private-local-token"
    with (home / ".env").open("a") as env:
        env.write(f"DASHBOARD_KEY={token}\n")
    assert main(["doctor", str(home)]) == 1
    out = capsys.readouterr().out
    assert "fail web:" in out and "32 characters" in out and token not in out


def test_an_unbuilt_dashboard_is_a_warning_with_the_build_step(home, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(doctor.dashboard, "APP_INDEX", tmp_path / "missing" / "index.html")
    main(["doctor", str(home)])
    assert "dashboard:" not in capsys.readouterr().out  # the dashboard is off
    change_config(home, "[web]\nenabled = false", "[web]\nenabled = true")
    main(["doctor", str(home)])
    out = capsys.readouterr().out
    assert "warn dashboard:" in out and "npm run build" in out
    built = tmp_path / "index.html"
    built.write_text("<!doctype html>")
    monkeypatch.setattr(doctor.dashboard, "APP_INDEX", built)
    main(["doctor", str(home)])
    assert "ok dashboard:" in capsys.readouterr().out


def test_local_desktop_and_optional_plugin_warnings(home, monkeypatch, capsys):
    change_config(home, 'mode = "off"', 'mode = "local"')
    change_config(home, "lan_probes = []", 'lan_probes = ["192.0.2.1:443"]')
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(doctor, "choose_runner", lambda home, store, settings, port: bubblewrap(home, present=False))
    assert main(["doctor", str(home)]) == 1
    out = capsys.readouterr().out
    assert "fail desktop:" in out and "Docker" in out
    assert "warn plugin runner:" in out and "warn plugin sandbox:" in out
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(doctor, "choose_runner", lambda home, store, settings, port: bubblewrap(home))
    monkeypatch.setattr(doctor.PluginRunner, "self_test", lambda self: False)
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    assert "ok desktop:" in out and "ok plugin runner: Bubblewrap." in out and "warn plugin sandbox:" in out


def test_doctor_names_the_container_runner_where_there_is_no_bubblewrap(home, monkeypatch, capsys):
    network = [None]

    def container(home, store, settings, port):
        runner = doctor.ContainerRunner(home=home, store=store, settings=settings, web_port=port, docker="/usr/bin/docker")
        runner.unavailable = lambda: None
        runner.self_test = lambda: True
        runner.network_ready = lambda: network[0]
        return runner

    monkeypatch.setattr(doctor, "choose_runner", container)
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    assert "ok plugin runner: Containers:" in out and "ok plugin sandbox: Isolation self-test passed (container)." in out
    assert "ok network plugins:" in out
    network[0] = "the plugin network 'dom-plugins' is missing"
    assert main(["doctor", str(home)]) == 0
    assert "warn network plugins: Off: the plugin network 'dom-plugins' is missing. Offline plugins still work." in \
        capsys.readouterr().out


def test_doctor_on_a_bubblewrap_host_names_where_network_plugins_run(home, monkeypatch, capsys):
    state = {"self_test": True, "network": None}

    def pi(home, store, settings, port):
        runner = bubblewrap(home)
        online = doctor.ContainerRunner(home=home, store=store, settings=settings, web_port=port, docker="/usr/bin/docker")
        online.unavailable = lambda: None
        online.self_test = lambda: state["self_test"]
        online.last_failure = "could not pull the plugin image"
        online.network_ready = lambda: state["network"]
        runner.online = online
        return runner

    monkeypatch.setattr(doctor, "choose_runner", pi)
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    assert "ok plugin runner: Bubblewrap for offline plugins; network plugins in containers" in out
    assert "ok network plugins: Last check from the plugin network: the public test address connects and a public " \
        "name resolves; the lan_probes services, this host, the bridge's gateway, sampled private addresses and the cloud metadata " \
        "address do not answer." in out
    state["network"] = "the plugin network can reach 192.0.2.1:443"
    main(["doctor", str(home)])
    assert "warn network plugins: Off: the plugin network can reach 192.0.2.1:443. Offline plugins still work." in \
        capsys.readouterr().out
    state["self_test"] = False
    main(["doctor", str(home)])
    assert "warn network plugins: Off: could not pull the plugin image. Offline plugins still work." in \
        capsys.readouterr().out
    monkeypatch.setattr(doctor, "choose_runner", lambda home, store, settings, port: bubblewrap(home))
    main(["doctor", str(home)])
    out = capsys.readouterr().out
    assert "ok plugin runner: Bubblewrap." in out
    assert "warn network plugins: Off: network plugins need Docker" in out and "never get this host's own network" in out
    assert "desktop-setup" not in out.split("warn network plugins:")[1].splitlines()[0]  # no Docker: setup can't help


def test_doctor_and_the_setup_status_never_pull_the_plugin_image_on_a_bubblewrap_host(home, monkeypatch, capsys):
    from dom.plugins import container_runner, runner as plugin_runner
    from test_container_runner import NoImage

    trap = NoImage()  # a `docker pull` fails the test
    monkeypatch.setattr(subprocess, "run", trap)
    monkeypatch.setattr(doctor, "choose_runner", container_runner.choose)
    monkeypatch.setattr(doctor.ContainerRunner, "self_test", REAL_SELF_TEST)
    monkeypatch.setattr(container_runner.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(doctor.PluginRunner, "unavailable", lambda self: None)
    monkeypatch.setattr(container_runner.os, "access", lambda path, mode: True)
    plugin_runner._PROBES.clear()
    try:
        command = f"docker pull {container_runner.IMAGE}"
        main(["doctor", str(home)])
        out = capsys.readouterr().out
        assert "ok plugin runner: Bubblewrap for offline plugins" in out
        assert f"warn network plugins: Off: plugin image not present: run {command}." in out
        plugin_runner._PROBES.clear()
        checks = doctor.collect(home, modules={"plugins"})  # what the setup status (dom.onboarding.status) runs
        network, = [check for check in checks if check.name == "network plugins"]
        assert network.status == "warn" and command in network.detail
        assert not any("pull" in call for call in trap.calls)
    finally:
        plugin_runner._PROBES.clear()


def test_remote_desktop_configuration_needs_isolation_confirmation(home, capsys):
    change_config(home, 'mode = "off"', 'mode = "remote"')
    change_config(home, 'url = ""', 'url = "https://desktop.example.org"')
    assert main(["doctor", str(home)]) == 1
    assert "remote_isolation_confirmed" in capsys.readouterr().out
    (home / ".env").write_text((home / ".env").read_text() + "SANDBOX_API_KEY=test-sandbox-secret\n")
    change_config(home, "remote_isolation_confirmed = false", "remote_isolation_confirmed = true")
    assert main(["doctor", str(home)]) == 0
    assert "ok desktop:" in capsys.readouterr().out


def mock_http(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(doctor.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def test_online_probes_use_only_synthetic_data(home, monkeypatch, capsys, caplog):
    caplog.set_level("INFO", logger="httpx")
    path = home / "config.toml"
    path.write_text(path.read_text() + """
[models.chat_fallback]
base_url = "http://localhost:8000/v1"
model = "test-fallback"
""")
    calls = []

    def handler(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        if request.url.host == "api.telegram.org":
            assert BOT_TOKEN in request.url.path
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={"ok": True, "result": {"is_bot": True}})
            assert json.loads(request.content) == {"scope": {"type": "chat", "chat_id": 12345}}
            return httpx.Response(200, json={"ok": True, "result": [{"command": "status"}]})
        if request.url.host == "openrouter.ai":
            assert request.headers["Authorization"] == f"Bearer {MODEL_KEY}"
        if request.url.path.endswith("/decisions"):
            body = json.loads(request.content)
            assert body["state"] == "Health check."
            assert set(body["questions"]["check"]["criteria"]) == {"yes", "no"}
            return httpx.Response(200, json={"answers": {"check": {"type": "choice", "choice": "yes"}}})
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit_remaining": 3.25, "label": MODEL_KEY}})
        body = json.loads(request.content)
        assert body["max_tokens"] == 1
        if request.url.host == "openrouter.ai":
            assert body["provider"] == {"zdr": True}
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    mock_http(monkeypatch, handler)
    assert main(["doctor", str(home), "--online"]) == 0
    out = capsys.readouterr().out
    assert calls.count("completions") == 5 and calls.count("key") == 1
    assert "ok models.chat.fallbacks[0]:" in out and "ok models.drafting:" in out
    assert {"getMe", "getMyCommands", "decisions"} <= set(calls)
    assert "warn Telegram privacy:" in out and "BotFather" in out
    assert "ok Telegram getMyCommands:" in out and "$3.25" in out
    assert BOT_TOKEN not in out + caplog.text and MODEL_KEY not in out + caplog.text


def test_online_reports_failures_without_response_bodies_or_urls(home, monkeypatch, capsys):
    def handler(request):
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {
                "is_bot": True, "can_read_all_group_messages": True, "username": "private-name",
            }})
        if request.url.path.endswith("/getMyCommands"):
            return httpx.Response(200, json={"ok": False, "description": BOT_TOKEN})
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit_remaining": None}})
        if request.url.path.endswith("/decisions"):
            return httpx.Response(200, json={"answers": {}})
        return httpx.Response(401, text=MODEL_KEY)

    mock_http(monkeypatch, handler)
    assert main(["doctor", str(home), "--online"]) == 1
    out = capsys.readouterr().out
    assert "ok Telegram privacy:" in out
    assert "fail Telegram getMyCommands:" in out and "fail models.chat:" in out
    assert "fail models.triage:" in out and "no key spend limit" in out
    assert not any(secret in out for secret in (BOT_TOKEN, MODEL_KEY, "private-name", "https://"))


def test_online_rejected_token(home, monkeypatch, capsys):
    mock_http(monkeypatch, lambda _: httpx.Response(401, text=BOT_TOKEN))
    assert main(["doctor", str(home), "--online"]) == 1
    out = capsys.readouterr().out
    assert "fail Telegram getMe:" in out and BOT_TOKEN not in out


async def test_model_probe_names_a_data_policy_block():
    from dom.config import ModelEndpoint
    from dom.doctor import _model

    def handler(request):
        return httpx.Response(404, json={"error": {"message": "0 endpoints available: ZDR violation (account settings)"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        check = await _model(http, "media", ModelEndpoint(base_url="https://example.org/v1", model="m", api_key_env="K"), "key")
    assert check.status == "fail" and "zero data retention" in check.detail


@pytest.mark.parametrize(("body", "zdr"), [
    ('{"error": {"message": "ZDR violation"}}', True),
    ('{"error": "data policy block"}', True),
    ('{"error": null}', False),
    ('{"error": []}', False),
    ('{"error": {"message": null}}', False),
    ('["service unavailable"]', False),
    ('null', False),
    ('"service unavailable"', False),
    ('service unavailable', False),
    ('provider data policy blocked the request', True),
    ('["Zero Data Retention required"]', True),
])
def test_probe_hint_accepts_different_error_bodies(body, zdr):
    hint = doctor._probe_hint(httpx.Response(403, content=body))
    assert hint.startswith("HTTP 403:")
    assert ("zero data retention" in hint) is zdr


def test_probe_hint_classifies_openrouter_404_no_endpoints_as_zdr():
    hint = doctor._probe_hint(httpx.Response(404, json={"error": {"message": "No endpoints found that can handle the requested parameters."}}))
    assert hint.startswith("HTTP 404:") and "zero data retention" in hint
    other = doctor._probe_hint(httpx.Response(404, json={"error": {"message": "Model not found"}}))
    assert other.startswith("HTTP 404:") and "zero data retention" not in other


@pytest.mark.parametrize("policy", [False, True])
def test_online_probe_hints_redact_provider_text(home, monkeypatch, capsys, policy):
    fake_key = "sk-" + "ExampleFakeKeyOnlyForTests"
    escape = "\x1b[31m"
    reason = "request blocked by data policy" if policy else "request failed"
    message = f"{reason}: {fake_key} {escape}"
    mock_http(monkeypatch, lambda _: httpx.Response(403, json={"error": {"message": message}}))

    assert main(["doctor", str(home), "--online"]) == 1
    out = capsys.readouterr().out
    assert "fail models.chat: HTTP 403:" in out
    assert ("zero data retention" in out) is policy
    assert reason not in out and fake_key not in out and escape not in out


@pytest.mark.parametrize(("name", "value"), [
    ("OPENROUTER_API_KEY", "lowercase_env"),
    ("OPENROUTER_API_KEY", "X" * 65),
    ("OPENROUTER_API_KEY", "sk-or-v1-" + "A" * 32),
    ("OPENROUTER_API_KEY", "tvly-" + "T" * 24),
    ("OPENROUTER_API_KEY", "gsk_" + "B" * 24),
    ("OPENROUTER_API_KEY", "hf_" + "C" * 24),
    ("OPENROUTER_API_KEY", "abcd_" + "D" * 20),
    ("OPENROUTER_API_KEY", "Bearer " + "A" * 24),
    ("OPENROUTER_API_KEY", "123456" + ":" + "B" * 30),
    ("SANDBOX_API_KEY", "X" * 65),
])
def test_doctor_rejects_and_redacts_suspect_api_key_env(home, capsys, name, value):
    change_config(home, f'api_key_env = "{name}"', f"api_key_env = {json.dumps(value)}")
    assert main(["doctor", str(home)]) == 1
    out = capsys.readouterr().out
    assert "api_key_env looks like a secret, not a variable name" in out
    assert value not in out


def test_doctor_does_not_probe_online_with_a_misplaced_secret(home, monkeypatch, capsys):
    fake_secret = "X" * 65
    change_config(home, 'api_key_env = "OPENROUTER_API_KEY"', f'api_key_env = "{fake_secret}"')
    monkeypatch.setattr(doctor.httpx, "AsyncClient", lambda **kwargs: pytest.fail("unexpected HTTP client"))
    assert main(["doctor", str(home), "--online"]) == 1
    assert fake_secret not in capsys.readouterr().out


def test_doctor_warns_about_unknown_config_keys_in_nested_tables(home, capsys):
    path = home / "config.toml"
    path.write_text('time_zone = "unknown-value"\n' + path.read_text() + """
[models.custom]
base_url = "https://example.org/v1"
model = "custom"
api_key_en = "unknown-value"
""")
    change_config(home, "[desktop]\n", '[desktop]\nmod = "unknown-value"\n')
    change_config(home, "[openers]\n", '[openers]\nmax_per_days = 5\n')
    change_config(home, "[web]\n", '[web]\nenabeld = true\n')
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    assert "warn config: Unknown keys in config.toml" in out
    for key in ("time_zone", "desktop.mod", "openers.max_per_days", "web.enabeld", "models.custom.api_key_en"):
        assert key in out
    assert "unknown-value" not in out


def test_doctor_stops_after_one_line_when_home_is_missing(tmp_path, capsys):
    missing = tmp_path / "missing"
    assert main(["doctor", str(missing), "--online"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "fail home: Instance home does not exist or is not a directory. → docs/guides/troubleshooting.md#home",
    ]
    assert not missing.exists()


def test_doctor_warns_about_unknown_keys_in_every_config_table(home, capsys):
    change_config(home, "[web]\n", '[web]\nenabeld = true\n')
    change_config(home, "[t3]\n", '[t3]\nprot = 1\n')
    change_config(home, "[update]\n", '[update]\nrepo_ulr = "unknown-value"\n')
    path = home / "config.toml"
    path.write_text(path.read_text() + "\n[presence]\nseen_reactoin = true\n")
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    for key in ("presence.seen_reactoin", "t3.prot", "update.repo_ulr", "web.enabeld"):
        assert key in out
    assert "unknown-value" not in out


def test_doctor_requires_each_remote_desktop_hosts_api_key(home, capsys, monkeypatch):
    monkeypatch.delenv("BOX_SANDBOX_KEY", raising=False)
    change_config(home, 'mode = "off"', 'mode = "local"')
    path = home / "config.toml"
    path.write_text(path.read_text() + """
[[desktop.hosts]]
name = "box"
mode = "remote"
url = "https://sandbox.example.org"
api_key_env = "BOX_SANDBOX_KEY"
remote_isolation_confirmed = true
""")
    main(["doctor", str(home)])
    assert "fail secrets: Set in .env or the environment: BOX_SANDBOX_KEY." in capsys.readouterr().out
    (home / ".env").write_text((home / ".env").read_text() + "BOX_SANDBOX_KEY=test-box-secret\n")
    main(["doctor", str(home)])
    assert "ok secrets:" in capsys.readouterr().out


def test_self_directed_work_reports_the_last_guard_verification(home, monkeypatch, capsys):
    main(["doctor", str(home)])
    assert "ok self-directed work: Inactive" in capsys.readouterr().out  # desktop is off in the starter config
    change_config(home, 'mode = "off"', 'mode = "local"')
    change_config(home, "lan_probes = []", 'lan_probes = ["192.0.2.1:443"]')
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/" + name)
    main(["doctor", str(home)])
    out = capsys.readouterr().out
    assert "ok self-directed work: No task has run yet" in out  # nothing to warn about before the first task

    def record(ok, detail):
        with sqlite3.connect(home / "state.db") as db:
            db.execute(
                "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES ('self_work:guard', ?, 't')",
                (json.dumps({"ok": ok, "at": "2026-01-01T12:00:00+00:00", "detail": detail}),),
            )

    record(False, "the sandbox can reach 192.0.2.1:443 on the local network")
    main(["doctor", str(home)])
    out = capsys.readouterr().out
    # Plain words: what was held and how to fix it; the probe's reason stays on the Own work page. The time is the
    # last task's, which a restart doesn't change (R4-9): it says so, and that the next task checks again.
    assert "warn self-directed work: Dom's last own task was held back" in out and "sudo dom desktop-setup" in out
    assert "He checks again before each task." in out and "(checked" not in out
    assert "192.0.2.1:443" not in out
    assert "2026-01-01T12:00" not in out and " 1 Jan " in out  # the owner's local time, not a raw UTC stamp
    record(True, "verified")
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    assert "ok self-directed work: Dom's sandbox was cut off from your home network at his last own task" in out
    assert "He checks again before each task." in out
    change_config(home, "[self_work]\nenabled = true", "[self_work]\nenabled = false")
    main(["doctor", str(home)])
    assert "ok self-directed work: Off." in capsys.readouterr().out


async def test_doctor_probes_searxng_deepseek_and_tavily_search_providers():
    from dom.config import ProviderEndpoint
    from dom.doctor import _model

    seen = []

    def handler(request):
        seen.append((request.method, str(request.url)))
        if request.url.host == "192.0.2.10":
            if request.url.port == 4030:
                return httpx.Response(403, text="json disabled")
            return httpx.Response(200, json={"results": [{"title": "ok", "url": "https://a.example", "content": "hi"}]})
        return httpx.Response(200, json={"results": [{"title": "ok", "url": "https://a.example", "snippet": "hi", "content": "hi"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ok_sx = await _model(http, "search", ProviderEndpoint(provider="searxng", base_url="http://192.0.2.10:8080"), None)
        bad_sx = await _model(http, "search", ProviderEndpoint(provider="searxng", base_url="http://192.0.2.10:4030"), None)
        ok_ds = await _model(http, "search.fallbacks[0]", ProviderEndpoint(provider="deepseek", base_url="https://api.deepseek.com/v1", api_key_env="DEEPSEEK_API_KEY"), "k")
        ok_tv = await _model(http, "search.fallbacks[1]", ProviderEndpoint(provider="tavily", base_url="https://api.tavily.com", api_key_env="TAVILY_API_KEY"), "k")
    assert ok_sx.status == "ok" and bad_sx.status == "fail" and "formats: [html, json]" in bad_sx.detail
    assert ok_ds.status == "ok" and ok_tv.status == "ok"
    assert ("GET", "http://192.0.2.10:8080/search?q=test&format=json") in seen
    assert ("POST", "https://api.deepseek.com/v1/tools/search") in seen
    assert ("POST", "https://api.tavily.com/search") in seen


def test_unknown_config_keys_reads_providers_by_its_table_name():
    from dom.doctor import _unknown_config_keys
    raw = {"providers": {"Router": {
        "kind": "openrouter", "type": "chat", "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY", "colour": "blue",
    }}}
    assert _unknown_config_keys(raw) == ["providers.Router.colour"]


def test_online_probes_an_embedding_model_with_an_embeddings_request_not_a_chat_one(home, monkeypatch, capsys):
    path = home / "config.toml"
    path.write_text(path.read_text() + """
[models.embedding]
base_url = "http://localhost:8001/v1"
model = "test-embed"
""")
    embedding_calls = []

    def handler(request):
        if request.url.port == 8001:
            embedding_calls.append((request.url.path, json.loads(request.content)))
            if request.url.path.endswith("/embeddings"):
                return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})
            return httpx.Response(404)
        if request.url.host == "api.telegram.org":
            ok = request.url.path.endswith("/getMe")
            return httpx.Response(200, json={"ok": True, "result": {"is_bot": True} if ok else []})
        if request.url.path.endswith("/decisions"):
            return httpx.Response(200, json={"answers": {"check": {"type": "choice", "choice": "yes"}}})
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit_remaining": 3.25}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    mock_http(monkeypatch, handler)
    main(["doctor", str(home), "--online"])
    out = capsys.readouterr().out
    assert "ok models.embedding:" in out
    [(route, body)] = embedding_calls
    assert route.endswith("/embeddings") and body["model"] == "test-embed" and body["input"] == ["Health check."]


def test_doctor_lists_chats_that_may_have_switched_bots(home, capsys):
    main(["doctor", str(home)])
    assert "bot change" not in capsys.readouterr().out
    with sqlite3.connect(home / "state.db") as db:
        db.execute("INSERT INTO kv (key, value, updated_at) VALUES ('era_suspect:222', 'x', 't')")
    assert main(["doctor", str(home)]) == 0  # a warning, not a failure
    out = capsys.readouterr().out
    assert "warn bot change: Chat 222 may have switched Telegram bots" in out


def test_collect_exposes_stable_ids_and_limits_modules(tmp_path):
    home = tmp_path / "home"
    init_home(home)
    checks = doctor.collect(home)
    assert len({check.id for check in checks}) == len(checks)
    assert [(check.id, check.module) for check in doctor.collect(home, modules={"owner", "basics"})] == [
        ("owner", "owner"), ("timezone", "basics"),
    ]


def test_format_check_links_documented_problems_and_ids_stay_unique(home, monkeypatch):
    ok_check = doctor.Check("ok", "owner", "owner", "owner", "Claimed.")
    assert doctor.format_check(ok_check) == "ok owner: Claimed."
    spend_warn = doctor.Check("warn", "OpenRouter spend (OPENROUTER_API_KEY)", "openrouter.spend.openrouter_api_key", "models", "No spend.")
    assert doctor.format_check(spend_warn) == (
        "warn OpenRouter spend (OPENROUTER_API_KEY): No spend. → docs/guides/troubleshooting.md#openrouter.spend"
    )
    unknown = doctor.Check("warn", "x", "something.new", "home", "Odd.")
    assert doctor.format_check(unknown) == "warn x: Odd."  # no section, so no link
    assert doctor.anchor_for("models.embedding") == "models" and doctor.anchor_for("models.chat") == "models.chat"

    # Repeated custom roles and colliding/secret-shaped OpenRouter variable names produce unique, secret-free check IDs.
    secret_role = "sk-or-v1-" + "aa11" * 8
    (home / "config.toml").write_text(
        (home / "config.toml").read_text()
        + '\n[models."custom-one"]\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m1"\napi_key_env = "OPENROUTER_API_KEY"\n'
        + '\n[models."custom-two"]\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m2"\napi_key_env = "OPENROUTER_API_KEY"\n'
        + f'\n[models."{secret_role}"]\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m3"\napi_key_env = "OPENROUTER_API_KEY"\n'
        + '\n[models."!!!"]\nbase_url = "https://openrouter.ai/api/v1"\nmodel = "m4"\napi_key_env = "OPENROUTER_API_KEY"\n'
    )
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.host)
        if request.url.host == "api.telegram.org":
            ok = request.url.path.endswith("/getMe")
            return httpx.Response(200, json={"ok": True, "result": {"is_bot": True} if ok else []})
        if request.url.path.endswith("/decisions"):
            return httpx.Response(200, json={"answers": {"check": {"type": "choice", "choice": "yes"}}})
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit_remaining": 1.5}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    mock_http(monkeypatch, handler)
    online_search = doctor.collect(home, online=True, modules={"search"})
    assert [check.id for check in online_search] == ["models.search"]
    assert "api.telegram.org" not in called

    all_online = doctor.collect(home, online=True)
    ids = [check.id for check in all_online]
    assert len(ids) == len(set(ids))
    assert "models.custom-one" in ids and "models.custom-two" in ids
    assert "models.custom" in ids and "models.custom.2" in ids
    assert all(secret_role not in check_id for check_id in ids)


@pytest.fixture
def linux_unit(tmp_path, monkeypatch):
    """A Linux host with an installed user unit; nothing here asks the real systemd."""
    unit = tmp_path / "config" / "systemd" / "user" / "dom.service"
    unit.parent.mkdir(parents=True)
    unit.touch()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(doctor.sys, "platform", "linux")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/" + name)
    return unit


def fake_systemctl(monkeypatch, result):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(returncode=0, stdout=result)

    monkeypatch.setattr(doctor.subprocess, "run", run)
    return calls


@pytest.mark.parametrize(("shown", "status"), [
    ("OOMPolicy=continue\n", "ok"),
    ("OOMPolicy=stop\n", "warn"),
    ("OOMPolicy=kill\n", "warn"),
])
def test_doctor_checks_the_installed_services_oom_policy(home, linux_unit, monkeypatch, capsys, shown, status):
    calls = fake_systemctl(monkeypatch, shown)
    monkeypatch.setattr(doctor.video_links, "describe_tools", lambda download: "on: captions")
    assert main(["doctor", str(home)]) == 0
    out = capsys.readouterr().out
    assert calls == [["systemctl", "--user", "show", "dom.service", "-p", "OOMPolicy"]]
    line = next(line for line in out.splitlines() if "service OOMPolicy:" in line)
    assert line.startswith(f"{status} ")
    if status == "warn":
        for hint in ("OOMPolicy=continue under [Service]", "daemon-reload", "restart dom.service"):
            assert hint in line


@pytest.mark.parametrize("missing", ["macos", "unit", "systemctl"])
def test_oom_policy_check_is_skipped_without_a_linux_user_service(linux_unit, monkeypatch, missing):
    calls = fake_systemctl(monkeypatch, "OOMPolicy=stop\n")
    if missing == "macos":
        monkeypatch.setattr(doctor.sys, "platform", "darwin")
    elif missing == "unit":
        linux_unit.unlink()
    else:
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    assert doctor._oom_policy() is None
    assert calls == []


@pytest.mark.parametrize("error", [
    FileNotFoundError("systemctl"),
    subprocess.CalledProcessError(1, "systemctl"),
    subprocess.TimeoutExpired("systemctl", 10),
])
def test_oom_policy_check_is_skipped_when_systemd_cannot_answer(linux_unit, monkeypatch, error):
    fake_systemctl(monkeypatch, error)
    assert doctor._oom_policy() is None


def private_notes(home, parts):
    """Private notes of `parts` leak check parts: one line each, near the size of a whole part."""
    body = "x" * (guard.MAX_PRIVATE_PART_CHARS - 40)
    (home / "private").mkdir(exist_ok=True)
    (home / "private" / "NOTES.md").write_text("".join(f"- ferns {n} {body}\n" for n in range(parts)))


def leak_checks(home):
    return [check for check in doctor.collect(home, modules={"home"}) if check.id == "leak-check"]


@pytest.mark.parametrize(("parts", "status", "percent"), [
    (1, "ok", "5%"), (15, "ok", "75%"), (16, "warn", "80%"), (21, "warn", "105%"),
])
def test_doctor_warns_before_the_leak_check_is_full(home, parts, status, percent):
    private_notes(home, parts)
    [check] = leak_checks(home)
    assert check.status == status and percent in check.detail
    assert "ferns" not in check.detail and "xxx" not in check.detail


@pytest.mark.parametrize("notes", [
    ("- ferns " + "x" * guard.MAX_PRIVATE_PART_CHARS + "\n").encode(),  # one line over what a question holds
    b"- ferns \xff\xfe\n",  # not readable as text
])
def test_doctor_says_when_what_is_private_can_not_be_checked(home, notes):
    (home / "private").mkdir(exist_ok=True)
    (home / "private" / "NOTES.md").write_bytes(notes)
    [check] = leak_checks(home)
    assert check.status == "warn" and "held" in check.detail
    assert "ferns" not in check.detail and "xxx" not in check.detail


def test_doctor_has_nothing_to_say_of_the_leak_check_when_nothing_is_private_or_it_is_off(home):
    private_notes(home, 0)
    for path in (home / "private").glob("*.md"):
        path.write_text("")
    assert not leak_checks(home)
    private_notes(home, 16)
    config = home / "config.toml"
    config.write_text("leak_check = false\n" + config.read_text())
    assert not leak_checks(home)
