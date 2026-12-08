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


async def run_night(app, reply: dict, jev=None):
    """One noticings pass whose model call answers `reply`; returns the request it was sent."""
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


async def test_a_gap_on_two_days_that_jev_pitches_is_kept_in_shadow_and_nothing_is_sent(make_app):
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
    assert row["status"] == "shadow" and row["action_kind"] == "plugin_build"
    payload = json.loads(row["action_payload_json"])
    assert payload["name"] == "bus_times" and payload["network"] is True and len(payload["days"]) == 2
    assert payload["refused"] == {"web_search": 1}
    assert "It would need the internet." in row["body"]
    assert not [call for call in app.bot.calls if call[0] == "send"]  # shadow: nothing goes out
    assert await app.noticings.pending() == []  # and it never becomes an opener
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


@pytest.mark.parametrize("case", ["builds_off", "away", "no_jev"])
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
    requests = await run_night(app, {"plugin_gap": gap([201, 301])}, None if case == "no_jev" else PitchJev())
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
    """Main's 0057_mind and cross-chat's three migrations (versions 58-61) merge before this stack. A database they
    already brought to 61 takes the plugin migrations next, from 62."""
    import sqlite3

    from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database

    db = tmp_path / "dom.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for version, name in MIGRATIONS:
        if version > 57:
            break
        conn.executescript((MIGRATIONS_DIR / name).read_text())
    conn.execute("CREATE TABLE mind_stand_in (id INTEGER PRIMARY KEY)")  # what 58-61 made, untouched by ours
    conn.execute("PRAGMA user_version = 61")
    conn.close()
    assert [version for version, _ in MIGRATIONS if version > 57][0] == 62
    assert migrate_database(db) == TARGET_VERSION
    conn = sqlite3.connect(db, isolation_level=None)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"mind_stand_in", "noticings"} <= tables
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

