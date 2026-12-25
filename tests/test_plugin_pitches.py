"""Plugin pitches (plugins-as-builds spec §6): evidence from the owner DM only, checked by code, decided by Jev."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from dom import plugin_pitches
from dom.jev import JevUnavailable
from dom.models import StoredMessage, VISIBILITY_OWNER_PRIVATE
from test_usage import chat, completion
from tghelpers import FRIEND, GROUP, OWNER


async def add_msg(app, chat_id, text, msg_id, *, role="user", sender=None, delta=timedelta(), authored=True):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), msg_id=msg_id, role=role, sender_user_id=sender or (chat_id if chat_id > 0 else FRIEND),
        visibility_scope=VISIBILITY_OWNER_PRIVATE if chat_id == OWNER else f"chat:{chat_id}", text=text,
        created_at=(app.dispatch.now() - delta).isoformat(), authored=authored and role == "user",
    ))


class FakeDesktop:
    def __init__(self, busy=None):
        self.busy, self.calls = busy, []

    def available(self):
        return True

    async def close(self):
        pass

    async def enqueue(self, chat_id, brief, container=None, *, claim=None, build=None):
        if self.busy:
            raise ValueError(self.busy)
        if claim is not None and (reason := await claim()):
            raise ValueError(reason)
        self.calls.append((chat_id, brief, build))
        return 7


class PitchJev:
    """A Jev that answers the pitch question with `choice` at `confidence`, or fails."""

    def __init__(self, choice="pitch", confidence=0.9, failure=None):
        self.choice, self.confidence, self.failure = choice, confidence, failure
        self.calls: list[tuple[str, dict]] = []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        if self.failure:
            raise self.failure
        return {"pitch": {"type": "choice", "choice": self.choice, "confidence": self.confidence}}


def gap(msg_ids, *, name="bus_times", network=True):
    return {
        "gap": "Bus times for the 12 from Clementi",
        "name": name,
        "brief": "Show the next arrivals at a bus stop from the public bus API. Needs the internet.",
        "network": network,
        "pitch": "You've asked me for bus times twice this week and I couldn't. Want me to build a small plugin for it?",
        "msg_ids": msg_ids,
    }


async def run_night(app, reply: dict, jev=None, desktop="local"):
    """One noticings pass whose model call answers `reply`; returns the request it was sent."""
    if desktop and app.desktop_worker is None:
        app.desktop_worker = FakeDesktop()
        app.config = app.config.model_copy(update={"desktop_mode": desktop})  # builds need a local one
    if jev is not None:
        app.jev = app.dispatch.jev = jev
    seen = []

    async def respond(request):
        seen.append(json.loads(request.content))
        return completion(json.dumps({"goal_updates": [], "noticings": [], **reply}), {"cost": 0.001})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        await app.noticings.reflect()
    return seen


async def two_days(app):
    """The owner asked for bus times on two days, and Dom couldn't."""
    await add_msg(app, OWNER, "when's the next 12 bus?", 201, delta=timedelta(days=3))
    await add_msg(app, OWNER, "I can't check live bus times, sorry", 202, role="assistant", sender=0, delta=timedelta(days=3))
    await add_msg(app, OWNER, "bus times for the 12 again pls", 301, delta=timedelta(hours=2))


async def rows(app, status=None):
    return [row for row in await app.store.list_noticings(status=status, limit=50) if row["kind"] == "plugin"]


async def test_a_gap_on_two_days_that_jev_pitches_becomes_a_pending_pitch_and_nothing_is_built(make_app):
    app = make_app()
    await two_days(app)
    await app.store.record_turn(app.dispatch.now() - timedelta(days=3), OWNER, "owner_dm", 1,
                                ["web_search refused", "remind"], "m", False, 10, "replied")
    jev = PitchJev()
    requests = await run_night(app, {"plugin_gap": gap([201, 202, 301])}, jev)

    system, user = requests[0]["messages"][0]["content"], requests[0]["messages"][1]["content"]
    assert '"plugin_gap"' in system
    assert "when&apos;s the next 12 bus?" in user or "when's the next 12 bus?" in user  # an earlier day, shown
    assert '<tool name="web_search" turns="1"/>' in user  # names and counts only

    [row] = await rows(app)
    assert row["status"] == "pending" and row["action_kind"] == "plugin_build"
    payload = json.loads(row["action_payload_json"])
    assert payload["name"] == "bus_times" and payload["network"] is True and len(payload["days"]) == 2
    assert payload["refused"] == {"web_search": 1}
    assert "It would need the internet." in row["body"]
    assert not [call for call in app.bot.calls if call[0] == "send"]  # it goes out later, as the day's one opener
    assert [item["id"] for item in await app.noticings.pending()] == [row["id"]]
    [(state, questions)] = jev.calls
    assert set(questions["pitch"]["criteria"]) == {"pitch", "not_repeated", "not_pluggable", "declined_before", "already_have"}
    assert "bus times for the 12 again pls" in state


@pytest.mark.parametrize("jev", [
    PitchJev(failure=JevUnavailable("down", transport=True)), PitchJev(confidence=0.79), PitchJev("not_repeated", 0.95),
], ids=["down", "unsure", "no"])
async def test_jev_down_or_unsure_means_no_pitch(make_app, jev):
    app = make_app()
    await two_days(app)
    await run_night(app, {"plugin_gap": gap([201, 301])}, jev)
    assert jev.calls and await rows(app) == []


async def test_evidence_must_be_the_owners_own_words_on_two_days(make_app):
    app = make_app()
    await add_msg(app, OWNER, "next 12 bus?", 201, delta=timedelta(hours=5))
    await add_msg(app, OWNER, "bus times again", 301, delta=timedelta(hours=2))  # the same day
    await add_msg(app, OWNER, "no live bus times here", 202, role="assistant", sender=0, delta=timedelta(days=3))
    jev = PitchJev()
    await run_night(app, {"plugin_gap": gap([201, 202, 301, 999])}, jev)  # Dom's own reply and an unknown id don't count
    assert jev.calls == [] and await rows(app) == []


async def test_group_and_friend_messages_are_never_evidence(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Crew")
    await app.store.set_chat_auth_status(FRIEND, "approved")
    await add_msg(app, OWNER, "bus times for the 12 again pls", 301, delta=timedelta(hours=2))
    await add_msg(app, GROUP, "anyone know when the 12 comes", 201, delta=timedelta(days=3))
    await add_msg(app, FRIEND, "friend secret about buses", 202, delta=timedelta(days=4))
    jev = PitchJev()
    requests = await run_night(app, {"plugin_gap": gap([201, 202, 301])}, jev)
    user = requests[0]["messages"][1]["content"]
    earlier = user[user.index("<earlier_owner_dm"):]
    assert "friend secret" not in user
    assert "anyone know when the 12 comes" not in earlier
    assert jev.calls == [] and await rows(app) == []


async def test_declined_or_existing_plugins_stop_a_pitch_before_jev(make_app):
    app = make_app()
    await two_days(app)
    await app.store.create_plugin_pitch("2026-01-01", {
        "title": "Bus times", "body": "Want a plugin?", "source_chat_id": str(OWNER), "source_msg_id": 1,
        "action_payload_json": json.dumps({"name": "bus_times"}),
    }, (app.dispatch.now() - timedelta(days=60)).isoformat(), "shadow", (app.dispatch.now() - timedelta(days=61)).isoformat())
    [old] = await rows(app)
    await app.store._run(app.store._conn.execute, "UPDATE noticings SET status = 'declined', decided_at = ? WHERE id = ?",
                         ((app.dispatch.now() - timedelta(days=60)).isoformat(), old["id"]))
    jev = PitchJev()
    await run_night(app, {"plugin_gap": gap([201, 301])}, jev)
    assert jev.calls == [] and len(await rows(app)) == 1

    # A different name goes to Jev, with the declined pitch in its state.
    await app.store.kv_set_many({"job:reflection:noticings:last": "", "noticings:last_end": ""})  # another night
    await run_night(app, {"plugin_gap": gap([201, 301], name="bus_stops")}, jev)
    [(state, _)] = jev.calls
    assert '<pitch said="Not that">Bus times</pitch>' in state


async def test_a_plugin_of_that_name_is_already_had(make_app):
    app = make_app()
    await two_days(app)
    await app.store._run(app.store._conn.execute,
                         "INSERT INTO plugins (name, hash, status, manifest_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                         ("bus_times", "a" * 64, "approved", "{}", app.dispatch.now().isoformat()))
    jev = PitchJev()
    await run_night(app, {"plugin_gap": gap([201, 301])}, jev)
    assert jev.calls == [] and await rows(app) == []


async def test_a_pitch_this_week_means_none_tonight(make_app):
    app = make_app()
    await two_days(app)
    week_start = (app.dispatch.now() - timedelta(days=7)).isoformat()
    item = {"title": "t", "body": "b", "source_chat_id": str(OWNER), "source_msg_id": 1, "action_payload_json": "{}"}
    assert await app.store.create_plugin_pitch("d", item, (app.dispatch.now() - timedelta(days=3)).isoformat(), "shadow", week_start)
    requests = await run_night(app, {"plugin_gap": gap([201, 301])}, PitchJev())
    assert '"plugin_gap"' not in requests[0]["messages"][0]["content"] and len(await rows(app)) == 1
    # The store refuses a second one this week too, and any while one is open.
    assert await app.store.create_plugin_pitch("d", item, app.dispatch.now().isoformat(), "pending", week_start) is None
    await app.store._run(app.store._conn.execute, "UPDATE noticings SET status = 'pending', created_at = ?",
                         ((app.dispatch.now() - timedelta(days=30)).isoformat(),))
    assert await app.store.create_plugin_pitch("d", item, app.dispatch.now().isoformat(), "pending", week_start) is None


@pytest.mark.parametrize("case", ["builds_off", "away", "no_jev", "no_desktop", "remote_desktop_only"])
async def test_builds_off_away_or_no_jev_mean_no_pitch_is_asked_for(make_app, case):
    app = make_app()
    if case == "builds_off":
        app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={
            "builds": app.config.desktop.builds.model_copy(update={"enabled": False})})})
    if case == "away":  # nothing from the owner for three days
        await add_msg(app, OWNER, "when's the next 12 bus?", 201, delta=timedelta(days=6))
        await add_msg(app, OWNER, "bus times for the 12 again pls", 301, delta=timedelta(days=4))
        await app.goals.create("Something to reflect on")
    else:
        await two_days(app)
    requests = await run_night(app, {"plugin_gap": gap([201, 301])}, None if case == "no_jev" else PitchJev(),
                               desktop={"no_desktop": None, "remote_desktop_only": "remote"}.get(case, "local"))
    assert '"plugin_gap"' not in requests[0]["messages"][0]["content"] and await rows(app) == []


async def test_refused_tool_counts_carry_names_only(make_app):
    app = make_app()
    now = app.dispatch.now()
    for steps in (["web_search refused"], ["web_search refused", "web_search refused", "remind refused"], ["remind"]):
        await app.store.record_turn(now - timedelta(days=1), OWNER, "owner_dm", 1, steps, "m", False, 1, "replied")
    await app.store.record_turn(now - timedelta(days=1), GROUP, "group", 1, ["web_search refused"], "m", False, 1, "replied")
    await app.store.record_turn(now - timedelta(days=20), OWNER, "owner_dm", 1, ["web_search refused"], "m", False, 1, "replied")
    assert await app.store.refused_tool_counts(OWNER, now - timedelta(days=14)) == {"web_search": 2, "remind": 1}


async def test_the_migration_keeps_noticings_and_their_public_ids(tmp_path):
    import sqlite3

    from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database

    db = tmp_path / "dom.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for version, name in MIGRATIONS:
        if name == "0061_plugin_pitches.sql":
            break
        conn.executescript((MIGRATIONS_DIR / name).read_text())
    conn.execute("INSERT INTO noticings (day, kind, title, body, source_kind, created_at) VALUES "
                 "('d', 'idea', 't', 'b', 'memory', 'x'), ('d', 'help', 't2', 'b2', 'memory', 'x')")
    before = conn.execute("SELECT id, public_id FROM noticings ORDER BY id").fetchall()
    conn.execute("DELETE FROM noticings WHERE id = 2")
    conn.close()
    assert migrate_database(db) == TARGET_VERSION  # the real path: its statement splitter, one transaction
    conn = sqlite3.connect(db, isolation_level=None)
    assert conn.execute("SELECT id, public_id FROM noticings ORDER BY id").fetchall() == before[:1]
    conn.execute("INSERT INTO noticings (day, kind, title, body, source_kind, status, action_kind, created_at) "
                 "VALUES ('d', 'plugin', 't', 'b', 'owner_dm', 'shadow', 'plugin_build', 'x')")
    new_id, new_public = conn.execute("SELECT id, public_id FROM noticings WHERE kind = 'plugin'").fetchone()
    assert new_id == 3 and new_public.startswith("n")  # the deleted id is not given again
    assert conn.execute("PRAGMA user_version").fetchone()[0] == TARGET_VERSION
    conn.close()


async def test_a_database_already_at_61_takes_the_plugin_migrations(tmp_path):
    """Cross-chat's three migrations (versions 59-61) merge before this stack. A database they already brought to 61
    takes the plugin migrations next, from 62."""
    import sqlite3

    from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database

    db = tmp_path / "dom.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for version, name in MIGRATIONS:
        if version > 61:
            break
        conn.executescript((MIGRATIONS_DIR / name).read_text())
    conn.execute("CREATE TABLE mind_stand_in (id INTEGER PRIMARY KEY)")  # what 59-61 made, untouched by ours
    conn.execute("PRAGMA user_version = 61")
    conn.close()
    assert [version for version, _ in MIGRATIONS if version > 61][0] == 62
    assert migrate_database(db) == TARGET_VERSION
    conn = sqlite3.connect(db, isolation_level=None)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"mind_stand_in", "noticings", "plugin_shares", "plugin_chat_storage", "plugin_uploads"} <= tables
    assert "public_id" in {row[1] for row in conn.execute("PRAGMA table_info(noticings)")}
    conn.close()


def test_gap_check_needs_a_valid_name_and_text():
    evidence = plugin_pitches.Evidence(start=None, rows={
        1: {"msg_id": 1, "role": "user", "created_at": "2026-01-01T10:00:00+00:00", "text": "a"},
        2: {"msg_id": 2, "role": "user", "created_at": "2026-01-03T10:00:00+00:00", "text": "b"},
    })
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("UTC")
    assert plugin_pitches.check_gap(gap([1, 2]), evidence, tz) is not None
    assert plugin_pitches.check_gap(gap([1, 2], name="Bus Times"), evidence, tz) is None
    assert plugin_pitches.check_gap({**gap([1, 2]), "pitch": ""}, evidence, tz) is None
    assert plugin_pitches.check_gap({**gap([1, 2]), "msg_ids": ["1", 2]}, evidence, tz) is None
    assert plugin_pitches.check_gap({**gap([1, 2]), "msg_ids": [[1], {"a": 1}, 1, 2]}, evidence, tz) is not None
    assert plugin_pitches.check_gap(gap([1, 2]), evidence, tz, safe=lambda text: "twice" not in text) is None


async def test_a_pitch_that_echoes_a_group_line_is_never_made(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Crew")
    await two_days(app)
    await add_msg(app, GROUP, "Priya says the 12 is always late on Fridays", 401, delta=timedelta(hours=1))
    jev = PitchJev()
    echoed = {**gap([201, 301]), "pitch": "Priya says the 12 is always late on Fridays. Want a bus times plugin?"}
    await run_night(app, {"plugin_gap": echoed}, jev)
    assert jev.calls == [] and await rows(app) == []



# ---- live pitches (PR 7) -------------------------------------------------------------------------------------------

async def pitched(app):
    await two_days(app)
    await run_night(app, {"plugin_gap": gap([201, 301])}, PitchJev())
    [row] = await rows(app)
    return row


def callback(data):
    from test_noticings import make_callback

    return make_callback(data)


async def test_the_pitch_goes_out_as_the_days_opener_with_three_buttons(make_app):
    from dom.noticings import card_markup

    app = make_app()
    row = await pitched(app)
    due = await app.noticings.opener_due(app.dispatch.now())
    assert due["id"] == row["id"]
    [[build, later, never]] = card_markup(due["public_id"], due["kind"]).inline_keyboard
    assert (build.text, later.text, never.text) == ("Build it", "Not now", "Not that")
    assert never.callback_data == f"notice:never:{due['public_id']}"
    [[do, no]] = card_markup("n1").inline_keyboard  # other noticings keep their two buttons
    assert (do.text, no.text) == ("Let's do it", "Not now")


async def test_build_it_starts_the_plugin_build_once(make_app):
    from dom.telegram.handlers import handle_callback

    app = make_app()
    row = await pitched(app)
    await handle_callback(app, callback(f"notice:do:{row['public_id']}"))
    [(chat_id, brief, build)] = app.desktop_worker.calls
    assert chat_id == OWNER and brief.startswith("Make the plugin bus_times. Show the next arrivals")
    assert build["checks"] == "build_plugin" and build["name"] == "plugin-bus-times"
    assert build["create"]["plugin"] == "bus_times" and build["create"]["why"] == "Bus times for the 12 from Clementi"
    after = await app.store.get_noticing(row["id"])
    assert after["status"] == "accepted" and after["outcome"].startswith("Started building the plugin bus_times")
    sent = [call for call in app.bot.calls if call[0] == "send"]
    assert sent and "waits for your review" in sent[-1][2] and "made" not in sent[-1][2].casefold()
    # A second tap starts nothing.
    await handle_callback(app, callback(f"notice:do:{row['public_id']}"))
    assert len(app.desktop_worker.calls) == 1


async def test_a_busy_desktop_leaves_the_pitch_waiting(make_app):
    from dom.telegram.handlers import handle_callback

    app = make_app()
    row = await pitched(app)
    app.desktop_worker.busy = "I'm already on something"
    await handle_callback(app, callback(f"notice:do:{row['public_id']}"))
    assert (await app.store.get_noticing(row["id"]))["status"] == "pending"
    assert any(call[0] == "answer" and "Not started" in (call[2] or "") for call in app.bot.calls)


async def test_not_that_declines_and_stops_a_like_pitch(make_app):
    from dom.telegram.handlers import handle_callback

    app = make_app()
    row = await pitched(app)
    await handle_callback(app, callback(f"notice:never:{row['public_id']}"))
    after = await app.store.get_noticing(row["id"])
    assert after["status"] == "declined"
    assert any(call[0] == "markup" or call[0] == "edit" for call in app.bot.calls)
    # Next week the same gap comes up again: code stops it before Jev.
    await app.store._run(app.store._conn.execute, "UPDATE noticings SET created_at = ?, decided_at = ?",
                         ((app.dispatch.now() - timedelta(days=8)).isoformat(),) * 2)
    await app.store.kv_set_many({"job:reflection:noticings:last": "", "noticings:last_end": ""})
    jev = PitchJev()
    await run_night(app, {"plugin_gap": gap([201, 301])}, jev)
    assert jev.calls == [] and len(await rows(app)) == 1


async def test_not_now_puts_a_like_pitch_off_for_thirty_days(make_app):
    app = make_app()
    row = await pitched(app)
    ok, _, _ = await app.noticings.decide(row["id"], accept=False)
    assert ok and (await app.store.get_noticing(row["id"]))["status"] == "dismissed"
    await app.store._run(app.store._conn.execute, "UPDATE noticings SET created_at = ?, decided_at = ?",
                         ((app.dispatch.now() - timedelta(days=8)).isoformat(),) * 2)
    await app.store.kv_set_many({"job:reflection:noticings:last": "", "noticings:last_end": ""})
    jev = PitchJev()
    await run_night(app, {"plugin_gap": gap([201, 301])}, jev)
    assert jev.calls == [] and len(await rows(app)) == 1


async def test_the_switch_off_means_no_pitch_and_none_sent(make_app):
    app = make_app()
    row = await pitched(app)
    await app.store.create_noticings(row["day"], [{
        "kind": "idea", "title": "Other", "body": "Something else", "action_kind": "chat", "action_payload_json": "{}",
        "source_kind": "memory", "source_chat_id": None, "source_msg_id": None, "source_label": "Memory",
    }], app.dispatch.now().isoformat())
    await app.store._run(app.store._conn.execute, "UPDATE noticings SET id = id + 100 WHERE kind = 'plugin'")  # newest
    assert (await app.noticings.opener_due(app.dispatch.now()))["kind"] == "plugin"
    app.config = app.config.model_copy(update={"plugins": app.config.plugins.model_copy(update={"pitches": False})})
    assert (await app.noticings.opener_due(app.dispatch.now()))["kind"] == "idea"  # the pitch is held back
    await app.store.kv_set_many({"job:reflection:noticings:last": "", "noticings:last_end": ""})
    await app.goals.create("Something to reflect on")
    requests = await run_night(app, {"plugin_gap": gap([201, 301], name="bus_stops")}, PitchJev())
    assert '"plugin_gap"' not in requests[0]["messages"][0]["content"]


async def test_stop_pitching_plugins_in_words_saves_the_switch(make_app):
    from dom.actions import requested_actions
    from dom.intent import QUESTIONS
    from dom.plugins.tools import PLUGIN_PITCHES_TOOL
    from dom.tools import TurnCtx

    app = make_app()
    (app.home.root / "config.toml").write_text('owner_id = 111\n[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')
    assert [action.kind for action in requested_actions("pls stop pitching me plugins")] == ["plugin_pitches"]
    assert "plugin_pitches" in QUESTIONS
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app)
    result = await PLUGIN_PITCHES_TOOL.handler({"on": False}, ctx)
    assert result.startswith("Saved") and app.config.plugins.pitches is False
    assert "pitches = false" in (app.home.root / "config.toml").read_text()
    friend = TurnCtx("friend_dm", FRIEND, FRIEND, app.home, app.store, OWNER, app=app)
    assert (await PLUGIN_PITCHES_TOOL.handler({"on": True}, friend)).startswith("error")
    assert app.config.plugins.pitches is False
    (app.home.root / "config.toml").unlink()  # a save that fails is never "Saved"
    (app.home.root / "config.toml").mkdir()
    assert (await PLUGIN_PITCHES_TOOL.handler({"on": True}, ctx)).startswith("error: Not saved")
    assert app.config.plugins.pitches is False


async def test_the_dashboard_offers_build_it_not_now_and_not_that(make_app, browser):
    from test_web_auth import ORIGIN

    app = make_app()
    row = await pitched(app)
    async with browser(app) as client:
        home = (await client.get("/api/home")).json()
        assert [item["kind"] for item in home["for_you"]["items"]] == ["plugin"]
        response = await client.post("/api/noticings/decide", headers={"Origin": ORIGIN},
                                     json={"id": row["public_id"], "decision": "decline"})
        assert response.status_code == 200 and response.json()["ok"] is True
    assert (await app.store.get_noticing(row["id"]))["status"] == "declined"


async def test_the_card_shows_what_build_it_starts(make_app):
    from dom.noticings import format_card

    app = make_app()
    row = await pitched(app)
    text = format_card(row)
    assert text.startswith("You've asked me for bus times twice")
    assert "I'd build the plugin bus_times: Show the next arrivals at a bus stop" in text


async def test_a_failure_after_the_claim_gives_the_pitch_back(make_app):
    from dom.telegram.handlers import handle_callback

    app = make_app()
    row = await pitched(app)

    async def broken(chat_id, brief, container=None, *, claim=None, build=None):
        assert await claim() is None
        raise OSError("disk full")

    app.desktop_worker.enqueue = broken
    await handle_callback(app, callback(f"notice:do:{row['public_id']}"))
    assert (await app.store.get_noticing(row["id"]))["status"] == "pending"
    assert any(call[0] == "answer" and "Not started" in (call[2] or "") for call in app.bot.calls)
    assert not [call for call in app.bot.calls if call[0] == "markup"]  # the card keeps its buttons


async def test_private_notes_in_the_why_stop_the_build(make_app):
    app = make_app()
    row = await pitched(app)
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "private" / "NOTES.md").write_text("- Bus times for the 12 from Clementi\n")
    ok, message, after = await app.noticings.decide(row["id"], accept=True)
    assert not ok and "private notes" in message and after["status"] == "pending"
    assert app.desktop_worker.calls == []


async def test_a_pitch_left_a_week_expires_and_frees_the_next(make_app):
    app = make_app()
    row = await pitched(app)
    await app.noticings.mark_opener_sent(row["id"], app.dispatch.now() - timedelta(days=8), 900)  # sent, then left
    await app.store._run(app.store._conn.execute, "UPDATE noticings SET created_at = ? WHERE id = ?",
                         ((app.dispatch.now() - timedelta(days=8)).isoformat(), row["id"]))
    await app.store.kv_set_many({"job:reflection:noticings:last": "", "noticings:last_end": ""})
    await run_night(app, {"plugin_gap": gap([201, 301], name="bus_stops")}, PitchJev())
    assert (await app.store.get_noticing(row["id"]))["status"] == "dismissed"
    assert [r["status"] for r in await rows(app)] == ["pending", "dismissed"]


async def test_never_on_an_ordinary_noticing_does_nothing(make_app):
    app = make_app()
    [row] = await app.store.create_noticings("d", [{
        "kind": "idea", "title": "Other", "body": "Something else", "action_kind": "chat", "action_payload_json": "{}",
        "source_kind": "memory", "source_chat_id": None, "source_msg_id": None, "source_label": "Memory",
    }], app.dispatch.now().isoformat())
    ok, _, _ = await app.noticings.decline(row["id"])
    assert not ok and (await app.store.get_noticing(row["id"]))["status"] == "pending"


@pytest.mark.parametrize("text", [
    "don't suggest plugin changes to the code", "do not offer to install plugins in vscode", "stop suggesting that plugin",
    "don't offer me a plugin for chrome", "don't suggest the jetbrains plugin", "stop suggesting plugins for vscode",
])
def test_the_fallback_only_hears_the_pitches_themselves(text):
    from dom.actions import requested_actions

    assert "plugin_pitches" not in [action.kind for action in requested_actions(text)]


async def test_a_pitch_reaches_the_owner_dm_with_openers_off(make_app):
    """`[plugins] pitches` is the pitch's own switch: with the default `[openers] enabled = false` its card still goes
    to the owner's DM, and nothing else does (no ordinary noticing, no composed opener)."""
    from dom.config import OpenersConfig
    from test_openers import Draw

    app = make_app()
    row = await pitched(app)
    await app.store.create_noticings(row["day"], [{
        "kind": "idea", "title": "Other", "body": "Something else", "action_kind": "chat", "action_payload_json": "{}",
        "source_kind": "memory", "source_chat_id": None, "source_msg_id": None, "source_label": "Memory",
    }], app.dispatch.now().isoformat())  # newer than the pitch: an opener would send it first
    app.config = app.config.model_copy(update={"openers": OpenersConfig(enabled=False)})
    app.dispatch.openers.rng = Draw(0)
    await app.store.mark_chat_read(OWNER, 301)  # Dom has read the owner's last message, two hours ago
    await app.dispatch.openers.maybe(app.dispatch.now())
    [send] = app.bot.of("send", OWNER)
    assert send[2] == plugin_pitches.card_text(row)
    assert [button.text for button in send[3]["reply_markup"].inline_keyboard[0]] == ["Build it", "Not now", "Not that"]
    assert (await app.store.get_noticing(row["id"]))["sent_as_opener_at"] is not None
    app.dispatch.now.advance(days=1, hours=4)  # the next day: no pitch is due, so nothing at all goes out
    await app.dispatch.openers.maybe(app.dispatch.now())
    assert len(app.bot.of("send", OWNER)) == 1


@pytest.mark.parametrize("pending", ["noticing", "nothing"])
async def test_openers_turned_off_mid_turn_send_nothing_but_a_pitch(make_app, monkeypatch, pending):
    """Openers switched off while an opener is under way: with pitches on, the owner's DM is still checked, but only a
    pitch card may go out, so the ordinary noticing (or the composed opener) it had picked is not sent."""
    from tghelpers import FINAL
    from dom.config import OpenersConfig
    from test_openers import Draw

    app = make_app(contents=(FINAL,))
    await two_days(app)
    monkeypatch.setattr(plugin_pitches, "enabled", lambda app: True)  # pitches on, no desktop needed to compose
    if pending == "noticing":
        await app.store.create_noticings(app.dispatch.now().date().isoformat(), [{
            "kind": "idea", "title": "Other", "body": "Something else", "action_kind": "chat",
            "action_payload_json": "{}", "source_kind": "memory", "source_chat_id": None, "source_msg_id": None,
            "source_label": "Memory",
        }], app.dispatch.now().isoformat())
    app.config = app.config.model_copy(update={"openers": OpenersConfig(enabled=True)})
    app.dispatch.openers.rng = Draw(0)
    await app.store.mark_chat_read(OWNER, 301)
    picked = app.goals.due_checkin if pending == "nothing" else app.noticings.opener_due

    async def then_off(*args, **kwargs):
        found = await picked(*args, **kwargs)
        app.config = app.config.model_copy(update={"openers": OpenersConfig(enabled=False)})
        return found

    if pending == "nothing":
        app.goals.due_checkin = then_off
    else:
        app.noticings.opener_due = then_off
    await app.dispatch.openers.maybe(app.dispatch.now())
    assert app.bot.of("send", OWNER) == []
    if pending == "nothing":
        assert len(app.script.requests) == 1  # it did compose an opener, and then sent nothing


async def test_an_unsent_pitch_expires_as_never_sent_not_as_not_now(make_app):
    app = make_app()
    row = await pitched(app)
    await app.store._run(app.store._conn.execute, "UPDATE noticings SET created_at = ? WHERE id = ?",
                         ((app.dispatch.now() - timedelta(days=8)).isoformat(), row["id"]))
    await plugin_pitches.ready(app, app.dispatch.now(), app.dispatch.now())
    after = await app.store.get_noticing(row["id"])
    assert (after["status"], after["outcome"]) == ("shadow", "Never sent")
    gap_ = plugin_pitches.Gap("g", "bus_times", "b", "p", True, (), ())
    assert await plugin_pitches._refusal(app, gap_, app.dispatch.now()) is None  # a like pitch may come again


async def test_an_internet_pitch_carries_its_sample_pages_into_the_build(make_app):
    """Build it on a pitch that needs the internet hands the build up to three public sample pages, as draft_plugin
    does, so its offline tests have the API's real format; the card shows them first."""
    from dom.noticings import format_card
    from dom.telegram.handlers import handle_callback

    app = make_app()
    await two_days(app)
    urls = ["https://bus.example.org/arrivals?stop=1", "http://insecure.example.org/x", "https://192.0.2.7/a",
            "https://bus.example.org/stops", "https://bus.example.org/routes", "https://bus.example.org/more"]
    await run_night(app, {"plugin_gap": {**gap([201, 301]), "sample_urls": urls}}, PitchJev())
    [row] = await rows(app)
    kept = ["https://bus.example.org/arrivals?stop=1", "https://bus.example.org/stops", "https://bus.example.org/routes"]
    assert plugin_pitches.payload(row)["sample_urls"] == kept  # public https:// only, at most three
    assert f"Sample pages I'd save for its offline tests: {', '.join(kept)}" in format_card(row)
    await handle_callback(app, callback(f"notice:do:{row['public_id']}"))
    [(_, _, build)] = app.desktop_worker.calls
    assert build["samples"] == kept


async def test_an_offline_pitch_carries_no_sample_pages(make_app):
    app = make_app()
    await two_days(app)
    await run_night(app, {"plugin_gap": {**gap([201, 301], network=False), "sample_urls": ["https://a.example.org/"]}},
                    PitchJev())
    [row] = await rows(app)
    assert "sample_urls" not in plugin_pitches.payload(row) and "Sample pages" not in plugin_pitches.card_text(row)


async def test_sample_pages_with_private_or_group_text_never_reach_the_pitch_or_the_build(make_app, monkeypatch):
    """A sample URL is checked when the pitch is made, as written and percent-decoded: no instance credential, no
    private-note line, no group line or group-only handle. It is left off the card, so Build it never fetches it."""
    from dom.telegram.handlers import handle_callback

    app = make_app()
    monkeypatch.setenv("KLIPY_API_KEY", "fake-secret-value-123")
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "private" / "NOTES.md").write_text("- Saving up for the Kyoto trip\n")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Crew")
    await two_days(app)
    await add_msg(app, GROUP, "the reunion is at the old pier on Friday", 401, delta=timedelta(hours=1))
    await add_msg(app, GROUP, "ask @sam_example for tickets", 402, sender=FRIEND, delta=timedelta(hours=1))
    clean = "https://bus.example.org/arrivals?stop=1"
    urls = [
        "https://bus.example.org/a?key=fake-secret-value-123",  # an instance credential
        "https://bus.example.org/b?q=saving%20up%20for%20the%20kyoto%20trip",  # a private-note line, encoded
        "https://bus.example.org/c?q=the%2520reunion%2520is%2520at%2520the%2520old%2520pier%2520on%2520friday",  # a group line, twice
        "https://bus.example.org/d?who=%40sam_example",  # a group-only handle, encoded
        clean,
    ]
    await run_night(app, {"plugin_gap": {**gap([201, 301]), "sample_urls": urls}}, PitchJev())
    [row] = await rows(app)
    assert plugin_pitches.payload(row)["sample_urls"] == [clean]
    assert "kyoto" not in plugin_pitches.card_text(row).casefold() and "pier" not in plugin_pitches.card_text(row)
    await handle_callback(app, callback(f"notice:do:{row['public_id']}"))
    [(_, _, build)] = app.desktop_worker.calls
    assert build["samples"] == [clean]


async def test_build_it_checks_the_pitchs_sample_pages_again(make_app):
    """A note written after the pitch was made still stops Build it from fetching a page that spells it."""
    app = make_app()
    await two_days(app)
    url = "https://bus.example.org/b?q=saving+up+for+the+kyoto+trip"
    await run_night(app, {"plugin_gap": {**gap([201, 301]), "sample_urls": [url]}}, PitchJev())
    [row] = await rows(app)
    assert plugin_pitches.payload(row)["sample_urls"] == [url]
    (app.home.root / "private").mkdir(exist_ok=True)
    (app.home.root / "private" / "NOTES.md").write_text("- Saving up for the Kyoto trip\n")
    ok, message, after = await app.noticings.decide(row["id"], accept=True)
    assert not ok and "private notes" in message and after["status"] == "pending"
    assert app.desktop_worker.calls == []


async def test_sample_pages_are_dropped_when_the_notes_cannot_be_read(make_app, monkeypatch):
    """The private-text check fails closed: notes that can't be read leave every sample URL off the pitch."""
    from dom import guard

    app = make_app()
    await two_days(app)

    def unreadable(home):
        raise OSError("notes unreadable")

    monkeypatch.setattr(guard, "_private_lines", unreadable)
    await run_night(app, {"plugin_gap": {**gap([201, 301]), "sample_urls": ["https://bus.example.org/stops"]}},
                    PitchJev())
    [row] = await rows(app)
    assert "sample_urls" not in plugin_pitches.payload(row) and "Sample pages" not in plugin_pitches.card_text(row)


async def test_hidden_owner_messages_are_excluded_from_plugin_pitch_evidence(make_app):
    """B044: owner DM messages marked excluded_from_memory must not appear in owner_dm_evidence or nightly pitch prompts."""
    from dom.memory.engine import hide_messages

    app = make_app()
    await add_msg(app, OWNER, "secret forgotten bus query 12", 201, delta=timedelta(days=3))
    await add_msg(app, OWNER, "bus times for the 12 again pls", 301, delta=timedelta(hours=2))
    hidden = await app.store.get_message(OWNER, 201)
    await app.store.pac_tx(hide_messages, [hidden.id])

    now = app.dispatch.now()
    ev = await app.store.owner_dm_evidence(now - timedelta(days=14), now, 50)
    assert [r["msg_id"] for r in ev] == [301]

    jev = PitchJev()
    requests = await run_night(app, {"plugin_gap": gap([201, 301])}, jev)
    assert len(requests) == 1
    prompt = json.dumps(requests[0])
    assert "bus times for the 12 again pls" in prompt
    assert "secret forgotten bus query 12" not in prompt
    assert jev.calls == [] and await rows(app) == []
