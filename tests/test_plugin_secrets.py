"""S5 (docs/superpowers/specs/2026-12-08-stage5-safety.md §4.4): a saved secret, by name, for an approved plugin.

The manifest declares the names; approving the version makes a `plugin_secret` allowance for each; at call time Dom's
code adds the allowed values to the request line, and `_dom.secret(name)` reads them in the sandbox. What comes back
(the result, an error, storage) is scrubbed of the value in every form the tracer knows. Trials and page checks get a
fixed fake value. The value never reaches a model, a tool argument or result, a trace, the turn log, usage rows or
plugin storage."""

from __future__ import annotations

import html
import io
import json
import re
import logging
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from aiogram.types import ExternalReplyInfo, MessageOriginUser, User

from dom import allowances
from dom.plugins import built, registry as plugin_registry
from dom.plugins.manifest import Manifest
from dom.plugins.runner import PluginError, PluginRunner, exchange
from dom.plugins.secrets import OWNER_ONLY, OWNER_ONLY_PANEL, TRIAL_SECRET
from dom.presence import read_habits
from dom.tracer import secret_forms, value_redactor
from test_owner_events import press
from test_plugin_tools import JSON, _ref, decide, review_code
from tghelpers import OWNER

CANARY = "CANARY_S5_SECRET_VALUE_7391"
OTHER = "CANARY_S5_OTHER_VALUE_2846"
NAME = "bus-api-key"
STRANGER = User(id=4242, is_bot=False, first_name="Stranger")
MANIFEST = f"""name = "bus"
description = "Bus times"
version = "1"
storage = true
secrets = ["{NAME}"]
[[tools]]
name = "echo"
description = "Echo the key back"
parameters = {{type = "object"}}
"""
MAIN = """import base64, json, sys, urllib.parse
from _dom import tool, self_test, secret, run, save_storage


@tool
def echo():
    value = secret("bus-api-key")
    if value is None:
        return "no key; other=" + str(secret("other"))
    save_storage({"kept": value})
    print("stderr " + value, file=sys.stderr)
    return " | ".join([
        value, json.dumps({"k": value}), urllib.parse.quote(value), base64.b64encode(value.encode()).decode(),
        "other=" + str(secret("other")),
    ])


@self_test
def check():
    return "trial key: " + str(secret("bus-api-key"))


run()
"""


def local_execute(self, snapshot, request, network, *, structured=False, save_storage=None):
    """The sandbox's exchange, run here without a sandbox (as tests/test_build_fixtures.py's LocalPlugins does)."""
    with tempfile.TemporaryDirectory(prefix="dom-plugin-") as directory:
        folder = Path(directory)
        for relative, content in {**snapshot.files, "_dom/__init__.py": built.lib()["_dom/__init__.py"].encode()}.items():
            (folder / relative).parent.mkdir(parents=True, exist_ok=True)
            (folder / relative).write_bytes(content)
        boot = f"import runpy, sys; sys.path.append({str(folder)!r}); runpy.run_path({str(folder / 'main.py')!r}, run_name='__main__')"
        process = subprocess.Popen([sys.executable, "-I", "-S", "-c", boot], cwd=folder, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        options = {"save_storage": save_storage} if save_storage is not None else {}
        return exchange(process, request, snapshot.manifest.timeout_seconds, structured=structured, **options)


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(PluginRunner, "self_test", lambda self: True)
    monkeypatch.setattr(PluginRunner, "_execute_locked", local_execute)


async def save(app, name: str = NAME, value: str = CANARY) -> None:
    await app.secrets.put("owner_secret", name, {"value": value, "label": name})
    await app.store.upsert_owner_secret(name, name, "2026-12-09T00:00:00+00:00")


async def draft(app, manifest: str = MANIFEST, main: str = MAIN):
    await app.proposals.create("plugin", "", {
        "name": "bus", "description": "Bus times", "files": {"main.py": main}, "manifest_toml": manifest,
    }, "test")
    row, = await app.store.list_plugins()
    return row


async def approve(app, browser, row) -> None:
    async with browser(app) as client:
        await review_code(client, row)
        assert (await decide(client, row)).status_code == 200


async def call_echo(app) -> str:
    from dom.plugins.tools import run_tool
    from dom.tools import TurnCtx

    plugin = next(plugin for plugin in await app.plugins.approved() if plugin.manifest.name == "bus")
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app)
    kind, text = await run_tool(app, plugin, plugin.manifest.tools[0], {}, ctx)
    assert kind == "ok", text
    return text


def forms() -> set[str]:
    return secret_forms(CANARY)


# ---- the manifest ---------------------------------------------------------------------------------------------------


def test_a_manifest_declares_up_to_four_secret_names():
    assert Manifest.parse(MANIFEST).secrets == (NAME,)
    assert Manifest.parse(MANIFEST.replace(f'secrets = ["{NAME}"]\n', "")).secrets == ()
    five = ", ".join(f'"key-{n}"' for n in range(5))
    for bad, why in (
        (f"secrets = [{five}]", "at most 4"),
        ('secrets = ["a", "a"]', "twice"),
        ('secrets = ["no spaces"]', "name"),
        ('secrets = [""]', "name"),
        ('secrets = "bus-api-key"', "list"),
        ("secrets = [1]", "name"),
    ):
        with pytest.raises(ValueError, match=why):
            Manifest.parse(MANIFEST.replace(f'secrets = ["{NAME}"]', bad))


def test_only_an_owner_only_plugin_may_declare_a_secret():
    with pytest.raises(ValueError, match="owner_dm"):
        Manifest.parse(MANIFEST + 'scopes = ["owner_dm", "group"]\n')
    with pytest.raises(ValueError, match="owner_dm"):
        Manifest.parse(MANIFEST + '[[commands]]\nname = "bus"\ndescription = "Bus"\nscopes = ["friend_dm"]\n')
    with pytest.raises(ValueError, match="owner_dm"):
        Manifest.parse(MANIFEST + '[page]\nentry = "page/index.html"\ntitle = "Bus"\nscopes = ["group"]\n')


def test_adding_a_secret_is_a_surface_change():
    without = Manifest.parse(MANIFEST.replace(f'secrets = ["{NAME}"]\n', ""))
    assert plugin_registry._surfaces(without) != plugin_registry._surfaces(Manifest.parse(MANIFEST))


# ---- the whole path -------------------------------------------------------------------------------------------------


async def test_the_value_reaches_only_the_plugin(make_app, browser, monkeypatch, local, caplog):
    """The canary: in the plugin's request line and nowhere else. Not in a model request, a tool argument or result,
    a trace, the turn log, a usage row, plugin storage, a Telegram message, a log line or any file under Dom's home."""
    caplog.set_level(logging.DEBUG)
    app = make_app()
    await save(app)
    await save(app, "other", OTHER)
    row = await draft(app)
    # The trial ran with the fixed fake value, never the real one.
    assert TRIAL_SECRET in row["test_run_json"] and CANARY not in row["test_run_json"]
    await approve(app, browser, row)
    assert [(r["kind"], r["subject"], r["target"], r["made_via"]) for r in await app.store.pac_read(allowances.list_all)] == [
        ("plugin_secret", NAME, "bus", "approval"),
    ]

    requests = []

    async def complete(messages, schemas):
        requests.append((json.dumps(messages, default=str), json.dumps(schemas)))
        if len(requests) == 1:
            return {"role": "assistant", "tool_calls": [{"id": "t", "function": {"name": "plugin_bus_echo", "arguments": "{}"}}]}
        return {"role": "assistant", "content": '{"bubbles":[{"text":"done"}]}'}

    monkeypatch.setattr(app.client, "complete", complete)
    now = app.dispatch.now()
    await app.dispatch._compose_turn(OWNER, "owner_dm", None, None, [], now + timedelta(minutes=5), 0, False,
                                     read_habits(app.home))
    assert len(requests) == 2
    result = requests[1][0]
    assert "[redacted]" in result and "other=None" in result  # it ran, got its key, and nothing undeclared
    for form in forms():
        for request, schemas in requests:
            assert form not in request and form not in schemas, form
        assert form not in caplog.text and form not in str(app.bot.calls), form
    stored = app.store._conn.execute("SELECT value_json FROM plugin_storage").fetchall()
    assert stored and all(CANARY not in row[0] for row in stored) and "[redacted]" in stored[0][0]
    for path in Path(app.home.root).rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            for form in forms():
                assert form.encode() not in data, (path, form)


async def test_removing_the_allowance_stops_the_next_call(make_app, browser, local):
    app = make_app()
    await save(app)
    await approve(app, browser, await draft(app))
    assert "[redacted]" in await call_echo(app)
    allowance, = await app.store.pac_read(allowances.list_all)
    async with browser(app) as client:
        response = await client.post("/api/access/allowances/remove", json={"id": allowance["id"]}, headers=JSON)
        assert response.status_code == 200
    assert "no key" in await call_echo(app)


async def test_an_undeclared_or_unsaved_secret_is_nothing(make_app, browser, local):
    app = make_app()
    await save(app, "other", OTHER)  # saved, but the plugin does not declare it
    await approve(app, browser, await draft(app))
    assert "no key; other=None" in await call_echo(app)


async def test_a_short_value_is_never_handed_over(make_app, browser, local):
    """Redaction leaves values under 8 characters alone inside words, so a plugin never gets one."""
    app = make_app()
    await save(app, value="short1")
    await approve(app, browser, await draft(app))
    assert "no key" in await call_echo(app)


async def test_errors_and_storage_are_scrubbed_in_the_runner(tmp_path, local):
    from dom.plugins.manifest import read_plugin

    folder = tmp_path / "bus"
    folder.mkdir()
    (folder / "plugin.toml").write_text(MANIFEST.replace("storage = true\n", ""))
    (folder / "main.py").write_text(
        "from _dom import tool, secret, run\n\n@tool\ndef echo():\n    raise ValueError('bad key ' + secret('bus-api-key'))\n\nrun()\n"
    )
    plugin = read_plugin(folder)
    runner = PluginRunner(home=tmp_path / "home")
    with pytest.raises(PluginError) as raised:
        runner.run(folder, "echo", {}, plugin.manifest, approved_hash=plugin.hash, secrets={NAME: CANARY})
    assert CANARY not in str(raised.value) and "[redacted]" in str(raised.value)


async def test_a_page_check_gets_the_fake_value(tmp_path, local):
    from dom.plugins.manifest import read_plugin

    folder = tmp_path / "bus"
    folder.mkdir()
    (folder / "plugin.toml").write_text(MANIFEST.replace("storage = true\n", ""))
    (folder / "main.py").write_text("from _dom import tool, secret, run\n\n@tool\ndef echo():\n    return secret('bus-api-key')\n\nrun()\n")
    plugin = read_plugin(folder)
    assert PluginRunner(home=tmp_path / "home").page_call(plugin, "echo", {}) == TRIAL_SECRET


def test_domtest_hands_declared_names_the_fake_value(tmp_path):
    project = tmp_path / "project"
    (project / "plugin").mkdir(parents=True)
    (project / "plugin" / "plugin.toml").write_text(MANIFEST.replace("storage = true\n", ""))
    (project / "plugin" / "main.py").write_text(
        "from _dom import tool, secret, run\n\n@tool\ndef echo():\n    return f'{secret(\"bus-api-key\")} {secret(\"x\")}'\n\nrun()\n"
    )
    lib = tmp_path / "lib"
    for relative, text in built.lib().items():
        (lib / relative).parent.mkdir(parents=True, exist_ok=True)
        (lib / relative).write_text(text)
    script = f"import sys; sys.path.insert(0, {str(lib)!r}); import domtest; print(domtest.call('tool', 'echo'))"
    done = subprocess.run([sys.executable, "-c", script], cwd=project, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == f"{TRIAL_SECRET} None"
    assert tomllib.loads((project / "plugin" / "plugin.toml").read_text())["secrets"] == [NAME]


# ---- the card -------------------------------------------------------------------------------------------------------


async def test_the_card_names_the_secret_and_offers_the_secure_card_when_it_is_not_set(make_app, local):
    app = make_app()
    await draft(app)
    sent = " ".join(str(call) for call in app.bot.of("send", OWNER))
    assert f"Uses your saved secret: {NAME} · not set" in sent
    markup = next(call[3]["reply_markup"] for call in app.bot.of("send", OWNER) if call[3].get("reply_markup"))
    buttons = {button.text: button.callback_data for row in markup.inline_keyboard for button in row}
    assert f"Save {NAME}" in buttons
    await press(app, buttons[f"Save {NAME}"])
    pending = await app.secret_requests.pending_list()
    assert [(item["label"], item["target_key"]) for item in pending] == [(NAME, NAME)]


async def test_the_review_page_names_the_secret_and_whether_it_is_set(make_app, browser, local):
    app = make_app()
    row = await draft(app)
    async with browser(app) as client:
        review = (await client.get(f"/api/system/plugins/{row['name']}/{row['hash']}")).json()
        assert review["secrets"] == [{"name": NAME, "set": False, "short": False, "allowed": True}]
        sent = await client.post("/api/system/plugins/secret", json=_ref(row) | {"secret": NAME}, headers=JSON)
        assert sent.status_code == 200
        assert [(item["label"], item["target_key"]) for item in await app.secret_requests.pending_list()] == [(NAME, NAME)]
        undeclared = await client.post("/api/system/plugins/secret", json=_ref(row) | {"secret": "other"}, headers=JSON)
        assert undeclared.status_code == 409
        await save(app)
        review = (await client.get(f"/api/system/plugins/{row['name']}/{row['hash']}")).json()
        assert review["secrets"] == [{"name": NAME, "set": True, "short": False, "allowed": True}]


async def test_deleting_the_plugin_takes_its_allowances(make_app, browser, local):
    app = make_app()
    row = await draft(app)
    await approve(app, browser, row)
    assert await app.store.pac_read(allowances.list_all)
    assert await app.plugins.delete("bus", row["hash"]) == "Deleted"
    assert await app.store.pac_read(allowances.list_all) == []


async def test_an_approved_version_that_drops_a_secret_drops_its_allowance(make_app, browser, local):
    app = make_app()
    await approve(app, browser, await draft(app))
    plain = MANIFEST.replace(f'secrets = ["{NAME}"]\n', "").replace('version = "1"', 'version = "2"')
    row = await draft(app, plain, MAIN.replace("secret(\"bus-api-key\")", "None"))
    await approve(app, browser, row)
    assert await app.store.pac_read(allowances.list_all) == []


async def test_a_reply_that_read_outside_content_cannot_use_a_secret(make_app, browser, local, monkeypatch):
    from dom.plugins.tools import run_tool
    from dom.tools import TurnCtx

    app = make_app()
    await save(app)
    await approve(app, browser, await draft(app))
    plugin = next(plugin for plugin in await app.plugins.approved() if plugin.manifest.name == "bus")
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app)
    ctx.mark_untrusted()
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **k: pytest.fail("ran with outside content"))
    kind, text = await run_tool(app, plugin, plugin.manifest.tools[0], {}, ctx)
    assert kind == "dom" and "outside content" in text


def test_the_outside_content_refusal_says_why_and_what_works():
    """Asking again fails again while the content that marked the reply is still in the chat, so the refusal says what
    clears it: for a photo or file, a few more messages; for a forward or a quote, /fresh; or the owner types the
    plugin's /command himself or opens its panel on the dashboard."""
    from dom.plugins import secrets as plugin_secrets

    text = plugin_secrets.TAINTED
    assert "ask again" not in text.lower().replace("asking again won't help", "")
    for needed in ("Tell the owner", "photo", "a few more messages", "forward", "/fresh", "himself", "dashboard",
                   "next message"):
        assert needed in text, needed


def test_the_full_card_lists_each_secret_and_its_save_button():
    from dom import proposals

    body = {"name": "bus", "description": "Bus times", "hash": "a" * 64, "network": False, "storage": False,
            "test_run": None, "tools": [], "commands": [], "panels": [], "files": {"main.py": 10},
            "secrets": [NAME, "other-key"], "unset": ["other-key"]}
    text = proposals.summary({"kind": "plugin", "title": "Plugin: bus", "body_json": json.dumps(body)})
    assert f"Uses your saved secret: {NAME}\n" in text and "Uses your saved secret: other-key · not set" in text
    assert [(b.text, b.callback_data) for b in proposals.secret_buttons(body, "P7")] == [("Save other-key", "prop:secret:P7:1")]


# ---- review fixes ----------------------------------------------------------------------------------------------------


async def test_a_value_saved_with_spaces_around_it_is_saved_without_them(make_app):
    """A pasted key often carries a space or a line break at its ends: Dom keeps the key, so a plugin that strips it
    holds exactly what Dom scrubs."""
    app = make_app()
    request = await app.secret_requests.create(label=NAME, reason="bus times", target="secret", key=NAME)
    await app.secret_requests.submit(request_id=request["request_id"], value=f"  {CANARY}\n")
    assert (await app.secrets.get("owner_secret", NAME))["value"] == CANARY
    blank = await app.secret_requests.create(label="blank", reason="bus times", target="secret", key="blank")
    with pytest.raises(ValueError):
        await app.secret_requests.submit(request_id=blank["request_id"], value="   ")


async def test_a_value_saved_before_with_spaces_is_handed_over_and_scrubbed_without_them(make_app, browser, local):
    app = make_app()
    await save(app, value=f"  {CANARY}  ")
    stripping = MAIN.replace('value = secret("bus-api-key")', 'value = (secret("bus-api-key") or "").strip() or None')
    await approve(app, browser, await draft(app, main=stripping))
    text = await call_echo(app)
    assert "[redacted]" in text and "CANARY" not in text


def test_the_redactor_matches_the_value_without_the_spaces_around_it():
    redact = value_redactor([f"  {CANARY}\n"])
    assert redact(f"upstream said: bad key {CANARY}.") == "upstream said: bad key [redacted]."


def test_the_redactor_matches_lowercase_percent_escapes_and_html_escapes():
    value = "CANARY/S5&<value>=7391"
    redact = value_redactor([value])
    quoted = urllib.parse.quote(value, safe="")
    for form in (
        re.sub(r"%[0-9A-F]{2}", lambda match: match.group().lower(), quoted),  # %2f, as some clients write it
        html.escape(value), html.escape(value, quote=False),
    ):
        assert form != value
        assert redact(f"x {form} y") == "x [redacted] y", form


def test_stderr_is_scrubbed_before_it_is_cut(monkeypatch):
    """A value that straddles where the log line is cut leaves no prefix of it behind."""
    from dom.plugins import container_runner, runner

    raw = b"x" * 490 + CANARY.encode() + b" more"
    token = runner._SCRUB.set(value_redactor([CANARY]))
    try:
        detail = runner.stderr_detail(raw)
    finally:
        runner._SCRUB.reset(token)
    assert "CANARY" not in detail and len(detail) <= runner.STDERR_LOGGED
    kept = bytearray()
    container_runner._drain(io.BytesIO(raw), kept)
    assert bytes(kept) == raw  # the container keeps enough to scrub, and the cut comes after


async def test_approving_grants_in_the_same_transaction(make_app, browser, local, monkeypatch):
    """A crash while granting leaves the version pending, never approved with no allowance."""
    app = make_app()
    row = await draft(app)

    def crash(*args, **kwargs):
        raise RuntimeError("crash")

    monkeypatch.setattr(allowances, "grant_plugin", crash)
    async with browser(app) as client:
        await review_code(client, row)
        with pytest.raises(RuntimeError):
            await decide(client, row)
    row, = await app.store.list_plugins()
    assert row["status"] == "pending"


async def test_a_secret_goes_to_the_owners_own_dm_only(make_app, browser, local, monkeypatch):
    from dom.plugins.tools import run_tool
    from dom.tools import TurnCtx

    app = make_app()
    await save(app)
    await approve(app, browser, await draft(app))
    plugin = next(plugin for plugin in await app.plugins.approved() if plugin.manifest.name == "bus")
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **k: pytest.fail("ran outside the owner's DM"))
    someone_else = TurnCtx("owner_dm", OWNER, 777, app.home, app.store, OWNER, app=app)
    assert await run_tool(app, plugin, plugin.manifest.tools[0], {}, someone_else) == ("dom", OWNER_ONLY)
    friend = TurnCtx("friend_dm", 777, 777, app.home, app.store, OWNER, app=app)  # refused by its scopes already
    assert (await run_tool(app, plugin, plugin.manifest.tools[0], {}, friend))[0] == "dom"


async def test_a_short_secret_says_so_on_the_card_and_the_review_page(make_app, browser, local):
    app = make_app()
    await save(app, value="short1")
    row = await draft(app)
    sent = " ".join(str(call) for call in app.bot.of("send", OWNER))
    assert f"Uses your saved secret: {NAME} · too short (needs 8+ characters)" in sent
    async with browser(app) as client:
        review = (await client.get(f"/api/system/plugins/{row['name']}/{row['hash']}")).json()
        assert review["secrets"] == [{"name": NAME, "set": True, "short": True, "allowed": True}]
        sent = await client.post("/api/system/plugins/secret", json=_ref(row) | {"secret": NAME}, headers=JSON)
        assert sent.status_code == 200  # saving it again replaces it


def test_a_network_plugin_with_a_secret_says_it_can_send_it_anywhere():
    from dom import proposals
    from dom.plugins.manifest import SECRET_NETWORK_NOTICE

    body = {"name": "bus", "description": "Bus times", "hash": "a" * 64, "network": True, "storage": False,
            "test_run": None, "tools": [], "commands": [], "panels": [], "files": {"main.py": 10},
            "secrets": [NAME], "unset": []}
    text = proposals.summary({"kind": "plugin", "title": "Plugin: bus", "body_json": json.dumps(body)})
    assert SECRET_NETWORK_NOTICE in text and "internet" in SECRET_NETWORK_NOTICE
    assert SECRET_NETWORK_NOTICE not in proposals.summary(
        {"kind": "plugin", "title": "Plugin: bus", "body_json": json.dumps({**body, "network": False})})


# ---- commands and panels --------------------------------------------------------------------------------------------

SURFACES = MANIFEST + """[[commands]]
name = "bus"
description = "Next bus"
[[panels]]
id = "times"
title = "Bus times"
"""


async def surfaces_app(make_app, browser, monkeypatch):
    """The bus plugin with a command and a panel, approved, and a runner that records what each request was handed."""
    app = make_app()
    await save(app)
    await approve(app, browser, await draft(app, SURFACES))
    calls = []

    def run_request(folder, request, manifest, *, approved_hash, secrets=None):
        calls.append(secrets)
        return "next bus at 9" if "command" in request else {"title": "Bus times"}

    monkeypatch.setattr(app.plugin_runner, "run_request", run_request)
    return app, calls


async def bus_command(app, msg_id=50, **extra):
    from dom.telegram import handlers
    from tghelpers import drain_dispatch, tg

    before = len(app.bot.of("send", OWNER))
    await handlers.handle_message(app, tg(OWNER, OWNER, text="/bus home", msg_id=msg_id, **extra))
    await drain_dispatch(app.dispatch)
    return [call[2] for call in app.bot.of("send", OWNER)[before:]]


async def test_the_owners_own_command_hands_the_secret_over(make_app, browser, local, monkeypatch):
    app, calls = await surfaces_app(make_app, browser, monkeypatch)
    assert await bus_command(app) == ["next bus at 9"]
    assert calls == [{NAME: CANARY}]


@pytest.mark.parametrize("extra", [
    pytest.param({"forward_origin": MessageOriginUser(date=datetime(2026, 1, 1), sender_user=STRANGER)}, id="forwarded"),
    pytest.param({"via_bot": User(id=4343, is_bot=True, first_name="Inline", username="inline_example_bot")},
                 id="via_bot"),
    pytest.param({"external_reply": ExternalReplyInfo(
        origin=MessageOriginUser(date=datetime(2026, 1, 1), sender_user=STRANGER))}, id="quoted"),
])
async def test_a_command_he_did_not_type_never_gets_the_secret(make_app, browser, local, monkeypatch, extra):
    """As /relay: a forwarded, inline-bot or quoted /command is someone else's words, so a plugin with a saved secret
    does not run on it."""
    app, calls = await surfaces_app(make_app, browser, monkeypatch)
    sent = await bus_command(app, **extra)
    assert calls == []
    assert sent and "yourself" in sent[0]


async def test_a_panel_outside_the_owners_context_never_gets_the_secret(make_app, browser, local, monkeypatch):
    from dom.plugins import surfaces

    app, calls = await surfaces_app(make_app, browser, monkeypatch)
    plugin, panel = await surfaces.find_panel(app, "bus", "times")
    data, error = await surfaces.run_panel(app, plugin, panel, owner=False)
    assert data is None and error == OWNER_ONLY_PANEL and calls == []
    data, error = await surfaces.run_panel(app, plugin, panel, owner=True)
    assert error is None and calls == [{NAME: CANARY}]


async def test_every_hand_over_checks_the_owner_and_the_taint(make_app, browser, local):
    """The one helper every call site goes through refuses before it reads a value."""
    from dom.plugins import secrets as plugin_secrets

    app = make_app()
    await save(app)
    await approve(app, browser, await draft(app))
    plugin = next(plugin for plugin in await app.plugins.approved() if plugin.manifest.name == "bus")
    with pytest.raises(plugin_secrets.Refused, match="owner's own DM"):
        await plugin_secrets.options(app, plugin, owner=False)
    with pytest.raises(plugin_secrets.Refused, match="outside content"):
        await plugin_secrets.options(app, plugin, owner=True, outside=True)
    assert await plugin_secrets.options(app, plugin, owner=True) == {"secrets": {NAME: CANARY}}


def test_the_stderr_read_holds_the_longest_form_of_the_longest_secret():
    """A 4096-character secret of astral characters is 12 bytes a character JSON-escaped (a surrogate pair of \\uXXXX):
    the read still holds it whole, so no part of it reaches the log line."""
    from dom.plugins import runner
    from dom.secrets import SECRET_VALUE_LIMIT

    value = "\U0001f600" * SECRET_VALUE_LIMIT
    raw = b"x" * 490 + json.dumps(value)[1:-1].encode() + b" more"
    token = runner._SCRUB.set(value_redactor([value]))
    try:
        detail = runner.stderr_detail(raw[:runner.STDERR_READ])
    finally:
        runner._SCRUB.reset(token)
    assert "\\ud83d" not in detail and "[redacted]" in detail


async def test_a_secret_saved_again_after_a_delete_waits_for_the_owner_to_allow_it(make_app, browser, local):
    app = make_app()
    await save(app)
    row = await draft(app)
    await approve(app, browser, row)
    assert "[redacted]" in await call_echo(app)
    async with browser(app) as client:
        deleted = await client.post("/api/access/secrets/delete", json={"key": NAME}, headers=JSON)
        assert deleted.status_code == 200
        await save(app, value=CANARY + "2")  # rotated: a new value, saved under the same name
        url = f"/api/system/plugins/{row['name']}/{row['hash']}"
        assert (await client.get(url)).json()["secrets"] == [{"name": NAME, "set": True, "short": False, "allowed": False}]
        assert "no key" in await call_echo(app)  # the plugin gets nothing until the owner says so

        other = await client.post("/api/system/plugins/secret/allow", json=_ref(row) | {"secret": "other"}, headers=JSON)
        assert other.status_code == 409  # only a secret this version declares
        allowed = await client.post("/api/system/plugins/secret/allow", json=_ref(row) | {"secret": NAME}, headers=JSON)
        assert allowed.status_code == 200 and allowed.json()["review"]["secrets"][0]["allowed"] is True
        assert "[redacted]" in await call_echo(app)
        again = await client.post("/api/system/plugins/secret/allow", json=_ref(row) | {"secret": NAME}, headers=JSON)
        assert again.status_code == 409  # nothing left to allow
    [made] = await app.store.pac_read(allowances.list_all)
    assert (made["kind"], made["subject"], made["target"], made["made_via"]) == ("plugin_secret", NAME, "bus", "dashboard")


async def test_a_pending_version_does_not_ask_for_an_allowance_its_approval_will_make(make_app, browser, local):
    app = make_app()
    await save(app)
    row = await draft(app)
    async with browser(app) as client:
        review = (await client.get(f"/api/system/plugins/{row['name']}/{row['hash']}")).json()
        assert review["status"] == "pending" and review["secrets"][0]["allowed"] is True
        refused = await client.post("/api/system/plugins/secret/allow", json=_ref(row) | {"secret": NAME}, headers=JSON)
        assert refused.status_code == 409
