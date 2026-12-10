"""Plugin updates (plugins-as-builds spec §5): an update is another build on the plugin's project, its card says the
approved version is off while it waits, and Reject brings that version back only if its saved copy has its hash."""

import asyncio
import json

from dom import projects, proposals
from dom.plugins.manifest import read_plugin
from dom.plugins.tools import DRAFT_PLUGIN_TOOL
from dom.tools import TurnCtx
from dom.web import api_system
from test_build_fixtures import INVALID, run_fixture
from test_desktop_worker import Model, call, task_row
from test_owner_events import events
from tghelpers import OWNER

NAME = "dice_passes"
PROJECT = "plugin-dice-passes"
LAST_ROLL = (
    "import random\nfrom _dom import run, self_test, tool\n\n\n\x40tool\ndef roll(sides=6):\n    return str(random.randint(1, sides))\n\n\n"
    "\x40tool\ndef last():\n    return 'last roll'\n\n\n\x40self_test\ndef check():\n    for _ in range(50):\n"
    "        if not 1 <= int(roll(sides=6)) <= 6:\n            raise ValueError(\"out of range\")\n    return \"rolled 50 dice\"\n\n\nrun()\n"
)
LAST_TOML = (
    "name = \"dice_passes\"\ndescription = \"Roll dice\"\nversion = \"2\"\n[[tools]]\nname = \"roll\"\n"
    "description = \"Roll one die\"\nparameters = {type = \"object\", properties = {sides = {type = \"integer\"}}}\n"
    "[[tools]]\nname = \"last\"\ndescription = \"The last roll\"\nparameters = {type = \"object\"}\n"
)


async def approved_dice(make_app):
    """The dice plugin built, reviewed and approved: the version an update replaces."""
    row, receipt, box, app = await run_fixture(make_app, "plugin-dice-passes")
    digest = receipt["plugin"]["hash"]
    await app.plugins.mark_reviewed(NAME, digest)
    assert await app.plugins.decide(NAME, digest, "approve") == "Approved"
    return app, box, digest


async def update(app, box) -> dict:
    """Ask for a change to the plugin: a second build on its project, no commands stated. Returns its receipt."""
    root = projects.container_path("owner", PROJECT, box.projects_mount)
    app.client = Model(
        call("write_file", path=f"{root}/plugin/main.py", content=LAST_ROLL),
        call("write_file", path=f"{root}/plugin/plugin.toml", content=LAST_TOML),
        call("run_tests"), call("finish", result="Added last.", outcome="done"), INVALID,
    )
    spec = projects.build_spec({"plugin": NAME})
    assert spec["create"] is None and spec["checks"] == "build_plugin"
    task_id = await app.desktop_worker.enqueue(OWNER, "Make dice_passes also show the last roll.", build=spec)
    worker = app.desktop_worker.lanes[app.desktop_worker.default].worker
    await asyncio.wait_for(asyncio.shield(worker._job), 120)
    row = await task_row(app, task_id)
    receipt = json.loads(row["receipt_json"])
    assert row["outcome"] == "done", receipt
    return receipt


async def test_an_update_waits_with_the_old_version_off_and_approve_makes_the_new_one_live(make_app):
    app, box, old = await approved_dice(make_app)
    receipt = await update(app, box)
    new = receipt["plugin"]["hash"]
    assert new != old and "id" in receipt["card"]
    card, = await app.proposals.pending()
    body = json.loads(card["body_json"])
    assert body["hash"] == new and body["replaces"] == old
    assert f"Updates approved version {old[:12]}, which is off while this waits." in proposals.summary(card)
    assert await app.plugins.approved() == []  # the approved version is off while the update waits
    review = await app.plugins.review(NAME, new)
    assert review["replaces"] == old and review["surfaces_changed"] is True
    shown = await api_system._review(app, NAME, new)  # what the dashboard's review page gets
    assert shown["update_note"].startswith(f"Updates approved version {old[:12]}")
    assert any(line.startswith("+") and "def last" in line for doc in review["documents"] for line in doc["changes"])
    await app.plugins.mark_reviewed(NAME, new)
    assert await app.plugins.decide(NAME, new, "approve") == "Approved"
    assert [plugin.hash for plugin in await app.plugins.approved()] == [new]


async def test_rejecting_an_update_brings_the_approved_version_back(make_app):
    app, box, old = await approved_dice(make_app)
    before, = await app.store.list_plugins()
    receipt = await update(app, box)
    new = receipt["plugin"]["hash"]
    assert await app.plugins.decide(NAME, new, "reject") == "Rejected"
    row, = await app.store.list_plugins()
    assert (row["hash"], row["status"], row["approved_hash"]) == (old, "approved", old)
    assert row["test_run_json"] == before["test_run_json"]  # its own trial, never run again
    assert read_plugin(app.home.root / "plugins" / NAME).hash == old
    assert [plugin.hash for plugin in await app.plugins.approved()] == [old]
    assert await app.proposals.pending() == []
    listing = {item["hash"]: item for item in await app.plugins.listing()}
    assert listing[old]["status"] == "approved" and listing[old]["available"] is True
    assert "the approved version" in str(await events(app))
    # The project still holds the rejected version: the next build's start card says the folders differ.
    drift = projects.plugin_drift(app.home.root, projects.build_spec({"plugin": NAME}))
    assert drift.startswith(f"plugins/{NAME}/ is not what this project's plugin/ holds")


async def test_an_update_card_nobody_answers_expires_and_the_approved_version_comes_back(make_app):
    app, box, old = await approved_dice(make_app)
    receipt = await update(app, box)
    new = receipt["plugin"]["hash"]
    card, = await app.proposals.pending()
    await app.proposals.expire()  # fresh: still waiting, the approved version still off
    assert [row["id"] for row in await app.proposals.pending()] == [card["id"]] and await app.plugins.approved() == []
    app.store._conn.execute("UPDATE proposals SET created_at = ? WHERE id = ?", ("2000-01-01T00:00:00+00:00", card["id"]))
    await app.proposals.expire()
    row, = await app.store.list_plugins()
    assert (row["hash"], row["status"], row["approved_hash"]) == (old, "approved", old)
    assert read_plugin(app.home.root / "plugins" / NAME).hash == old
    assert [plugin.hash for plugin in await app.plugins.approved()] == [old]
    assert (await app.store.get_proposal(card["id"]))["status"] == "expired"  # the card says expired, not rejected
    assert await app.plugins.update_of(NAME, new) is None
    assert "Nobody answered the update to plugin" in str(await events(app))  # not "Rejected": the owner never did


OLD = "2000-01-01T00:00:00+00:00"


def copy_card(app, card_id, **changes):
    """A second proposals row like `card_id`, with `changes`; returns its id."""
    conn = app.store._conn
    columns = [row[1] for row in conn.execute("PRAGMA table_info(proposals)") if row[1] not in ("id", "public_id")]
    row = dict(conn.execute(f"SELECT {', '.join(columns)} FROM proposals WHERE id = ?", (card_id,)).fetchone())
    row.update(changes)
    return conn.execute(
        f"INSERT INTO proposals ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()),
    ).lastrowid


async def test_an_old_card_expiring_leaves_a_newer_card_for_the_same_update_waiting(make_app):
    app, box, old = await approved_dice(make_app)
    new = (await update(app, box))["plugin"]["hash"]
    first, = await app.proposals.pending()
    copy_card(app, first["id"], created_at=app.dispatch.now().isoformat())  # a same-bytes rebuild files a second card
    app.store._conn.execute("UPDATE proposals SET created_at = ? WHERE id = ?", (OLD, first["id"]))
    await app.proposals.expire()
    assert (await app.store.get_proposal(first["id"]))["status"] == "expired"
    second, = await app.proposals.pending()
    row, = await app.store.list_plugins()
    assert (row["hash"], row["approved_hash"]) == (new, old)  # still the update, waiting on the newer card
    await app.plugins.mark_reviewed(NAME, new)
    assert await app.plugins.decide(NAME, new, "approve") == "Approved"


async def test_one_expired_update_that_cannot_be_restored_does_not_strand_the_others(make_app, monkeypatch):
    app, box, old = await approved_dice(make_app)
    await update(app, box)
    card, = await app.proposals.pending()
    for name in ("first", "second"):
        copy_card(app, card["id"], created_at=OLD, body_json=json.dumps({"name": name, "hash": "h" * 64}))
    app.store._conn.execute("DELETE FROM proposals WHERE id = ?", (card["id"],))
    tried = []

    async def lapse(name, digest):
        tried.append(name)
        if name == "first":
            raise OSError("disk")

    monkeypatch.setattr(app.plugins, "lapse", lapse)
    await app.proposals.expire()
    assert tried == ["first", "second"]


async def test_a_new_plugin_whose_card_expires_stays_pending_for_the_plugins_page(make_app):
    row, receipt, box, app = await run_fixture(make_app, "plugin-dice-passes")
    card, = await app.proposals.pending()
    app.store._conn.execute("UPDATE proposals SET created_at = ? WHERE id = ?", ("2000-01-01T00:00:00+00:00", card["id"]))
    await app.proposals.expire()
    plugin, = await app.store.list_plugins()
    assert (plugin["hash"], plugin["status"]) == (receipt["plugin"]["hash"], "pending")  # nothing ran before it


async def test_a_tampered_snapshot_is_not_restored(make_app):
    app, box, old = await approved_dice(make_app)
    snapshot = json.loads(await app.store.kv_get(f"plugin-files:{NAME}"))
    snapshot["main.py"] += "# changed in the database\n"
    await app.store.kv_set(f"plugin-files:{NAME}", json.dumps(snapshot))
    receipt = await update(app, box)
    new = receipt["plugin"]["hash"]
    assert await app.plugins.decide(NAME, new, "reject") == "Rejected"
    row, = await app.store.list_plugins()
    assert (row["hash"], row["status"]) == (new, "disabled")  # rejected as any version is; nothing else came back
    assert read_plugin(app.home.root / "plugins" / NAME).hash == new
    assert await app.plugins.approved() == []
    assert "does not match the approved hash" in str(await events(app))


async def test_a_retired_plugin_is_not_brought_back_by_rejecting_a_new_version(make_app):
    app, box, old = await approved_dice(make_app)
    assert await app.plugins.decide(NAME, old, "disable") == "Disabled"
    receipt = await update(app, box)
    new = receipt["plugin"]["hash"]
    assert "replaces" not in json.loads((await app.proposals.pending())[0]["body_json"])
    assert await app.plugins.decide(NAME, new, "reject") == "Rejected"
    row, = await app.store.list_plugins()
    assert (row["hash"], row["status"]) == (new, "disabled") and await app.plugins.approved() == []


async def test_a_retired_plugin_is_not_brought_back_by_an_old_update_staged_again(make_app):
    app, box, old = await approved_dice(make_app)
    receipt = await update(app, box)
    new = receipt["plugin"]["hash"]
    folder = app.home.root / "plugins" / NAME
    update_files = {path.name: path.read_bytes() for path in folder.iterdir()}
    assert await app.plugins.decide(NAME, new, "reject") == "Rejected"  # the approved version is back
    assert await app.plugins.decide(NAME, old, "disable") == "Disabled"  # then the owner retires it
    for path, content in update_files.items():  # the update's very bytes placed again by hand
        (folder / path).write_bytes(content)
    await app.plugins.scan()
    row, = await app.store.list_plugins()
    assert (row["hash"], row["status"]) == (new, "pending")
    assert await app.plugins.update_of(NAME, new) is None
    assert await app.plugins.decide(NAME, new, "reject") == "Rejected"
    row, = await app.store.list_plugins()
    assert (row["hash"], row["status"]) == (new, "disabled") and await app.plugins.approved() == []


async def test_a_failed_write_back_leaves_the_update_waiting_and_reject_can_try_again(make_app, monkeypatch):
    app, box, old = await approved_dice(make_app)
    receipt = await update(app, box)
    new = receipt["plugin"]["hash"]
    write = app.plugins._write
    def fail(plugin):
        raise OSError("disk full")
    monkeypatch.setattr(app.plugins, "_write", fail)
    assert (await app.plugins.decide(NAME, new, "reject")).startswith("Could not bring back the approved version.")
    row, = await app.store.list_plugins()
    assert (row["hash"], row["status"], row["approved_hash"]) == (new, "pending", old)
    assert read_plugin(app.home.root / "plugins" / NAME).hash == new and await app.plugins.approved() == []
    assert (await app.plugins.update_of(NAME, new))["hash"] == old
    monkeypatch.setattr(app.plugins, "_write", write)
    assert await app.plugins.decide(NAME, new, "reject") == "Rejected"
    assert [plugin.hash for plugin in await app.plugins.approved()] == [old]
    assert await app.plugins.update_of(NAME, new) is None


async def test_a_start_card_says_when_the_plugin_folder_and_the_project_differ(make_app):
    app, box, old = await approved_dice(make_app)
    spec = projects.build_spec({"plugin": NAME})
    assert projects.plugin_drift(app.home.root, spec) is None  # approved from the project's own bytes
    main = app.home.root / "plugins" / NAME / "main.py"
    main.write_text(main.read_text() + "# a hand edit\n")
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    ctx.mark_untrusted()
    assert "Waiting for the owner's OK" in await DRAFT_PLUGIN_TOOL.handler({"name": NAME, "brief": "Add a last roll."}, ctx)
    card = next(row for row in await app.proposals.pending() if row["kind"] == "desktop_task")
    assert json.loads(card["body_json"])["drift"].startswith(f"plugins/{NAME}/ is not what this project's plugin/ holds")
    assert "This build starts from the project." in proposals.summary(card)
