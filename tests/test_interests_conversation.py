"""Dom's interests in conversation (#211, slice 3): an "into lately" line in the world block that never repeats what he
just said in the chat, and at most one interest card a week in the owner's DM, from his own Into lately, where "Not
now" counts against the topic."""

import asyncio
import json
from datetime import date, timedelta
from types import SimpleNamespace

from dom import interests
from dom.home import Home
from dom.world import interests_block
from test_interests import note
from test_openers import always_try
from test_reflection import finished_reading
from test_traits import put
from test_usage import deliver, online
from tghelpers import FRIEND, GROUP, OWNER, tg, turn_requests

NOTE = note(
    into=[
        "- how ports schedule ships (since 2025-12-20, last 2025-12-31, journal:2025-12-31)",
        "- tide tables (since 2025-12-10, last 2025-12-29, chat:group)",
        "- paper folding (since 2025-12-01, last 2025-12-20, journal:2025-12-20)",
    ],
    opinions=["- thinks tide tables are underrated as design (2025-12-28, journal:2025-12-28)"],
    moved=["- mechanical keyboards (2025-11, journal:2025-11-02)", "- sourdough (2025-12, removed)"],
)


def said(text, at):
    return SimpleNamespace(role="assistant", text=text, created_at=at.isoformat())


def test_the_line_shows_the_two_freshest_interests_and_never_opinions_or_moved_on(tmp_path, make_app):
    put(Home(tmp_path), interests.REL, NOTE)
    now = make_app().dispatch.now()
    line = interests_block(Home(tmp_path), "owner_dm", [], now)
    assert line.startswith("into lately")
    assert "how ports schedule ships; tide tables" in line
    for hidden in ("paper folding", "underrated", "mechanical keyboards", "sourdough"):
        assert hidden not in line


def test_an_interest_dom_brought_up_here_lately_drops_out_of_the_line(tmp_path, make_app):
    put(Home(tmp_path), interests.REL, NOTE)
    now = make_app().dispatch.now()
    window = [said("been reading how the ports schedule their ships, wild", now - timedelta(hours=3))]
    line = interests_block(Home(tmp_path), "owner_dm", window, now)
    assert "ports" not in line and "tide tables; paper folding" in line
    old = [said("ports schedule ships", now - timedelta(days=3))]  # outside the variety window
    assert "how ports schedule ships" in interests_block(Home(tmp_path), "owner_dm", old, now)
    everything = window + [said("tide tables again", now), said("folding paper today", now)]
    assert interests_block(Home(tmp_path), "owner_dm", everything, now) == ""


def test_groups_and_friends_are_told_never_to_start_on_them(tmp_path, make_app):
    put(Home(tmp_path), interests.REL, NOTE)
    now = make_app().dispatch.now()
    assert "never start on them" not in interests_block(Home(tmp_path), "owner_dm", [], now)
    for scope in ("group", "friend_dm"):
        assert "never start on them" in interests_block(Home(tmp_path), scope, [], now)


def test_no_note_or_no_interest_means_no_line(tmp_path, make_app):
    now = make_app().dispatch.now()
    assert interests_block(Home(tmp_path), "owner_dm", [], now) == ""
    put(Home(tmp_path), interests.REL, note(moved=["- sourdough (2025-12, removed)"]))
    assert interests_block(Home(tmp_path), "owner_dm", [], now) == ""


def test_the_topics_are_data_not_markup(tmp_path, make_app):
    put(Home(tmp_path), interests.REL, note(into=["- tides & ships (since 2025-12-20, last 2025-12-31, chat:group)"]))
    assert "tides &amp; ships" in interests_block(Home(tmp_path), "owner_dm", [], make_app().dispatch.now())


async def test_the_line_reaches_a_group_turn_after_the_window(make_app):
    app = make_app()
    await online(app)
    put(app.home, interests.REL, NOTE)
    await deliver(app, tg(GROUP, FRIEND, "hello", 1))
    prompt = turn_requests(app)[0]["messages"][1]["content"]
    assert prompt.index("</chat_window>") < prompt.index("into lately")
    assert "sourdough" not in json.dumps(turn_requests(app)[0]["messages"])


# --- The weekly card --------------------------------------------------------------------------------------------------

async def reflect(app):
    app.script.contents.append(json.dumps({"goal_updates": [], "noticings": []}))
    await app.noticings.reflect()


async def cards(app):
    return [row for row in await app.store.list_noticings(limit=50) if row["source_label"] == interests.CARD_LABEL]


async def test_the_night_makes_one_card_from_his_freshest_interest(make_app):
    app = make_app()
    put(app.home, interests.REL, NOTE)
    await reflect(app)
    [card] = await cards(app)
    assert card["title"] == "how ports schedule ships"
    assert "how ports schedule ships" in card["body"] and card["kind"] == "idea" and card["action_kind"] == "chat"
    assert card["source_kind"] == "memory" and card["source_chat_id"] is None


async def test_no_card_without_the_note_or_a_fresh_interest(make_app):
    app = make_app()
    await reflect(app)
    assert await cards(app) == []
    put(app.home, interests.REL, note(into=["- paper folding (since 2025-11-01, last 2025-12-01, journal:2025-12-01)"]))
    app.dispatch.now.advance(days=1)
    await reflect(app)
    assert await cards(app) == []  # untouched for a month: nothing he's into this week


async def test_one_card_a_week_and_not_now_counts_against_the_topic(make_app):
    app = make_app()
    put(app.home, interests.REL, NOTE)
    await reflect(app)
    [card] = await cards(app)
    await app.noticings.mark_opener_sent(card["id"], app.dispatch.now(), 77)
    await app.noticings.decide(card["id"], accept=False)
    for _ in range(6):  # the rest of the week: no new card
        app.dispatch.now.advance(days=1)
        await reflect(app)
    assert len(await cards(app)) == 1
    app.dispatch.now.advance(days=2)
    today = app.dispatch.now().date()
    put(app.home, interests.REL, note(into=[
        f"- how ports schedule ships (since 2025-12-20, last {today}, journal:{today})",
        f"- tide tables (since 2025-12-10, last {today - timedelta(days=1)}, chat:group)",
    ]))
    await reflect(app)
    titles = [row["title"] for row in await cards(app)]
    assert len(titles) == 2 and titles[0] != "how ports schedule ships"  # Not now: that topic is not offered again


async def test_the_opener_sends_the_card(make_app):
    app = make_app()
    openers, now = always_try(app, enabled=True)
    put(app.home, interests.REL, NOTE)
    await reflect(app)
    await openers.maybe(now())
    [(_, _, text, kw)] = [send for send in app.bot.of("send", OWNER) if send[3].get("reply_markup")]
    assert "how ports schedule ships" in text and kw["reply_markup"].inline_keyboard[0][1].text == "Not now"


async def test_a_card_he_moved_on_from_is_never_sent(make_app):
    app = make_app()
    openers, now = always_try(app, enabled=True)
    put(app.home, interests.REL, NOTE)
    await reflect(app)
    [card] = await cards(app)
    put(app.home, interests.REL, note(moved=["- how ports schedule ships (2026-01, removed)"]))
    await openers.maybe(now())
    assert not any(kw.get("reply_markup") for *_, kw in app.bot.of("send", OWNER))
    assert (await app.noticings.get(card["id"]))["status"] == "shadow"  # settled, never sent


async def test_lets_do_it_answers_from_what_he_read(make_app):
    from test_selfwork import TopicJev

    app = make_app()
    app.dispatch.jev = TopicJev()
    task = await finished_reading(app, "how ports schedule ships", "Ports book berths days ahead by tide window.")
    today = app.dispatch.now().date()
    put(app.home, interests.REL, note(into=[
        f"- how ports schedule ships (since {today}, last {today}, reading:{task['public_id']})",
    ]))
    await reflect(app)
    [card] = await cards(app)
    assert "reading about" in card["body"]
    app.script.contents.append(json.dumps({"bubbles": ["so basically tides run everything"]}))
    await app.noticings.decide(card["id"], accept=True)
    await asyncio.gather(*list(app.dispatch._tasks), return_exceptions=True)
    note_text = json.dumps(app.script.requests[-1]["messages"])
    assert "berths days ahead" in note_text and "your own interests" in note_text


def test_a_card_topic_is_fresh_and_not_one_already_used():
    sheet = interests.parse(NOTE)
    today = date(2026, 1, 1)
    assert interests.card_topic(sheet, today, set()).text == "how ports schedule ships"
    assert interests.card_topic(sheet, today, {"how ports schedule ships"}).text == "tide tables"
    assert interests.card_topic(sheet, today + timedelta(days=30), set()) is None


def test_no_writer_that_reads_the_owners_dm_saves_a_seed():
    """Slice 2 closed `propose_memory_edit` and every note writer to INTERESTS.md; the memory passes, which read the
    owner's DM, are told a "you should get into Y" is never a fact either."""
    from dom.memory.writer import SYSTEM_PROMPT as layered
    from dom.memory_pass import SYSTEM_PROMPT as notes_pass
    from dom.memory_edit import PROPOSE_MEMORY_EDIT_TOOL

    for prompt in (layered, notes_pass):
        assert interests.NOT_A_SEED in prompt
    assert "propose nothing" in PROPOSE_MEMORY_EDIT_TOOL.description


# --- Review fixes (PR #338) -------------------------------------------------------------------------------------------

def test_a_mention_counts_on_the_topics_main_word_and_in_chinese():
    topic = "how ports schedule ships"
    for text in ("been reading about ports lately", "the whole port scheduling thing"):
        assert interests.mentioned(topic, [text])
    for text in ("had a nice lunch today", "what a day, honestly", "important stuff"):
        assert not interests.mentioned(topic, [text])
    assert interests.mentioned("港口调度", ["最近在读港口调度的东西"])
    assert not interests.mentioned("港口调度", ["今天吃饭了"])


def test_a_topic_naming_someone_dom_met_since_stays_out_of_other_chats(tmp_path, make_app):
    put(Home(tmp_path), interests.REL, note(into=[
        "- zephyrine pottery (since 2025-12-20, last 2025-12-31, journal:2025-12-31)",
        "- tide tables (since 2025-12-10, last 2025-12-29, chat:group)",
    ]))
    now = make_app().dispatch.now()
    people = [(["Zephyrine Okafor"], ["zeph"])]  # a friend added after the line was written
    for scope in ("group", "friend_dm"):
        line = interests_block(Home(tmp_path), scope, [], now, people)
        assert "zephyrine" not in line and "tide tables" in line
    assert "zephyrine pottery" in interests_block(Home(tmp_path), "owner_dm", [], now, people)


async def test_the_turn_note_checks_the_people_dom_knows_now(make_app):
    app = make_app()
    await online(app)
    put(app.home, interests.REL, note(into=[
        "- fran's pottery nights (since 2025-12-20, last 2025-12-31, journal:2025-12-31)",
        "- tide tables (since 2025-12-10, last 2025-12-29, chat:group)",
    ]))
    await deliver(app, tg(GROUP, FRIEND, "hello", 1))  # Fran (@fran) is known by now
    prompt = turn_requests(app)[0]["messages"][1]["content"]
    assert "tide tables" in prompt and "pottery nights" not in prompt


def model_noticings(night):
    return json.dumps({"goal_updates": [], "noticings": [{
        "kind": "deadline", "title": f"Night {night} item {i}", "body": f"Saw item {i}, want a reminder?",  # letters: R2-11
        "action_kind": "chat", "action_payload": {}, "source_kind": "owner_dm", "source_chat_id": str(OWNER),
        "source_msg_id": 1000 + night,
    } for i in "ABC"]})


async def test_over_many_nights_one_card_a_week_goes_out_and_no_noticing_is_lost(make_app):
    """The reviewer's run: nine nights of three model noticings each, the opener once a day. The card is made at most
    once a week, sent the next day ahead of newer noticings, and never costs the night one of its own."""
    from test_noticings import add_msg

    app = make_app()
    now = app.dispatch.now
    for night in range(9):
        today = now().date()
        put(app.home, interests.REL, note(into=[
            f"- how ports schedule ships (since 2025-12-20, last {today}, journal:{today})",
            f"- tide tables (since 2025-12-10, last {today}, chat:group)",
        ]))
        await add_msg(app, OWNER, f"my passport renewal is due, night {night}", msg_id=1000 + night)
        app.script.contents.append(model_noticings(night))
        stored = await app.noticings.reflect()
        assert len(stored) == 3, night  # the card never takes one of the night's slots
        app.dispatch.now.advance(hours=12)
        if due := await app.noticings.opener_due(now()):  # the day's one noticing opener
            await app.noticings.mark_opener_sent(due["id"], now(), 500 + night)
        app.dispatch.now.advance(hours=12)
    rows = await cards(app)
    days = sorted(row["day"] for row in rows)
    assert len(rows) == 2 and (date.fromisoformat(days[1]) - date.fromisoformat(days[0])).days >= 7
    assert all(row["sent_as_opener_at"] for row in rows)  # each card went out
    assert sum(row["status"] == "pending" and not row["sent_as_opener_at"] for row in rows) == 0


async def test_a_card_whose_topic_was_used_meanwhile_is_never_sent(make_app):
    app = make_app()
    openers, now = always_try(app, enabled=True)
    put(app.home, interests.REL, NOTE)
    day = app.dispatch.now().date().isoformat()
    item = {
        "kind": "idea", "title": "how ports schedule ships", "body": "b", "action_kind": "chat",
        "action_payload_json": "{}", "source_kind": "memory", "source_chat_id": None, "source_msg_id": None,
        "source_label": interests.CARD_LABEL,
    }
    first, second = [
        (await app.store.create_noticings(day, [item], now().isoformat()))[0] for _ in range(2)
    ]
    await app.noticings.decide(first["id"], accept=False)  # Not now, from the dashboard
    await openers.maybe(now())
    assert not any(kw.get("reply_markup") for *_, kw in app.bot.of("send", OWNER))
    assert (await app.noticings.get(second["id"]))["status"] == "shadow"


async def test_a_group_labelled_like_the_card_never_counts_as_one(make_app):
    app = make_app()
    await app.store.create_noticings("2026-01-01", [{
        "kind": "idea", "title": "how ports schedule ships", "body": "b", "action_kind": "chat",
        "action_payload_json": "{}", "source_kind": "group_paraphrase", "source_chat_id": str(GROUP), "source_msg_id": 1,
        "source_label": interests.CARD_LABEL,
    }], "2026-01-01T00:00:00+00:00")
    assert await app.store.labelled_noticings(interests.CARD_LABEL) == []


# --- Follow-ups to PR #338 --------------------------------------------------------------------------------------------

def test_one_everyday_word_no_longer_hides_a_topic():
    for topic, text in (
        ("remote work culture", "back to work tomorrow"),
        ("indie game design", "that game last night was fun"),
        ("city pop music", "put some music on"),
        ("book binding", "finished my book"),
        ("coffee roasting", "need coffee first"),
        ("how ports schedule ships", "my schedule is packed"),
    ):
        assert not interests.mentioned(topic, [text]), topic
    assert not interests.mentioned("日本料理", ["我想去日本"])


def test_a_topics_specific_words_still_count_as_a_mention():
    assert interests.mentioned("indie game design", ["indie devs are wild"])
    assert interests.mentioned("city pop music", ["city pop again tonight"])
    assert interests.mentioned("coffee roasting", ["tried roasting my own beans"])
    assert interests.mentioned("tide tables", ["the tide was so low"])
    assert interests.mentioned("coffee", ["need coffee first"])  # a topic of everyday words only: all of them
    assert interests.mentioned("日本料理", ["昨天吃了日本料理"])


def test_a_topic_of_three_specific_words_needs_two_of_them():
    topic = "victorian lighthouse keepers"
    assert not interests.mentioned(topic, ["saw a lighthouse today"])
    assert interests.mentioned(topic, ["those lighthouse keepers had it rough"])


async def test_not_now_bars_the_topic_in_other_words_too(make_app):
    app = make_app()
    put(app.home, interests.REL, note(into=["- tide tables (since 2025-12-20, last 2025-12-31, journal:2025-12-31)"]))
    await reflect(app)
    [card] = await cards(app)
    await app.noticings.decide(card["id"], accept=False)
    app.dispatch.now.advance(days=8)
    today = app.dispatch.now().date()
    put(app.home, interests.REL, note(into=[
        f"- tide tables of Europe (since {today}, last {today}, journal:{today})",
    ]))
    await reflect(app)
    assert [row["title"] for row in await cards(app)] == ["tide tables"]


async def test_a_card_past_its_days_is_settled_unsent(make_app):
    app = make_app()
    openers, now = always_try(app, enabled=True)
    put(app.home, interests.REL, NOTE)
    await reflect(app)
    [card] = await cards(app)
    app.dispatch.now.advance(days=3)
    await app.noticings.opener_due(now())
    row = await app.noticings.get(card["id"])
    assert row["status"] == "shadow" and not row["sent_as_opener_at"]
    assert card["id"] not in [pending["id"] for pending in await app.noticings.pending()]


async def test_with_openers_off_the_night_settles_a_card_past_its_days(make_app):
    app = make_app()
    put(app.home, interests.REL, NOTE)
    await reflect(app)
    [card] = await cards(app)
    app.dispatch.now.advance(days=3)
    await reflect(app)
    assert (await app.noticings.get(card["id"]))["status"] == "shadow"
