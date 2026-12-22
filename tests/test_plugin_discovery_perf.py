"""One plugin inventory per read-only view: the Context page scans and hashes the plugin folder once for all three
scopes, each scope still sees only its own tools, and running a plugin always checks the disk and approvals afresh."""

from types import SimpleNamespace

from dom import context_view
from dom.home import Home
from dom.plugins import tools as plugin_tools
from dom.plugins.registry import PluginRegistry
from dom.store import Store

MANIFEST = """name = "convert"
description = "Convert units"
version = "1"
[[tools]]
name = "length"
description = "Convert lengths"
parameters = {type = "object"}
scopes = ["owner_dm", "friend_dm"]
"""


def write_plugin(root):
    folder = root / "plugins" / "convert"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.toml").write_text(MANIFEST)
    (folder / "main.py").write_text("print('hello')\n")
    return folder


def counting(registry):
    calls = []
    original = registry._read_all

    def read_all():
        calls.append(1)
        return original()

    registry._read_all = read_all
    return calls


async def approved_registry(tmp_path, store):
    folder = write_plugin(tmp_path)
    registry = PluginRegistry(Home(tmp_path), store)
    await registry.scan()
    row, = await store.list_plugins()
    assert await store.set_plugin_status("convert", row["hash"], "approved")
    return registry, folder, row


def names(schemas):
    return [schema["function"]["name"] for schema in schemas]


async def test_unchanged_scan_is_read_only_but_an_obsolete_card_still_expires(tmp_path):
    store = Store(tmp_path, owner_id=111)
    try:
        registry, _, row = await approved_registry(tmp_path, store)
        writes = []
        store._conn.set_trace_callback(writes.append)
        assert [p.hash for p in await registry.approved()] == [row["hash"]]
        store._conn.set_trace_callback(None)
        assert not [sql for sql in writes if sql.lstrip().upper().startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE"))]
        for digest in ("older", row["hash"]):
            store._conn.execute(
                "INSERT INTO proposals(kind,title,body_json,created_at,source) "
                "VALUES('plugin','Review',json_object('name','convert','hash',?),'2026-01-01','test')", (digest,),
            )
        assert [p.hash for p in await registry.approved()] == [row["hash"]]
        assert [r[0] for r in store._conn.execute("SELECT status FROM proposals ORDER BY id")] == ["expired", "pending"]
    finally:
        store.close()


async def test_build_status_and_tools_share_one_scan_only_until_model_request(make_app, monkeypatch):
    from datetime import timedelta

    from dom.presence import read_habits
    from test_artifact_journey import request_turn
    from test_build_fixtures import run_fixture
    from tghelpers import OWNER

    _, receipt, _, app = await run_fixture(make_app, "plugin-dice-passes")
    digest = receipt["plugin"]["hash"]
    newest = (await request_turn(app, 151, text="How did the build go?")).artifact_request
    calls = counting(app.plugins)
    seen = []

    async def complete(messages, schemas):
        seen.append(len(calls))
        assert (await app.plugins.build_versions())[1] == {("dice_passes", digest)}
        assert len(calls) == seen[-1] + 1
        return {"role": "assistant", "content": '{"no_response": true}'}

    monkeypatch.setattr(app.client, "complete", complete)
    await app.dispatch._compose_turn(
        OWNER, "owner_dm", newest, None, [newest], app.dispatch.now() + timedelta(minutes=5), 0, False,
        read_habits(app.home),
    )
    assert seen[0] == 1


async def test_one_scan_serves_every_scope_with_its_own_eligibility(tmp_path):
    store = Store(tmp_path, owner_id=111)
    try:
        registry, _, _ = await approved_registry(tmp_path, store)
        calls = counting(registry)
        before = {scope: names(await registry.approved_tools(scope)) for scope in context_view.SCOPES}
        assert len(calls) == 3  # baseline: one full scan and hash per scope
        calls.clear()
        async with registry.inventory():
            after = {scope: names(await registry.approved_tools(scope)) for scope in context_view.SCOPES}
        assert len(calls) == 1
        assert after == before == {"owner_dm": ["plugin_convert_length"], "friend_dm": ["plugin_convert_length"], "group": []}
    finally:
        store.close()


async def test_revocation_and_file_changes_are_seen_at_execution_and_after_the_view(tmp_path):
    store = Store(tmp_path, owner_id=111)
    try:
        registry, folder, row = await approved_registry(tmp_path, store)
        async with registry.inventory():
            plugin, = await registry.approved()
            assert await store.set_plugin_status("convert", row["hash"], "disabled")  # revoked mid-view
            assert names(await registry.approved_tools("owner_dm")) == ["plugin_convert_length"]  # the view's snapshot
            assert await registry.approved_folder(plugin) is None  # execution rescans: refused
        assert await registry.approved_tools("owner_dm") == []  # the next view is fresh
    finally:
        store.close()


async def test_file_changes_are_never_run_from_a_snapshot(tmp_path):
    store = Store(tmp_path, owner_id=111)
    try:
        registry, folder, _ = await approved_registry(tmp_path, store)
        async with registry.inventory():
            plugin, = await registry.approved()
            (folder / "main.py").write_text("print('changed')\n")
            assert await registry.approved_folder(plugin) is None  # changed bytes are never run
        assert await registry.approved_tools("owner_dm") == []
    finally:
        store.close()


async def test_nested_views_share_the_outer_snapshot_and_other_tasks_stay_fresh(tmp_path):
    import asyncio

    store = Store(tmp_path, owner_id=111)
    try:
        registry, _, _ = await approved_registry(tmp_path, store)
        calls = counting(registry)
        async with registry.inventory():
            await registry.approved()
            async with registry.inventory():
                await registry.approved()
            await registry.approved()
            assert len(calls) == 1
            await asyncio.create_task(registry.approved())  # must not inherit its parent's snapshot
            assert len(calls) == 2
        await asyncio.create_task(registry.approved())  # started outside any view
        await registry.approved()
        assert len(calls) == 4
    finally:
        store.close()


class _Runner:
    def __init__(self):
        self.probes = 0

    def self_test(self):
        self.probes += 1
        return True


async def test_context_sheets_scan_plugins_once(tmp_path, monkeypatch):
    store = Store(tmp_path, owner_id=111)
    try:
        registry, _, _ = await approved_registry(tmp_path, store)
        calls = counting(registry)
        app = SimpleNamespace(plugins=registry, plugin_runner=_Runner())
        seen = {}

        async def enabled_tools(app, scope):
            tools = await plugin_tools.offered(app, scope)
            seen[scope] = [tool.name for tool in tools]
            return tools

        async def sheet(app, scope, tools):
            return f"<capabilities>{scope}</capabilities>"

        monkeypatch.setattr(context_view, "enabled_tools", enabled_tools)
        monkeypatch.setattr(context_view.capabilities, "sheet", sheet)
        sheets = await context_view._sheets(app)
        assert [s["scope"] for s in sheets] == list(context_view.SCOPES)
        assert len(calls) == 1
        assert seen == {"owner_dm": ["plugin_convert_length"], "friend_dm": ["plugin_convert_length"], "group": []}
        await context_view._sheets(app)
        assert len(calls) == 2  # each request takes its own fresh inventory
    finally:
        store.close()


def test_source_visibility_fast_path_matches_ascii_and_mixed_text():
    from dom.skills import _visible

    for n in range(128):
        allowed = n in (9, 10) or 32 <= n <= 126
        assert _visible("item" + chr(n)) is allowed
        assert _visible("茶" + chr(n)) is allowed
    assert not _visible("item\u200b")
