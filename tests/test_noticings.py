"""Tests for owner-only noticings and ideas (R7): nightly cap, group privacy, openers, cards, buttons and API."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from aiogram.types import CallbackQuery, Chat, Message, User

from dom import noticings
from dom.config import SelfWorkConfig
from dom.jobs import Unfinished
from dom.models import StoredMessage, VISIBILITY_OWNER_PRIVATE
from dom.noticings import MAX_PER_NIGHT, contains_group_verbatim
from dom.telegram.handlers import handle_callback
from test_openers import always_try, record as opener_record
from test_traits import put
from test_usage import chat, completion, usage_rows
from test_web_api_memory_chats import JSON
from tghelpers import FINAL, FRIEND, GROUP, OWNER, NOW, ref


async def add_msg(app, chat_id, text, msg_id, *, role="user", sender=None, delta=timedelta()):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id),
        msg_id=msg_id,
        role=role,
        sender_user_id=sender or (chat_id if chat_id > 0 else FRIEND),
        visibility_scope=VISIBILITY_OWNER_PRIVATE if chat_id == OWNER else f"chat:{chat_id}",
        text=text,
        created_at=(app.dispatch.now() - delta).isoformat(),
    ))


def make_callback(data: str, *, user_id: int = OWNER, chat_id: int = OWNER, chat_type: str = "private", msg_id: int = 5001) -> CallbackQuery:
    msg = Message(
        message_id=msg_id,
        date=NOW,
        chat=Chat(id=chat_id, type=chat_type, title=None if chat_type == "private" else "Book Club"),
        from_user=User(id=999, is_bot=True, first_name="Dom"),
        text="Noticing card",
    )
    return CallbackQuery(
        id="cb-1",
        from_user=User(id=user_id, is_bot=False, first_name="Owner"),
        chat_instance="inst",
        message=msg,
        data=data,
    )


async def test_reflection_caps_noticings_at_three_updates_goals_and_tracks_spend(make_app):
    app = make_app()
    goal = await app.goals.create("Finish tax filing", category="money", target_date="2026-04-15")
    await add_msg(app, OWNER, "I gathered my receipts for taxes, and my passport expires next month.", msg_id=101)

    five_noticings = {
        "goal_updates": [
            {"goal_id": goal["public_id"], "note": "Gathered tax receipts"},
            {"goal_id": 9999, "note": "Unknown goal ignored"},
        ],
        "noticings": [
            {
                "kind": "deadline", "title": f"Item {i}", "body": f"Saw item {i} — want me to set a reminder?",
                "action_kind": "chat", "action_payload": {},
                "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": 101,
            }
            for i in "ABCDE"  # letters: a number the sources don't hold drops the card (R2-11)
        ],
    }

    calls = 0

    async def respond(request):
        nonlocal calls
        calls += 1
        assert not app.locks[OWNER].locked()
        return completion(json.dumps(five_noticings), {"cost": 0.004})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        created = await app.noticings.reflect()
        # Running a second time on the same waking day is a no-op (at most one call per night).
        second = await app.noticings.reflect()

    assert calls == 1
    assert len(created) == MAX_PER_NIGHT == 3
    assert second == []
    assert [n["title"] for n in created] == ["Item A", "Item B", "Item C"]
    assert all(n["source_chat_id"] == str(OWNER) and n["source_msg_id"] == 101 for n in created)

    # Goal progress updated from reflection
    updated_goal = await app.goals.get(goal["id"])
    assert updated_goal["progress_note"] == "Gathered tax receipts"
    assert any(h["kind"] == "progress" and h["source"] == "reflection" for h in updated_goal["history"])

    # Spend attributed to reflection under owner
    assert usage_rows(app)[-1][0] == "reflection"
    assert usage_rows(app)[-1][3] == OWNER

    # Store-level cap also refuses more than 3 on the same day
    extra = await app.store.create_noticings(
        created[0]["day"],
        [{
            "kind": "idea", "title": "Fourth", "body": "Too many",
            "action_kind": "chat", "action_payload_json": "{}",
            "source_kind": "memory", "source_chat_id": None, "source_msg_id": None, "source_label": "Memory",
        }],
        app.dispatch.now().isoformat(),
        daily_cap=3,
    )
    assert extra == []


async def test_a_card_or_progress_note_stating_what_no_source_holds_is_dropped(make_app):
    """R2-11: an Idea card said "only 4 of your first 7 came out usable", which no message or fact held. A card or goal
    note whose numbers, dates, times or quotes aren't in what the night read is dropped; one that keeps to them stays."""
    app = make_app()
    goal = await app.goals.create("Finish the soap batch", category="interests", target_date="2026-12-29")
    await add_msg(app, OWNER, "the flea market stall is B-28 on 3 Jan, see you at 9am", msg_id=101)

    def card(title, body):
        return {"kind": "idea", "title": title, "body": body, "action_kind": "chat", "action_payload": {},
                "source_kind": "goal", "source_chat_id": None, "source_msg_id": None}

    reply = {
        "goal_updates": [{"goal_id": goal["public_id"], "note": "12 bars cut"}],
        "noticings": [
            card("batch due 29 dec, stall 3 jan, thin margin", "only 4 of your first 7 came out usable, want a buffer plan?"),
            card("stall B-28 is close", 'you said "see you at 9am" for the stall on 3 Jan, want a reminder the night before?'),
            card("a quote nobody said", 'you said "the soap is cursed", want me to look into it?'),
            card("five day gap", "the batch is due five days before the stall, want a plan?"),
        ],
    }

    async def respond(request):
        return completion(json.dumps(reply), {"cost": 0.001})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        created = await app.noticings.reflect()

    assert [n["title"] for n in created] == ["stall B-28 is close"]
    assert (await app.goals.get(goal["id"]))["progress_note"] in (None, "")


async def test_a_card_about_a_goal_carries_it_and_leaves_when_the_goal_is_dropped(make_app):
    """R4 live: the coaster idea card stayed in For you after its goal was dropped: only a reminder card could carry the
    goal's id. Any card about a goal now does, and settles with it."""
    app = make_app()
    goal = await app.goals.create("Finish the coaster batch", category="interests")
    await add_msg(app, OWNER, "the coaster batch is going slowly", msg_id=101)
    reply = {"goal_updates": [], "noticings": [{
        "kind": "idea", "title": "coaster batch pace", "body": "want a plan to speed up the coaster batch?",
        "action_kind": "chat", "action_payload": {"goal_id": goal["public_id"]},
        "source_kind": "goal", "source_chat_id": None, "source_msg_id": None,
    }]}

    async def respond(request):
        assert "A noticing about one of the goals gives its id" in json.dumps(json.loads(request.content))
        return completion(json.dumps(reply), {"cost": 0.001})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        [card] = await app.noticings.reflect()
    assert json.loads(card["action_payload_json"]) == {"goal_id": goal["public_id"]}
    await app.goals.set_status(goal["id"], "dropped")
    assert await app.noticings.pending() == []
    [settled] = await app.store.list_noticings(status="dismissed")
    assert settled["outcome"] == noticings.OVER_GOAL


def test_sources_back_dates_times_and_their_parts():
    sources = noticings.Sources(["Batch due Tue 29 Dec 2026", "meet at 09:30"])
    assert sources.back("due on the 29th") and sources.back("29 Dec") and sources.back("half past 9")
    assert sources.back("in 2026") and not sources.back("30 Dec") and not sources.back("only 4 of 7")


def test_each_clause_is_backed_by_one_source_with_what_its_numbers_count():
    """Review of #387: "I tried 4 ideas" and "I have 7 books" must not together back "4 of your 7 ideas worked"."""
    sources = noticings.Sources(["I tried 4 ideas this week", "I have 7 books on the shelf", "sold 1,000 bars",
                                 "stall B-28 on 3 Jan"])
    assert not sources.back("4 of your 7 ideas worked")
    assert sources.back("you tried 4 ideas") and sources.back("those 7 books")
    assert not sources.back("you have 4 books")  # the number is there, but not counting books
    assert sources.back("you tried 4 ideas, and you have 7 books")  # one source per clause
    assert sources.back("1000 bars sold") and sources.back("stall B-28, 3 Jan")
    assert not sources.back('you called it "urgent"')  # a short quote counts too
    assert noticings.Sources(['it is "urgent", he said']).back('you called it "urgent"')


def test_a_count_must_sit_beside_the_same_word_in_its_source():
    """Re-check of #387: "I tried 4 ideas and have 7 books" backed "you have 4 books", as "books" was in it somewhere."""
    sources = noticings.Sources(["I tried 4 ideas and have 7 books"])
    assert not sources.back("you have 4 books") and not sources.back("7 ideas")
    assert sources.back("you tried 4 ideas") and sources.back("those 7 books") and sources.back("4 ideas, 7 books")
    assert sources.back("you have seven books")  # a number word is its number
    # Round 3: a verb they share ("have") is not what is counted; the noun after the number must match.
    shared_verb = noticings.Sources(["I have 4 ideas and have 7 books"])
    assert not shared_verb.back("you have 4 books") and not shared_verb.back("you have 7 ideas")
    assert shared_verb.back("you have 4 ideas") and shared_verb.back("you have 7 book")  # singular or plural


def test_a_count_past_filler_words_and_a_spelled_small_number_are_checked_too():
    """Final review of 0.10.1: "4 of your ideas" was backed by "4 books and 7 ideas", and "one"/"two" counted nothing."""
    sources = noticings.Sources(["I have 4 books and 7 ideas"])
    assert not sources.back("4 of your ideas worked") and sources.back("4 of your books")
    assert not sources.back("you tried two ideas") and not sources.back("you have one book")
    two = noticings.Sources(["I tried two ideas this week"])
    assert two.back("you tried two ideas") and two.back("2 of your ideas") and not two.back("two books")
    assert not two.back("you tried 3 ideas")
    # a "one" or "two" that counts nothing is no number
    assert sources.back("one more thing: no one minds a thing or two")


@pytest.mark.parametrize(("card", "backed"), [
    ("you called it 'urgent'", False),  # re-check of #387: single quotes are quotes too
    ("you said ‘ship it’ twice", False),
    ("you called it ‘urgent’", False),
    ("don't forget Sam's plan", True),  # apostrophes are no quote marks
    ("back in the '90s, Sam's era", True),
    ("you called Sam's plan 'quite good'", True),
])
def test_single_and_curly_quotes_are_checked_but_apostrophes_are_not(card, backed):
    assert noticings.Sources(["Sam's plan is quite good, back in the 90s"]).back(card) is backed


async def test_sources_are_what_the_reflection_prompt_showed(make_app):
    """Review of #387: what the prompt cut from a message can't back a card."""
    app = make_app()
    await add_msg(app, OWNER, "x" * noticings.SHOWN_OWNER_CHARS + " I have 42 jars", msg_id=101)
    await add_msg(app, OWNER, "I have 12 lids", msg_id=102)
    reply = {"goal_updates": [], "noticings": [
        {"kind": "idea", "title": title, "body": "want a shelf plan?", "action_kind": "chat", "action_payload": {},
         "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": 102}
        for title in ("you have 42 jars", "you have 12 lids")
    ]}

    async def respond(request):
        assert "42 jars" not in request.content.decode()
        return completion(json.dumps(reply), {"cost": 0.001})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        created = await app.noticings.reflect()
    assert [n["title"] for n in created] == ["you have 12 lids"]


async def test_reflection_respects_spend_cap(make_app):
    app = make_app()
    await add_msg(app, OWNER, "Remind me to check flight prices", msg_id=101)
    # Spend exceeds default daily cap
    await app.dispatch.usage.record("chat", "mock", "example.org", {"cost": app.config.daily_spend_cap_usd + 1.0})

    calls = 0

    async def respond(request):
        nonlocal calls
        calls += 1
        return completion(json.dumps({"goal_updates": [], "noticings": []}), {"cost": 0.01})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        with pytest.raises(Unfinished):  # held back, so the night is not done: the job tries again later
            await app.noticings.reflect()

    assert calls == 0
    assert await app.store.kv_get(noticings.NOTICINGS_DAY_KEY) is None


async def test_a_failed_noticings_call_is_not_swallowed_so_the_night_is_tried_again(make_app):
    app = make_app()
    await add_msg(app, OWNER, "Remind me to check flight prices", msg_id=101)

    async def respond(request):
        return httpx.Response(500, json={"error": "down"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        with pytest.raises(Exception):
            await app.noticings.reflect()
    assert await app.store.kv_get(noticings.NOTICINGS_DAY_KEY) is None
    assert await app.store.kv_get(noticings.NOTICINGS_LAST_END_KEY) is None


async def test_the_night_sees_the_cards_still_waiting_and_the_goals_just_closed(make_app):
    """R3-4 live: an idea about the coaster batch came the night after its goal was dropped, and "8am job died twice"
    came while "8am headline job is flaky" still waited. The tidy never guesses which card a new one repeats, so the
    reflection is shown both, and asked for no card that repeats one waiting or is about a goal the owner closed."""
    app = make_app()
    now = app.dispatch.now()
    dropped = await app.goals.create("Finish the test coaster batch")
    await app.goals.set_status(dropped["id"], "dropped")
    old = await app.goals.create("Learn the ukulele")
    await app.goals.set_status(old["id"], "done")
    app.store._conn.execute("UPDATE goals SET closed_at = ? WHERE id = ?", ((now - timedelta(days=30)).isoformat(), old["id"]))
    await app.goals.create("Run a 10k")
    [waiting] = await app.store.create_noticings((now - timedelta(days=1)).date().isoformat(), [{
        "kind": "followup", "title": "8am headline job is flaky", "body": "", "action_kind": "chat",
        "action_payload_json": "{}", "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": None,
        "source_label": "Your DM",
    }], (now - timedelta(days=1)).isoformat())
    await add_msg(app, OWNER, "the coaster batch and the 8am job, ugh", msg_id=101)
    seen = {}

    async def respond(request):
        body = json.loads(request.content)
        seen["frame"], seen["context"] = body["messages"][0]["content"], body["messages"][1]["content"]
        return completion(json.dumps({"goal_updates": [], "noticings": []}), {"cost": 0.001})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        await app.noticings.reflect()
    context = seen["context"]
    assert f'<card kind="followup">{waiting["title"]}</card>' in context
    assert "<closed_goals>" in context and "Finish the test coaster batch (dropped)" in context
    assert "Learn the ukulele" not in context  # closed a month ago: no longer news
    assert "Run a 10k" not in context.split("<closed_goals>")[1]
    assert "never one that says again what a card in <waiting_cards> says" in seen["frame"]
    assert "nothing about a goal in <closed_goals>" in seen["frame"]


async def test_a_noticing_nobody_answered_in_a_week_expires_but_is_no_dislike(make_app):
    app = make_app(contents=(json.dumps({"goal_updates": [], "noticings": []}),))
    now = app.dispatch.now()
    card = {
        "kind": "idea", "body": "", "action_kind": "chat", "action_payload_json": "{}",
        "source_kind": "memory", "source_chat_id": None, "source_msg_id": None, "source_label": "Memory",
    }
    [old] = await app.store.create_noticings((now - timedelta(days=8)).date().isoformat(), [{**card, "title": "Haircut on 12 Dec"}],
                                             (now - timedelta(days=8)).isoformat())
    [fresh] = await app.store.create_noticings((now - timedelta(days=2)).date().isoformat(), [{**card, "title": "Water intake"}],
                                               (now - timedelta(days=2)).isoformat())
    await add_msg(app, OWNER, "Hello", msg_id=1)
    await app.noticings.reflect()
    expired, kept = await app.noticings.get(old["id"]), await app.noticings.get(fresh["id"])
    assert (expired["status"], expired["outcome"]) == ("dismissed", "Expired")
    assert kept["status"] == "pending"
    assert await app.store.dismissed_noticings() == []  # unanswered is not a "Not now"


async def test_cards_whose_subject_passed_was_dropped_or_repeats_leave_for_you(make_app):
    """R3-4: Today → For you held 19 cards back to 4 Dec: a question about a day already gone, an idea about a goal the
    owner dropped, and near-identical follow-ups. A card whose days have all passed, whose reminder time has passed, or
    whose linked goal was dropped or done is over; of cards of one kind drawn from one goal or message, or under one
    title, only the newest waits. Cards that only share words ("Book dentist appointment", "Cancel dentist
    appointment") both wait: a settled card never comes back, so a guess never settles one. None counts as a "Not now"."""
    app = make_app()
    now = app.dispatch.now()
    gone, ahead = now - timedelta(days=2), now + timedelta(days=6)

    async def made(days_ago, title, *, kind="followup", body="", action="chat", payload="{}", msg=None):
        at = now - timedelta(days=days_ago, minutes=10)
        [row] = await app.store.create_noticings(at.date().isoformat(), [{
            "kind": kind, "title": title, "body": body, "action_kind": action, "action_payload_json": payload,
            "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": msg, "source_label": "Your DM",
        }], at.isoformat(), daily_cap=None)
        return row

    goal = await app.goals.create("Finish the test coaster batch", target_date=ahead.date().isoformat())
    linked = await app.goals.create("Run a 10k", target_date=ahead.date().isoformat())
    await made(5, f"Haircut date: {gone.day - 1 if gone.day > 1 else gone.day} or {gone.day} {gone:%b}?")
    await made(5, f"Haircut on {gone.day} {gone:%b}", kind="deadline", action="reminder",
               payload=json.dumps({"when": (now - timedelta(hours=3)).isoformat(), "text": "haircut tomorrow"}))
    await made(4, "thin margin", kind="idea", body="the coaster batch is due soon and only some came out usable")
    await made(4, "10k pacing", kind="idea", payload=json.dumps({"goal_id": linked["public_id"]}))
    await made(3, "8am headline job card still pending", msg=1412)
    newest = await made(2, "8am job died twice and never said so", msg=1412)
    await made(3, "Water the plants.")
    await made(2, "water the  plants", kind="idea")  # another kind
    await made(1, "Water the plants")
    await made(2, "Book dentist appointment")
    await made(1, "Cancel dentist appointment")
    await made(1, f"Dinner with Sam on {ahead.day} {ahead:%b}", kind="deadline")
    since = now - timedelta(days=4)
    await made(1, f"Running streak since {since.day} {since:%b}", kind="idea")  # a day gone when it was made: context
    await app.goals.set_status(goal["id"], "dropped")
    await app.goals.set_status(linked["id"], "done")

    titles = [row["title"] for row in await app.noticings.pending()]
    assert sorted(titles) == sorted([
        "thin margin", newest["title"], "water the  plants", "Water the plants", "Book dentist appointment",
        "Cancel dentist appointment", f"Dinner with Sam on {ahead.day} {ahead:%b}",
        f"Running streak since {since.day} {since:%b}",
    ])
    assert await app.store.dismissed_noticings() == []  # over, not a "Not now"
    over = {row["title"]: row["outcome"] for row in await app.store.list_noticings(status="dismissed")}
    assert sorted(over.values()) == sorted([noticings.OVER_DAYS] * 2 + [noticings.OVER_GOAL] + [noticings.OVER_REPEAT] * 2)


@pytest.mark.parametrize(("made", "today", "title", "over"), [
    ("2026-12-09", "2027-01-05", "Show on 12 Dec", True),
    ("2026-12-09", "2027-01-05", "Show on Sat 12 Dec", True),
    ("2026-12-09", "2027-01-05", "Show on 12 Dec this year", True),
    ("2026-12-09", "2027-01-05", "Show on 12 Dec next year", False),
    ("2026-12-09", "2027-01-05", "Show on 12 Dec 2027", False),
    ("2026-12-09", "2027-01-05", "Dentist 10 or 12 Dec?", True),
    # numbers alone, a range, something relative: never settled by its days
    ("2026-12-09", "2027-01-05", "Show on 12/12", False),
    ("2026-12-09", "2027-01-05", "Show on 2026-12-12", False),
    ("2026-12-09", "2027-01-05", "Show runs 12-14 Dec", False),
    ("2026-12-09", "2027-01-05", "Show runs 12 Dec to 3 Jan", False),
    ("2026-12-09", "2027-01-05", "Show between 12 and 14 Dec", False),
    ("2026-12-09", "2027-01-05", "Show on 12 Dec, tickets go on sale tomorrow", False),
    ("2026-12-09", "2027-01-05", "Show on 12 Dec, then dinner on Friday", False),
    # a leap day is never resolved: 29 Feb on a card made in a year without one
    ("2027-12-09", "2028-03-05", "Show on 28 Feb", True),
    ("2027-12-09", "2028-03-05", "Show on 29 Feb", False),
])
def test_only_a_plainly_named_day_that_passed_settles_a_card(made, today, title, over):
    """R3-4 review: a card's days settle it only when each resolves to one date; anything unsure keeps it for the
    week's expiry."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Singapore")
    card = {"title": title, "body": "", "action_kind": "chat", "action_payload_json": "{}",
            "created_at": datetime.fromisoformat(f"{made}T10:00:00+08:00").isoformat()}
    now = datetime.fromisoformat(f"{today}T10:00:00+08:00")
    assert (noticings._over(card, now, date.fromisoformat(today), tz, {}) == noticings.OVER_DAYS) is over


async def test_a_card_keeps_the_year_it_names(make_app):
    """A card made on 9 Dec 2026 about "12 Dec 2027" looks a year ahead, not back to 12 Dec 2026. A day with no year is
    its next one on or after the day the card was made."""
    app = make_app()
    now = app.dispatch.now()
    made_at = now - timedelta(days=5)
    gone = now - timedelta(days=2)

    async def made(title):
        [row] = await app.store.create_noticings(made_at.date().isoformat(), [{
            "kind": "deadline", "title": title, "body": "", "action_kind": "chat", "action_payload_json": "{}",
            "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": None, "source_label": "Your DM",
        }], made_at.isoformat(), daily_cap=None)
        return row

    await made(f"Exhibition opens {gone.day} {gone:%b} {gone.year + 1}")
    await made(f"Haircut on {gone.day} {gone:%b} {gone.year}")
    await made(f"Haircut again on {gone.day} {gone:%b}")
    assert [row["title"] for row in await app.noticings.pending()] == [f"Exhibition opens {gone.day} {gone:%b} {gone.year + 1}"]


async def test_group_verbatim_leak_and_r13_privacy_filter(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend Crew")
    await app.store.set_chat_auth_status(FRIEND, "approved", title="Fran")
    await app.store.set_chat_auth_status(-2005, "pending_approval", title="Unapproved Group")

    group_secret = "Hey @newbie let's book the secret mountain cabin on Friday evening before prices jump"
    friend_secret = "FRIEND_DM_ONLY_SECRET_TEXT"
    unapproved_secret = "UNAPPROVED_GROUP_SECRET"

    await add_msg(app, GROUP, group_secret, msg_id=301, sender=FRIEND)
    await add_msg(app, FRIEND, friend_secret, msg_id=401, sender=FRIEND)
    await add_msg(app, -2005, unapproved_secret, msg_id=501, sender=FRIEND)
    await add_msg(app, OWNER, "Busy week ahead", msg_id=101, sender=OWNER)

    # People notes with R13 tags: friend DM line must NEVER reach reflection; group-tagged line is guarded
    put(
        app.home,
        f"memory/people/{FRIEND}.md",
        f"# Fran\n- Loves hiking {{any}}\n- Secret friend DM detail {{chat {FRIEND}}}\n"
        f"- Mentioned bringing specialty pour over coffee beans to the cabin {{chat {GROUP}}}\n",
    )

    # Model attempts multiple leak vectors + one valid clean one-line group paraphrase
    model_reply = {
        "goal_updates": [],
        "noticings": [
            # 1. Verbatim 5-word phrase from group message -> MUST BE DROPPED
            {
                "kind": "followup", "title": "Cabin plans",
                "body": "Saw the group talk about book the secret mountain cabin on Friday.",
                "action_kind": "chat", "action_payload": {},
                "source_kind": "group_paraphrase", "source_chat_id": str(GROUP), "source_msg_id": 301,
            },
            # 2. Leak disguised as memory source -> MUST BE DROPPED
            {
                "kind": "help", "title": "Coffee gear",
                "body": "Someone mentioned bringing specialty pour over coffee beans to the cabin.",
                "action_kind": "chat", "action_payload": {},
                "source_kind": "memory", "source_chat_id": None, "source_msg_id": None,
            },
            # 3. Group handle leaked -> MUST BE DROPPED
            {
                "kind": "followup", "title": "Check in with @newbie",
                "body": "Want to coordinate weekend plans with @newbie?",
                "action_kind": "chat", "action_payload": {},
                "source_kind": "group_paraphrase", "source_chat_id": str(GROUP), "source_msg_id": 301,
            },
            # 4. Friend DM source pointer -> MUST BE DROPPED
            {
                "kind": "help", "title": "Friend chat",
                "body": "Want me to follow up with Fran?",
                "action_kind": "chat", "action_payload": {},
                "source_kind": "group_paraphrase", "source_chat_id": str(FRIEND), "source_msg_id": 401,
            },
            # 5. Verbatim group text hidden in action_payload -> MUST BE DROPPED
            {
                "kind": "reminder", "title": "Weekend trip",
                "body": "Looks like a weekend getaway came up — want a reminder?",
                "action_kind": "reminder",
                "action_payload": {"when": "2026-01-02T09:00:00", "text": "book the secret mountain cabin on Friday"},
                "source_kind": "group_paraphrase", "source_chat_id": str(GROUP), "source_msg_id": 301,
            },
            # 6. Clean one-line paraphrase following R13 -> ALLOWED!
            {
                "kind": "followup", "title": "Weekend trip plans",
                "body": "Sounds like your weekend group is eyeing a getaway — want me to help look up options?",
                "action_kind": "chat", "action_payload": {},
                "source_kind": "group_paraphrase", "source_chat_id": str(GROUP), "source_msg_id": 301,
            },
        ],
    }
    app.script.contents = [json.dumps(model_reply)]
    created = await app.noticings.reflect()

    # Friend DM, unapproved group, and friend-DM-tagged note NEVER entered the reflection prompt
    prompt_blob = json.dumps(app.script.requests[-1])
    assert friend_secret not in prompt_blob
    assert unapproved_secret not in prompt_blob
    assert "Secret friend DM detail" not in prompt_blob
    assert "Loves hiking" in prompt_blob
    assert "{chat" not in prompt_blob and "{any}" not in prompt_blob

    # Only the clean one-line paraphrase survived code filtering
    assert len(created) == 1
    kept = created[0]
    assert kept["title"] == "Weekend trip plans"
    assert kept["source_kind"] == "group_paraphrase"
    assert kept["source_chat_id"] == str(GROUP)
    assert kept["source_msg_id"] == 301
    assert "\n" not in kept["body"]
    assert not contains_group_verbatim(kept["body"], [group_secret])


async def test_at_most_one_noticing_opener_per_day_as_telegram_card(make_app):
    app = make_app(contents=(FINAL, FINAL))
    openers, now = always_try(app, enabled=True, max_per_day=3)

    day = now().date().isoformat()
    created = await app.store.create_noticings(
        day,
        [
            {
                "kind": "deadline", "title": "Renew passport",
                "body": "You mentioned your passport is up soon — want me to set a reminder?",
                "action_kind": "chat", "action_payload_json": "{}",
                "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": 10, "source_label": "Your DM",
            },
            {
                "kind": "idea", "title": "Compare coffee grinders",
                "body": "I could browse a few grinder reviews on my own computer tomorrow if you'd like?",
                "action_kind": "chat", "action_payload_json": "{}",
                "source_kind": "self_work", "source_chat_id": None, "source_msg_id": None, "source_label": "Own work",
            },
        ],
        now().isoformat(),
        daily_cap=3,
    )
    assert len(created) == 2

    # First opener today sends the newest pending noticing as a Telegram card with both buttons (0 model calls!)
    await openers.maybe(now())
    assert len(app.script.requests) == 0
    sends = app.bot.of("send", OWNER)
    assert len(sends) == 1
    _, _, text, kw = sends[0]
    assert "grinder" in text
    markup = kw["reply_markup"]
    buttons = [(b.text, b.callback_data) for b in markup.inline_keyboard[0]]
    assert buttons == [("Let's do it", f"notice:do:{created[1]['public_id']}"), ("Not now", f"notice:no:{created[1]['public_id']}")]

    # Owner replies, 3h pass on the SAME day -> second noticing MUST NOT go out as a second noticing opener!
    await opener_record(app, 6000, chat_id=OWNER, minutes_ago=0)
    await app.store.mark_chat_read(OWNER, 6000)
    now.advance(hours=4)
    await openers.maybe(now())
    # Ordinary opener ran instead (used the chat model, no noticing card buttons)
    assert len(app.script.requests) == 1
    assert app.bot.of("send", OWNER)[-1][3].get("reply_markup") is None
    assert (await app.noticings.get(created[0]["id"]))["sent_as_opener_at"] is None

    # Next local day -> the second pending noticing can go out as today's 1 noticing opener!
    await opener_record(app, 6010, chat_id=OWNER, minutes_ago=0)
    await app.store.mark_chat_read(OWNER, 6010)
    now.advance(days=1)
    await openers.maybe(now())
    last_send = app.bot.of("send", OWNER)[-1]
    assert "passport" in last_send[2]
    assert last_send[3]["reply_markup"].inline_keyboard[0][0].callback_data == f"notice:do:{created[0]['public_id']}"


async def test_not_now_button_dismisses_settles_card_and_feeds_preferences(make_app):
    app = make_app()
    now = app.dispatch.now()
    [item] = await app.store.create_noticings(
        now.date().isoformat(),
        [{
            "kind": "idea", "title": "Track daily water intake",
            "body": "Want me to ping you about water?",
            "action_kind": "chat", "action_payload_json": "{}",
            "source_kind": "memory", "source_chat_id": None, "source_msg_id": None, "source_label": "Memory",
        }],
        now.isoformat(),
    )

    # Non-owner tap is ignored
    await handle_callback(app, make_callback(f"notice:no:{ref(app, 'n', item['id'])}", user_id=FRIEND, chat_id=FRIEND))
    assert (await app.noticings.get(item["id"]))["status"] == "pending"

    # Owner taps "Not now"
    await handle_callback(app, make_callback(f"notice:no:{ref(app, 'n', item['id'])}", user_id=OWNER, chat_id=OWNER, msg_id=5555))
    settled = await app.noticings.get(item["id"])
    assert settled["status"] == "dismissed"
    assert app.bot.of("answer")[-1][2] == "Dismissed."
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "Not now"

    # Double tap answers "already handled"
    await handle_callback(app, make_callback(f"notice:no:{ref(app, 'n', item['id'])}", user_id=OWNER, chat_id=OWNER, msg_id=5555))
    assert app.bot.of("answer")[-1][2] == "already handled"

    # Next night's reflection sees the dismissed preference in <dismissed_preferences>
    app.dispatch.now.advance(days=1)
    await add_msg(app, OWNER, "Long day at work", msg_id=202)
    app.script.contents = [json.dumps({"goal_updates": [], "noticings": []})]
    await app.noticings.reflect()
    req_text = app.script.requests[-1]["messages"][1]["content"]
    assert "<dismissed_preferences>" in req_text
    assert "Track daily water intake" in req_text


async def test_lets_do_it_flows_reminder_self_work_cross_chat_and_chat(make_app):
    from test_selfwork import TopicJev

    app = make_app()
    app.dispatch.jev = TopicJev()  # an own-work idea's topic is checked by the decisions model
    app.config = app.config.model_copy(update={
        "desktop_mode": "local",
        "self_work": SelfWorkConfig(enabled=True, delay_hours=1, max_minutes=15, max_steps=15),
    })
    now = app.dispatch.now()
    goal = await app.goals.create("Renew ID", category="productivity")
    await app.store.set_chat_auth_status(GROUP, "approved", title="Weekend Crew")

    items = await app.store.create_noticings(
        now.date().isoformat(),
        [
            # 1. Reminder action linked to a goal
            {
                "kind": "deadline", "title": "Renew ID reminder",
                "body": "Want me to remind you tomorrow morning?",
                "action_kind": "reminder",
                "action_payload_json": json.dumps({
                    "when": (now + timedelta(hours=6)).replace(tzinfo=None).isoformat(),
                    "text": "Renew ID card",
                    "importance": "normal",
                    "repeat": "",
                    "goal_id": goal["public_id"],
                }),
                "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": 1, "source_label": "Your DM",
            },
            # 2. Idea -> Own work task
            {
                "kind": "idea", "title": "Research hiking trails",
                "body": "I could check trail conditions on my own computer tomorrow?",
                "action_kind": "self_work",
                "action_payload_json": json.dumps({
                    "goal": "Check local trail status",
                    "why": "Owner wants to hike this weekend",
                    "tools": ["browse", "read_page"],
                    "sites": ["example.org"],
                    "minutes": 10,
                    "steps": 12,
                }),
                "source_kind": "self_work", "source_chat_id": None, "source_msg_id": None, "source_label": "Own work",
            },
            # 3. Cross-chat action -> MUST create an approval card, NEVER send to GROUP directly!
            {
                "kind": "followup", "title": "Reply to Weekend Crew",
                "body": "Want me to draft a quick RSVP to Weekend Crew?",
                "action_kind": "cross_chat",
                "action_payload_json": json.dumps({
                    "chat": "Weekend Crew",
                    "text": "Count us in for Saturday!",
                    "reason": "Owner wanted to RSVP",
                }),
                "source_kind": "group_paraphrase", "source_chat_id": str(GROUP), "source_msg_id": 2, "source_label": "Weekend Crew",
            },
        ],
        now.isoformat(),
        daily_cap=3,
    )

    # 1. Tap "Let's do it" on reminder noticing
    await handle_callback(app, make_callback(f"notice:do:{ref(app, 'n', items[0]['id'])}", msg_id=5101))
    rems = await app.dispatch.reminders.active()
    assert len(rems) == 1 and rems[0]["text"] == "Renew ID card"
    assert [r["id"] for r in (await app.goals.get(goal["id"]))["reminders"]] == [rems[0]["id"]]
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "✅ Let's do it"

    # 2. Tap "Let's do it" on Own work idea noticing
    await handle_callback(app, make_callback(f"notice:do:{ref(app, 'n', items[1]['id'])}", msg_id=5102))
    tasks = await app.store.self_tasks()
    assert len(tasks) == 1 and tasks[0]["status"] == "planned"
    assert tasks[0]["goal"] == "Check local trail status"

    # 3. Tap "Let's do it" on cross_chat noticing -> approval card created, ZERO direct messages sent to GROUP!
    await handle_callback(app, make_callback(f"notice:do:{ref(app, 'n', items[2]['id'])}", msg_id=5103))
    assert app.bot.of("send", GROUP) == []
    pending_props = [p for p in await app.proposals.pending() if p["kind"] == "cross_chat"]
    assert len(pending_props) == 1

    # 4. Chat action noticing spawns follow-up turn in owner DM
    app.dispatch.now.advance(days=1)
    [chat_item] = await app.store.create_noticings(
        app.dispatch.now().date().isoformat(),
        [{
            "kind": "help", "title": "Draft packing list",
            "body": "Want me to put together a quick packing list?",
            "action_kind": "chat", "action_payload_json": "{}",
            "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": 3, "source_label": "Your DM",
        }],
        app.dispatch.now().isoformat(),
    )
    app.script.contents = [json.dumps({"no_response": False, "bubbles": [{"text": "Here is your packing list!"}]})]
    await handle_callback(app, make_callback(f"notice:do:{ref(app, 'n', chat_item['id'])}", msg_id=5104))
    # Wait for spawned background follow-up task to finish
    await asyncio.gather(*app.dispatch._tasks, return_exceptions=True)
    assert any("Here is your packing list!" in call[2] for call in app.bot.of("send", OWNER))


async def test_noticings_owner_only_api_and_home_for_you(make_app, browser):
    app = make_app()
    now = app.dispatch.now()
    [item] = await app.store.create_noticings(
        now.date().isoformat(),
        [{
            "kind": "idea", "title": "Weekend hike research",
            "body": "Want me to look up trails for Saturday?",
            "action_kind": "chat", "action_payload_json": "{}",
            "source_kind": "self_work", "source_chat_id": None, "source_msg_id": None, "source_label": "Own work",
        }],
        now.isoformat(),
    )
    await app.noticings.mark_opener_sent(item["id"], now, 7777)

    async with browser(app) as client:
        assert (await client.get("/api/noticings", headers={"Authorization": ""})).status_code == 403
        assert (await client.post("/api/noticings/decide", json={"id": item["public_id"], "decision": "dismiss"})).status_code == 403
        assert (await client.post("/api/noticings/decide", json={"id": item["public_id"], "decision": "dismiss"}, headers={"Origin": "https://evil.example.org"})).status_code == 403

        # Home exposes "for_you" pending items
        home_data = (await client.get("/api/home")).json()
        assert home_data["for_you"]["count"] == 1
        assert home_data["for_you"]["items"][0]["title"] == "Weekend hike research"

        # List with filter
        listed = (await client.get("/api/noticings?status=pending&kind=idea")).json()
        assert listed["pending_count"] == 1
        assert listed["noticings"][0]["id"] == item["public_id"]

        # Decide dismiss via API -> settles Telegram card too!
        decided = await client.post("/api/noticings/decide", json={"id": item["public_id"], "decision": "dismiss"}, headers=JSON)
        assert decided.status_code == 200
        body = decided.json()
        assert body["ok"] is True and body["noticing"]["status"] == "dismissed" and body["pending_count"] == 0
        assert any(call[2] == 7777 for call in app.bot.of("markup"))

        # Delete with stale check
        assert (await client.post("/api/noticings/delete", json={"id": item["public_id"], "expected": "wrong"}, headers=JSON)).status_code == 409
        deleted = await client.post("/api/noticings/delete", json={"id": item["public_id"], "expected": item["created_at"]}, headers=JSON)
        assert deleted.status_code == 200 and deleted.json()["noticings"] == []


async def test_reflection_handles_malformed_json_gracefully(make_app, caplog):
    app = make_app(contents=("not valid json at all",))
    await add_msg(app, OWNER, "Mentioned a dentist appointment next Tuesday", msg_id=101)
    with caplog.at_level("WARNING"):
        created = await app.noticings.reflect()
    assert created == []
    assert "malformed" in caplog.text


async def test_lets_do_it_with_an_unknown_chat_falls_back_instead_of_sticking(make_app):
    # Review of #82: an unmatched cross-chat target raised inside decide, leaving the noticing "accepted" and silent.
    app = make_app()
    now = app.dispatch.now()
    [item] = await app.store.create_noticings(now.date().isoformat(), [{
        "kind": "followup", "title": "Tell the book club", "body": "Want me to pass it on?",
        "action_kind": "cross_chat",
        "action_payload_json": json.dumps({"chat": "the book club", "text": "Hello", "reason": "a follow-up"}),
        "source_kind": "owner_dm", "source_chat_id": str(OWNER), "source_msg_id": 1, "source_label": "Your DM",
    }], now.isoformat())
    ok, outcome, row = await app.noticings.decide(item["id"], True, settle_telegram=False)
    assert ok and outcome == "Following up in your DM." and row["status"] == "accepted"


async def test_for_you_counts_and_opens_every_waiting_card(make_app, browser):
    """Final review of 0.10.1: Home capped the cards at 20 and counted only those, so "Show more" never reached the rest."""
    app = make_app()
    now = app.dispatch.now()
    await app.store.create_noticings(now.date().isoformat(), [{
        "kind": "idea", "title": f"Idea number {n}", "body": f"Want me to try idea {n}?", "action_kind": "chat",
        "action_payload_json": "{}", "source_kind": "self_work", "source_chat_id": None, "source_msg_id": None,
        "source_label": "Own work",
    } for n in range(25)], now.isoformat(), daily_cap=None)
    async with browser(app) as client:
        for_you = (await client.get("/api/home")).json()["for_you"]
        assert for_you["count"] == 25 and len(for_you["items"]) == 25
        assert (await client.get("/api/noticings")).json()["pending_count"] == 25


UNAPPROVED = -2005


def validated(**item):
    """`validate_noticing_item` with one approved group and no group text or handles to trip over."""
    raw = {"kind": "followup", "title": "Weekend plans", "body": "Want a hand with them?", "action_kind": "chat", **item}
    return noticings.validate_noticing_item(
        raw, owner_id=OWNER, owner_msg_ids={1}, approved_groups={str(GROUP): ("Weekend Crew", {301})},
        group_texts=[], leaked_handles=set(), max_minutes=30, max_steps=20,
    )


def test_a_group_card_is_stored_as_one_line_within_the_group_limit():
    card = validated(source_kind="group_paraphrase", source_chat_id=str(GROUP), source_msg_id=301,
                     title="Weekend\nplans\r\nfor the group", body="a getaway\nis on the cards\r\n" * 40)
    assert card["title"] == "Weekend plans for the group"
    assert "\n" not in card["body"] and "\r" not in card["body"]
    assert len(card["body"]) == noticings.MAX_GROUP_PARAPHRASE == 200
    for empty in ({"title": " \n "}, {"body": "\r\n"}):
        assert validated(source_kind="group_paraphrase", source_chat_id=str(GROUP), **empty) is None


@pytest.mark.parametrize("source_kind", ["memory", "self_work", "goal"])
def test_a_card_from_his_own_things_carries_no_foreign_chat_pointer(source_kind):
    for chat_id in (FRIEND, UNAPPROVED):
        assert validated(source_kind=source_kind, source_chat_id=str(chat_id), source_msg_id=301) is None

    for chat_id in (str(OWNER), OWNER, None):
        own = validated(source_kind=source_kind, source_chat_id=chat_id, source_msg_id=301)
        assert (own["source_kind"], own["source_chat_id"], own["source_msg_id"]) == (source_kind, None, None)
        assert own["source_label"] == {"memory": "Memory", "self_work": "Own work", "goal": "Goals"}[source_kind]

    group = validated(source_kind=source_kind, source_chat_id=str(GROUP), source_msg_id=301)
    assert (group["source_kind"], group["source_chat_id"], group["source_msg_id"], group["source_label"]) == (
        "group_paraphrase", str(GROUP), 301, "Weekend Crew")
    assert validated(source_kind=source_kind, source_chat_id=str(GROUP), source_msg_id=999)["source_msg_id"] is None
