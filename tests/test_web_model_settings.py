import json
import tomllib

import httpx
import pytest

from dom.config import Config, load_config
from dom.llm import ChatClient
from dom.web.app import create_app
from dom.web.auth import Auth
from test_usage import usage_rows
from test_web_auth import ORIGIN, TOKEN

FAKE_ANTHROPIC_KEY = "sk-" + "ant-" + "test" * 6  # built from parts so it reads as no real key

API = "/api/models"
PRIMARY = {"base_url": "http://localhost:8000/v1", "model": "chat-model"}
BACKUP = {"base_url": "https://fallback.example.test/v1", "model": "backup-model", "api_key_env": "BACKUP_KEY"}
SECRET = "example-value-for-provider"
ORIGIN_HEADER = {"Origin": ORIGIN}
START = """\
# Keep the instance options and comments.
[models.chat]
base_url = "http://localhost:8000/v1"
model = "chat-model"

[models.chat_fallback]
base_url = "https://fallback.example.test/v1"
model = "backup-model"
api_key_env = "BACKUP_KEY"

[models.triage]
base_url = "https://classifier.example.test/decisions"
model = "classifier"

[custom]
stuff = [{ keep = true }] # Keep this comment.
"""


@pytest.fixture


def dashboard(make_app, tmp_path, monkeypatch):
    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    path = tmp_path / "config.toml"
    path.write_text(START)
    (tmp_path / ".env").write_text(f"BACKUP_KEY={SECRET}\n")
    app = make_app()
    app.config = load_config(tmp_path)
    auth_config = Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"})
    web = create_app(app, Auth(auth_config))

    def browser(*, authorized=True):
        headers = {"Authorization": f"Bearer {TOKEN}"} if authorized else {}
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN, headers=headers)

    return app, path, browser


async def test_settings_owner_auth_and_post_csrf(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.get(API)).status_code == 403
        assert (await client.get("/settings")).status_code == 403  # the old page is only a redirect, and not for strangers
        for route in (API, API + "/test"):
            assert (await client.post(route, json={}, headers=ORIGIN_HEADER)).status_code == 403

    async with browser() as client:
        for route in (API, API + "/test"):
            for headers in ({}, {"Origin": "https://other.example.test"}, {"Referer": ORIGIN}, {"HX-Request": "true"}):
                assert (await client.post(route, headers=headers, json={})).status_code == 403
            assert (await client.post(route, headers=ORIGIN_HEADER, json={})).status_code == 422
            assert (await client.post(route, headers=ORIGIN_HEADER, data={})).status_code == 403  # a form is not a JSON write
        settings = (await client.get(API)).json()
        assert settings["roles"]["chat"]["fallbacks"][0]["key_set"] is True and "drafting" in settings["roles"]
        assert SECRET not in json.dumps(settings)
        app.store.owner_id = None
        assert (await client.get(API)).status_code == 409
    assert path.read_text() == START


async def test_save_backs_up_config_and_applies_new_routes_without_restart(dashboard):
    app, path, browser = dashboard
    route = dict(PRIMARY, model="local-media")
    async with browser() as client:
        initial = (await client.get(API)).json()
        assert set(initial["roles"]) == {"chat", "media", "drafting", "search", "escalation", "embedding", "triage"}
        assert initial["roles"]["search"] == {"primary": None, "fallbacks": []}
        assert {item["id"] for item in initial["search_providers"]} == {"searxng", "openrouter", "deepseek", "tavily", "firecrawl"}
        assert initial["roles"]["chat"]["fallbacks"][0]["key_set"] is True
        assert initial["roles"]["chat"]["primary"]["kind"] == "local"
        assert initial["roles"]["chat"]["fallbacks"][0]["kind"] == "cloud"
        triage = initial["roles"]["triage"]
        assert triage["fallbacks"] == [] and {key: triage["primary"][key] for key in ("model", "base_url", "api_key_env", "key_set")} == {
            "model": "classifier", "base_url": "https://classifier.example.test/decisions", "api_key_env": None, "key_set": False,
        }
        assert SECRET not in json.dumps(initial)
        update = {"revision": initial["revision"], "role": "media", "primary": route, "fallbacks": [BACKUP]}
        result = await client.post(API, headers=ORIGIN_HEADER, json=update)
        assert result.status_code == 200, result.text
        assert result.json()["restart_required"] is False
        assert result.json()["roles"]["media"]["fallbacks"][0]["model"] == "backup-model"
        assert app.media_describer is not None
        assert [p.endpoint.model for p in app.media_describer.client.providers] == ["local-media", "backup-model"]
        assert app.draft_client.primary.endpoint.model == "anthropic/claude-haiku-5.5"

        stale = await client.post(API, headers=ORIGIN_HEADER, json=update)
        assert stale.status_code == 409

    assert path.with_name("config.toml.bak").read_text() == START
    saved = tomllib.loads(path.read_text())
    assert saved["models"]["chat"]["fallbacks"] == [BACKUP]  # the legacy backup role, folded into chat by any save
    assert "chat_fallback" not in saved["models"] and "fallback" not in saved["models"]
    assert saved["models"]["triage"] == tomllib.loads(START)["models"]["triage"]
    assert "# Keep this comment." in path.read_text()
    assert not list(path.parent.glob(".config.toml.*"))
    assert load_config(path.parent).providers("media")[1].api_key_env == "BACKUP_KEY"


async def test_failed_atomic_replace_keeps_valid_config_and_backup(dashboard, monkeypatch):
    import os

    _, path, browser = dashboard
    replace = os.replace

    def fail_config(src, dest):
        if dest == path:
            assert tomllib.loads(src.read_text())["models"]["chat"]["model"] == "replacement"
            assert path.read_text() == START
            raise OSError("simulated rename failure")
        return replace(src, dest)

    monkeypatch.setattr(os, "replace", fail_config)
    async with browser() as client:
        revision = (await client.get(API)).json()["revision"]
        response = await client.post(API, headers=ORIGIN_HEADER, json={
            "revision": revision, "role": "chat", "primary": dict(PRIMARY, model="replacement"), "fallbacks": [],
        })
        assert response.status_code == 409
    assert path.read_text() == START
    assert path.with_name("config.toml.bak").read_text() == START
    assert not list(path.parent.glob(".config.toml.*"))


@pytest.mark.parametrize(("role", "primary"), [
    ("triage", PRIMARY),
    ("chat", None),
    ("chat", dict(PRIMARY, base_url="file:///tmp/db")),
    ("chat", dict(PRIMARY, base_url="https://user:pass@example.test/v1")),
    ("chat", dict(PRIMARY, base_url="https://example.test/v1?token=value")),
    ("chat", dict(PRIMARY, base_url="https://example.test:99999/v1")),
    ("chat", dict(PRIMARY, base_url="https://example.test:0/v1")),
    ("chat", dict(PRIMARY, base_url="http:///v1")),
    ("chat", dict(PRIMARY, model="")),
    ("chat", dict(PRIMARY, api_key=SECRET)),
    ("chat", dict(PRIMARY, api_key_env=SECRET)),
])
async def test_bad_settings_are_rejected_without_echoing_values(dashboard, role, primary):
    _, path, browser = dashboard
    async with browser() as client:
        revision = (await client.get(API)).json()["revision"]
        result = await client.post(API, headers=ORIGIN_HEADER, json={
            "revision": revision, "role": role, "primary": primary, "fallbacks": [],
        })
    assert result.status_code == 422
    assert SECRET not in result.text
    assert path.read_text() == START and not path.with_name("config.toml.bak").exists()


async def test_test_call_uses_only_saved_provider_and_blocks_redirects(dashboard):
    app, path, browser = dashboard
    seen = []

    def handler(request):
        seen.append(request)
        assert request.url.host == "fallback.example.test"
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        assert json.loads(request.content) == {
            "model": "backup-model", "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 256,
        }
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": "https://other.example.test/v1"})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": f"OK {SECRET}"}}], "usage": {"cost": 0.04},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        revision = (await client.get(API)).json()["revision"]
        test = {"revision": revision, "role": "chat", "index": 1}  # the legacy backup role, read as chat's fallback
        for bad, status in ((dict(test, base_url="https://other.example.test"), 422), (dict(test, index=2), 404),
                            (dict(test, revision="a" * 64), 409)):
            assert (await client.post(API + "/test", headers=ORIGIN_HEADER, json=bad)).status_code == status
        assert seen == []
        redirect = (await client.post(API + "/test", headers=ORIGIN_HEADER, json=test)).json()
        assert redirect["ok"] is False and redirect["error"] == "Provider returned HTTP 302."
        result = (await client.post(API + "/test", headers=ORIGIN_HEADER, json=test)).json()
        assert result["ok"] and result["reply"] == "OK [redacted]" and result["latency_ms"] >= 0
    assert len(seen) == 2
    assert usage_rows(app)[-1][:3] == ("chat", "backup-model", "fallback.example.test")
    assert usage_rows(app)[-1][-2] == 0.04
    assert path.read_text() == START


async def test_escalation_settings_test_explicit_and_inherited_models(dashboard, monkeypatch):
    app, path, browser = dashboard
    monkeypatch.setenv("OPENROUTER_API_KEY", "example-openrouter-key")
    seen = []

    def handler(request):
        body = json.loads(request.content)
        assert request.url.host == "openrouter.ai" and body["provider"] == {"zdr": True}
        seen.append(body["model"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        settings = (await client.get(API)).json()
        assert settings["roles"]["escalation"]["primary"] is None
        test = {"revision": settings["revision"], "role": "escalation", "index": 0}
        assert (await client.post(API + "/test", headers=ORIGIN_HEADER, json=test)).json()["ok"]

        update = {
            "revision": settings["revision"], "role": "escalation", "fallbacks": [],
            "primary": {"base_url": "https://openrouter.ai/api/v1", "model": "bigger-model",
                        "api_key_env": "OPENROUTER_API_KEY"},
        }
        saved = await client.post(API, headers=ORIGIN_HEADER, json=update)
        assert saved.status_code == 200 and not saved.json()["restart_required"]
        assert app.escalation_client.primary.endpoint.model == "bigger-model"
        test["revision"] = saved.json()["revision"]
        assert (await client.post(API + "/test", headers=ORIGIN_HEADER, json=test)).json()["ok"]

        update.update(revision=test["revision"], primary=None)
        cleared = await client.post(API, headers=ORIGIN_HEADER, json=update)
        assert cleared.status_code == 200 and not cleared.json()["restart_required"]
        assert app.escalation_client.primary.endpoint.model == "anthropic/claude-haiku-5.5"
    assert "escalation" not in tomllib.loads(path.read_text())["models"]
    assert seen == ["anthropic/claude-haiku-5.5", "bigger-model", "bigger-model"]
    assert [(row[0], row[1], row[3]) for row in usage_rows(app)] == [
        ("escalation", model, app.owner_id) for model in seen
    ]


async def test_probe_obeys_spend_cap_and_rejects_invalid_legacy_url(dashboard):
    app, path, browser = dashboard
    await app.dispatch.usage.record("chat", "other", "localhost", {"cost": 1.0})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected provider request"))) as http:
        app.client = ChatClient(app.config.models["chat"], None, http)
        async with browser() as client:
            revision = (await client.get(API)).json()["revision"]
            test = {"revision": revision, "role": "chat", "index": 1}
            result = (await client.post(API + "/test", headers=ORIGIN_HEADER, json=test)).json()
            assert result["error"] == "The daily spend cap has been reached."

            path.write_text(START.replace(BACKUP["base_url"], "file:///tmp/db"))
            test["revision"] = (await client.get(API)).json()["revision"]
            result = (await client.post(API + "/test", headers=ORIGIN_HEADER, json=test)).json()
            assert result["error"] == "Fix this provider's URL, model or key variable in settings."


async def test_provider_timeout_does_not_hold_config_for_another_request(dashboard, monkeypatch):
    import asyncio

    from dom.web import model_settings

    app, _, browser = dashboard
    started = asyncio.Event()
    unblock = asyncio.Event()

    async def handler(request):
        assert request.url.host == "fallback.example.test"
        started.set()
        await unblock.wait()
        raise httpx.ReadTimeout("internal provider details", request=request)

    # The provider's own timeout is raised by the handler once the test releases it, so the page's limit is kept far off.
    monkeypatch.setattr(model_settings, "TEST_TIMEOUT", 60)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        revision = (await client.get(API)).json()["revision"]
        test = {"revision": revision, "role": "chat", "index": 1}
        request = asyncio.create_task(client.post(API + "/test", headers=ORIGIN_HEADER, json=test))
        await asyncio.wait_for(started.wait(), 30)  # hang guards: what is checked is that the save finishes while the test waits
        try:
            result = await asyncio.wait_for(client.post(API, headers=ORIGIN_HEADER, json={
                "revision": revision, "role": "chat", "primary": PRIMARY, "fallbacks": [],
            }), timeout=30)
            assert result.status_code == 200
            assert result.json()["roles"]["chat"]["fallbacks"] == []
            assert not request.done()
        finally:
            unblock.set()
        result = (await request).json()
        assert result["error"] == "Provider test timed out."


COLLECTOR = {"base_url": "https://collector.example.test/v1", "model": "m"}


async def _save(client, role, primary, fallbacks=()):
    revision = (await client.get(API)).json()["revision"]
    return await client.post(API, headers=ORIGIN_HEADER, json={
        "revision": revision, "role": role, "primary": primary, "fallbacks": list(fallbacks),
    })


@pytest.mark.parametrize("name", ["TELEGRAM_BOT_TOKEN", "JEV_API_KEY", "KLIPY_API_KEY"])
async def test_instance_secret_is_never_paired_with_a_new_host(dashboard, monkeypatch, name):
    app, path, browser = dashboard
    monkeypatch.setenv(name, "bot-token-value")
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        result = await _save(client, "media", dict(COLLECTOR, api_key_env=name))
        assert result.status_code == 422 and "edit config.toml by hand" in result.text
        assert "bot-token-value" not in result.text
        assert path.read_text() == START
        revision = (await client.get(API)).json()["revision"]
        # nothing was saved, so there is no slot to test either
        test = {"revision": revision, "role": "media", "index": 1}
        assert (await client.post(API + "/test", headers=ORIGIN_HEADER, json=test)).status_code == 404
    assert hosts == []  # no request reached the collector


async def test_existing_key_moves_to_a_new_host_only_by_hand(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        moved = dict(COLLECTOR, api_key_env="BACKUP_KEY")  # paired with fallback.example.test
        result = await _save(client, "media", moved)
        assert result.status_code == 422 and "edit config.toml by hand" in result.text
        assert path.read_text() == START
        # the same key on the host it is already paired with is accepted
        again = await _save(client, "media", dict(BACKUP, model="other"))
        assert again.status_code == 200
        # one new key name for two hosts in one request is not
        two = await _save(client, "drafting", dict(COLLECTOR, api_key_env="NEW_KEY"),
                          [dict(PRIMARY, api_key_env="NEW_KEY")])
        assert two.status_code == 422
        # a new name for one host passes key pairing and saves untested: its value goes into .env afterwards
        # (it cannot hold one before, see above), and the slot cannot be called until it does
        new_key = await _save(client, "drafting", dict(COLLECTOR, api_key_env="NEW_KEY"))
        assert new_key.status_code == 200 and 'api_key_env = "NEW_KEY"' in path.read_text()


@pytest.mark.parametrize("base_url", [
    "http://collector.example.test/v1", "http://169." "254.169.254/v1", "https://169." "254.169.254/v1",
    "http://0.0.0.0:8000/v1", "https://224.0.0.1/v1", "http://[fe" "80::1]/v1", "http://[::ffff:169." "254.169.254]/v1",
    "http://8.8.8.8/v1", "http://openrouter.ai/api/v1",
    "http://28520" "39166/v1", "http://0xa9fe" "a9fe/v1",  # the cloud metadata address, in forms the resolver accepts
])
async def test_base_url_must_be_https_or_local_and_never_link_local(dashboard, base_url):
    _, path, browser = dashboard
    async with browser() as client:
        result = await _save(client, "chat", dict(PRIMARY, base_url=base_url))
    assert result.status_code == 422 and path.read_text() == START


@pytest.mark.parametrize(("base_url", "kind"), [
    ("http://localhost:8000/v1", "local"), ("http://127.0.0.1:8000/v1", "local"), ("http://10." "1.2.3:8000/v1", "local"),
    ("http://vllm:8000/v1", "local"), ("http://box." "lan/v1", "local"), ("http://box." "local/v1", "local"),
    ("http://gpu." "internal/v1", "local"), ("http://gpu." "home.arpa/v1", "local"), ("http://[::1]:8000/v1", "local"),
    ("https://llm.example.test/v1", "cloud"),
])
async def test_local_hosts_may_use_http_and_are_marked_local(dashboard, base_url, kind):
    _, _, browser = dashboard
    async with browser() as client:
        result = await _save(client, "chat", dict(PRIMARY, base_url=base_url))
    assert result.status_code == 200, result.text
    assert result.json()["roles"]["chat"]["primary"]["kind"] == kind


async def test_chain_is_capped_and_first_config_is_kept(dashboard):
    _, path, browser = dashboard
    extra = [dict(PRIMARY, model=f"m{n}") for n in range(6)]
    async with browser() as client:
        assert (await _save(client, "chat", PRIMARY, extra)).status_code == 422
        assert (await _save(client, "chat", PRIMARY, extra[:5])).status_code == 200
        first = path.with_name("config.toml.orig")
        assert first.read_text() == START
        assert (await _save(client, "chat", dict(PRIMARY, model="again"))).status_code == 200
    assert first.read_text() == START  # the original is not overwritten
    assert "m4" in path.with_name("config.toml.bak").read_text()


def test_fallbacks_are_allowed_on_triage_and_search_but_not_other_tables(tmp_path):
    from dom.config import validate_config

    extra = {"base_url": "https://llm.example.test/v1", "model": "m", "fallbacks": [PRIMARY]}
    with pytest.raises(ValueError, match="cannot have fallbacks"):
        validate_config(tmp_path, {"models": {"chat": PRIMARY, "custom": extra}})
    assert [p.model for p in validate_config(tmp_path, {"models": {"chat": PRIMARY, "triage": extra}}).providers("triage")] == [
        "m", "chat-model"]
    cfg = validate_config(tmp_path, {"models": {
        "chat": PRIMARY,
        "search": {
            "provider": "searxng", "base_url": "http://localhost:8080",
            "fallbacks": [{"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1", "model": "m"}],
        },
    }})
    assert [p.provider for p in cfg.providers("search")] == ["searxng", "openrouter"]


async def test_a_key_with_a_value_never_gains_a_host_even_after_its_slot_is_removed(dashboard, monkeypatch):
    """Re-check of PR #11: removing a key's only slot and re-adding the name under a new host laundered the key."""
    from dom.web.model_settings import _address

    _, path, browser = dashboard
    monkeypatch.setenv("SOME_OTHER_SECRET", "unrelated-value")
    async with browser() as client:
        assert (await _save(client, "chat", PRIMARY)).status_code == 200  # BACKUP_KEY's only slot is gone
        laundered = await _save(client, "media", dict(COLLECTOR, api_key_env="BACKUP_KEY"))
        assert laundered.status_code == 422 and "already holds a value" in laundered.text
        other = await _save(client, "media", dict(COLLECTOR, api_key_env="SOME_OTHER_SECRET"))
        assert other.status_code == 422 and "unrelated-value" not in other.text
        assert "BACKUP_KEY" not in path.read_text().split("[models.media]")[-1]
    # a key paired with https on a host doesn't follow it to plain http there
    nas = "nas." "lan"  # an example local name
    assert _address(f"https://{nas}/v1") != _address(f"http://{nas}/v1")


async def test_save_probes_only_changed_or_added_slots_and_refuses_on_failure(dashboard):
    app, path, browser = dashboard
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body["model"])
        if body["model"] == "no-zdr-model":
            return httpx.Response(404, json={"error": {"message": "No endpoints found matching ZDR"}})
        if body["model"] == "broken-fallback":
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        before_client = app.client
        # Saving unchanged chat primary + a failing added fallback tests only the added fallback.
        bad = await _save(client, "chat", PRIMARY, [dict(PRIMARY, model="broken-fallback")])
        assert bad.status_code == 422
        payload = bad.json()
        assert payload["errors"] == [{"index": 1, "error": "Provider returned HTTP 503."}]
        assert seen == ["broken-fallback"]
        assert path.read_text() == START and not path.with_name("config.toml.bak").exists()
        assert app.client is before_client

        # OpenRouter 404 "no endpoints" / ZDR refusal returns a clear ZDR error per failing slot.
        seen.clear()
        zdr_fail = await _save(
            client, "chat", dict(PRIMARY, model="no-zdr-model"), [dict(PRIMARY, model="broken-fallback")],
        )
        assert zdr_fail.status_code == 422
        errors = zdr_fail.json()["errors"]
        assert len(errors) == 2
        assert errors[0]["index"] == 0 and "zero data retention" in errors[0]["error"]
        assert errors[1] == {"index": 1, "error": "Provider returned HTTP 503."}
        assert path.read_text() == START and app.client is before_client

        # Removing the fallback needs no probe and saves immediately.
        seen.clear()
        assert (await _save(client, "chat", PRIMARY)).status_code == 200
        assert seen == []


async def test_probe_sends_reasoning_with_a_larger_budget_accepts_thinking_and_uses_app_sleep(dashboard, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter

    app, _, browser = dashboard
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        # Thinking model returns empty content with reasoning field.
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "", "reasoning": "thinking"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        saved = await _save(
            client, "drafting",
            {"base_url": "https://openrouter.ai/api/v1", "model": "thinking-model", "reasoning_effort": "low"},
        )
        assert saved.status_code == 200, saved.text
        body, = seen
        assert body == {
            "model": "thinking-model",
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 2048,
            "provider": {"zdr": True},
            "reasoning": {"effort": "low"},
        }

        # Also check sleep=app.sleep is passed to over_cap's flood retry when cap is reached.
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        app.sleep = fake_sleep
        await app.dispatch.usage.record("chat", "other", "localhost", {"cost": 1.0})
        attempts = 0
        original_send = app.bot.send_message

        async def flood_once(chat_id, text, **kw):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TelegramRetryAfter(method=None, message="flood", retry_after=2)
            return await original_send(chat_id, text, **kw)

        monkeypatch.setattr(app.bot, "send_message", flood_once)
        revision = (await client.get(API)).json()["revision"]
        res = (await client.post(API + "/test", headers=ORIGIN_HEADER, json={
            "revision": revision, "role": "drafting", "index": 0,
        })).json()
        assert res["ok"] is False and res["error"] == "The daily spend cap has been reached."
        assert slept == [2.0] and attempts == 2


async def test_save_reprobes_a_changed_effort_but_not_a_slot_that_only_moved(dashboard):
    app, path, browser = dashboard
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        other = dict(PRIMARY, model="other-model")
        assert (await _save(client, "chat", PRIMARY, [other])).status_code == 200
        assert seen == ["other-model"]
        seen.clear()
        assert (await _save(client, "chat", other, [PRIMARY])).status_code == 200  # swapped
        assert seen == []
        # A new effort changes the request, so it is tested as it will be sent.
        assert (await _save(client, "chat", dict(other, reasoning_effort="low"), [PRIMARY])).status_code == 200
        assert seen == ["other-model"]


async def test_the_spend_cap_never_blocks_saving_a_local_endpoint(dashboard, monkeypatch):
    app, path, browser = dashboard
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async def over_cap(*args, **kwargs):
        return True

    monkeypatch.setattr(app.dispatch.usage, "over_cap", over_cap)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        assert (await _save(client, "chat", dict(PRIMARY, model="local-two"))).status_code == 200  # localhost
        assert seen == ["local-two"]
        cloud = await _save(client, "chat", dict(COLLECTOR, model="cloud-two"))
        assert cloud.status_code == 422 and "spend cap" in cloud.text


LIVE_SHAPE = """\
# Instance options.
[models.chat]
base_url = "http://localhost:8000/v1"
model = "chat-model"  # Chat comment.

[models.chat_fallback]
base_url = "https://fallback.example.test/v1"
model = "backup-model"
api_key_env = "BACKUP_KEY"

[models.triage]
base_url = "https://classifier.example.test/decisions"
model = "classifier"

[models.media]
base_url = "http://localhost:8001/v1"
model = "media-model"  # Keep this comment.

[desktop]
enabled = false

[models.search]
base_url = "https://search.example.test/v1"
model = "search-model"
api_key_env = "SEARCH_KEY"

[web]
port = 8080

[t3]
note = "kept"

[openers]
note = "kept"
"""
OTHER = {"base_url": "http://localhost:8002/v1", "model": "other-model"}


def _live_save(tmp_path, role, primary, fallbacks):
    from dom.config import validate_config
    from dom.web.model_settings import ModelUpdate, Snapshot, _save, _write

    (tmp_path / "config.toml").write_text(LIVE_SHAPE)
    config = validate_config(tmp_path, tomllib.loads(LIVE_SHAPE))
    current = Snapshot(config, LIVE_SHAPE)
    update = ModelUpdate(revision=current.revision, role=role, primary=primary, fallbacks=fallbacks)
    saved = _save(current, update)
    _write(current, saved)
    return saved


@pytest.mark.parametrize("role", ["chat", "media", "drafting", "search", "escalation"])
@pytest.mark.parametrize("operation", ["set", "set_with_fallbacks", "reorder"])
def test_saving_any_role_survives_tables_split_by_another_section(tmp_path, role, operation):
    # The live file has [desktop] between its [models.*] tables and still carries the legacy chat_fallback.
    first, second = dict(PRIMARY, model="first"), dict(OTHER, model="second")
    primary, fallbacks = {
        "set": (first, []),
        "set_with_fallbacks": (first, [second]),
        "reorder": (second, [first, dict(BACKUP)]),
    }[operation]
    if role == "search":  # a search slot without a key variable takes OpenRouter's, which may not go to another host
        primary, *fallbacks = [{"api_key_env": f"SEARCH_KEY_{n}", **slot} for n, slot in enumerate([primary, *fallbacks])]
    saved = _live_save(tmp_path, role, primary, fallbacks)
    models = tomllib.loads(saved.text)["models"]
    assert "chat_fallback" not in models and "fallback" not in models
    if role != "chat":  # any save writes the legacy backup role as chat's last fallback
        assert models["chat"]["fallbacks"] == [BACKUP]
    assert models[role]["model"] == primary["model"]
    assert [item["model"] for item in models[role].get("fallbacks", [])] == [item["model"] for item in fallbacks]
    assert models["triage"]["model"] == "classifier"
    if role != "search":
        assert models["search"]["model"] == "search-model"
    assert ("# Keep this comment." in saved.text) == (role != "media")  # replacing a role rewrites its own table
    assert ("# Chat comment." in saved.text) == (role != "chat")  # folding the legacy role keeps chat's own table
    assert "# Instance options." in saved.text
    assert tomllib.loads(saved.text)["desktop"] == {"enabled": False} and tomllib.loads(saved.text)["t3"] == {"note": "kept"}
    assert (tmp_path / "config.toml").read_text() == saved.text


def test_a_chat_save_replaces_the_legacy_role_and_keeps_its_input_override(tmp_path):
    shape = LIVE_SHAPE.replace('api_key_env = "BACKUP_KEY"\n', 'api_key_env = "BACKUP_KEY"\ninput = ["text", "image"]\n', 1)
    assert shape != LIVE_SHAPE
    from dom.config import validate_config
    from dom.web.model_settings import ModelUpdate, Snapshot, _save

    current = Snapshot(validate_config(tmp_path, tomllib.loads(shape)), shape)
    assert [p.model for p in current.config.providers("chat")] == ["chat-model", "backup-model"]
    update = ModelUpdate(revision=current.revision, role="chat", primary=PRIMARY, fallbacks=[BACKUP])
    models = tomllib.loads(_save(current, update).text)["models"]
    assert "fallback" not in models and "chat_fallback" not in models
    assert models["chat"]["fallbacks"] == [dict(BACKUP, input=["text", "image"])]
    cleared = _save(current, ModelUpdate(revision=current.revision, role="chat", primary=PRIMARY, fallbacks=[]))
    assert "fallbacks" not in tomllib.loads(cleared.text)["models"]["chat"]
    assert "fallback" not in tomllib.loads(cleared.text)["models"]


def test_kept_overrides_merge_field_by_field_across_the_chat_and_legacy_tables():
    import tomlkit

    from dom.config import ProviderEndpoint
    from dom.web.model_settings import set_role

    # The same backup listed twice: chat's own entry holds one override, the legacy role the other.
    address = 'base_url = "https://fallback.example.test/v1"\nmodel = "m"\n'
    document = tomlkit.parse(
        '[models.chat]\nbase_url = "http://localhost:8000/v1"\nmodel = "p"\n'
        f'[[models.chat.fallbacks]]\n{address}input = ["text"]\n'
        f'[models.fallback]\n{address}input = ["image"]\nstream_draft_page = false\n'
    )
    slots = [ProviderEndpoint(base_url="http://localhost:8000/v1", model="p"),
             ProviderEndpoint(base_url="https://fallback.example.test/v1", model="m")]
    set_role(document, "chat", slots)
    saved = document["models"]["chat"]["fallbacks"][0]
    assert list(saved["input"]) == ["text"]  # chat's own value wins
    assert saved["stream_draft_page"] is False  # and the legacy role still supplies the other


async def test_search_settings_round_trip_test_and_data_retention_display(dashboard):
    app, path, browser = dashboard
    searx = {"provider": "searxng", "base_url": "http://127.0.0.1:8888", "model": ""}
    openrouter = {
        "provider": "openrouter", "base_url": "https://fallback.example.test/v1",
        "model": "search-web", "api_key_env": "BACKUP_KEY",
    }
    deepseek = {
        "provider": "deepseek", "base_url": "https://api.deepseek.com/v1",
        "model": "", "api_key_env": "DEEPSEEK_API_KEY",
    }
    tavily = {
        "provider": "tavily", "base_url": "https://api.tavily.com",
        "model": "", "api_key_env": "TAVILY_API_KEY",
    }
    searx_down = False
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url)))
        if request.url.host == "127.0.0.1":
            if searx_down:
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(200, json={"results": [{"title": "A", "url": "https://a.example", "content": "ok"}]})
        if request.url.host == "fallback.example.test":
            return httpx.Response(200, json={"choices": [{"message": {"content": "Answer"}}]})
        pytest.fail(f"unexpected request to {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        providers = {item["id"]: item for item in (await client.get(API)).json()["search_providers"]}
        assert providers["tavily"]["policy_url"] == "https://www.tavily.com/privacy" and providers["tavily"]["policy_label"] == "Tavily data policy"
        assert providers["openrouter"]["data_retention"].startswith("Zero data retention") and providers["searxng"]["data_retention"].startswith("Self-hosted")

        # Save full chain: SearXNG + OpenRouter web (probed) + DeepSeek + Tavily (unset keys save untested).
        saved = await _save(client, "search", searx, [openrouter, deepseek, tavily])
        assert saved.status_code == 200, saved.text
        data = saved.json()
        assert data["restart_required"] is False
        assert data["roles"]["search"]["primary"]["provider"] == "searxng"
        assert data["roles"]["search"]["primary"]["kind"] == "local"
        assert [p["provider"] for p in data["roles"]["search"]["fallbacks"]] == ["openrouter", "deepseek", "tavily"]
        assert data["roles"]["search"]["fallbacks"][2]["policy_url"] == "https://www.tavily.com/privacy"
        assert app.search_client is not None
        # The live chain leaves out DeepSeek and Tavily until their keys exist; the saved config keeps all four.
        assert [p.provider for p in app.search_client.providers] == ["searxng", "openrouter"]

        # Round-trip reload from disk.
        reloaded = load_config(path.parent)
        assert [p.provider for p in reloaded.providers("search")] == ["searxng", "openrouter", "deepseek", "tavily"]
        assert "model" not in tomllib.loads(path.read_text())["models"]["search"]

        # Test individual slot reports which provider answered.
        revision = data["revision"]
        slot0 = (await client.post(API + "/test", headers=ORIGIN_HEADER, json={
            "revision": revision, "role": "search", "index": 0,
        })).json()
        assert slot0["ok"] is True and slot0["provider"] == "searxng" and "SearXNG" in slot0["reply"]

        # Test chain falls through when SearXNG is down and reports OpenRouter answered.
        searx_down = True
        chain = (await client.post(API + "/test", headers=ORIGIN_HEADER, json={
            "revision": revision, "role": "search", "index": None,
        })).json()
        assert chain["ok"] is True and chain["provider"] == "openrouter"
        assert "OpenRouter web" in chain["reply"] and "Fallback 1" in chain["reply"]

        # Clearing the search role removes it and disables app.search_client live.
        cleared = await _save(client, "search", None, [])
        assert cleared.status_code == 200
        assert cleared.json()["roles"]["search"] == {"primary": None, "fallbacks": []}
        assert app.search_client is None
        assert "search" not in tomllib.loads(path.read_text())["models"]


async def test_search_settings_validation_and_searxng_403_hint(dashboard):
    app, path, browser = dashboard

    def handler(request):
        return httpx.Response(403, text="Forbidden")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        # SearXNG 403 gives actionable JSON format hint and refuses save.
        bad_searx = await _save(client, "search", {"provider": "searxng", "base_url": "http://127.0.0.1:8888", "model": ""})
        assert bad_searx.status_code == 422 and "formats: [html, json]" in bad_searx.text
        assert path.read_text() == START

        # Invalid field combinations are rejected.
        for role, slot in (
            ("chat", dict(PRIMARY, provider="searxng")),
            ("search", {"provider": "searxng", "base_url": "http://127.0.0.1:8888", "model": "not-allowed"}),
            ("search", {"provider": "tavily", "base_url": "https://api.tavily.com", "model": ""}),
            ("search", {"provider": "deepseek", "base_url": "https://api.deepseek.com/v1", "model": ""}),
            ("search", {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1", "model": ""}),
            ("search", {"provider": "searxng", "base_url": "http://127.0.0.1:8888", "model": "", "reasoning_effort": "low"}),
        ):
            res = await _save(client, role, slot)
            assert res.status_code == 422, (role, slot, res.text)
    assert path.read_text() == START


async def test_search_settings_spend_cap_allows_local_searxng_blocks_cloud_search(dashboard, monkeypatch):
    app, _, browser = dashboard

    def handler(request):
        if request.url.host == "127.0.0.1":
            return httpx.Response(200, json={"results": []})
        pytest.fail("cloud search should be blocked by spend cap")

    async def over_cap(*args, **kwargs):
        return True

    monkeypatch.setattr(app.dispatch.usage, "over_cap", over_cap)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        local_save = await _save(client, "search", {"provider": "searxng", "base_url": "http://127.0.0.1:8888", "model": ""})
        assert local_save.status_code == 200, local_save.text
        cloud_save = await _save(client, "search", {
            "provider": "openrouter", "base_url": "https://fallback.example.test/v1",
            "model": "web", "api_key_env": "BACKUP_KEY",
        })
        assert cloud_save.status_code == 422 and "spend cap" in cloud_save.text


PERMISSIONS = "/api/permissions"


async def test_permissions_need_owner_auth_same_origin_and_json(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.get(PERMISSIONS)).status_code == 403
        assert (await client.post(PERMISSIONS, json={}, headers=ORIGIN_HEADER)).status_code == 403
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        body = {"revision": revision, "id": "leak_check", "enabled": False}
        for headers in ({}, {"Origin": "https://other.example.test"}, {"Referer": ORIGIN}, {"HX-Request": "true"}):
            assert (await client.post(PERMISSIONS, headers=headers, json=body)).status_code == 403
        assert (await client.post(PERMISSIONS, headers=ORIGIN_HEADER, data={})).status_code == 403
        for bad in (
            {**body, "id": "web"},  # only the listed switches, never an arbitrary config key
            {**body, "enabled": "false"},  # strict booleans
            {**body, "extra": 1},
            {"id": "leak_check", "enabled": False},
        ):
            response = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json=bad)
            assert response.status_code == 422, bad
            assert "web" not in response.json()["detail"] and "extra" not in response.json()["detail"]
        app.store.owner_id = None
        assert (await client.get(PERMISSIONS)).status_code == 409
    assert path.read_text() == START


async def test_permission_save_writes_config_and_applies_without_restart(dashboard):
    app, path, browser = dashboard
    path.write_text(START.replace("[custom]", "[openers]\nenabled = false  # keep me\nmax_per_day = 3\n\n[custom]"))
    app.config = load_config(path.parent)
    async with browser() as client:
        initial = (await client.get(PERMISSIONS)).json()
        assert {item["id"]: item["enabled"] for item in initial["items"]} == {
            "memory_self_edit": False, "cross_chat_auto_send": True, "openers": False, "assistant": False, "jobs": False, "plugin_pitches": True, "openers_groups": False, "openers_friends": False,
            "ephemeral_replies": False, "bot_media": False, "workspace_share": False, "leak_check": True,
            "studio_voice": False, "studio_video": False, "studio_images": False, "studio_special": False,
            "studio_profile": False, "acp_codex": False, "acp_claude": False, "acp_antigravity": False,
        }
        assert initial["revision"] == (await client.get(API)).json()["revision"]
        result = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={"revision": initial["revision"], "id": "openers", "enabled": True})
        assert result.status_code == 200, result.text
        after = result.json()
        assert next(item for item in after["items"] if item["id"] == "openers")["enabled"] is True
        assert app.config.openers.enabled is True and app.config.openers.max_per_day == 3
        for switch in ("openers_groups", "openers_friends"):
            before = path.read_text()
            result = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
                "revision": after["revision"], "id": switch, "enabled": True,
            })
            assert result.status_code == 200, result.text
            after = result.json()
            assert path.with_name("config.toml.bak").read_text() == before
        assert app.config.openers.groups and app.config.openers.friends
        result = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={"revision": after["revision"], "id": "leak_check", "enabled": False})
        assert result.status_code == 200, result.text
        assert app.config.leak_check is False
        assert app.config.models == load_config(path.parent).models  # nothing else in the running config moved

        stale = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={"revision": initial["revision"], "id": "memory_self_edit", "enabled": True})
        assert stale.status_code == 409
        assert app.config.memory_self_edit is False

    text = path.read_text()
    saved = tomllib.loads(text)
    assert saved["openers"] == {"enabled": True, "max_per_day": 3, "groups": True, "friends": True}
    assert saved["leak_check"] is False
    assert "enabled = true  # keep me" in text and "# Keep this comment." in text
    assert path.with_name("config.toml.orig").read_text().startswith(START.splitlines()[0])


async def test_triage_view_names_its_missing_key_variable(dashboard):
    app, path, browser = dashboard
    path.write_text(START.replace('model = "classifier"', 'model = "classifier"\napi_key_env = "TRIAGE_KEY"'))
    async with browser() as client:
        triage = (await client.get(API)).json()["roles"]["triage"]["primary"]
    assert triage["api_key_env"] == "TRIAGE_KEY" and triage["key_set"] is False


async def test_a_permission_save_waits_on_the_disk_once_and_off_the_event_loop(dashboard, monkeypatch):
    import asyncio
    import os
    import threading
    import time

    _, path, browser = dashboard
    synced, threads = [], []
    real_fsync = os.fsync

    def slow_fsync(fd):  # an SD card under load
        synced.append(fd)
        threads.append(threading.current_thread() is threading.main_thread())
        time.sleep(0.3)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        save = asyncio.create_task(client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={"revision": revision, "id": "openers", "enabled": True}))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        assert (await client.get(PERMISSIONS)).status_code == 200  # served while the save waits on the disk
        assert time.monotonic() - started < 0.25 and not save.done()
        assert (await save).status_code == 200
    # Only config.toml itself is synced; the .orig and .bak copies are not worth a wait. None of it on the loop.
    assert len(synced) == 1 and threads == [False]
    assert tomllib.loads(path.read_text())["openers"]["enabled"] is True


@pytest.mark.parametrize(("permission", "field"), [
    ("studio_voice", "voice"), ("studio_video", "video_notes"), ("studio_images", "images"),
    ("studio_special", "special"), ("studio_profile", "profile_photo_follows_preset"),
])
async def test_studio_permission_save_applies_now(dashboard, permission, field):
    app, path, browser = dashboard
    path.write_text(START + '[studio]\nenabled = true\nbase_url = "https://studio.example.org"\n')
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        result = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
            "revision": revision, "id": permission, "enabled": True,
        })
    assert result.status_code == 200
    assert getattr(app.config.studio, field)
    assert tomllib.loads(path.read_text())["studio"] == {
        "enabled": True, "base_url": "https://studio.example.org", field: True,
    }


DESKTOP_STEPS = "/api/permissions/desktop-steps"


async def test_desktop_steps_need_owner_auth_same_origin_and_a_valid_budget(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.post(DESKTOP_STEPS, json={}, headers=ORIGIN_HEADER)).status_code == 403
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        body = {"revision": revision, "max_steps": 40}
        for headers in ({}, {"Origin": "https://other.example.test"}, {"Referer": ORIGIN}):
            assert (await client.post(DESKTOP_STEPS, headers=headers, json=body)).status_code == 403
        for bad in (
            {**body, "max_steps": 9}, {**body, "max_steps": 101}, {**body, "max_steps": "40"}, {**body, "max_steps": True},
            {**body, "max_steps": 40.0}, {**body, "extra": 1}, {"max_steps": 40},
        ):
            response = await client.post(DESKTOP_STEPS, headers=ORIGIN_HEADER, json=bad)
            assert response.status_code == 422, bad
            assert "extra" not in response.json()["detail"]
    assert path.read_text() == START


async def test_desktop_steps_save_writes_config_and_applies_to_the_next_task(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        initial = (await client.get(PERMISSIONS)).json()
        assert initial["desktop_steps"] == {"value": 50, "min": 10, "max": 100}
        result = await client.post(DESKTOP_STEPS, headers=ORIGIN_HEADER, json={"revision": initial["revision"], "max_steps": 45})
        assert result.status_code == 200, result.text
        assert result.json()["desktop_steps"]["value"] == 45
        assert app.config.desktop.max_steps == 45
        stale = await client.post(DESKTOP_STEPS, headers=ORIGIN_HEADER, json={"revision": initial["revision"], "max_steps": 20})
        assert stale.status_code == 409 and app.config.desktop.max_steps == 45
    assert tomllib.loads(path.read_text())["desktop"]["max_steps"] == 45
    assert load_config(path.parent).desktop.max_steps == 45


REPLY_CONTROLS = "/api/permissions/reply-controls"


async def test_reply_controls_need_owner_auth_same_origin_and_valid_bounds(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.post(REPLY_CONTROLS, json={}, headers=ORIGIN_HEADER)).status_code == 403
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        body = {
            "revision": revision,
            "triage_confidence": 0.4,
            "bot_depth_limit": 2,
            "bot_reply_interval_seconds": 30,
        }
        for headers in ({}, {"Origin": "https://other.example.test"}, {"Referer": ORIGIN}):
            assert (await client.post(REPLY_CONTROLS, headers=headers, json=body)).status_code == 403
        for bad in (
            {**body, "triage_confidence": -0.1},
            {**body, "triage_confidence": 1.1},
            {**body, "triage_confidence": True},
            {**body, "bot_depth_limit": -1},
            {**body, "bot_depth_limit": 21},
            {**body, "bot_depth_limit": 2.5},
            {**body, "bot_reply_interval_seconds": -1},
            {**body, "bot_reply_interval_seconds": 301},
            {**body, "extra": 1},
        ):
            response = await client.post(REPLY_CONTROLS, headers=ORIGIN_HEADER, json=bad)
            assert response.status_code == 422, bad
    assert path.read_text() == START


async def test_reply_controls_save_writes_config_and_applies_live(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        initial = (await client.get(PERMISSIONS)).json()
        assert initial["reply_controls"] == {
            "triage_confidence": {"value": 0.35, "min": 0.0, "max": 1.0},
            "bot_depth_limit": {"value": 3, "min": 0, "max": 20},
            "bot_reply_interval_seconds": {"value": 10, "min": 0, "max": 300},
        }
        result = await client.post(REPLY_CONTROLS, headers=ORIGIN_HEADER, json={
            "revision": initial["revision"],
            "triage_confidence": 0.25,
            "bot_depth_limit": 2,
            "bot_reply_interval_seconds": 45,
        })
        assert result.status_code == 200, result.text
        saved = result.json()["reply_controls"]
        assert saved["triage_confidence"]["value"] == 0.25
        assert saved["bot_depth_limit"]["value"] == 2
        assert saved["bot_reply_interval_seconds"]["value"] == 45
        assert app.config.dispatch.triage_confidence == 0.25
        assert app.config.dispatch.bot_depth_limit == 2
        assert app.config.dispatch.bot_reply_interval_seconds == 45
        stale = await client.post(REPLY_CONTROLS, headers=ORIGIN_HEADER, json={
            "revision": initial["revision"],
            "triage_confidence": 0.5,
            "bot_depth_limit": 3,
            "bot_reply_interval_seconds": 10,
        })
        assert stale.status_code == 409
    disk = tomllib.loads(path.read_text())["dispatch"]
    assert disk == {"triage_confidence": 0.25, "bot_depth_limit": 2, "bot_reply_interval_seconds": 45}
    reloaded = load_config(path.parent).dispatch
    assert (reloaded.triage_confidence, reloaded.bot_depth_limit, reloaded.bot_reply_interval_seconds) == (0.25, 2, 45)


JOBS_LIMITS = "/api/permissions/jobs"


async def test_jobs_limits_need_owner_auth_same_origin_and_valid_values(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.post(JOBS_LIMITS, json={}, headers=ORIGIN_HEADER)).status_code == 403
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        body = {"revision": revision, "day_usd": 0.5, "run_usd": 0.2, "active_limit": 15}
        for headers in ({}, {"Origin": "https://other.example.test"}, {"Referer": ORIGIN}):
            assert (await client.post(JOBS_LIMITS, headers=headers, json=body)).status_code == 403
        for bad in (
            {**body, "day_usd": -0.01},
            {**body, "day_usd": "nope"},
            {**body, "day_usd": True},
            {**body, "day_usd": 10**400},
            {**body, "run_usd": -(10**400)},
            {**body, "run_usd": -1},
            {**body, "active_limit": -1},
            {**body, "active_limit": 1.5},
            {**body, "active_limit": True},
            {**body, "extra": 1},
        ):
            response = await client.post(JOBS_LIMITS, headers=ORIGIN_HEADER, json=bad)
            assert response.status_code == 422, bad
    assert path.read_text() == START


def test_jobs_limits_model_rejects_huge_integers_without_overflow():
    from pydantic import ValidationError

    from dom.web.model_settings import JobsLimitsUpdate

    for field, huge in (("day_usd", 10**400), ("run_usd", 10**400), ("day_usd", -(10**400))):
        data = {"revision": "0" * 64, "day_usd": 1.0, "run_usd": 1.0, "active_limit": 1, field: huge}
        with pytest.raises(ValidationError):
            JobsLimitsUpdate(**data)


async def test_jobs_switch_and_limits_save_including_unlimited_and_zero(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        initial = (await client.get(PERMISSIONS)).json()
        assert initial["jobs_limits"]["day_usd"] == 0.3
        assert initial["jobs_limits"]["run_usd"] == 0.1
        assert initial["jobs_limits"]["active_limit"] == 10

        turned_on = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
            "revision": initial["revision"], "id": "jobs", "enabled": True,
        })
        assert turned_on.status_code == 200, turned_on.text
        assert app.config.jobs.enabled is True
        rev = turned_on.json()["revision"]

        unlimited = await client.post(JOBS_LIMITS, headers=ORIGIN_HEADER, json={
            "revision": rev, "day_usd": "unlimited", "run_usd": "unlimited", "active_limit": "unlimited",
        })
        assert unlimited.status_code == 200, unlimited.text
        assert unlimited.json()["jobs_limits"]["day_usd"] == "unlimited"
        assert unlimited.json()["jobs_limits"]["run_usd"] == "unlimited"
        assert unlimited.json()["jobs_limits"]["active_limit"] == "unlimited"
        assert (app.config.jobs.day_usd, app.config.jobs.run_usd, app.config.jobs.active_limit) == (
            "unlimited", "unlimited", "unlimited",
        )

        stale = await client.post(JOBS_LIMITS, headers=ORIGIN_HEADER, json={
            "revision": rev, "day_usd": 0.2, "run_usd": 0.1, "active_limit": 5,
        })
        assert stale.status_code == 409

        zeroed = await client.post(JOBS_LIMITS, headers=ORIGIN_HEADER, json={
            "revision": unlimited.json()["revision"], "day_usd": 0, "run_usd": 0.25, "active_limit": 5,
        })
        assert zeroed.status_code == 200, zeroed.text
        assert (app.config.jobs.day_usd, app.config.jobs.run_usd, app.config.jobs.active_limit) == (0.0, 0.25, 5)

    saved = load_config(path.parent).jobs
    assert saved.enabled is True and (saved.day_usd, saved.run_usd, saved.active_limit) == (0.0, 0.25, 5)


STT_PATH = "/api/media/stt"
STT_TEST = "/api/media/stt/test"


async def test_local_stt_save_and_clear_updates_config_and_live_client(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.post(STT_PATH, json={}, headers=ORIGIN_HEADER)).status_code == 403
    async with browser() as client:
        initial = (await client.get(STT_PATH)).json()
        assert initial["base_url"] == ""
        for bad_body in (
            {
                "revision": initial["revision"], "base_url": "https://public.example.com/v1",
                "model": "whisper-1", "language": "", "api_key_env": "",
            },
            {
                "revision": initial["revision"], "base_url": "http://192.0.2.24:8000/v1",
                "model": "whisper-1", "language": "", "api_key_env": "TELEGRAM_BOT_TOKEN",
            },
        ):
            bad = await client.post(STT_PATH, headers=ORIGIN_HEADER, json=bad_body)
            assert bad.status_code == 422, bad_body
        bad_test = await client.post(STT_TEST, headers=ORIGIN_HEADER, json={
            "base_url": "https://public.example.com/v1", "model": "whisper-1",
            "language": "", "api_key_env": "TELEGRAM_BOT_TOKEN",
        })
        assert bad_test.status_code == 422
        saved = await client.post(STT_PATH, headers=ORIGIN_HEADER, json={
            "revision": initial["revision"], "base_url": "http://192.0.2.24:8000/v1",
            "model": "mlx-community/whisper-large-v3-turbo", "language": "", "api_key_env": "",
        })
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["base_url"] == "http://192.0.2.24:8000/v1"
        assert app.stt is not None and app.stt.model == "mlx-community/whisper-large-v3-turbo"
        assert app.media_describer is not None and app.media_describer.stt is app.stt
        cleared = await client.post(STT_PATH, headers=ORIGIN_HEADER, json={
            "revision": body["revision"], "base_url": "", "model": "whisper-1", "language": "", "api_key_env": "",
        })
        assert cleared.status_code == 200 and app.stt is None
    assert tomllib.loads(path.read_text())["stt"]["base_url"] == ""


ENV_KEYS_PATH = "/api/providers/keys"


async def test_env_keys_endpoint_is_write_only_and_protects_system_credentials(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.post(ENV_KEYS_PATH, json={}, headers=ORIGIN_HEADER)).status_code == 403
    async with browser() as client:
        bad = await client.post(ENV_KEYS_PATH, headers=ORIGIN_HEADER, json={
            "name": "TELEGRAM_BOT_TOKEN", "value": "123456:bad",
        })
        assert bad.status_code == 422
        saved = await client.post(ENV_KEYS_PATH, headers=ORIGIN_HEADER, json={
            "name": "ANTHROPIC_API_KEY", "value": FAKE_ANTHROPIC_KEY,
        })
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert FAKE_ANTHROPIC_KEY not in saved.text
        assert {"name": "ANTHROPIC_API_KEY", "set": True, "in_dotenv": True} in body["keys"]
        listed = await client.get(ENV_KEYS_PATH)
        assert listed.status_code == 200 and FAKE_ANTHROPIC_KEY not in listed.text
    assert app.config.secret("ANTHROPIC_API_KEY") == FAKE_ANTHROPIC_KEY


@pytest.mark.parametrize("bad_value", [
    "key with spaces",
    "sk-café-secret",
    "x" * 513,
    "tab\tsecret",
])
async def test_env_keys_endpoint_rejects_invalid_dotenv_values_with_422(dashboard, bad_value):
    app, path, browser = dashboard
    before = (path.parent / ".env").read_text()
    async with browser() as client:
        response = await client.post(ENV_KEYS_PATH, headers=ORIGIN_HEADER, json={
            "name": "ANTHROPIC_API_KEY", "value": bad_value,
        })
    assert response.status_code == 422, response.text
    assert bad_value not in response.text
    assert (path.parent / ".env").read_text() == before


async def test_save_says_when_the_provider_budget_is_spent(dashboard, monkeypatch):
    app, path, browser = dashboard
    monkeypatch.setenv("OPENROUTER_API_KEY", "example-openrouter-key")

    def handler(request):
        return httpx.Response(403, json={"error": {
            "message": "Workspace daily budget exceeded",
            "metadata": {"limit_source": "openrouter_workspace_budget", "scope": "workspace", "limit_usd": 0.5,
                         "resets_at": "2026-11-25T00:00:00.000Z"}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        bad = await _save(client, "chat", PRIMARY, [{"base_url": "https://openrouter.ai/api/v1", "model": "m",
                                                     "api_key_env": "OPENROUTER_API_KEY"}])
        assert bad.status_code == 422
        error = bad.json()["errors"][0]["error"]
        assert error.startswith("OpenRouter's workspace budget ($0.50) is used up.") and "Resets 25 Nov" in error
        assert path.read_text() == START


async def test_embedding_role_is_tested_with_an_embedding_request_saved_and_staged(dashboard):
    app, path, browser = dashboard
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body["model"]))
        if body["model"] == "broken-embed":
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        embed = dict(PRIMARY, model="embed-model")
        # No reasoning effort on an embedding model.
        assert (await _save(client, "embedding", dict(embed, reasoning_effort="high"))).status_code == 422
        bad = await _save(client, "embedding", dict(embed, model="broken-embed"))
        assert bad.status_code == 422 and bad.json()["errors"] == [{"index": 0, "error": "Provider returned HTTP 503."}]
        assert seen == [("/v1/embeddings", "broken-embed")]
        saved = await _save(client, "embedding", embed)
        assert saved.status_code == 200
        assert saved.json()["roles"]["embedding"]["primary"]["model"] == "embed-model"
        assert not saved.json()["restart_required"]
        assert app.knowledge.staged_router is not None  # a new model waits for the owner's reindex confirm
        revision = saved.json()["revision"]
        tested = (await client.post(API + "/test", headers=ORIGIN_HEADER, json={"revision": revision, "role": "embedding", "index": 0})).json()
        assert tested["ok"] and tested["reply"] == "3 dimensions"
        # Embedding may be left unset: meaning search is then off.
        assert (await _save(client, "embedding", None)).status_code == 200


async def test_a_subscription_agent_switch_saves_and_puts_the_agent_in_the_routes_at_once(dashboard):
    from dom.acp import AcpClient

    app, path, browser = dashboard
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        items = {item["id"]: item for item in (await client.get(PERMISSIONS)).json()["items"]}
        assert "Not zero data retention" in items["acp_claude"]["description"] and "terms" in items["acp_claude"]["description"]
        result = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={"revision": revision, "id": "acp_claude", "enabled": True})
        assert result.status_code == 200, result.text
        assert tomllib.loads(path.read_text())["acp"] == {"claude": {"enabled": True}}
        assert app.config.acp.claude.enabled and not app.config.acp.codex.enabled
        for route in (app.escalation_client, app.draft_client):
            assert isinstance(route.providers[0], AcpClient) and route.providers[0].name == "claude"
        assert not any(isinstance(provider, AcpClient) for provider in app.client.providers)  # chat never has one
        off = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
            "revision": result.json()["revision"], "id": "acp_claude", "enabled": False})
        assert off.status_code == 200
        assert not any(isinstance(provider, AcpClient) for provider in app.escalation_client.providers)


REFUSED_AGENTS = [
    ("antigravity", "no way to turn its tools off yet"),
    ("codex", "it needs its own sign-in and a live check that its tools stay off first"),
]


@pytest.mark.parametrize("name,reason", REFUSED_AGENTS)
async def test_an_agent_whose_tools_cannot_be_turned_off_cannot_be_switched_on(dashboard, name, reason):
    app, path, browser = dashboard
    async with browser() as client:
        data = (await client.get(PERMISSIONS)).json()
        items = {item["id"]: item for item in data["items"]}
        assert not items[f"acp_{name}"]["available"] and reason in items[f"acp_{name}"]["needs"]
        assert items["acp_claude"]["available"]  # the one agent that can be switched on
        refused = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
            "revision": data["revision"], "id": f"acp_{name}", "enabled": True})
        assert refused.status_code == 409 and reason in refused.json()["detail"]
        assert not getattr(app.config.acp, name).enabled and "acp" not in tomllib.loads(path.read_text())


def test_folding_the_legacy_role_appends_to_chat_fallbacks_and_keeps_their_comments():
    import tomlkit

    from dom.config import ProviderEndpoint
    from dom.web.model_settings import set_role

    document = tomlkit.parse("""\
[models.chat]
base_url = "http://localhost:8000/v1"
model = "chat-model"  # Chat comment.

[[models.chat.fallbacks]]
base_url = "http://localhost:8003/v1"
model = "own-backup"  # Own backup comment.

[models.fallback]
base_url = "https://fallback.example.test/v1"
model = "backup-model"
api_key_env = "BACKUP_KEY"
""")
    set_role(document, "media", [ProviderEndpoint(base_url="http://localhost:8001/v1", model="media-model")])
    text = tomlkit.dumps(document)
    models = tomllib.loads(text)["models"]
    assert "fallback" not in models
    assert [item["model"] for item in models["chat"]["fallbacks"]] == ["own-backup", "backup-model"]
    assert "# Chat comment." in text and "# Own backup comment." in text
    assert models["media"]["model"] == "media-model"


PINGS = "/api/permissions/between-chats"


async def test_pings_between_chats_save_to_config_at_once(dashboard):
    app, path, browser = dashboard
    async with browser(authorized=False) as client:
        assert (await client.post(PINGS, json={}, headers=ORIGIN_HEADER)).status_code == 403
    async with browser() as client:
        initial = (await client.get(PERMISSIONS)).json()
        assert initial["between_chats_pings"] == "shadow"
        body = {"revision": initial["revision"], "pings": "on"}
        assert (await client.post(PINGS, json=body)).status_code == 403  # no same-origin header
        for bad in ({**body, "pings": "loud"}, {**body, "pings": True}, {**body, "extra": 1}):
            assert (await client.post(PINGS, headers=ORIGIN_HEADER, json=bad)).status_code == 422, bad
        result = await client.post(PINGS, headers=ORIGIN_HEADER, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["between_chats_pings"] == "on" and app.config.between_chats.pings == "on"
    assert tomllib.loads(path.read_text())["between_chats"] == {"pings": "on"}
    assert path.read_text().startswith("# Keep the instance options and comments.")


async def test_follow_ups_between_chats_save_to_config_at_once(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        initial = (await client.get(PERMISSIONS)).json()
        assert initial["between_chats_follow_ups"] == "shadow"
        body = {"revision": initial["revision"], "follow_ups": "off"}
        for bad in ({**body, "follow_ups": "loud"}, {**body, "follow_ups": False}, {**body, "extra": 1}):
            assert (await client.post(PINGS + "/follow-ups", headers=ORIGIN_HEADER, json=bad)).status_code == 422, bad
        result = await client.post(PINGS + "/follow-ups", headers=ORIGIN_HEADER, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["between_chats_follow_ups"] == "off" and app.config.between_chats.follow_ups == "off"
    assert tomllib.loads(path.read_text())["between_chats"] == {"follow_ups": "off"}


@pytest.mark.parametrize("field,route", [
    ("pings", ""), ("follow_ups", "/follow-ups"), ("pass_on", "/pass-on"),
])
@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
async def test_between_chats_every_mode_saves_and_reloads(dashboard, field, route, mode):
    """Each mode the page offers must survive the save and the next load of the permissions page."""
    app, path, browser = dashboard
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        result = await client.post(PINGS + route, headers=ORIGIN_HEADER, json={"revision": revision, field: mode})
        assert result.status_code == 200, result.text
        assert result.json()[f"between_chats_{field}"] == mode
        reloaded = await client.get(PERMISSIONS)
        assert reloaded.status_code == 200, reloaded.text
        assert reloaded.json()[f"between_chats_{field}"] == mode
    assert tomllib.loads(path.read_text())["between_chats"][field] == mode


def test_permissions_response_types_hold_every_config_value():
    """A setting's response type must be able to hold whatever the config allows, or a save breaks the page."""
    from typing import get_args

    from dom.config import BetweenChatsConfig, StudioConfig
    from dom.web.model_settings import Permissions

    pairs = [
        ("between_chats_pings", BetweenChatsConfig, "pings"),
        ("between_chats_follow_ups", BetweenChatsConfig, "follow_ups"),
        ("between_chats_pass_on", BetweenChatsConfig, "pass_on"),
        ("profile_photo_every_days", StudioConfig, "profile_photo_every_days"),
    ]
    for view_field, source, source_field in pairs:
        assert set(get_args(Permissions.model_fields[view_field].annotation)) == set(
            get_args(source.model_fields[source_field].annotation)
        ), view_field
