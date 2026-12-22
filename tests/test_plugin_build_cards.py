"""From a plugin build's receipt to the plugin card (plugins-as-builds spec §3): only a `done` build files one, with the
exact bytes its checks passed; `draft_plugin` starts a build; the turn ledger backs "made" and "live" only from code."""

import json

import pytest

from dom import projects
from dom.plugins.manifest import read_plugin
from dom.plugins.tools import DRAFT_PLUGIN_TOOL
from dom.tools import TurnCtx
from test_build_fixtures import run_fixture
from test_desktop_worker import worker_for
from tghelpers import GROUP, OWNER

INVALID = "not a tool call"


def ctx(app, scope="owner_dm", chat=OWNER):
    return TurnCtx(scope, chat, chat, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)


async def test_a_done_plugin_build_files_one_card_with_the_receipts_hash(make_app):
    row, receipt, box, app = await run_fixture(make_app, "plugin-dice-passes")
    found = receipt["plugin"]
    assert row["outcome"] == "done" and "id" in receipt["card"], receipt.get("card")
    card, = await app.proposals.pending()
    body = json.loads(card["body_json"])
    assert (card["kind"], card["source"], body["hash"]) == ("plugin", "build", found["hash"])
    assert body["build"]["project"] == "owner/plugin-dice-passes" and body["build"]["commit"] == receipt["head"]
    assert body["build"]["lines"] == [line for line in projects.receipt_lines(receipt) if not line.startswith("Plugin card")]
    # Staged as pending at plugins/<name>/ from the commit's plugin/ bytes, and never trialled a second time.
    staged = read_plugin(app.home.root / "plugins" / "dice_passes")
    assert staged.hash == found["hash"] and "tests" not in {path.split("/")[0] for path in staged.files}
    plugin_row, = await app.store.list_plugins()
    assert (plugin_row["status"], plugin_row["hash"]) == ("pending", found["hash"])
    # Trialled by the self-check before finish and by the receipt's check, on the same bytes; never by the card.
    assert [digest for digest, _ in app.plugin_runner.trials] == [found["hash"], found["hash"]]
    review = await app.plugins.review("dice_passes", found["hash"])
    assert review["test_run"]["label"] == "self-test" and review["build"]["task"] == body["build"]["task"]
    assert set(review["build"]["tests"]) == {"tests/test_roll.py"}  # shown on the review page, never shipped
    # The owner hears where the card waits; the plugin is off until approved.
    assert (f"Plugin card: waiting for your review as #{receipt['card']['id']}. The plugin is off until you approve it."
            in projects.receipt_lines(receipt))
    assert await app.plugins.approved() == []


@pytest.mark.parametrize("name", ["plugin-failing-self-test", "plugin-no-tests", "plugin-broken-manifest"])
async def test_a_build_that_is_not_done_files_no_card_and_stages_nothing(make_app, name):
    row, receipt, box, app = await run_fixture(make_app, name)
    assert row["outcome"] != "done" and "card" not in receipt
    assert await app.proposals.pending() == []
    assert not (app.home.root / "plugins").exists() and await app.store.list_plugins() == []
    assert not any(line.startswith("Plugin card") for line in projects.receipt_lines(receipt))
    assert projects.NO_CARD in projects.receipt_lines(receipt)  # the owner hears that no card was made


async def test_the_card_needs_the_review_and_the_very_bytes_the_build_checked(make_app):
    row, receipt, box, app = await run_fixture(make_app, "plugin-dice-passes")
    digest = receipt["plugin"]["hash"]
    assert await app.plugins.decide("dice_passes", digest, "approve") == (
        "Open the dashboard to review this plugin before approving."
    )
    await app.plugins.mark_reviewed("dice_passes", digest)
    main = app.home.root / "plugins" / "dice_passes" / "main.py"
    checked = main.read_text()
    main.write_text(checked + "# changed after the build\n")  # bytes on disk differ from the receipt's
    assert (await app.plugins.decide("dice_passes", digest, "approve")).startswith("Plugin changed")
    main.write_text(checked)
    latest, = await app.dispatch._recent_builds(OWNER)
    assert (latest["plugin"], latest["outcome"], latest["live"]) == ("pass", "done", False)  # made, not yet live
    assert await app.plugins.decide("dice_passes", digest, "approve") == "Approved"
    assert [plugin.hash for plugin in await app.plugins.approved()] == [digest]
    latest, = await app.dispatch._recent_builds(OWNER)
    assert latest["live"] is True and projects.summary_backs("The dice plugin is live.", [latest]) is True
    # Live means the registry runs it: approved bytes on disk. A changed or missing folder is not live.
    (app.home.root / "plugins" / "dice_passes").rename(app.home.root / "dice-moved")
    assert (await app.dispatch._recent_builds(OWNER))[0]["live"] is False
    (app.home.root / "dice-moved").rename(app.home.root / "plugins" / "dice_passes")
    assert (await app.dispatch._recent_builds(OWNER))[0]["live"] is True
    main.write_text(checked + "# changed after approval\n")  # a new version, pending: the approved one is off
    assert (await app.dispatch._recent_builds(OWNER))[0]["live"] is False


def test_a_live_claim_is_about_the_plugin_it_names_never_the_latest_other_one():
    weather = {"project": "owner/plugin-weather", "plugin_name": "weather", "plugin": "pass", "outcome": "done", "live": True}
    dice = {"project": "owner/plugin-dice-passes", "plugin_name": "dice_passes", "plugin": "pass", "outcome": "done",
            "live": False}
    newest_first = [weather, dice]
    assert projects.summary_backs("The dice passes plugin is live.", newest_first) is False
    assert projects.summary_backs("dice_passes is live now, the plugin is on.", newest_first) is False
    assert projects.summary_backs("The weather plugin is live.", newest_first) is True
    assert projects.named("the bus times plugin", "owner/plugin-bus-times", "bus_times")
    assert not projects.named("the busy times", "owner/plugin-bus-times", "bus_times")


async def test_a_card_body_whose_files_are_not_the_checked_ones_is_refused(make_app):
    row, receipt, box, app = await run_fixture(make_app, "plugin-dice-passes")
    card, = await app.proposals.pending()
    body = json.loads(card["body_json"])
    folder = app.home.root / "plugins" / "dice_passes"
    files = {path.name: path.read_text() for path in folder.iterdir() if path.name != "plugin.toml"}
    forged = {
        "name": "dice_passes", "description": "Roll dice", "manifest_toml": (folder / "plugin.toml").read_text(),
        "files": {**files, "main.py": files["main.py"] + "# not checked\n"}, "test_run": body["test_run"],
        "build": {"task": "d1", "project": "owner/plugin-dice-passes", "commit": receipt["head"], "hash": body["hash"]},
    }
    with pytest.raises(ValueError, match="not the ones the build's checks passed"):
        await app.proposals.create("plugin", "", forged, "build")
    with pytest.raises(ValueError, match="made by a build"):
        await app.proposals.create("plugin", "", {"name": "dice_passes", "brief": "Roll dice."}, "chat")


async def test_draft_plugin_starts_a_build_or_holds_it_after_outside_content(make_app):
    app = make_app()
    worker = await worker_for(app, INVALID)
    args = {"name": "bus_times", "brief": "Show the next buses at a stop.", "why": "Bus times in the DM"}
    turn = ctx(app)
    turn.mark_untrusted()  # outside content was read: the build waits on the same start card a build uses
    held = await DRAFT_PLUGIN_TOOL.handler(args, turn)
    assert "Waiting for the owner's OK" in held
    card, = await app.proposals.pending()
    build = json.loads(card["body_json"])["build"]
    assert (build["name"], build["checks"]) == ("plugin-bus-times", "build_plugin")
    assert build["create"]["plugin"] == "bus_times" and build["create"]["why"] == "Bus times in the DM"
    assert worker.busy() is False and not (app.home.root / "plugins").exists()
    # Outside the owner's DM, or with a private note in the brief, nothing starts.
    assert "owner" in await DRAFT_PLUGIN_TOOL.handler(args, ctx(app, "group", GROUP))
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "- Confidential sample phrase\n")
    private = await DRAFT_PLUGIN_TOOL.handler({**args, "brief": "Confidential sample phrase"}, ctx(app))
    assert private.startswith("error: Not started:") and "private" in private
    assert len(await app.proposals.pending()) == 1


async def test_draft_plugin_says_so_and_does_nothing_when_builds_are_off(make_app):
    app = make_app()
    worker = await worker_for(app, INVALID)
    off = app.config.desktop.builds.model_copy(update={"enabled": False})
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={"builds": off})})
    result = await DRAFT_PLUGIN_TOOL.handler({"name": "dice", "brief": "Roll dice."}, ctx(app))
    assert result.startswith("error: Not started: plugins are made by builds") and "builds are off" in result
    assert worker.busy() is False and await app.proposals.pending() == []


@pytest.mark.parametrize("text,claims", [
    ("I made the dice plugin.", {"plugin"}),
    ("The plugin is ready.", {"plugin"}),
    ("It's live now.", {"live"}),
    ("The dice plugin is live.", {"live"}),
    ("I built you a bus-times plugin.", {"plugin"}),
    ("I made sure the plugin has tests.", set()),
    ("It goes live on Tuesday once you approve.", set()),
    ("It's enabled now.", {"live"}),
    ("I turned it on for you.", {"live"}),
])
def test_made_and_live_are_claims_the_receipt_must_back(text, claims):
    assert projects.claimed(text) & {"plugin", "live"} == claims


def test_made_needs_a_done_receipt_and_live_needs_the_owners_approval():
    done = {"outcome": "done", "checks": "build_plugin", "plugin": {"hash": "3fa2", "trial": {"error": None}, "error": None}}
    partial = {**done, "outcome": "partial"}
    assert projects.unbacked("I made the plugin.", done) == set()
    assert projects.unbacked("I made the plugin.", partial) == {"plugin"}
    assert projects.unbacked("It's live.", done) == {"live"}  # a receipt never makes it live: the owner's Approve does
    made = {"project": "owner/plugin-dice", "plugin": "pass", "outcome": "done"}
    assert projects.summary_backs("I made the plugin.", [made]) is True
    assert projects.summary_backs("I made the plugin.", [made | {"outcome": "partial"}]) is False
    assert projects.summary_backs("The plugin is live.", [made]) is False
    assert projects.summary_backs("The plugin is live.", [made | {"live": True}]) is True


async def test_reply_recheck_uses_one_fresh_plugin_snapshot_and_no_reminder_scan(make_app, monkeypatch):
    _, _, _, app = await run_fixture(make_app, "plugin-dice-passes")
    reads = []

    def count_read(obj, name):
        original = getattr(obj, name)

        async def counted(*args, **kwargs):
            reads.append(name)
            return await original(*args, **kwargs)

        monkeypatch.setattr(obj, name, counted)

    count_read(app.store, "stage_plugins")  # returns the inventory while holding the store lock
    count_read(app.store, "list_plugins")
    count_read(app.dispatch.reminders, "active")
    for _ in range(2):
        reads.clear()
        _, (build,) = await app.dispatch._work_now(OWNER)
        assert build["review"] and not build["live"]
        assert reads == ["stage_plugins"]
