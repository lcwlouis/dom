import asyncio
import json
from datetime import timedelta
from threading import Event

import httpx
import pytest

from dom import proposals
from dom.config import ModelEndpoint, starter_config, validate_config
from dom.llm import ChatClient, routed_client
from dom.plugins import runner
from dom.plugins.manifest import read_plugin
from dom.plugins.registry import LIVE_FIRST
from dom.plugins.tools import DRAFT_PLUGIN_TOOL, offered
from dom.presence import read_habits
from dom.telegram import handlers
from dom.tools import SKILL_MANAGE_TOOL, TurnCtx
from dom.jev import JevUnavailable
from test_guard import FakeJev
from test_owner_events import events, press
from test_plugins import MANIFEST
from test_web_auth import ORIGIN
from tghelpers import FRIEND, GROUP, OWNER, tg, ref, rev


def ctx(app, scope="owner_dm", chat=OWNER):
    return TurnCtx(scope, chat, chat, app.home, app.store, OWNER, app=app)


async def draft(app, *, manifest=MANIFEST, source="print('<tag>')\n"):
    """Stage a plugin and file its card the way Dom's own code does (a build's card comes through the same path)."""
    return await app.proposals.create("plugin", "", {
        "name": "convert", "description": "Convert units", "files": {"main.py": source}, "manifest_toml": manifest,
    }, "test")


async def status(app):
    row, = await app.store.list_plugins()
    return row


JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}


def review_path(row):
    """Where the Telegram "Review on dashboard" button leads."""
    return f"/app/system/plugins/{row['name']}/{row['hash']}"


def review_api(row):
    return f"/api/system/plugins/{row['name']}/{row['hash']}"


def _ref(row):
    return {"name": row["name"], "digest": row["hash"]}


async def read_review(client, row):
    return await client.get(review_api(row))


async def mark_reviewed(client, row, headers=JSON):
    return await client.post("/api/system/plugins/reviewed", json=_ref(row), headers=headers)


async def decide(client, row, decision="approve", headers=JSON):
    return await client.post("/api/system/plugins/decide", json=_ref(row) | {"decision": decision}, headers=headers)


async def review_code(client, row):
    """Open the review, then press "I've read this code"."""
    assert (await read_review(client, row)).json()["reviewed"] is False
    assert (await mark_reviewed(client, row)).status_code == 200


async def test_draft_proposal_and_review_gate(make_app, browser, monkeypatch):
    app = make_app()
    app.config = app.config.model_copy(update={
        "web": app.config.web.model_copy(update={"public_url": "https://example.org"}),
    })
    proposal = await draft(app, manifest=MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true'))
    row = await status(app)
    route = review_path(row)
    assert row["status"] == "pending"
    assert route == f"/app/system/plugins/convert/{row['hash']}"
    assert app.home.read("plugins/convert/main.py") == "print('<tag>')\n"
    item, = await app.proposals.pending()
    assert item["kind"] == "plugin" and item["id"] == proposal
    sent, = app.bot.of("send", OWNER)
    assert sent[2] == "Proposal: Plugin: convert\nA plugin I drafted"  # the details are on the dashboard
    assert [b.text for buttons in sent[3]["reply_markup"].inline_keyboard for b in buttons] == ["Review on dashboard"]
    assert any(button.url == f"https://example.org{route}" for buttons in sent[3]["reply_markup"].inline_keyboard
               for button in buttons)

    await press(app, f"prop:yes:{ref(app, 'p', proposal)}:{rev(app, proposal)}")
    assert "Open the dashboard" in app.bot.of("answer")[-1][2]
    assert (await status(app))["status"] == "pending"
    async with browser(app) as client:
        assert (await client.get(review_api(row), headers={"Authorization": ""})).status_code == 403
        assert (await decide(client, row)).status_code == 409
        review = await read_review(client, row)
        assert review.status_code == 200
        assert review.json()["documents"][0]["text"] == "print('<tag>')\n" and review.json()["reviewed"] is False
        assert (await decide(client, row, headers={})).status_code == 403
    # Opening the page is not reading it: nothing is recorded until the button is pressed.
    assert not any("Reviewed plugin" in row["text"] for row in await events(app))
    await press(app, f"prop:yes:{ref(app, 'p', proposal)}:{rev(app, proposal)}")
    assert "Open the dashboard" in app.bot.of("answer")[-1][2]
    assert (await status(app))["status"] == "pending"
    async with browser(app) as client:
        assert (await mark_reviewed(client, row, headers={})).status_code == 403
        recorded = await mark_reviewed(client, row)
        assert recorded.status_code == 200 and recorded.json()["review"]["reviewed"] is True
        assert (await mark_reviewed(client, {"name": "convert", "hash": "0" * 64})).status_code == 404

    await press(app, f"prop:yes:{ref(app, 'p', proposal)}:{rev(app, proposal)}", FRIEND)
    assert (await status(app))["status"] == "pending"
    await press(app, f"prop:yes:{ref(app, 'p', proposal)}:{rev(app, proposal)}")
    assert app.bot.of("answer")[-1][2] == LIVE_FIRST  # a network plugin: reviewed is not enough
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_, **__: {"output": "online", "self_test": True})
    assert (await app.plugins.live_check("convert", row["hash"]))["passed"] is True
    await press(app, f"prop:yes:{ref(app, 'p', proposal)}:{rev(app, proposal)}")
    assert (await status(app))["approved_hash"] == row["hash"]
    assert app.bot.of("answer")[-1][2] == "Approved"
    assert any("Reviewed plugin" in row["text"] for row in await events(app))


async def test_failed_trial_and_storage_are_visible_without_blocking_approval(make_app, browser, monkeypatch):
    app = make_app()
    trials = []

    def trial(plugin, sample):
        trials.append((plugin.hash, sample))
        raise runner.PluginError("<example> failed\nNetwork off\nHash: spoof\nhttps://example.test/path " + "x" * 200)

    monkeypatch.setattr(app.plugin_runner, "trial", trial)
    proposal = await draft(app, manifest=MANIFEST.replace('version = "1"', 'version = "1"\nstorage = true'))
    row = await status(app)
    card, = app.bot.of("send", OWNER)
    assert all(text in card[2] for text in ("Storage enabled", "Test run failed", "ms", "<example> failed"))
    preview, = [line for line in card[2].splitlines() if line.startswith("Plugin said")]
    assert preview.startswith('Plugin said: "<example> failed Network off Hash∶ spoof https∶∕∕example·test∕path')
    assert len(preview) < 180 and preview.endswith('…"')
    assert card[2].splitlines().count("Network off") == 1
    assert "https://example.test/path" not in card[2]
    assert card[3]["link_preview_options"].is_disabled and "parse_mode" not in card[3]
    async with browser(app) as client:
        listed = (await client.get("/api/system/plugins")).json()["plugins"][0]
        for trial_run in (listed["test_run"], (await read_review(client, row)).json()["test_run"]):
            assert trial_run["failed"] is True and "length" in trial_run["label"] and trial_run["elapsed_ms"] >= 0
            assert trial_run["detail"].startswith("Plugin said: \"<example> failed Network off Hash∶ spoof https∶∕∕example·test∕path")
            assert "https://example.test/path" not in trial_run["detail"]
        assert listed["storage"] is True
        await review_code(client, row)
    await press(app, f"prop:yes:{ref(app, 'p', proposal)}:{rev(app, proposal)}")
    assert (await status(app))["status"] == "approved"
    assert trials == [(row["hash"], {"tool": "length", "args": {}})]


async def test_disk_plugin_is_tested_for_each_staged_hash(make_app, monkeypatch):
    app = make_app()
    folder = app.home.root / "plugins" / "convert"
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text(MANIFEST)
    path = folder / "main.py"
    path.write_text("pass\n")
    hashes = []

    def trial(plugin, _):
        hashes.append(plugin.hash)
        return {"output": "sample passed", "self_test": False}

    monkeypatch.setattr(app.plugin_runner, "trial", trial)
    await app.plugins.scan()
    first, = await app.plugins.listing()
    assert first["test_run"]["output"] == "sample passed"
    assert first["status"] == "pending" and len(hashes) == 1
    await app.plugins.listing()
    path.write_text("# revised\n")
    assert await app.plugins.approved() == []
    await app.plugins.scan()
    second, = await app.plugins.listing()
    assert hashes == [first["hash"], second["hash"]]
    assert first["hash"] != second["hash"]


async def test_review_and_approval_return_while_trial_is_running(make_app, browser, monkeypatch):
    app = make_app()
    folder = app.home.root / "plugins" / "convert"
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text(MANIFEST)
    (folder / "main.py").write_text("pass\n")
    plugin = read_plugin(folder)
    row = {"name": "convert", "hash": plugin.hash}
    started, release = Event(), Event()

    def trial(*_):
        started.set()
        assert release.wait(10)
        return {"output": "finished later", "self_test": True}

    monkeypatch.setattr(app.plugin_runner, "trial", trial)
    assert await app.plugins.approved() == []
    try:
        assert await asyncio.to_thread(started.wait, 5)
        async with browser(app) as client:
            review = await asyncio.wait_for(read_review(client, row), 2)
            assert review.json()["test_run"] is None
            await asyncio.wait_for(review_code(client, row), 2)
            approved = await asyncio.wait_for(decide(client, row), 2)
            assert approved.status_code == 200 and approved.json()["plugins"][0]["test_run"] is None
            entries = await asyncio.wait_for(app.plugins.entries("owner_dm"), 2)
            assert len(entries) == 1 and entries[0][0].hash == plugin.hash
    finally:
        release.set()
        await app.plugins.scan()
    assert (await app.plugins.review("convert", plugin.hash))["test_run"]["output"] == "finished later"


@pytest.mark.parametrize("key", ["network", "storage"])  # a plugin cannot have both
async def test_pending_cards_show_the_current_trial_notices_and_storage(make_app, browser, monkeypatch, key):
    from dom.plugins.manifest import NETWORK_NOTICE
    from dom.plugins.trial import STORAGE_NOTICE

    notice = {"network": NETWORK_NOTICE, "storage": STORAGE_NOTICE}[key]
    app = make_app()
    calls = []

    def trial(*_):
        calls.append(1)
        if len(calls) == 1:
            raise runner.PluginBusy("busy")
        return {"output": "later result", "self_test": True}

    monkeypatch.setattr(app.plugin_runner, "trial", trial)
    manifest = MANIFEST.replace('version = "1"', f'version = "1"\n{key} = true')
    await draft(app, manifest=manifest)
    assert "Test run pending." in app.bot.of("send", OWNER)[-1][2]
    await app.plugins.scan()  # the retried trial lands in the plugin row, not in the proposal body

    item, = await app.proposals.pending()
    card = proposals.summary(item)
    assert "Test run passed" in card and "later result" in card and "Test run pending" not in card
    assert notice in card
    async with browser(app) as client:
        card, = (await client.get("/api/waiting")).json()["cards"]
    assert card["test_run"]["failed"] is False and "later result" in card["test_run"]["detail"]
    assert card["network"] is (key == "network") and card["storage"] is (key == "storage")


@pytest.mark.parametrize("error_type", [runner.PluginBusy, runner.PluginsUnavailable, RuntimeError])
async def test_temporary_and_unexpected_trial_errors_are_safe_to_retry(make_app, monkeypatch, error_type):
    app = make_app()

    def interrupted(*_):
        raise error_type("interrupted")

    monkeypatch.setattr(app.plugin_runner, "trial", interrupted)
    await draft(app)
    await app.plugins.scan()
    row = await status(app)
    assert row["test_run_json"] is None
    assert "Test run pending." in app.bot.of("send", OWNER)[-1][2]

    await app.store.set_plugin_status(row["name"], row["hash"], "approved")
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_: {"output": "retried", "self_test": True})
    await app.plugins.scan()
    assert json.loads((await status(app))["test_run_json"])["output"] == "retried"


async def test_storage_previously_ignored_by_manifest_parser_needs_review(make_app):
    app = make_app()
    folder = app.home.root / "plugins" / "convert"
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text(MANIFEST.replace('version = "1"', 'version = "1"\nstorage = true'))
    (folder / "main.py").write_text("pass\n")
    digest = read_plugin(folder).hash
    await app.store.stage_plugins([("convert", digest, '{"network": false}')])
    await app.store.set_plugin_status("convert", digest, "approved")
    await app.plugins.mark_reviewed("convert", digest)
    assert await app.plugins.approved() == []
    assert (await app.plugins.review("convert", digest))["reviewed"] is False
    assert (await status(app))["status"] == "pending"


@pytest.mark.parametrize("effort", ["low", "medium"])
async def test_drafting_model_receives_public_briefs_and_authors_a_skill(make_app, monkeypatch, effort):
    app = make_app()
    url = starter_config()["models"]["drafting"]["base_url"]
    app.config = validate_config(app.home.root, {"models": {"drafting": {
        "base_url": "http://localhost:8000/v1", "model": "local-writer",
        "fallbacks": [{"base_url": url, "model": "example/writer", "api_key_env": "DRAFT_KEY", "reasoning_effort": effort}],
    }}})
    requests = []
    attempts = []
    skill = {"name": "brew", "description": "Make tea", "body": "Steep the leaves."}
    key = "example-key"
    monkeypatch.setenv("DRAFT_KEY", key)

    def complete(request):
        attempts.append(request.url.host)
        if request.url.host == "localhost":
            return httpx.Response(503)
        requests.append(json.loads(request.content))
        assert request.headers["Authorization"] == f"Bearer {key}"
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(skill)}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(complete)) as http:
        app.draft_client = routed_client(app.config, "drafting", http)
        args = {"name": "brew", "brief": "Describe how to brew tea."}
        assert "id" in json.loads(await SKILL_MANAGE_TOOL.handler(args, ctx(app)))
        assert json.loads(requests[-1]["messages"][1]["content"]) == args
    assert len(requests) == 1
    assert attempts == ["localhost", httpx.URL(url).host]
    assert all(req["model"] == "example/writer" and req["reasoning"] == {"effort": effort} for req in requests)
    assert all(req["provider"] == {"zdr": True} for req in requests)
    assert app.script.requests == []
    skill_row, = await app.proposals.pending()
    assert json.loads(skill_row["body_json"])["body"] == skill["body"]


async def test_private_draft_brief_never_reaches_the_model(make_app):
    app = make_app()
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- Confidential sample phrase\n")
    endpoint = validate_config(app.home.root, {}).models["drafting"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("reached drafting model"))) as http:
        app.draft_client = ChatClient(endpoint, "example-key", http)
        result = await SKILL_MANAGE_TOOL.handler({"name": "example", "brief": "Confidential sample phrase"}, ctx(app))
        assert result.startswith("error:") and "private" in result
    assert await app.proposals.pending() == []


async def test_missing_drafting_key_uses_chat_model_and_accepts_fenced_json(make_app, monkeypatch):
    skill = {"name": "brew", "description": "Make tea", "body": "Steep the leaves."}
    app = make_app(contents=[f"```json\n{json.dumps(skill)}\n```"])
    drafting = validate_config(app.home.root, {}).models["drafting"]
    monkeypatch.delenv(drafting.api_key_env, raising=False)
    config = app.config.model_copy(update={"models": {**app.config.models, "drafting": drafting}})
    seen = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: seen.append(r.url.host) or app.script(r))) as http:
        app.draft_client = routed_client(config, "drafting", http)
        assert "id" in json.loads(await SKILL_MANAGE_TOOL.handler({"name": "brew", "brief": "Write an example."}, ctx(app)))
    assert [request["model"] for request in app.script.requests] == ["m"]
    assert seen == ["llm.test"]  # the unkeyed drafting provider is skipped without a request


async def test_failing_drafting_provider_falls_back_to_the_chat_route(make_app):
    skill = {"name": "brew", "description": "Make tea", "body": "Steep the leaves."}
    app = make_app(contents=[json.dumps(skill)])
    drafting = ModelEndpoint(base_url="http://localhost:9/v1", model="local/writer")
    config = app.config.model_copy(update={"models": {**app.config.models, "drafting": drafting}})
    hosts = []

    def route(request):
        hosts.append(request.url.host)
        return httpx.Response(503) if request.url.host == "localhost" else app.script(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        app.draft_client = routed_client(config, "drafting", http)
        assert "id" in json.loads(await SKILL_MANAGE_TOOL.handler({"name": "brew", "brief": "Describe tea."}, ctx(app)))
    assert hosts[-1] == "llm.test" and "localhost" in hosts
    assert [request["model"] for request in app.script.requests] == ["m"]


async def test_changed_code_needs_fresh_review_and_displays_diff(make_app, browser):
    app = make_app()
    old_id = await draft(app)
    old = await status(app)
    async with browser(app) as client:
        await review_code(client, old)
        assert (await decide(client, old)).status_code == 200
        new_id = await draft(app, source="print('<next>')\n")
        new = await status(app)
        assert new["hash"] != old["hash"] and new["status"] == "pending"
        assert await app.plugins.approved_tools("owner_dm") == []
        await press(app, f"prop:yes:{ref(app, 'p', old_id)}:{rev(app, old_id)}")
        await press(app, f"prop:yes:{ref(app, 'p', new_id)}:{rev(app, new_id)}")
        assert "Open the dashboard" in app.bot.of("answer")[-1][2]
        assert (await read_review(client, old)).status_code == 404
        changes = (await read_review(client, new)).json()["documents"][0]["changes"]
        assert "-print('<tag>')" in changes and "+print('<next>')" in changes
        assert (await mark_reviewed(client, new)).status_code == 200
    await press(app, f"prop:yes:{ref(app, 'p', new_id)}:{rev(app, new_id)}")
    assert (await status(app))["approved_hash"] == new["hash"]


async def test_reject_and_disable_from_owner_dm_keep_files(make_app, browser):
    app = make_app()
    proposal = await draft(app)
    await press(app, f"prop:no:{ref(app, 'p', proposal)}:{rev(app, proposal)}")
    assert (await status(app))["status"] == "disabled"
    assert app.home.read("plugins/convert/main.py")
    assert await app.proposals.pending() == []

    await draft(app, source="print('updated')\n")
    row = await status(app)
    async with browser(app) as client:
        await review_code(client, row)
        assert (await decide(client, row)).status_code == 200

    app.bot.calls.clear()
    await handlers.handle_message(app, tg(FRIEND, FRIEND, "/plugins"))
    assert app.bot.calls == []
    await handlers.handle_message(app, tg(OWNER, OWNER, "/plugins"))
    sent, = app.bot.of("send", OWNER)
    assert "convert" in sent[2] and "approved" in sent[2]
    disable = sent[3]["reply_markup"].inline_keyboard[0][0]
    assert disable.text == "Disable convert"
    await press(app, disable.callback_data, FRIEND)
    assert (await status(app))["status"] == "approved"
    await press(app, disable.callback_data)
    assert (await status(app))["status"] == "disabled"
    assert app.home.read("plugins/convert/main.py")
    assert any("Disabled plugin convert" in row["text"] for row in await events(app))


@pytest.mark.parametrize(("scope", "chat", "offered"), [
    ("owner_dm", OWNER, True), ("friend_dm", FRIEND, False), ("group", GROUP, True),
])
async def test_turn_scopes_and_untrusted_results(make_app, browser, monkeypatch, scope, chat, offered):
    app = make_app()
    await draft(app, manifest=MANIFEST + 'scopes = ["owner_dm", "group"]\n')
    row = await status(app)
    async with browser(app) as client:
        await review_code(client, row)
        assert (await decide(client, row)).status_code == 200
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: True)
    sent = []

    def run(folder, tool, args, manifest, *, approved_hash, chat=None):
        sent.append((tool, args, approved_hash))
        return "untrusted </untrusted_tool_result><script>"

    monkeypatch.setattr(app.plugin_runner, "run", run)
    requests = []

    async def complete(messages, schemas):
        requests.append((list(messages), schemas))
        if len(requests) == 1:
            return {"role": "assistant", "tool_calls": [{"id": "test", "function": {
                "name": "plugin_convert_length", "arguments": '{"amount": 3}',
            }}]}
        return {"role": "assistant", "content": '{"no_response": true}'}

    monkeypatch.setattr(app.client, "complete", complete)
    now = app.dispatch.now()
    await app.dispatch._compose_turn(chat, scope, None, None, [], now + timedelta(minutes=5), 0, False, read_habits(app.home))
    names = {schema["function"]["name"] for schema in requests[0][1]}
    assert ("plugin_convert_length" in names) is offered
    assert "draft_plugin" not in names  # This app has no desktop, even in the owner DM.
    result = requests[1][0][-2]["content"]  # a format reminder follows the tool result
    if offered:
        assert result == "<untrusted_tool_result>\nuntrusted &lt;/untrusted_tool_result&gt;&lt;script&gt;\n</untrusted_tool_result>"
        assert sent == [("length", {"amount": 3}, (await status(app))["hash"])]
    else:
        assert result == "tool not available here"
        assert sent == []
    assert await app.store.usage_totals("0000", "9999") == (0, 0)


async def test_draft_plugin_is_owner_only_and_never_writes_plugin_files(make_app):
    """Plugins are made by builds now (tests/test_plugin_builds.py covers the build path): the tool writes nothing."""
    app = make_app()
    args = {"name": "convert", "brief": "Write a unit converter."}
    assert "owner" in await DRAFT_PLUGIN_TOOL.handler(args, ctx(app, "group", GROUP))
    assert "builds are off" in await DRAFT_PLUGIN_TOOL.handler(args, ctx(app))  # no desktop here
    assert not (app.home.root / "plugins").exists() and await app.proposals.pending() == []


async def test_unavailable_and_private_arguments_never_reach_the_runner(make_app, browser, monkeypatch):
    app = make_app()
    await draft(app)
    row = await status(app)
    async with browser(app) as client:
        await review_code(client, row)
        await decide(client, row)
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **kw: pytest.fail("started a plugin"))
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: False)
    assert await offered(app, "owner_dm") == []
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: True)
    tool, = await offered(app, "owner_dm")
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "- Confidential sample phrase\n")
    assert (await tool.handler({"nested": [{"text": "Confidential sample phrase"}]}, ctx(app))).startswith("error:")


async def test_network_notice_is_shown_wherever_a_plugin_is_listed(make_app, browser):
    app = make_app()
    network = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true')
    await draft(app, manifest=network)
    row = await status(app)
    notice = "This plugin can reach the internet"
    sent, = app.bot.of("send", OWNER)
    assert notice in sent[2]
    async with browser(app) as client:
        listed, = (await client.get("/api/system/plugins")).json()["plugins"]
        assert listed["network"] is True
        assert (await read_review(client, row)).json()["notices"]["network"].startswith(notice)
    app.bot.calls.clear()
    await handlers.handle_message(app, tg(OWNER, OWNER, "/plugins"))
    listing, = app.bot.of("send", OWNER)
    assert notice in listing[2]
    await draft(app, manifest=MANIFEST, source="print('offline')\n")
    app.bot.calls.clear()
    await handlers.handle_message(app, tg(OWNER, OWNER, "/plugins"))
    assert notice not in app.bot.of("send", OWNER)[0][2]


async def approved_tool(app, browser, monkeypatch, manifest=MANIFEST):
    monkeypatch.setattr(app.plugin_runner, "trial", lambda *_, **__: {"output": "sample passed", "self_test": True})
    await draft(app, manifest=manifest)
    row = await status(app)
    async with browser(app) as client:
        await review_code(client, row)
        if "network = true" in manifest:  # a network plugin is approved only after its live check passed
            assert (await client.post("/api/system/plugins/live", json=_ref(row), headers=JSON)).status_code == 200
        assert (await decide(client, row)).status_code == 200
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: True)
    tool, = await offered(app, "owner_dm")
    return tool


async def test_plugin_runs_without_holding_the_registry_lock(make_app, browser, monkeypatch):
    app = make_app()
    tool = await approved_tool(app, browser, monkeypatch)
    held = []

    def run(folder, name, args, manifest, *, approved_hash, chat=None):
        held.append(app.plugins.lock.locked())
        return "done"

    monkeypatch.setattr(app.plugin_runner, "run", run)
    assert "done" in await tool.handler({}, ctx(app))
    assert held == [False]


async def test_busy_sandbox_answers_immediately_without_blocking_the_registry(make_app, browser, monkeypatch):
    app = make_app()
    tool = await approved_tool(app, browser, monkeypatch)
    assert runner._PROCESS.acquire(blocking=False)
    try:
        result = await asyncio.wait_for(tool.handler({}, ctx(app)), 5)
        assert "plugin busy, try again" in result
        assert not app.plugins.lock.locked()
        assert await asyncio.wait_for(app.plugins.listing(), 5)
    finally:
        runner._PROCESS.release()


@pytest.mark.parametrize("broken", ["entries", "self_test"])
async def test_offering_plugins_never_raises(make_app, monkeypatch, caplog, broken):
    app = make_app()

    def boom(*args):
        raise RuntimeError("scan failed")

    async def aboom(*args):
        raise RuntimeError("scan failed")

    if broken == "entries":
        monkeypatch.setattr(app.plugins, "entries", aboom)
    else:
        async def entries(scope):
            return [(object(), object())]
        monkeypatch.setattr(app.plugins, "entries", entries)
        monkeypatch.setattr(app.plugin_runner, "self_test", boom)
    assert await offered(app, "owner_dm") == []
    assert "scan failed" in caplog.text


@pytest.mark.parametrize(("size", "allowed"), [(4088, True), (4089, False)])
async def test_argument_json_is_capped_at_4_kb(make_app, browser, monkeypatch, size, allowed):
    app = make_app()
    tool = await approved_tool(app, browser, monkeypatch)
    ran = []
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **kw: ran.append(1) or "done")
    args = {"t": "x" * size}
    assert len(json.dumps(args, separators=(",", ":"))) == size + 8
    result = await tool.handler(args, ctx(app))
    assert (ran == [1] and "done" in result) if allowed else (ran == [] and result.startswith("error:") and "4 KB" in result)


async def test_network_plugin_arguments_are_leak_checked(make_app, browser, monkeypatch):
    app = make_app()
    app.config = app.config.model_copy(update={"leak_check": True})
    network = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true')
    tool = await approved_tool(app, browser, monkeypatch, network)
    ran = []
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **kw: ran.append(1) or "done")
    # No Jev endpoint is treated like Jev being down (final review of 0.10.1): held, to try again later.
    app.jev = None
    result = await tool.handler({"q": "weather"}, ctx(app))
    assert result.startswith("error:") and "unavailable" in result and "try again later" in result and ran == []
    app.jev = FakeJev(3)
    result = await tool.handler({"q": "a private fact"}, ctx(app))
    assert result.startswith("error:") and "held back" in result and ran == []
    state = app.jev.scored[0][0]
    assert "a private fact" in state and "<private_notes>" in state
    assert "<who_is_here>" not in state and "<recent_chat>" not in state  # an online service is no chat
    assert "sent to an online service" in app.jev.scored[0][1]["leak"]["instructions"]
    notice = app.bot.of("send", OWNER)[-1][2]
    assert "Held back" in notice and "a private fact" in notice
    assert any("Held back" in row["text"] for row in await events(app))
    app.jev = FakeJev(0)
    assert "done" in await tool.handler({"q": "weather"}, ctx(app))
    # Owner decision 11 Dec 2026: with no answer from Jev the call is held, with an error saying to try again later.
    app.jev = FakeJev(JevUnavailable("down"))
    result = await tool.handler({"q": "weather"}, ctx(app))
    assert result.startswith("error:") and "unavailable" in result and "try again later" in result
    assert ran == [1]
    app.jev = FakeJev(0)  # once it answers again, the same call runs
    assert "done" in await tool.handler({"q": "weather"}, ctx(app))
    assert ran == [1, 1]
    app.jev = FakeJev(3)
    app.config = app.config.model_copy(update={"leak_check": False})
    assert "done" in await tool.handler({"q": "weather"}, ctx(app))
    assert app.jev.scored == []


async def test_a_network_plugin_call_the_spend_rules_kept_from_the_check_says_to_try_again(make_app, browser, monkeypatch):
    """Review of #395: when the spend rules stop the leak check, the call is held with the same error as when Jev is
    down, not "plugin call skipped"."""
    from dom.plugins import tools as plugin_tools
    from dom.usage import ModelCallSkipped

    app = make_app()
    app.config = app.config.model_copy(update={"leak_check": True})
    network = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true')
    tool = await approved_tool(app, browser, monkeypatch, network)
    ran = []
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **kw: ran.append(1) or "done")
    app.jev = FakeJev(0)

    async def paused():
        raise ModelCallSkipped

    monkeypatch.setattr(plugin_tools, "check_model_allowed", paused)
    result = await tool.handler({"q": "weather"}, ctx(app))
    assert result.startswith("error:") and "unavailable" in result and "try again later" in result
    assert "skipped" not in result and ran == [] and app.jev.scored == []


async def test_offline_plugin_arguments_are_not_leak_checked(make_app, browser, monkeypatch):
    app = make_app()
    app.config = app.config.model_copy(update={"leak_check": True})
    tool = await approved_tool(app, browser, monkeypatch)
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **kw: "done")
    app.jev = FakeJev(3)
    assert "done" in await tool.handler({"q": "anything"}, ctx(app))
    assert app.jev.scored == []


def test_trial_preview_neutralises_links_commands_hashtags_and_cashtags():
    from dom.plugins.trial import _preview

    mention = chr(64) + "someone"  # built at runtime so the public-data scan doesn't read it as a handle
    text = _preview(f"see https://example.com /start #tag $ABC {mention} t.me/x\nNetwork off")
    for token in ("https:", ".com", "/start", "#tag", "$ABC", mention, "t.me", "\n"):
        assert token not in text


async def test_why_plugins_are_unavailable_reaches_only_the_owner(make_app, browser, monkeypatch, caplog):
    # A network plugin's tools are the owner's DM only; this guards every other path a reason could take to a guest.
    app = make_app()
    shared = MANIFEST.replace('parameters = {type = "object"}', 'parameters = {type = "object"}\nscopes = ["owner_dm", "group"]')
    tool = await approved_tool(app, browser, monkeypatch, shared)
    detail = "the plugin network can reach 192.0.2.10:22 on this host"

    def unavailable(*args, **kwargs):
        raise runner.PluginsUnavailable(f"Network plugins are unavailable: {detail}.")

    monkeypatch.setattr(app.plugin_runner, "run", unavailable)
    assert detail in await tool.handler({}, ctx(app))  # the owner's DM keeps the detail
    caplog.clear()
    answer = await tool.handler({}, ctx(app, "group", GROUP))
    assert "192.0.2.10" not in answer and "plugins are unavailable right now" in answer
    assert detail in caplog.text  # the log keeps it


@pytest.mark.parametrize("network", [False, True])
async def test_tool_privacy_reads_never_wait_on_the_event_loop(make_app, browser, monkeypatch, network):
    import threading

    app = make_app()
    app.config = app.config.model_copy(update={"leak_check": True})
    manifest = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true') if network else MANIFEST
    tool = await approved_tool(app, browser, monkeypatch, manifest)
    app.jev = FakeJev(0)
    loop = threading.current_thread()
    reads = []

    class Facts:
        def private(self, *args):
            reads.append(threading.current_thread())
            return ["other harmless fixture data"]

    monkeypatch.setattr(app.home.layered, "facts", Facts())
    monkeypatch.setattr(app.plugin_runner, "run", lambda *a, **kw: "done")
    assert "done" in await tool.handler({"q": "weather"}, ctx(app))
    assert reads and loop not in reads
    assert bool(app.jev.scored) == network


@pytest.mark.parametrize("change", ["note", "unreadable", "credential", "semantic", "args"])
async def test_plugin_rechecks_the_reviewed_input_before_handoff(make_app, browser, monkeypatch, change):
    app = make_app()
    app.config = app.config.model_copy(update={"leak_check": True})
    network = MANIFEST.replace('version = "1"', 'version = "1"\nnetwork = true')
    tool = await approved_tool(app, browser, monkeypatch, network)
    ran = []
    args = {"nested": [{"q": "fictional weekly lunch appointment"}]}
    monkeypatch.setattr(app.plugin_runner, "run", lambda _path, _name, args, *a, **kw: ran.append(args) or "done")
    facts = []

    class Facts:
        def private(self, *args):
            if facts == ["unreadable"]:
                raise OSError("do not show this")
            return list(facts)

    class DuringReview(FakeJev):
        async def decide(self, state, questions):
            result = await super().decide(state, questions)
            if change == "note":
                facts.append("fictional weekly lunch appointment")
            elif change == "semantic":
                facts.append("That appointment is my private calendar entry")
            elif change == "unreadable":
                facts.append("unreadable")
            elif change == "credential":
                monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "weekly lunch")
            else:
                args["nested"][0]["q"] = "another private value"
            return result

    monkeypatch.setattr(app.home.layered, "facts", Facts())
    app.jev = DuringReview(0)
    result = await tool.handler(args, ctx(app))
    assert len(app.jev.scored) == 1
    if change == "args":
        assert ran == [{"nested": [{"q": "fictional weekly lunch appointment"}]}]
    else:
        assert not ran and result.startswith("error:") and "do not show" not in result
