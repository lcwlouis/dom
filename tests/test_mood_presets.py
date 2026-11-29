"""v0.9.2 W2: the daily vibe is picked from the mood by a table in the presets' `moods`, the journal is grounded in the
day, and the picks are kept as a history."""

import json
import random
from datetime import timedelta

import pytest

from dom import reflection, traits
from dom.models import StoredMessage
from dom.traits import (
    AUTO_PICKS_KEY, SEEDED_KEY, UNEDITED_CLASSIC, classic_without_moods, load_preset, mood_choice, pick_for_mood,
    pick_history, record_pick, seed_starter_presets, vibe_choices,
)
from test_traits import put
from tghelpers import GROUP, OWNER

# D27: the journal moods each starter preset suits, as the owner answered.
TABLE = {
    "classic": {"calm", "content", "relaxed", "thoughtful"},
    "low-battery": {"tired", "bored", "sad", "lonely", "wistful"},
    "hyped": {"excited", "cheerful", "playful"},
    "dry": {"irritated", "grumpy", "quietly amused"},
    "heads-down": {"restless", "anxious", "curious"},
}


def install_starters(app):
    for name, text in traits._starter_presets().items():
        put(app.home, f"presets/{name}.md", text)


def choices(app):
    install_starters(app)
    return vibe_choices(app.home)


def test_the_starter_table_covers_every_journal_mood_exactly_once(make_app):
    app = make_app()
    found = {preset.name: set(preset.moods) for preset in choices(app) if preset.moods}
    assert found == TABLE
    assert sorted(mood for moods in found.values() for mood in moods) == sorted(reflection.MOODS)
    assert all(load_preset(app.home, name).overlay for name in TABLE if name != "classic")


@pytest.mark.parametrize("mood", reflection.MOODS)
def test_each_mood_picks_its_own_preset(make_app, mood):
    app = make_app()
    expected = next(name for name, moods in TABLE.items() if mood in moods)
    assert {mood_choice(choices(app), mood, rng=random.Random(seed)).name for seed in range(20)} == {expected}


def test_an_unknown_or_missing_mood_falls_back_to_classic(make_app):
    app = make_app()
    for mood in (None, "", "furious", "CALM  "):
        assert mood_choice(choices(app), mood).name == "classic"
    assert mood_choice([p for p in choices(app) if p.name != "classic"], "furious") is None


def test_a_preset_worn_in_the_last_two_days_is_passed_over_when_another_matches(make_app):
    app = make_app()
    put(app.home, "presets/a.md", "---\ntitle: A\nmoods: [calm]\n---\n")
    put(app.home, "presets/b.md", "---\ntitle: B\nmoods: [calm]\n---\n")
    pool = vibe_choices(app.home)
    assert {mood_choice(pool, "calm", {"a"}, random.Random(seed)).name for seed in range(30)} == {"b"}
    assert {mood_choice(pool, "calm", {"a", "b"}, random.Random(seed)).name for seed in range(30)} == {"a", "b"}
    assert {mood_choice(pool[:1], "calm", {"a"}, random.Random(seed)).name for seed in range(30)} == {"a"}  # the only match


async def test_the_pick_looks_back_two_days_from_when_it_starts(make_app):
    app = make_app()
    install_starters(app)
    put(app.home, "presets/calm-too.md", "---\ntitle: Calm too\nmoods: [calm]\n---\n")
    now = app.dispatch.now()
    await record_pick(app.store, load_preset(app.home, "classic"), "x", "reflection", since=now - timedelta(days=1), now=now)
    seen = {(await pick_for_mood(app.home, app.store, "calm", since=now + timedelta(hours=5), now=now, rng=random.Random(i))).name
            for i in range(20)}
    assert seen == {"calm-too"}
    far = {(await pick_for_mood(app.home, app.store, "calm", since=now + timedelta(days=5), now=now, rng=random.Random(i))).name
           for i in range(20)}
    assert far == {"classic", "calm-too"}


def simulate(app, days, draw, seed=1):
    pool = choices(app)
    rng = random.Random(seed)
    worn, picked = [], []
    for _ in range(days):
        name = mood_choice(pool, draw(rng), set(worn[-2:]), rng).name
        worn.append(name)
        picked.append(name)
    return picked


def test_no_preset_suits_more_than_forty_percent_of_the_moods():
    assert max(len(moods) for moods in TABLE.values()) / len(reflection.MOODS) <= 0.4


@pytest.mark.parametrize("seed", (0, 1, 3, 4))  # samples of 30 days; the table's own bound is the test above
def test_thirty_random_days_use_every_preset_and_none_takes_over(make_app, seed):
    picked = simulate(make_app(), 30, lambda rng: rng.choice(reflection.MOODS), seed)
    assert set(picked) == set(TABLE)
    assert max(picked.count(name) for name in TABLE) <= 0.4 * 30


@pytest.mark.parametrize("seed", range(5))
def test_the_observed_narrow_mood_band_still_varies_the_preset(make_app, seed):
    band = ["relaxed"] * 5 + ["content"] * 2 + ["tired", "thoughtful", "curious"]
    assert len(set(simulate(make_app(), 30, lambda rng: rng.choice(band), seed))) >= 3


# ---- seeding ------------------------------------------------------------------------------------

def written(app, name):
    return (app.home.root / "presets" / f"{name}.md").read_text()


async def test_an_old_home_gains_the_new_presets_once_and_a_deleted_one_stays_deleted(make_app):
    app = make_app()
    put(app.home, "presets/assistant.md", traits._starter_presets()["assistant"])
    put(app.home, "presets/classic.md", UNEDITED_CLASSIC)
    assert sorted(await seed_starter_presets(app.home, app.store)) == ["dry", "heads-down", "hyped", "low-battery"]
    assert set(load_preset(app.home, "classic").moods) == TABLE["classic"]  # the unedited starter file gains its moods
    assert await seed_starter_presets(app.home, app.store) == []
    (app.home.root / "presets" / "hyped.md").unlink()
    assert await seed_starter_presets(app.home, app.store) == []
    assert "hyped" not in app.home.preset_names()
    assert "hyped" in json.loads(await app.store.kv_get(SEEDED_KEY))


async def test_a_deleted_legacy_starter_is_not_brought_back_and_an_owners_own_preset_is_never_overwritten(make_app):
    app = make_app()
    put(app.home, "presets/dry.md", "---\ntitle: My dry\nmoods: [bored]\n---\nMine.")
    await seed_starter_presets(app.home, app.store)
    assert app.home.preset_names() == ["dry", "heads-down", "hyped", "low-battery"]  # no classic, no assistant
    assert "Mine." in written(app, "dry")


async def test_an_edited_classic_is_left_alone_and_the_dashboard_says_it_has_no_moods(make_app):
    app = make_app()
    put(app.home, "presets/classic.md", "---\ntitle: Classic\ndescription: Mine.\ntraits:\n---\nMy own words.\n")
    before = written(app, "classic")
    await seed_starter_presets(app.home, app.store)
    assert written(app, "classic") == before and classic_without_moods(app.home)
    put(app.home, "presets/classic.md", before.replace("traits:", "moods: [calm]\ntraits:"))
    assert not classic_without_moods(app.home)


async def test_a_new_home_starts_with_every_preset_and_seeding_changes_nothing(make_app, tmp_path):
    from dom.home import Home, init_home

    target = tmp_path / "fresh"
    init_home(target, "UTC")
    home = Home(target)
    assert set(home.preset_names()) == {*TABLE, "assistant"}
    app = make_app()
    app.home = home
    assert await seed_starter_presets(home, app.store) == []


# ---- the journal --------------------------------------------------------------------------------

def entry(text, mood="calm"):
    return json.dumps({"entry": text, "mood": mood, "nudges": {}})


YESTERDAY = "## 2025-12-31\nmood: calm\nentry: spent the afternoon sorting receipts and answering emails about invoices\nnudges: {}"


async def test_an_entry_that_repeats_yesterday_is_asked_for_once_more(make_app, caplog):
    same = "spent the afternoon sorting receipts and answering emails about invoices again"
    app = make_app(contents=(entry(same), entry("the book club argued about an ending")))
    put(app.home, "memory/JOURNAL.md", YESTERDAY)
    await reflection.run(app)
    assert len(app.script.requests) >= 2
    assert "repeats yesterday's" in app.script.requests[1]["messages"][-1]["content"]
    assert "book club argued" in app.home.read("memory/JOURNAL.md") and "again" not in app.home.read("memory/JOURNAL.md")


async def test_a_repeat_is_asked_for_only_once_and_a_bad_second_answer_keeps_the_first(make_app):
    same = "spent the afternoon sorting receipts and answering emails about invoices again"
    app = make_app(contents=(entry(same), entry(same), "not json"))
    put(app.home, "memory/JOURNAL.md", YESTERDAY)
    await reflection.run(app)
    assert app.home.read("memory/JOURNAL.md").count("sorting receipts") == 2  # kept after one ask, never a third call
    assert len(app.script.requests) == 2


async def test_a_repeat_followed_by_malformed_answers_keeps_the_repeat(make_app):
    same = "spent the afternoon sorting receipts and answering emails about invoices again"
    app = make_app(contents=(entry(same), "not json", "not json"))
    put(app.home, "memory/JOURNAL.md", YESTERDAY)
    await reflection.run(app)
    assert "again" in app.home.read("memory/JOURNAL.md")


def test_the_overlap_is_the_jaccard_of_the_entry_lines_long_words():
    def made(text, mood="calm"):
        return f"mood: {mood}\nentry: {text}\nnudges: {{}}"

    assert reflection.overlap(made("the cat sat on the mat"), made("a dog ran")) == 0
    assert reflection.overlap(made("receipts sorting invoices"), made("receipts sorting invoices")) == 1
    assert reflection.overlap(made("receipts sorting"), made("receipts invoices")) == pytest.approx(1 / 3)
    # the mood and nudges lines are not the entry: two different entries with one mood do not overlap
    assert reflection.overlap(made("rain all morning", "quietly amused"), made("a long walk", "quietly amused")) == 0


async def test_the_journal_prompt_carries_the_day_and_no_private_fact(make_app):
    app = make_app(contents=(entry("a quiet one."),))
    app.config.world.__class__  # the world block is optional: nothing configured here
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book Club")
    for who, text in ((OWNER, "morning all"), (333, "hi"), (333, "anyone up?")):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), role="user", visibility_scope=f"chat:{GROUP}", text=text, sender_user_id=who,
            created_at=(app.dispatch.now() - timedelta(hours=2)).isoformat(),
        ))
    await app.store.record_new_message(StoredMessage(  # the owner's DM: never a count, never a flag
        chat_id=str(OWNER), role="user", visibility_scope="owner_private", text="private words", sender_user_id=OWNER,
        created_at=(app.dispatch.now() - timedelta(hours=1)).isoformat(),
    ))
    await reflection.run(app)
    request = app.script.requests[0]["messages"]
    assert "<day>\nChats with activity: 1. Messages you read: 3.\nThe owner wrote in one of them.\n</day>" in request[1]["content"]
    assert "private words" not in request[1]["content"]
    assert "quiet day may be written as a quiet day" in request[0]["content"]
    assert "don't repeat yesterday" in request[0]["content"]


async def test_an_empty_day_says_so(make_app):
    app = make_app(contents=(entry("nothing doing."),))
    await reflection.run(app)
    assert "Chats with activity: 0. Messages you read: 0.\nThe owner did not write in them." in app.script.requests[0]["messages"][1]["content"]


# ---- the dashboard ------------------------------------------------------------------------------

async def test_home_shows_the_last_picks_with_their_moods_and_the_classic_notice(make_app):
    from dom.web import api

    app = make_app()
    install_starters(app)
    put(app.home, "presets/classic.md", "---\ntitle: Classic\ntraits:\n---\n")  # edited: no moods
    await app.store.kv_set("preset:global", "auto")
    now = app.dispatch.now()
    for day, (name, mood) in enumerate([("low-battery", "tired"), ("hyped", "excited"), ("dry", "grumpy")]):
        await record_pick(
            app.store, load_preset(app.home, name), f"you're feeling {mood} today", "reflection",
            since=now - timedelta(days=3 - day), now=now, mood=mood,
        )
    await record_pick(  # one that has not started yet is not history
        app.store, load_preset(app.home, "dry"), "later", "reflection", since=now + timedelta(hours=9), now=now, mood="curious",
    )
    vibe = (await api.home(app))["vibe"]
    assert [(item["title"], item["mood"]) for item in vibe["history"]] == [("Dry", "grumpy"), ("Hyped", "excited"), ("Low battery", "tired")]
    assert "lists no moods" in vibe["notice"]
    put(app.home, "presets/classic.md", written(app, "classic").replace("traits:", "moods: [calm]\ntraits:"))
    assert (await api.home(app))["vibe"]["notice"] == ""
    assert len(await pick_history(app.home, app.store, now, count=2)) == 2


async def test_the_history_survives_a_pick_for_a_deleted_preset(make_app):
    app = make_app()
    install_starters(app)
    now = app.dispatch.now()
    await record_pick(app.store, load_preset(app.home, "dry"), "x", "switch", now=now)
    (app.home.root / "presets" / "dry.md").unlink()
    [item] = await pick_history(app.home, app.store, now)
    assert (item["name"], item["title"], item["mood"]) == ("dry", "dry", "")
    assert await app.store.kv_get(AUTO_PICKS_KEY)
