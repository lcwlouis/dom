"""Between chats, stage 1: pings to the owner that Dom remembers (cross-chat initiative §5.1, PR 1a onwards)."""

import json
import re
import sqlite3
import types
from datetime import timedelta

import pytest
from aiogram.types import MessageEntity, User

from dom import pings
from dom.config import BetweenChatsConfig, Config
from dom.mind import CODE_ASK, Mind
from dom.presence import parse_habits
from dom.web import api_between
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, migrate_database
from dom.telegram.handlers import handle_message
from dom.review import SERVER
from test_cross_chat import approve_chat, call_tool, process_ready
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg, turn_requests

HANDLE = "@captain"


def set_pings(app, mode):
    app.config = app.config.model_copy(update={"between_chats": BetweenChatsConfig(pings=mode)})


async def mention(app, msg_id, *, sender=FRIEND, chat=GROUP, text=None):
    """Someone in the group names the owner by his handle."""
    text = text or f"{HANDLE} are you coming tonight?"
    message = tg(chat_id=chat, sender=sender, msg_id=msg_id, text=text, chat_type="supergroup", entities=[
        MessageEntity(type="mention", offset=text.index(HANDLE), length=len(HANDLE)),
    ]).model_copy(update={"date": app.dispatch.now()})
    await handle_message(app, message)
    await drain_dispatch(app.dispatch)
    await flush(app)


async def flush(app):
    """Let waiting pings go: they gather for two minutes after the first."""
    await process_ready(app)
    app.dispatch.now.advance(seconds=pings.GATHER.total_seconds())
    await process_ready(app)


async def setup(app, mode="on"):
    set_pings(app, mode)
    await app.store.resolve_person(OWNER, HANDLE, "Captain")
    await approve_chat(app, GROUP, "The Group")
    await approve_chat(app, FRIEND)


def items(app):
    return [dict(row) for row in app.store._conn.execute("SELECT * FROM mind WHERE kind = 'ask' ORDER BY id")]


def test_pings_start_in_shadow():
    assert Config(home="/tmp/x").between_chats.pings == "shadow"


async def test_an_ask_shows_only_in_its_own_chat_and_the_owner_dm(make_app):
    app = make_app()
    await setup(app)
    await approve_chat(app, GROUP - 1, "Book Club")
    await mention(app, 5)
    [alert] = await app.store.cross_chat_items()
    [item] = items(app)
    assert alert["status"] == "sent" and alert["mind_id"] == item["id"]
    assert (item["state"], item["source_msg_id"], item["said_by"], item["gist"]) == ("waiting", 5, FRIEND, CODE_ASK)
    now = app.dispatch.now()
    group = await app.dispatch.mind.block_for(GROUP, "group", now)
    assert "- 2 min ago: Fran asked for the owner. You told him; no answer yet." in group
    assert "The Group" not in group  # a chat's own block never names chats
    assert await app.dispatch.mind.block_for(GROUP - 1, "group", now) == ""
    assert await app.dispatch.mind.block_for(FRIEND, "friend_dm", now) == ""
    owner = await app.dispatch.mind.block_for(OWNER, "owner_dm", now)
    assert f'in "The Group" (group, #{item["id"]}): Fran asked for the owner. You told the owner; no answer yet.' in owner


async def test_a_second_ask_makes_no_second_ping_and_the_turn_knows(make_app):
    app = make_app(contents=['{"bubbles":["told him already, no reply yet"]}'])
    await setup(app)
    await mention(app, 5)
    app.dispatch.now.advance(hours=2)  # past every alert limit: only the open ask stops a second ping
    await app.dispatch.presence.go_online(GROUP, parse_habits(""))
    await mention(app, 6, text=f"{HANDLE} hello?? coming or not")
    assert len(await app.store.cross_chat_items()) == 1
    assert len(app.bot.of("send", OWNER)) == 1
    [item] = items(app)
    assert item["why"] == "mentioned the owner; asked again: no second ping"
    [turn] = turn_requests(app)
    note = turn["messages"][-1]["content"]
    assert (
        "say you already told him; don't ask him twice.\n"
        "- 2 h ago: Fran asked for the owner. You told him; no answer yet.\n</across_chats>"
    ) in note
    # The last thing the turn reads says who asked, when he was told, and what to say instead of "ask him yourself".
    told = note[note.index("<already_told>"):]
    assert told.endswith("</already_told>") and note.endswith(told)
    assert "- Fran asked for him 2 h ago; you told him at " in told
    assert "he hasn't answered yet" in told and "ask him themselves" in told
    # Another person's ask is their own: it pings, within the usual limits.
    await mention(app, 7, sender=FRIEND + 1)
    assert len(items(app)) == 2 and len(app.bot.of("send", OWNER)) == 2


async def test_shadow_keeps_todays_alert_and_only_logs(make_app):
    app = make_app()
    await setup(app, "shadow")
    await mention(app, 5)
    app.dispatch.now.advance(hours=2)
    await mention(app, 6)
    assert len(app.bot.of("send", OWNER)) == 2  # today's alert, as before
    [item] = items(app)  # one shadow item: the second ask only adds to its why
    assert item["shadow"] == 1 and item["why"] == "mentioned the owner; asked again: would not have pinged again"
    now = app.dispatch.now()
    for chat, scope in ((GROUP, "group"), (OWNER, "owner_dm")):
        assert await app.dispatch.mind.block_for(chat, scope, now) == ""


async def test_pings_off_note_nothing(make_app):
    app = make_app()
    await setup(app, "off")
    await mention(app, 5)
    assert len(app.bot.of("send", OWNER)) == 1 and items(app) == []


async def test_tell_owner_notes_an_ask_and_refuses_a_second_while_it_is_open(make_app):
    app = make_app()
    await setup(app)
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, msg_id=3, text="can you ask him about sunday").model_copy(
        update={"date": app.dispatch.now()},
    ))
    await drain_dispatch(app.dispatch)
    sent = await call_tool(
        app, "friend_dm", FRIEND, "tell_owner", text="Fran wants to know if Sunday lunch is still on.", reason="She asked",
    )
    assert sent == "Sent to the owner."
    await process_ready(app)
    [item] = items(app)
    assert (item["source_msg_id"], item["said_by"], item["source_scope"], item["state"]) == (3, FRIEND, "friend_dm", "waiting")
    assert item["gist"] == "Fran wants to know if Sunday lunch is still on."
    app.dispatch.now.advance(minutes=30)
    again = await call_tool(app, "friend_dm", FRIEND, "tell_owner", text="Fran asks again about Sunday.", reason="Again")
    assert again.startswith("error:") and "already told the owner" in again
    block = await app.dispatch.mind.block_for(FRIEND, "friend_dm", app.dispatch.now())
    assert "- 30 min ago: Fran wanted the owner. You told him: Fran wants to know if Sunday lunch is still on; no answer yet." in block


async def test_the_owner_writing_in_the_group_closes_its_asks(make_app):
    app = make_app()
    await setup(app)
    await mention(app, 5)
    await handle_message(app, tg(chat_id=GROUP, sender=OWNER, msg_id=6, text="yes I'm coming").model_copy(
        update={"date": app.dispatch.now()},
    ))
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("the owner wrote in the chat himself")
    assert await app.dispatch.mind.block_for(GROUP, "group", app.dispatch.now()) == ""


async def test_an_undelivered_ping_drops_its_ask(make_app):
    app = make_app()
    await setup(app)

    async def refuse(*args, **kwargs):
        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage

        raise TelegramForbiddenError(method=SendMessage(chat_id=OWNER, text="x"), message="Forbidden: bot was blocked")

    app.bot.send_message = refuse
    await mention(app, 5)
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == "chat gone"
    assert await app.dispatch.mind.block_for(GROUP, "group", app.dispatch.now()) == ""


async def test_a_ping_the_limits_refuse_is_logged_dropped(make_app):
    app = make_app()
    await setup(app)
    await mention(app, 5)
    await mention(app, 6, sender=FRIEND + 1)  # the group's 15-minute limit
    first, second = items(app)
    assert first["state"] == "waiting" and (second["state"], second["drop_reason"]) == (
        "dropped", "not sent: you were pinged about this chat in the last 15 minutes")  # LS-11: says which limit
    await mention(app, 6, sender=FRIEND + 1)  # the same update again notes nothing new
    assert len(items(app)) == 2


@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_a_refused_alert_does_not_stop_doms_own_note(make_app, mode):
    """The owner wrote in the group a moment ago, so the mention's alert is refused and its ask is logged dropped. Dom
    may still tell the owner himself about the same message, as he could before asks were noted."""
    app = make_app()
    await setup(app, mode)
    await handle_message(app, tg(chat_id=GROUP, sender=OWNER, msg_id=4, text="back in a bit", chat_type="supergroup").model_copy(
        update={"date": app.dispatch.now(), "from_user": User(id=OWNER, is_bot=False, first_name="Captain", username="captain")},
    ))
    await mention(app, 5)
    [item] = items(app)
    assert (item["state"], item["drop_reason"]) == ("dropped", "not sent: you wrote in this chat in the last 15 minutes")
    sent = await call_tool(app, "group", GROUP, "tell_owner", text="Fran is asking if he's coming tonight.", reason="Asked")
    assert sent == "Sent to the owner."
    await process_ready(app)
    assert [row["kind"] for row in await app.store.cross_chat_items()] == ["owner_note"]
    assert len(items(app)) == 1


async def test_an_ask_without_a_source_message_is_not_noted(tmp_path):
    from dom.store import Store
    from tghelpers import Clock

    store = Store(tmp_path, owner_id=OWNER)
    try:
        fields, again, rule = await Mind(store).ask_fields(
            GROUP, "group", "G", msg_id=None, said_by=FRIEND, gist=CODE_ASK, why="w", at=Clock()(), mode="on",
        )
        assert (fields, again, rule) == (None, False, None)
        fields, _, _ = await Mind(store).ask_fields(
            OWNER, "owner_dm", "", msg_id=1, said_by=OWNER, gist=CODE_ASK, why="w", at=Clock()(), mode="on",
        )
        assert fields is None
    finally:
        store.close()


async def test_the_log_lists_asks_with_their_outcome(make_app, browser):
    app = make_app()
    await setup(app)
    await mention(app, 5)
    async with browser(app) as client:
        answer = (await client.get("/api/between-chats")).json()
    assert answer["pings"] == "on"
    [row] = answer["items"]
    assert (row["what"], row["source"], row["target"], row["state_label"], row["shadow"]) == (
        "Asked for you", "The Group", "Your DM", "Told you, no answer yet", False,
    )
    assert row["why"] == "mentioned you" and row["deliveries"][0]["status"] == "sent"  # the log in the owner's words


def test_migration_from_58_links_deliveries_to_items(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        for version, migration in MIGRATIONS:
            if version <= 58:
                conn.executescript((MIGRATIONS_DIR / migration).read_text())
        conn.execute(
            "INSERT INTO mind (kind, source_chat_id, source_scope, gist, created_at, updated_at, expires_at) "
            "VALUES ('happening', ?, 'group', 'g', 't', 't', 't')", (GROUP,),
        )
    assert migrate_database(db) >= 59
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("SELECT shadow FROM mind").fetchall() == [(0,)]
        row = "('alert', ?, ?, 'hi', 'r', 'sent', 't', 't', 1)"
        sql = f"INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, status, created_at, updated_at, mind_id) VALUES {row}"
        conn.execute(sql, (GROUP, OWNER))
        with pytest.raises(sqlite3.IntegrityError):  # one item reaches one chat once
            conn.execute(sql, (GROUP, OWNER))
        conn.execute("DELETE FROM mind")
        assert conn.execute("SELECT mind_id FROM cross_chat").fetchall() == [(None,)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


async def test_asks_expire_after_a_day(make_app):
    app = make_app()
    await setup(app)
    await mention(app, 5)
    app.dispatch.now.advance(hours=24, seconds=1)
    assert await app.dispatch.mind.block_for(GROUP, "group", app.dispatch.now()) == ""
    app.dispatch.now.advance(minutes=1)
    await mention(app, 6)  # a new day, a new ask
    assert len(items(app)) == 2 and len(app.bot.of("send", OWNER)) == 2


# ---- 1b: noticing without a mention -------------------------------------------------------------------------------


class Jev:
    """Answers every question it is asked; `for_owner` as told, or raises `failure`."""

    def __init__(self, for_owner=None, confidence=0.9, failure=None):
        self.for_owner, self.confidence, self.failure = for_owner, confidence, failure
        self.calls = []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        if self.failure is not None:
            raise self.failure
        answers = {
            "action": {"type": "choice", "choice": "ignore", "confidence": 1},
            "emoji": {"type": "choice", "choice": "👍"},
            "done": {"type": "choice", "choice": "yes", "confidence": 1},
            "kapoh": {"type": "score", "score": 0},
        }
        if self.for_owner is not None:
            answers["for_owner"] = {"type": "choice", "choice": self.for_owner, "confidence": self.confidence}
        return {name: answers.get(name) for name in questions}


async def with_jev(app, jev, *, online=(GROUP,)):
    from dom.dispatch import Dispatcher

    clock = app.dispatch.now
    await app.dispatch.close()
    app.dispatch = Dispatcher(app, app.dispatch.presence, jev, app.sleep, clock)
    for chat in online:
        await app.dispatch.presence.go_online(chat, parse_habits(""))
    return jev


async def say(app, text, *, msg_id, chat=GROUP, sender=FRIEND, reply_to=None):
    message = tg(
        chat_id=chat, sender=sender, msg_id=msg_id, text=text, chat_type="supergroup" if chat < 0 else "private",
        reply_to=reply_to,
    ).model_copy(update={"date": app.dispatch.now()})
    await handle_message(app, message)
    await drain_dispatch(app.dispatch)
    await flush(app)


def owner_message(app, msg_id=2):
    from aiogram.types import User

    return tg(sender=OWNER, msg_id=msg_id, text="I'll bring the quiz sheets", chat_type="supergroup").model_copy(update={
        "from_user": User(id=OWNER, is_bot=False, first_name="Captain", username="captain"),
        "date": app.dispatch.now() - timedelta(hours=1),
    })


async def test_someone_asking_for_the_owner_without_a_mention_pings_him(make_app):
    app = make_app()
    await setup(app)
    jev = await with_jev(app, Jev("asking", 0.9))
    await say(app, "anyone know if he's coming tonight?", msg_id=5)
    [alert] = await app.store.cross_chat_items()
    assert alert["kind"] == "alert" and alert["status"] == "sent" and alert["reason"] == "asking"
    [item] = items(app)
    assert (item["why"], item["state"], item["shadow"]) == ("Jev: asking (0.90)", "waiting", 0)
    question = jev.calls[0][1]["for_owner"]
    assert "Captain, @captain" in question["instructions"] and set(question["criteria"]) == {"no", "asking", "urgent"}
    assert 'owner="true"' not in jev.calls[0][0]  # nothing of his in this window


async def test_talking_about_the_owner_or_an_unsure_answer_pings_nobody(make_app):
    app = make_app()
    await setup(app)
    jev = await with_jev(app, Jev("no", 0.95))
    await say(app, "he said the funniest thing yesterday", msg_id=5)
    jev.for_owner, jev.confidence = "asking", 0.6  # under the bar: no confident yes means no ping
    await say(app, "wonder what he's up to", msg_id=6)
    assert await app.store.cross_chat_items() == []
    assert items(app) == [] and app.bot.of("send", OWNER) == []


async def test_a_bare_reply_to_the_owner_pings_unless_jev_is_sure_nobody_asks(make_app):
    from dom.jev import JevUnavailable

    app = make_app()
    await setup(app)
    jev = await with_jev(app, Jev("no", 0.9))
    await handle_message(app, owner_message(app))
    await say(app, "haha yes", msg_id=5, reply_to=owner_message(app))
    assert await app.store.cross_chat_items() == []  # replying to him in his own conversation is not asking for him
    app.dispatch.now.advance(hours=2)
    jev.failure = JevUnavailable("down")
    await say(app, "ok sounds good", msg_id=6, reply_to=owner_message(app))
    [alert] = await app.store.cross_chat_items()  # Jev down: the code path alerts, as today
    assert alert["status"] == "sent" and items(app)[0]["why"] == "replied to the owner; Jev gave no answer"


async def test_a_reply_no_arrival_judges_alerts_at_once(make_app):
    """A late, out-of-order reply starts no arrival (Dom has seen newer messages), so nothing would act on Jev's answer:
    `alert` must not leave it waiting."""
    app = make_app()
    await setup(app)
    jev = await with_jev(app, Jev("no", 0.99))
    await handle_message(app, owner_message(app))
    await say(app, "unrelated", msg_id=9)
    jev.calls.clear()
    await say(app, "ok sounds good", msg_id=6, reply_to=owner_message(app))
    [alert] = await app.store.cross_chat_items()
    assert alert["status"] == "sent" and jev.calls == []


async def test_a_ping_jev_noticed_in_a_group_names_nobody(make_app):
    """Jev judges the group's newest messages together: the last sender is not necessarily the one asking."""
    app = make_app()
    await setup(app)
    await with_jev(app, Jev("asking", 0.9))
    await say(app, "no idea", msg_id=5)
    [sent] = app.bot.of("send", OWNER)
    assert sent[2].startswith('👋 Someone is asking for you in "The Group"')
    [item] = items(app)
    assert item["said_by"] is None
    assert "Someone asked for the owner" in await app.dispatch.mind.block_for(GROUP, "group", app.dispatch.now())


async def test_the_spend_cap_keeps_the_code_path(make_app, monkeypatch):
    app = make_app()
    await setup(app)
    jev = await with_jev(app, Jev("asking", 0.99))

    async def capped(*_):
        return False

    monkeypatch.setattr(app.dispatch, "model_allowed", capped)
    await say(app, "is he coming?", msg_id=5)  # no mention: nothing without Jev
    await mention(app, 7)  # a handle mention always alerts
    assert jev.calls == []
    [alert] = await app.store.cross_chat_items()
    assert items(app)[0]["source_msg_id"] == 7


async def test_shadow_logs_what_jev_noticed_and_keeps_todays_alerts(make_app):
    app = make_app()
    await setup(app, "shadow")
    jev = await with_jev(app, Jev("asking", 0.9))
    await say(app, "anyone know if he's coming tonight?", msg_id=5)
    assert await app.store.cross_chat_items() == [] and app.bot.of("send", OWNER) == []
    [item] = items(app)
    assert (item["shadow"], item["why"], item["state"]) == (1, "Jev: asking (0.90)", "open")
    jev.for_owner = "no"
    await handle_message(app, owner_message(app))
    await say(app, "haha yes", msg_id=6, reply_to=owner_message(app))
    [alert] = await app.store.cross_chat_items()  # today's reply alert still goes
    assert alert["status"] == "sent"
    assert items(app)[1]["why"] == "replied to the owner; Jev: no (0.90): would not have pinged"


async def test_while_asleep_only_a_message_naming_the_owner_is_judged(make_app):
    app = make_app()
    await setup(app)
    jev = await with_jev(app, Jev("urgent", 0.95), online=())
    app.dispatch.now.advance(hours=12, minutes=1)  # inside the default sleep hours
    await say(app, "the car broke down, someone call", msg_id=5)
    assert jev.calls == []  # names nobody: no call while asleep
    await say(app, "Captain please call me, the car broke down", msg_id=6)
    [(_, questions)] = jev.calls
    assert list(questions) == ["for_owner"]
    [alert] = await app.store.cross_chat_items()
    assert alert["reason"] == "urgent" and alert["status"] == "sent"


async def test_a_friend_asking_in_their_dm_pings_from_there(make_app):
    app = make_app()
    await setup(app)
    await with_jev(app, Jev("asking", 0.85), online=(FRIEND,))
    await say(app, "is your owner around this weekend?", msg_id=5, chat=FRIEND)
    [alert] = await app.store.cross_chat_items()
    assert alert["text"] == "👋 Fran is asking for you, in a DM with me" and alert["status"] == "sent"
    [item] = items(app)
    assert item["source_scope"] == "friend_dm"
    assert item["source_title"] == "Fran's DM"  # LS-11: by whose DM it is, never "a DM with me"
    owner = await app.dispatch.mind.block_for(OWNER, "owner_dm", app.dispatch.now())
    assert "a DM with me" not in owner and 'in "Fran\'s DM"' in owner


async def test_pings_off_never_ask_jev(make_app):
    app = make_app()
    await setup(app, "off")
    jev = await with_jev(app, Jev("asking", 0.99))
    await say(app, "anyone know if he's coming tonight?", msg_id=5)
    assert all("for_owner" not in questions for _, questions in jev.calls) and items(app) == []


# ---- 1c: Dom's voice ----------------------------------------------------------------------------------------------

VOICE = "Fran, Gil and Hal are all after you: Fran's asking if you're coming tonight, the others want you too."


async def test_three_asks_in_a_minute_arrive_as_one_message_in_doms_words(make_app):
    app = make_app(contents=[VOICE])
    await setup(app)
    for offset, (chat, sender) in enumerate(((GROUP, FRIEND), (GROUP - 1, FRIEND + 1), (GROUP - 2, FRIEND + 2))):
        await approve_chat(app, chat, f"Room {offset}")
        message = tg(chat_id=chat, sender=sender, msg_id=5, text=f"{HANDLE} are you coming tonight?", chat_type="supergroup",
                     entities=[MessageEntity(type="mention", offset=0, length=len(HANDLE))])
        await handle_message(app, message.model_copy(update={"date": app.dispatch.now()}))
        await process_ready(app)
        app.dispatch.now.advance(seconds=20)
    assert app.bot.of("send", OWNER) == []  # still gathering
    app.dispatch.now.advance(seconds=pings.GATHER.total_seconds())
    await process_ready(app)
    [sent] = app.bot.of("send", OWNER)
    assert sent[2] == VOICE
    rows = await app.store.cross_chat_items()
    assert {(row["status"], row["text"]) for row in rows} == {("sent", VOICE)}
    assert len({row["sent_msg_id"] for row in rows}) == 1 and all(item["state"] == "waiting" for item in items(app))
    # One ping about several chats is not what Dom remembers saying: his later turns, a reply to one of those chats
    # included, would read every chat's ask in it. His DM keeps each ask's own fixed line instead, with no content.
    [event] = await app.store.get_recent_chat_window(OWNER, 5)
    assert event.role == "event" and VOICE not in event.text and event.text.count("is asking for you") == 3
    [request] = app.script.requests
    assert "tools" not in request or not request["tools"]  # the ping's writer can send nothing anywhere
    data = request["messages"][-1]["content"]
    assert data.startswith("<asks>") and data.count("<ask ") == 3 and "are you coming tonight?" in data


async def test_the_ping_writer_sees_only_the_asking_chat(make_app):
    app = make_app(contents=[VOICE, VOICE, VOICE])  # the owner's DM turn (and its put-back) and the ping, in either order
    await setup(app)
    from aiogram.types import User

    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=1, text="owner secret plan").model_copy(update={
        "date": app.dispatch.now(), "from_user": User(id=OWNER, is_bot=False, first_name="Captain", username="captain"),
    }))
    await handle_message(app, tg(chat_id=GROUP - 1, sender=FRIEND, msg_id=1, text="other group secret").model_copy(
        update={"date": app.dispatch.now()},
    ))
    await mention(app, 5)
    [request] = [r for r in app.script.requests if r["messages"][-1]["content"].startswith("<asks>")]
    assert "secret" not in json.dumps(request) and "are you coming tonight?" in json.dumps(request)
    assert app.bot.of("send", OWNER)[-1][2] == VOICE


async def test_the_ping_writer_sees_the_ask_not_the_owners_own_words_or_old_talk(make_app):
    """Dev check 0.10: the ping's writer read the owner's own group messages from the day before as part of the ask, and
    did not know the handle it named was his, so the ping told him he wanted to chat and that someone else was sought."""
    from dom.models import StoredMessage

    app = make_app(contents=[VOICE])
    await setup(app)
    day_ago = (app.dispatch.now() - timedelta(days=1)).isoformat()
    for msg_id, sender, name, text in ((2, OWNER, "Captain", "why so quiet, let's chat"), (3, FRIEND, "Fran", "old news")):
        await app.store.record_new_message(StoredMessage(
            chat_id=str(GROUP), msg_id=msg_id, sender_user_id=sender, sender_name=name, role="user", is_bot=False,
            visibility_scope=app.store.visibility_for(GROUP), text=text, created_at=day_ago,
        ))
    await mention(app, 5)
    [request] = [r for r in app.script.requests if r["messages"][-1]["content"].startswith("<asks>")]
    data = request["messages"][-1]["content"]
    assert "are you coming tonight?" in data
    assert "let's chat" not in data and "old news" not in data
    assert "Captain (@captain)" in request["messages"][0]["content"]


async def test_a_ping_that_cannot_be_written_goes_as_the_fixed_line(make_app, monkeypatch):
    app = make_app(contents=["<b>see https://example.com</b>"])  # not one plain text: refused
    await setup(app)
    await mention(app, 5)
    [sent] = app.bot.of("send", OWNER)
    assert sent[2].startswith('👋 Fran is asking for you in "The Group"')
    [event] = await app.store.get_recent_chat_window(OWNER, 5)
    assert event.role == "event" and event.text == sent[2]

    async def capped(*_):
        return False

    monkeypatch.setattr(app.dispatch, "model_allowed", capped)  # the spend cap: no call at all
    app.dispatch.now.advance(hours=2)
    await mention(app, 6, sender=FRIEND + 1)
    assert len(app.script.requests) == 1 and app.bot.of("send", OWNER)[-1][2].startswith("👋 Fran is asking")


async def test_an_urgent_ask_goes_at_once_and_takes_the_waiting_ones_along(make_app):
    app = make_app(contents=[VOICE])
    await setup(app)
    await approve_chat(app, GROUP - 1, "Book Club")
    await with_jev(app, Jev("asking", 0.9), online=(GROUP, GROUP - 1))
    await handle_message(app, tg(chat_id=GROUP - 1, msg_id=4, text="is he around later?", chat_type="supergroup").model_copy(
        update={"date": app.dispatch.now()},
    ))
    await drain_dispatch(app.dispatch)
    await process_ready(app)
    assert app.bot.of("send", OWNER) == []
    app.dispatch.jev.for_owner = "urgent"
    await handle_message(app, tg(msg_id=5, sender=FRIEND + 1, text="call him, the car broke down", chat_type="supergroup")
                         .model_copy(update={"date": app.dispatch.now()}))
    await drain_dispatch(app.dispatch)
    await process_ready(app)  # no time passes: urgent goes now
    [sent] = app.bot.of("send", OWNER)
    assert sent[2] == VOICE and 'urgent="true"' in app.script.requests[0]["messages"][-1]["content"]
    assert {row["status"] for row in await app.store.cross_chat_items()} == {"sent"}


async def test_while_the_owner_is_away_pings_wait_for_one_digest(make_app):
    from dom.active_context import db as pac_db

    app = make_app(contents=[VOICE])
    await setup(app)
    back = app.dispatch.now() + timedelta(hours=3)
    with app.store._tx() as conn:
        pac_db.write_slot(conn, app.dispatch.now(), "availability", "everywhere", {"state": "away", "t": None}, back,
                          seq=1, action="availability")
    await mention(app, 5)
    app.dispatch.now.advance(hours=1)
    await mention(app, 6, sender=FRIEND + 1)
    assert app.bot.of("send", OWNER) == []
    app.dispatch.now.at = back
    await process_ready(app)
    [sent] = app.bot.of("send", OWNER)
    assert sent[2] == VOICE and len(await app.store.cross_chat_items()) == 2


async def test_a_waiting_ping_whose_ask_closed_is_not_sent(make_app):
    """The owner answered in the group himself while his ping waited for him to be back: it is dropped, quietly."""
    from dom.active_context import db as pac_db

    app = make_app(contents=[VOICE])
    await setup(app)
    back = app.dispatch.now() + timedelta(hours=3)
    with app.store._tx() as conn:
        pac_db.write_slot(conn, app.dispatch.now(), "availability", "everywhere", {"state": "away", "t": None}, back,
                          seq=1, action="availability")
    await mention(app, 5)
    app.dispatch.now.advance(hours=1)
    await handle_message(app, owner_message(app, msg_id=6).model_copy(update={"date": app.dispatch.now()}))
    app.dispatch.now.at = back
    await process_ready(app)
    assert app.bot.of("send", OWNER) == [] and app.script.requests == []
    [row] = await app.store.cross_chat_items()
    assert (row["status"], row["drop_reason"]) == ("dropped", "answered")
    assert await app.store.get_recent_chat_window(OWNER, 5) == []  # no note about it either
    assert items(app)[0]["state"] == "done"


async def test_fixed_lines_sent_together_are_all_noted(make_app):
    app = make_app(contents=["<b>not plain</b>"])  # the writer's answer is refused: the fixed lines go
    await setup(app)
    for chat, sender in ((GROUP, FRIEND), (GROUP - 1, FRIEND + 1)):
        await approve_chat(app, chat)
        message = tg(chat_id=chat, sender=sender, msg_id=5, text=f"{HANDLE} are you coming tonight?", chat_type="supergroup",
                     entities=[MessageEntity(type="mention", offset=0, length=len(HANDLE))])
        await handle_message(app, message.model_copy(update={"date": app.dispatch.now()}))
        await process_ready(app)
    app.dispatch.now.advance(seconds=pings.GATHER.total_seconds())
    await process_ready(app)
    [sent] = app.bot.of("send", OWNER)
    assert sent[2].count("is asking for you") == 2
    [event] = await app.store.get_recent_chat_window(OWNER, 5)
    assert event.role == "event" and event.text == sent[2]


async def test_shadow_writes_the_ping_it_would_have_sent_and_sends_todays_line(make_app):
    app = make_app(contents=[VOICE])
    await setup(app, "shadow")
    await mention(app, 5)
    [sent] = app.bot.of("send", OWNER)
    assert sent[2].startswith('👋 Fran is asking for you in "The Group"')
    [item] = items(app)
    assert item["why"] == f'mentioned the owner; would have said: "{VOICE}"'


# ---- 1d: the answer goes back ------------------------------------------------------------------------------------

from test_cross_chat_undo import DELAY, client, draft, previews, tap, use_jev  # noqa: E402,F401
from test_owner_controls import buttons  # noqa: E402
from test_web_auth import POST_HEADERS  # noqa: E402


class AnswerJev:
    """Clears every leak check; answers the owner-answer question with `choice`."""

    def __init__(self, choice=None, confidence=0.9):
        self.choice, self.confidence, self.calls = choice, confidence, []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        answers = {"leak": {"type": "score", "score": 0.05}}
        if self.choice is not None:
            answers["answers"] = {"type": "choice", "choice": self.choice, "confidence": self.confidence}
        return {name: answers.get(name) for name in questions}


async def pinged(app, chat=GROUP, sender=FRIEND, msg_id=5):
    """Someone in a group asks for the owner and the ping reaches him (as its fixed line: no voice is scripted)."""
    await approve_chat(app, chat, "The Group" if chat == GROUP else "Book Club")
    await mention(app, msg_id, chat=chat, sender=sender)
    await flush(app)
    rows = [row for row in await app.store.cross_chat_items() if row["kind"] == "alert" and row["source_chat_id"] == chat]
    assert rows[0]["status"] == "sent"
    return rows[0]


async def owner_says(app, text, msg_id, reply_to=None):
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))
    reply = tg(chat_id=OWNER, sender=OWNER, msg_id=reply_to, text="the ping", chat_type="private") if reply_to else None
    message = tg(chat_id=OWNER, sender=OWNER, msg_id=msg_id, text=text, chat_type="private", reply_to=reply)
    await handle_message(app, message.model_copy(update={
        "date": app.dispatch.now(), "from_user": User(id=OWNER, is_bot=False, first_name="Captain", username="captain"),
    }))
    await drain_dispatch(app.dispatch)
    return json.dumps(turn_requests(app)[-1]["messages"])


def ask_id(app, chat):
    return [item["id"] for item in items(app) if item["source_chat_id"] == chat][-1]


async def test_a_reply_to_the_ping_answers_that_ask_and_its_answer_closes_it(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    first = await pinged(app)
    app.dispatch.now.advance(minutes=5)
    second = await pinged(app, chat=GROUP - 1, sender=FRIEND + 1)
    assert first["sent_msg_id"] != second["sent_msg_id"]
    book_club = ask_id(app, GROUP - 1)

    note = await owner_says(app, "yes, 8ish", msg_id=40, reply_to=second["sent_msg_id"])
    assert "<answering_ask>" in note and f"#{book_club}:" in note and f"#{ask_id(app, GROUP)}:" not in note.split("<answering_ask>")[1]

    wrong = await draft(app, chat=str(GROUP), text="he says yes, around 8", ask=book_club)
    assert wrong.startswith("error:") and "That ask came from" in wrong
    sent = await draft(app, chat=str(GROUP - 1), text="he says yes, around 8", ask=book_club)
    assert "sent yet" in sent
    again = await draft(app, chat=str(GROUP - 1), text="yes 8", ask=book_club)
    assert again.startswith("error:") and "already passed" in again
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", GROUP - 1)] == ["he says yes, around 8"]

    item = [item for item in items(app) if item["id"] == book_club][0]
    assert item["state"] == "done" and "passed on the owner's answer" in item["why"]
    block = await app.dispatch.mind.block_for(GROUP - 1, "group", app.dispatch.now())
    assert "asked for the owner. You passed his answer on." in block
    closed = await draft(app, chat=str(GROUP - 1), text="see you", ask=book_club)
    assert closed.startswith("error:") and "closed already" in closed


async def test_an_unrelated_owner_message_names_no_ask(make_app):
    app = make_app()
    await setup(app)
    jev = app.dispatch.jev = AnswerJev("none", 0.95)
    await pinged(app)
    note = await owner_says(app, "what's the weather tomorrow?", msg_id=40)
    assert "<answering_ask>" not in note
    [(state, questions)] = [call for call in jev.calls if "answers" in call[1]]
    assert "weather tomorrow" in state and "<asks>" in state
    assert app.bot.of("send", GROUP) == []  # nothing goes back by itself
    jev.choice, jev.confidence = str(ask_id(app, GROUP)), 0.6  # an unsure yes is no
    assert "<answering_ask>" not in await owner_says(app, "maybe", msg_id=41)
    jev.choice, jev.confidence = [ask_id(app, GROUP)], 0.99  # a malformed answer is no answer
    assert "<answering_ask>" not in await owner_says(app, "sure", msg_id=42)


async def test_the_answer_to_a_friends_dm_ask_names_that_chat_by_id_and_the_friend(make_app):
    # LS-10: the note called the chat "a DM with me" and gave no ID, so the model put the ask's number in `chat`
    app = make_app()
    await setup(app)
    await with_jev(app, Jev("asking", 0.85), online=(FRIEND,))
    await say(app, "is your owner around this weekend?", msg_id=5, chat=FRIEND)
    await flush(app)
    [alert] = await app.store.cross_chat_items()
    app.dispatch.jev = AnswerJev()
    note = await owner_says(app, "yes, saturday works", msg_id=40, reply_to=alert["sent_msg_id"])
    answering = note.split("<answering_ask>")[1].split("</answering_ask>")[0]
    assert "Fran's DM with you" in answering  # not "a DM with me": the chat it goes back to, by whose it is
    # The model takes the target and the ask from the note alone, as live Dom has to: it reaches Fran's DM.
    number, chat = re.search(r"#(\d+): .*, chat ID (-?\d+) ", answering.replace("\\", "")).groups()
    sent = await draft(app, chat=chat, text="he says saturday works", ask=number)
    assert not sent.startswith("error:") and "sent yet" in sent
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", FRIEND)][-1] == "he says saturday works"
    assert [item for item in items(app) if item["id"] == int(number)][0]["state"] == "done"


async def test_jev_finds_the_answer_without_a_reply(make_app):
    app = make_app()
    await setup(app)
    await pinged(app)
    jev = app.dispatch.jev = AnswerJev()
    jev.choice = str(ask_id(app, GROUP))
    note = await owner_says(app, "tell them I'll be there at 8", msg_id=40)
    assert f"#{ask_id(app, GROUP)}:" in note and "<answering_ask>" in note
    state = [call for call in jev.calls if "answers" in call[1]][0][0]
    assert "tell them I'll be there at 8" in state and "is asking for you" in state  # the owner's words and the ping


async def test_in_shadow_an_answer_is_only_logged(make_app):
    app = make_app()
    await setup(app, "shadow")
    await pinged(app)
    [ping] = app.bot.of("send", OWNER)
    [row] = await app.store.cross_chat_items()
    note = await owner_says(app, "yes", msg_id=40, reply_to=row["sent_msg_id"])
    assert "<answering_ask>" not in note
    assert items(app)[0]["why"].endswith("the owner replied to the ping: would have passed it on")
    refused = await draft(app, chat="The Group", text="yes", ask=items(app)[0]["id"])
    assert refused.startswith("error:") and "no such ask" in refused


async def test_unsend_deletes_the_message_once_and_hides_it(make_app, client):
    app = make_app()
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.1)
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [(_, _, text, _)] = app.bot.of("send", GROUP)
    [item] = await app.store.cross_chat_items()
    [(_, _, _, markup)] = app.bot.of("markup", OWNER)
    assert buttons(markup) == [[("✅ Sent", "noop"), ("Unsend", f"undo:unsend:{item['id']}")]]

    assert (await tap(app, f"undo:unsend:{item['id']}")).startswith('Unsent. It is gone from "Book club"')
    assert app.bot.of("delete", GROUP) == [("delete", GROUP, item["sent_msg_id"])]
    assert all(m.text != text for m in await app.store.get_recent_chat_window(GROUP, 10))  # gone from his window too
    assert buttons(app.bot.of("markup", OWNER)[-1][3]) == [[("Unsent", "noop")]]
    assert any("Unsent the message to" in m.text for m in await app.store.get_recent_chat_window(OWNER, 10))
    assert await tap(app, f"undo:unsend:{item['id']}") == "Already unsent."
    assert len(app.bot.of("delete")) == 1


async def test_unsend_is_refused_after_48_hours_and_when_telegram_says_no(make_app, client):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import DeleteMessage

    app = make_app()
    await approve_chat(app, GROUP, "Book club")
    use_jev(app, client, 0.1)
    await draft(app)
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [item] = await app.store.cross_chat_items()
    app.bot.delete_error = TelegramBadRequest(
        method=DeleteMessage(chat_id=GROUP, message_id=1), message="Bad Request: message can't be deleted",
    )
    assert await app.dispatch.cross_chat.unsend(item["id"]) == "Telegram wouldn't let me delete it."
    app.bot.delete_error = None
    app.dispatch.now.advance(hours=48)
    assert (await app.dispatch.cross_chat.unsend(item["id"])).startswith("Too late")
    assert len(app.bot.of("delete")) == 1


async def test_the_log_offers_unsend_for_a_passed_on_answer(make_app, browser):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await draft(app, chat="The Group", text="he says yes", ask=ask_id(app, GROUP))
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    async with browser(app) as web:
        [row] = (await web.get("/api/between-chats")).json()["items"]
        assert row["state_label"] == "Passed your answer on"
        [answer] = [d for d in row["deliveries"] if d["kind"] == "message"]
        assert answer["may_unsend"] and answer["to"] == "The Group"
        done = (await web.post("/api/between-chats/unsend", json={"id": answer["id"]}, headers=POST_HEADERS)).json()
    assert done["ok"] and done["items"][0]["state_label"] == "Your answer was unsent"
    assert "passed his answer on" not in await app.dispatch.mind.block_for(GROUP, "group", app.dispatch.now())


async def test_a_cancelled_answer_may_be_tried_again(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    ask = ask_id(app, GROUP)
    await draft(app, chat=str(GROUP), text="he says yes", ask=ask)
    await process_ready(app)
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    assert await tap(app, f"undo:cancel:{answer['id']}") == "Cancelled. Nothing was sent."
    assert items(app)[0]["state"] == "waiting"  # a send that did not go leaves the ask waiting
    assert "sent yet" in await draft(app, chat=str(GROUP), text="he says yes, at 8", ask=ask)


# ---- 1e: the owner's rules -----------------------------------------------------------------------------------------


async def rule(app, **args):
    return await call_tool(app, "owner_dm", OWNER, "between_chats", **args)


def rules(app):
    return [dict(row) for row in app.store._conn.execute("SELECT * FROM mind_rules ORDER BY id")]


async def test_a_never_rule_stops_pings_from_that_chat_and_tell_owner(make_app):
    app = make_app()
    await setup(app)
    saved = await rule(app, action="add", effect="never", chat="The Group")
    assert saved == 'Saved rule #1: pings and answers, "The Group": never'
    await mention(app, 5)
    assert app.bot.of("send", OWNER) == []
    [item] = items(app)
    assert item["state"] == "dropped" and "not pinged: the owner's rule #1" in item["why"]
    told = await call_tool(app, "group", GROUP, "tell_owner", text="Fran wants him", reason="She asked")
    assert told.startswith("error:") and "asked not to be told" in told
    assert app.bot.of("send", OWNER) == []

    assert (await rule(app, action="list")).startswith('#1: pings and answers, "The Group": never')
    assert await rule(app, action="remove", id="#1") == "Removed rule #1."
    assert (await rule(app, action="remove", id="1")).startswith("error:")
    app.dispatch.now.advance(hours=1)
    await mention(app, 7)
    assert len(app.bot.of("send", OWNER)) == 1  # pinged again once the rule is gone


async def test_in_shadow_a_never_rule_is_only_logged(make_app):
    app = make_app()
    await setup(app, "shadow")
    await rule(app, action="add", effect="never", chat="The Group")
    await mention(app, 5)
    assert len(app.bot.of("send", OWNER)) == 1  # today's alert, as before
    [item] = items(app)
    assert item["shadow"] == 1 and "would not have pinged: the owner's rule #1" in item["why"]


async def test_a_rule_names_one_chat_or_one_person(make_app):
    app = make_app()
    await setup(app)
    await app.store.resolve_person(FRIEND, "@fran", "Fran")
    both = await rule(app, action="add", effect="never", chat="The Group", person="Fran")
    assert both.startswith("error:") and "not both" in both
    assert (await rule(app, action="add", effect="sometimes")).startswith("error:")
    assert (await rule(app, action="add", effect="never", person="Nobody Known")).startswith("error:")
    assert (await rule(app, action="add", effect="never", person="Fran")).startswith("Saved rule #1: pings and answers, Fran")
    await mention(app, 5)  # Fran asks: the rule about her holds in any chat
    assert app.bot.of("send", OWNER) == []
    await mention(app, 6, sender=FRIEND + 1)  # someone else in the same chat still pings
    assert len(app.bot.of("send", OWNER)) == 1
    assert [r["scope"] for r in rules(app)] == ["person"] and rules(app)[0]["source"] == "words"


async def test_the_rules_tool_is_offered_only_with_pings_on_or_in_shadow(make_app):
    from dom.tools import enabled_tools

    app = make_app()
    for mode, offered in (("off", False), ("shadow", True), ("on", True)):
        app.config = app.config.model_copy(update={"between_chats": BetweenChatsConfig(pings=mode, follow_ups="off", pass_on="off")})
        names = {tool.name for tool in await enabled_tools(app, "owner_dm")}
        assert ("between_chats" in names) is offered, mode
    assert "between_chats" not in {tool.name for tool in await enabled_tools(app, "group")}


async def test_what_the_owner_taught_in_words_reaches_jevs_question(make_app):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", chat="The Group", description="memes and polls are never for me")
    jev = await with_jev(app, Jev("no", 0.95))
    await say(app, "anyone up for a poll on dinner?", msg_id=5)
    instructions = jev.calls[0][1]["for_owner"]["instructions"]
    assert 'The owner told Dom: "memes and polls are never for me"' in instructions
    await approve_chat(app, GROUP - 1, "Book Club")
    await app.dispatch.presence.go_online(GROUP - 1, parse_habits(""))
    await say(app, "anyone know if he's free?", msg_id=6, chat=GROUP - 1)  # another chat is not taught it
    assert len(jev.calls) == 2
    assert "memes and polls" not in jev.calls[-1][1]["for_owner"]["instructions"]
    # A lesson is Jev's to weigh, not a switch: a confident ask still pings.
    jev.for_owner = "asking"
    await approve_chat(app, GROUP, "The Group")
    await say(app, "is he coming tonight?", msg_id=7)
    assert len(app.bot.of("send", OWNER)) == 1


async def test_a_chat_that_may_not_be_passed_on_gets_the_fixed_line(make_app):
    app = make_app(contents=[VOICE])
    await setup(app)
    await app.store.set_may_pass_on(GROUP, False)
    await mention(app, 5)
    [sent] = app.bot.of("send", OWNER)
    assert sent[2].startswith('👋 Fran is asking for you in "The Group"')
    assert app.script.requests == []  # never put in Dom's words


def requested(text):
    from dom.actions import requested_actions

    return [action.kind for action in requested_actions(text)]


@pytest.mark.parametrize("text", [
    "stop pinging me from the book club", "don't ping me about memes", "never pass work stuff to the family group",
    "it's fine to tell Mei things from trivia", "no more alerting me for that chat",
])
def test_a_rule_request_needs_a_saved_rule_before_got_it(text):
    from dom.actions import Actions, requested_actions

    assert "rule" in requested(text)
    unbacked = tuple(action for action in requested_actions(text) if action.kind == "rule")
    assert Actions(bubbles=[{"text": "Got it."}]).completion_claim(unbacked) == "Got it."
    assert Actions(bubbles=[{"text": "Got it, which chat?"}]).completion_claim(unbacked) is None


@pytest.mark.parametrize("text", ["they keep pinging me", "did you pass it on?", "stop it", "ping me at 5"])
def test_talk_about_pings_is_no_rule_request(text):
    assert "rule" not in requested(text)


async def test_saving_a_rule_backs_the_claim_and_a_refused_one_does_not(make_app):
    from dom.actions import requested_actions
    from dom.turn_ledger import TurnLedger

    app = make_app()
    await setup(app)
    [action] = [a for a in requested_actions("stop pinging me from the group") if a.kind == "rule"]
    ledger = TurnLedger()
    call = {"name": "between_chats", "arguments": json.dumps({"action": "add", "effect": "never", "chat": "The Group"})}
    ledger.record(call, "error: Say never, ask or free.", ("between_chats", "add", 0))
    assert not ledger.backs(action)
    ledger.record(call, await rule(app, action="add", effect="never", chat="The Group"), ("between_chats", "add", 1))
    assert ledger.backs(action)


async def test_dont_do_that_on_a_preview_stops_it_and_this_chat_asks_first_next_time(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    ask = ask_id(app, GROUP)
    await draft(app, chat=str(GROUP), text="he says yes", ask=ask)
    await process_ready(app)
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    [preview] = previews(app)
    assert buttons(preview[3]["reply_markup"]) == [
        [("Cancel", f"undo:cancel:{answer['id']}"), ("Don't do that", f"undo:dont:{answer['id']}")],
    ]

    assert await tap(app, f"undo:dont:{answer['id']}") == "Stopped. What should I stop doing?"
    assert [row["status"] for row in await app.store.cross_chat_items() if row["kind"] == "message"] == ["dropped"]
    assert buttons(app.bot.of("markup", OWNER)[-1][3]) == [
        [("This chat", f"undo:dont:{answer['id']}:chat"), ("This person", f"undo:dont:{answer['id']}:person")],
        [("Things like this", f"undo:dont:{answer['id']}:like"), ("Never mind", f"undo:dont:{answer['id']}:none")],
    ]
    assert (await tap(app, f"undo:dont:{answer['id']}:chat")).startswith("Got it: I'll ask you first next time (rule #1)")
    [saved] = rules(app)
    assert (saved["scope"], saved["chat_id"], saved["effect"], saved["source"]) == ("chat", GROUP, "ask", "button")
    app.dispatch.now.advance(seconds=DELAY * 2)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []  # the stopped answer never went

    card = await draft(app, chat=str(GROUP), text="he says yes, at 8", ask=ask)
    assert card == "Waiting for the owner's OK on a card; it goes out once approved."
    await process_ready(app)
    [pending] = await app.proposals.pending()
    assert json.loads(pending["body_json"])["mind_id"] == ask


async def test_dont_do_that_things_like_this_teaches_a_lesson_and_never_mind_saves_nothing(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP))
    await process_ready(app)
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    await tap(app, f"undo:dont:{answer['id']}")
    assert await tap(app, f"undo:dont:{answer['id']}:none") == "Nothing saved."
    assert rules(app) == []
    await tap(app, f"undo:dont:{answer['id']}:like")
    [lesson] = rules(app)
    assert lesson["scope"] == "all" and lesson["description"].startswith("things like: ")


async def test_a_never_rule_refuses_to_pass_an_answer_on(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await rule(app, action="add", effect="never", chat="The Group")
    refused = await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP))
    assert refused.startswith("error:") and "never to pass his answers on" in refused


async def test_the_log_lists_rules_and_the_owner_removes_one_or_seals_a_chat(make_app, browser):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", chat="The Group")
    async with browser(app) as web:
        view = (await web.get("/api/between-chats")).json()
        [listed] = view["rules"]
        assert listed["id"] == 1 and "never" in listed["text"]
        assert (await web.post("/api/between-chats/rule/remove", json={"id": 1})).status_code == 403  # same origin only
        done = (await web.post("/api/between-chats/rule/remove", json={"id": 1}, headers=POST_HEADERS)).json()
        assert done["ok"] and done["rules"] == []
        sealed = await web.post("/api/between-chats/pass-on", json={"chat_id": GROUP, "on": False}, headers=POST_HEADERS)
        assert sealed.status_code == 200, sealed.text
        assert not await app.store.may_pass_on(GROUP)
        bad = await web.post("/api/between-chats/pass-on", json={"chat_id": "x", "on": False}, headers=POST_HEADERS)
        assert bad.status_code == 422


async def test_every_approved_chat_but_the_owners_has_its_own_switch(make_app, browser):
    """The switch belongs to the chat, not to a row: a chat with nothing logged has one, the owner's DM has none."""
    app = make_app()
    await setup(app)
    await approve_chat(app, OWNER, "Owner DM")
    await approve_chat(app, GROUP - 1, "Book Club")
    async with browser(app) as web:
        view = (await web.get("/api/between-chats")).json()
        assert view["items"] == []
        by_id = {chat["chat_id"]: chat for chat in view["chats"]}
        assert OWNER not in by_id
        assert {GROUP, GROUP - 1, FRIEND} <= set(by_id)
        assert (by_id[GROUP]["title"], by_id[GROUP]["scope"], by_id[GROUP]["pass_on"]) == ("The Group", "group", True)
        assert by_id[FRIEND]["scope"] == "friend_dm"
        done = (await web.post(
            "/api/between-chats/pass-on", json={"chat_id": GROUP - 1, "on": False}, headers=POST_HEADERS,
        )).json()
        assert {chat["chat_id"]: chat["pass_on"] for chat in done["chats"]}[GROUP - 1] is False


async def test_the_log_pages_back_through_older_rows(make_app, browser):
    app = make_app()
    await setup(app)
    now = app.dispatch.now()
    for number in range(api_between.PAGE + 30):
        await app.store.add_mind_item(
            "ask", GROUP, "group", f"Ask {number}", now, now + timedelta(days=1), source_title="The Group",
        )
    async with browser(app) as web:
        first = (await web.get("/api/between-chats")).json()
        assert len(first["items"]) == api_between.PAGE and first["items"][0]["what"] == f"Ask {api_between.PAGE + 29}"
        assert first["next_before"] == first["items"][-1]["id"]
        older = (await web.get(f"/api/between-chats/older?before={first['next_before']}")).json()
        assert [row["what"] for row in older["items"]] == [f"Ask {n}" for n in range(29, -1, -1)]
        assert older["next_before"] is None
        assert (await web.get("/api/between-chats/older?before=0")).status_code == 422


async def test_this_person_from_dont_do_that_makes_her_next_answer_a_card(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP))
    await process_ready(app)
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    await tap(app, f"undo:dont:{answer['id']}")
    assert (await tap(app, f"undo:dont:{answer['id']}:person")).startswith("Got it")
    [saved] = rules(app)
    assert (saved["scope"], saved["person_id"], saved["effect"]) == ("person", FRIEND, "ask")
    card = await draft(app, chat=str(GROUP), text="he says yes, at 8", ask=ask_id(app, GROUP))
    assert card == "Waiting for the owner's OK on a card; it goes out once approved."


MIXED = "Fran wants to borrow 500 for rent, and the group is asking if you're coming tonight."


class NoticeJev(Jev):
    """Jev that notices asks (`for_owner`) and answers the owner-answer question with `choice`."""

    def __init__(self, choice=None):
        super().__init__("asking", 0.9)
        self.choice, self.quiet = choice, True

    async def decide(self, state, questions):
        answers = await super().decide(state, questions)
        if not self.quiet:  # past the asks: the owner's own turn runs
            answers["action"] = None
        if "answers" in questions:
            answers["answers"] = None if self.choice is None else {"type": "choice", "choice": self.choice, "confidence": 0.9}
        if "leak" in questions:
            answers["leak"] = {"type": "score", "score": 0.05}
        return answers


async def mixed_ping(app, jev):
    """A friend's DM ask and a group mention, gathered into one ping in Dom's words."""
    await setup(app)
    await with_jev(app, jev, online=(GROUP, FRIEND))
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, msg_id=3, text="can he lend me 500 for rent?").model_copy(
        update={"date": app.dispatch.now()},
    ))
    await drain_dispatch(app.dispatch)
    message = tg(chat_id=GROUP, sender=FRIEND + 1, msg_id=5, text=f"{HANDLE} are you coming tonight?", chat_type="supergroup",
                 entities=[MessageEntity(type="mention", offset=0, length=len(HANDLE))])
    await handle_message(app, message.model_copy(update={"date": app.dispatch.now()}))
    await drain_dispatch(app.dispatch)
    await process_ready(app)
    app.dispatch.now.advance(seconds=pings.GATHER.total_seconds())
    await process_ready(app)
    [ping] = app.bot.of("send", OWNER)
    assert ping[2] == MIXED
    rows = await app.store.cross_chat_items()
    assert len({row["sent_msg_id"] for row in rows}) == 1
    jev.quiet = False
    return rows[0]["sent_msg_id"]


async def test_a_reply_to_a_ping_about_two_chats_answers_one_and_each_ask_keeps_its_own_words(make_app):
    app = make_app(contents=[MIXED])
    jev = NoticeJev()
    sent_msg_id = await mixed_ping(app, jev)
    group_ask, friend_ask = ask_id(app, GROUP), ask_id(app, FRIEND)
    jev.choice = str(group_ask)
    note = await owner_says(app, "yes, around 8", msg_id=40, reply_to=sent_msg_id)
    answering = note.split("<answering_ask>")[1].split("</answering_ask>")[0]
    assert f"#{group_ask}:" in answering and f"#{friend_ask}:" not in answering
    assert "borrow" not in answering and "rent" not in answering  # the other chat's ask stays out of this one
    [(state, questions)] = [call for call in jev.calls if "answers" in call[1]]
    assert MIXED not in state and set(questions["answers"]["criteria"]) == {"none", str(group_ask), str(friend_ask)}
    assert "for rent" not in note and "borrow" not in note  # the turn that may answer the group never reads the friend's ask

    jev.choice = "none"  # Jev can't tell which ask the reply answers: none
    assert "<answering_ask>" not in await owner_says(app, "sure", msg_id=41, reply_to=sent_msg_id)


async def test_an_answer_to_a_ping_shared_with_another_chat_waits_for_a_card(make_app):
    app = make_app(contents=[MIXED])
    jev = NoticeJev()
    await mixed_ping(app, jev)
    card = await draft(app, chat=str(GROUP), text="he says yes, around 8", ask=ask_id(app, GROUP))
    assert card == "Waiting for the owner's OK on a card; it goes out once approved."
    await process_ready(app)
    [shown] = [call for call in app.bot.of("send", OWNER) if "he says yes" in call[2]]
    assert "for rent" not in shown[2] and "borrow" not in shown[2]


@pytest.mark.parametrize("change", ["owner_spoke", "deleted", "edited"])
async def test_a_queued_answer_is_dropped_when_its_ask_changes_before_it_goes(make_app, change):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP))
    await process_ready(app)
    if change == "owner_spoke":
        await app.dispatch.mind.owner_spoke(GROUP, app.dispatch.now())
    elif change == "deleted":
        await app.store.record_message_delete(str(GROUP), [5])
    else:
        await app.store.record_message_edit(str(GROUP), 5, f"{HANDLE} never mind, sorted")
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    assert answer["status"] == "dropped"


async def test_an_answer_to_a_message_dom_has_no_copy_of_waits_for_a_card(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await app.store.record_message_delete(str(GROUP), [5])  # gone before the answer is drafted: nothing to check it by
    card = await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP))
    assert card == "Waiting for the owner's OK on a card; it goes out once approved."


async def test_a_voice_answer_is_checked_again_right_before_it_is_sent(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    app.config = app.config.model_copy(update={
        "studio": app.config.studio.model_copy(update={"enabled": True, "voice": True, "base_url": "http://127.0.0.1:8080"}),
    })
    sent_voices = []

    class FakeStudio:
        ready = True

        def can(self, kind):
            return kind == "voice"

        async def probe_early(self):
            pass

        def model_for(self, worker):
            return "fake-tts"

        async def voice(self, text):  # while it is being made, the owner answers in the group himself
            await app.dispatch.mind.owner_spoke(GROUP, app.dispatch.now())
            return b"OggS-fake-voice-bytes"

    async def fake_send_voice(chat_id, voice, **kwargs):
        sent_voices.append(chat_id)
        return types.SimpleNamespace(message_id=777)

    async def fake_chat_action(chat_id, action, **kwargs):
        return True

    app.studio, app.bot.send_voice, app.bot.send_chat_action = FakeStudio(), fake_send_voice, fake_chat_action
    await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP), voice=True)
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [pending] = await app.proposals.pending() or [None]
    if pending is not None:  # a voice answer may need its card: approve it
        await app.proposals.decide(pending["id"], True, revision=SERVER)
        await process_ready(app)
    assert sent_voices == []
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    assert (answer["status"], answer["drop_reason"]) == ("dropped", "the ask was closed")


async def test_only_never_words_reach_jev(make_app):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="free", chat="The Group", description="trivia is always fine to ping")
    await rule(app, action="add", effect="ask", chat="The Group", description="ask me about lunch plans")
    jev = await with_jev(app, Jev("no", 0.95))
    await say(app, "anyone up for trivia?", msg_id=5)
    assert "The owner told Dom" not in jev.calls[0][1]["for_owner"]["instructions"]
    # never-words about everything in this chat cover its pings too
    await rule(app, action="add", effect="never", about="everything", chat="The Group", description="no work stuff")
    await say(app, "anyone free for the work call?", msg_id=6)
    assert 'The owner told Dom: "no work stuff"' in jev.calls[-1][1]["for_owner"]["instructions"]


async def test_never_words_about_pings_anywhere_leave_answers_alone(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await rule(app, action="add", effect="never", description="don't ping me about memes")  # everywhere, about pings
    assert "sent yet" in await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP))
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    await process_ready(app)
    await tap(app, f"undo:cancel:{answer['id']}")
    await rule(app, action="add", effect="never", chat="The Group", description="not their business")  # about this chat
    card = await draft(app, chat=str(GROUP), text="he says yes", ask=ask_id(app, GROUP))
    assert card == "Waiting for the owner's OK on a card; it goes out once approved."


async def test_dont_do_that_is_truthful_once_sent_and_a_second_tap_saves_one_rule(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    await draft(app, chat=str(GROUP), text="he says yes, my private words", ask=ask_id(app, GROUP))
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    assert answer["status"] == "sent"
    assert (await tap(app, f"undo:dont:{answer['id']}")).startswith("Too late to stop this one")
    await tap(app, f"undo:dont:{answer['id']}:like")
    await tap(app, f"undo:dont:{answer['id']}:like")
    [lesson] = rules(app)
    assert lesson["description"] == 'things like: what was asked in "The Group"'  # never the owner's answer


async def test_a_turn_that_read_outside_content_cannot_change_rules(make_app):
    from dom.agent import execute_tool_call
    from dom.tools import TurnCtx, enabled_tools

    app = make_app()
    await setup(app)
    offered = {tool.name: tool for tool in await enabled_tools(app, "owner_dm")}
    ctx = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app)
    ctx.mark_untrusted()
    call = {"function": {"name": "between_chats", "arguments": json.dumps({"action": "add", "effect": "free"})}}
    refused = await execute_tool_call(call, offered, ctx)
    assert refused.startswith("error: Not changed") and rules(app) == []


# ---- 1e, cross-family review: rules hold for every send and for mentions -------------------------------------------


async def test_rules_about_a_chat_hold_for_a_message_without_an_ask(make_app):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await rule(app, action="add", effect="never", about="everything", chat="The Group")
    refused = await draft(app, chat=str(GROUP), text="he says yes")  # no ask given: the rule still holds
    assert refused.startswith("error:") and "rule #1" in refused
    await rule(app, action="remove", id="1")
    await rule(app, action="add", effect="never", chat="The Group")  # about pings and answers: the owner sees a card
    card = await draft(app, chat=str(GROUP), text="he says yes")
    assert card == "Waiting for the owner's OK on a card; it goes out once approved."
    await app.store.resolve_person(FRIEND, "@fran", "Fran")
    await rule(app, action="add", effect="ask", person="Fran")  # a person's rule holds for their DM
    assert (await draft(app, chat=str(FRIEND), text="he says hi")).startswith("Waiting for the owner's OK")
    await rule(app, action="add", effect="never")  # "never ping me", everywhere: not about sending
    await approve_chat(app, GROUP - 1, "Book Club")
    assert "sent yet" in await draft(app, chat=str(GROUP - 1), text="lunch at 2")


@pytest.mark.parametrize(("effect", "ask"), [("never", True), ("ask", True), ("never", False)])
async def test_a_rule_saved_while_a_send_waits_stops_it(make_app, effect, ask):
    app = make_app()
    await setup(app)
    app.dispatch.jev = AnswerJev()
    await pinged(app)
    args = {"ask": ask_id(app, GROUP)} if ask else {}
    assert "sent yet" in await draft(app, chat=str(GROUP), text="he says yes", **args)
    await process_ready(app)
    await rule(app, action="add", effect=effect, about="pings" if ask else "everything", chat="The Group")
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    [answer] = [row for row in await app.store.cross_chat_items() if row["kind"] == "message"]
    assert answer["status"] == "dropped" and answer["drop_reason"] == "the owner's rule #1"


async def test_never_words_hold_a_mention_until_jev_weighs_them(make_app):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", description="don't ping me about memes")
    jev = await with_jev(app, Jev("no", 0.95))
    await mention(app, 5, text=f"{HANDLE} look at this meme")
    assert app.bot.of("send", OWNER) == []  # Jev says the owner's words cover it
    assert "memes" in jev.calls[0][1]["for_owner"]["instructions"]
    jev.for_owner = "asking"
    app.dispatch.now.advance(hours=1)
    await mention(app, 6, sender=FRIEND + 1)
    assert len(app.bot.of("send", OWNER)) == 1  # a real ask still pings


async def test_an_unsure_urgent_never_gets_past_the_owners_words(make_app):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", description="don't ping me about memes")
    jev = await with_jev(app, Jev("urgent", 0.31))  # "URGENT lol come look": urgent 0.31, no 0.30, asking 0.29
    await mention(app, 5, text=f"URGENT lol {HANDLE} come look")
    assert app.bot.of("send", OWNER) == []  # his words hold it; only a confident answer pings past them
    jev.confidence = 0.9
    app.dispatch.now.advance(hours=1)
    await mention(app, 6, sender=FRIEND + 1)
    assert len(app.bot.of("send", OWNER)) == 1  # a confident urgent still does


async def test_an_unsure_urgent_without_the_owners_words_still_pings(make_app):
    app = make_app()
    await setup(app)
    await with_jev(app, Jev("urgent", 0.31))
    await say(app, "URGENT someone get him, the landlord is at his door", msg_id=5)
    assert len(app.bot.of("send", OWNER)) == 1  # a ping goes to him alone: an urgent one is never lost


async def test_an_unsure_urgent_never_lets_doms_own_note_past_the_owners_words(make_app):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", chat=str(FRIEND), description="don't ping me about her memes")
    await with_jev(app, Jev("urgent", 0.31), online=())
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, msg_id=3, text="URGENT lol look at this meme").model_copy(
        update={"date": app.dispatch.now()},
    ))
    note = await call_tool(app, "friend_dm", FRIEND, "tell_owner", text="Fran sent you a meme.", reason="Fun")
    assert note.startswith("error:") and "asked not to be told" in note


async def test_without_jev_never_words_keep_a_mention_from_pinging(make_app):
    from dom.jev import JevUnavailable

    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", description="don't ping me about memes")
    await with_jev(app, Jev(failure=JevUnavailable("down")))
    await mention(app, 5)
    assert app.bot.of("send", OWNER) == []
    [item] = items(app)
    assert item["state"] == "dropped" and "rule #1" in item["why"]
    app.dispatch.jev = None  # no Jev at all: the same
    app.dispatch.now.advance(hours=1)
    await mention(app, 6, sender=FRIEND + 1)
    assert app.bot.of("send", OWNER) == []


async def test_shadow_sends_the_owner_only_what_main_already_sent(make_app):
    """Before this stack a mention or a reply to the owner in a group sent today's alert; in shadow that alone goes."""
    app = make_app(contents=[VOICE])
    await setup(app, "shadow")
    await rule(app, action="add", effect="never", chat="The Group")
    await rule(app, action="add", effect="never", description="don't ping me about memes")
    jev = await with_jev(app, NoticeJev(), online=(GROUP, FRIEND))
    await mention(app, 5)  # a mention: today's alert, rules and words only logged
    await say(app, "anyone know if he's coming?", msg_id=6)  # Jev-noticed, no mention: logged only
    await say(app, "can you ask him something for me?", msg_id=7, chat=FRIEND)  # a friend's DM: logged only
    sent = [call[2] for call in app.bot.of("send", OWNER)]
    assert sent == ['👋 Fran is asking for you in "The Group" · https://t.me/c/9/5']
    assert all(item["shadow"] for item in items(app))  # composing a ping is logged only (spec §5.5)
    jev.quiet = False
    [row] = await app.store.cross_chat_items()
    note = await owner_says(app, "yes", msg_id=40, reply_to=row["sent_msg_id"])
    assert "<answering_ask>" not in note and app.bot.of("send", GROUP) == []


async def test_never_words_weigh_on_doms_own_note_too(make_app):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", chat=str(FRIEND), description="don't ping me about her memes")
    jev = await with_jev(app, Jev("no", 0.95), online=())
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, msg_id=3, text="lol look at this meme").model_copy(
        update={"date": app.dispatch.now()},
    ))
    note = await call_tool(app, "friend_dm", FRIEND, "tell_owner", text="Fran sent you a meme.", reason="Fun")
    assert note.startswith("error:") and "asked not to be told" in note
    assert "her memes" in jev.calls[-1][1]["for_owner"]["instructions"]
    [item] = items(app)
    assert item["state"] == "dropped" and "rule #1" in item["why"]
    jev.for_owner = "asking"  # Jev is sure she still wants him: the note goes
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, msg_id=4, text="also can he call me?").model_copy(
        update={"date": app.dispatch.now()},
    ))
    assert await call_tool(app, "friend_dm", FRIEND, "tell_owner", text="Fran asks you to call.", reason="She asked") \
        == "Sent to the owner."
    app.dispatch.jev = None  # no Jev to weigh his words: no note
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, msg_id=5, text="and another meme").model_copy(
        update={"date": app.dispatch.now() + timedelta(hours=2)},
    ))
    app.dispatch.now.advance(hours=2)
    assert (await call_tool(app, "friend_dm", FRIEND, "tell_owner", text="One more meme.", reason="Fun")).startswith("error:")


@pytest.mark.parametrize("answer", [("asking", 0.6), ("urgent", 0.31)])
@pytest.mark.parametrize("reply", [False, True])
async def test_a_held_mention_whose_rule_goes_while_jev_decides_still_pings(make_app, reply, answer):
    app = make_app()
    await setup(app)
    await rule(app, action="add", effect="never", description="don't ping me about memes")

    class RemovingJev(Jev):
        async def decide(self, state, questions):
            await app.store.revoke_mind_rule(1, app.dispatch.now())  # the owner removes it while Jev weighs it
            return await super().decide(state, questions)

    await with_jev(app, RemovingJev(*answer))  # unsure: no say either way
    if reply:
        await say(app, "and what about you?", msg_id=5, reply_to=owner_message(app))
    else:
        await mention(app, 5)
    assert len(app.bot.of("send", OWNER)) == 1  # a mention or reply with no rule over it pings, as it always did
    [item] = items(app)
    assert item["state"] == "waiting"


# ---- asked again: Jev says whether it is the same question --------------------------------------------------------


class AskJev(Jev):
    """Answers `same_ask` as told (`new` or `same`), or fails it; everything else as `Jev` does."""

    def __init__(self, answer="new", confidence=0.9, ask_failure=None):
        super().__init__()
        self.answer, self.ask_confidence, self.ask_failure = answer, confidence, ask_failure
        self.asked = []

    async def decide(self, state, questions):
        if "same_ask" not in questions:
            return await super().decide(state, questions)
        self.asked.append((state, questions["same_ask"]))
        if self.ask_failure is not None:
            raise self.ask_failure
        return {"same_ask": {"type": "choice", "choice": self.answer, "confidence": self.ask_confidence}}


async def asked_twice(app, jev, second="anyone got the quiz sheets?"):
    await with_jev(app, jev)
    await mention(app, 5)
    app.dispatch.now.advance(hours=2)  # past every alert limit: only the open ask would stop a second ping
    await mention(app, 6, text=f"{HANDLE} {second}")


async def test_a_genuinely_new_question_pings_again(make_app):
    app = make_app()
    await setup(app)
    jev = AskJev("new")
    await asked_twice(app, jev)
    assert len(items(app)) == 2 and len(app.bot.of("send", OWNER)) == 2
    [(state, question)] = jev.asked
    assert "are you coming tonight?" in state and "anyone got the quiz sheets?" in state
    assert set(question["criteria"]) == {"same", "new"}
    assert state.count("anyone got the quiz sheets?") == 1  # the new question is not also part of the earlier ask


async def test_the_same_question_asked_again_still_folds(make_app):
    app = make_app()
    await setup(app)
    jev = AskJev("same")
    await asked_twice(app, jev, "hello?? coming or not")
    assert len(jev.asked) == 1 and len(items(app)) == 1 and len(app.bot.of("send", OWNER)) == 1
    assert items(app)[0]["why"].endswith("asked again: no second ping")


async def test_an_unsure_or_failed_judgement_folds(make_app):
    from dom.jev import JevUnavailable

    app = make_app()
    await setup(app)
    jev = AskJev("new", 0.5)  # under the bar
    await asked_twice(app, jev)
    assert len(items(app)) == 1 and len(app.bot.of("send", OWNER)) == 1
    jev.answer, jev.ask_confidence = "new", 0.95
    jev.ask_failure = JevUnavailable("down")
    await mention(app, 7, text=f"{HANDLE} what about the raffle?")
    assert len(jev.asked) == 2 and len(items(app)) == 1 and len(app.bot.of("send", OWNER)) == 1


async def test_a_question_without_jev_folds(make_app):
    app = make_app()
    await setup(app)
    await mention(app, 5)
    app.dispatch.now.advance(hours=2)
    await mention(app, 6, text=f"{HANDLE} anyone got the quiz sheets?")
    assert len(items(app)) == 1 and len(app.bot.of("send", OWNER)) == 1


async def test_dom_telling_the_owner_of_the_same_message_asks_nobody(make_app):
    """A mention pings, then Dom's own note about that same message: one message cannot be a new question."""
    app = make_app()
    await setup(app)
    jev = AskJev("new")
    await with_jev(app, jev)
    await mention(app, 5)
    with pytest.raises(ValueError, match="already told"):
        await app.dispatch.cross_chat.tell_owner(GROUP, "group", "Fran wants you tonight.", "Asked")
    assert jev.asked == [] and len(items(app)) == 1


async def test_shadow_judges_the_same_way(make_app):
    app = make_app()
    await setup(app, "shadow")
    jev = AskJev("new")
    await asked_twice(app, jev)
    assert len(jev.asked) == 1 and len(items(app)) == 2


# ---- "already told him": the turn's last line --------------------------------------------------------------------


async def test_the_already_told_note_is_for_the_asking_chat_only_and_only_while_he_has_not_answered(make_app):
    app = make_app()
    await setup(app)
    await approve_chat(app, GROUP - 1, "Book Club")
    await mention(app, 5)
    now, tz = app.dispatch.now(), app.dispatch.presence.tz
    note = await app.dispatch.mind.told_note(GROUP, "group", now, tz)
    assert note.startswith("<already_told>") and "- Fran asked for him 2 min ago; you told him at " in note
    assert now.astimezone(tz).strftime("%H:%M") in note  # the ping went out at the test clock's minute
    assert await app.dispatch.mind.told_note(GROUP - 1, "group", now, tz) == ""  # another chat's ask is not its own
    assert await app.dispatch.mind.told_note(FRIEND, "friend_dm", now, tz) == ""
    assert await app.dispatch.mind.told_note(OWNER, "owner_dm", now, tz) == ""  # the owner's DM has its own block
    await app.dispatch.mind.owner_spoke(GROUP, now)  # he wrote in the group himself: the ask is closed
    assert await app.dispatch.mind.told_note(GROUP, "group", now, tz) == ""


async def test_an_ask_not_yet_told_has_no_already_told_note(make_app):
    app = make_app()
    await setup(app, "shadow")
    await mention(app, 5)
    assert await app.dispatch.mind.told_note(GROUP, "group", app.dispatch.now(), app.dispatch.presence.tz) == ""


def test_tell_owner_asks_for_who_where_and_what():
    from dom.tools import TELL_OWNER

    words = TELL_OWNER.description
    assert "who wants what, and where" in words and "never post it yourself" in words


@pytest.mark.parametrize("delete_history", [True, False])
async def test_forgetting_a_chat_with_its_history_deletes_what_dom_passed_between_it_and_others(
    make_app, browser, delete_history,
):
    """"Its history is deleted, so search won't find it either": that includes the messages Dom carried from the chat
    or into it (cross_chat), which the turn log's Cross-chat list shows. An undo card keeps how its send ended. One
    still on its way is dropped, not deleted, so the worker sending it finds it ended, and it keeps no words."""
    from dom.store.store import UNDO_SENT_SOURCE

    app = make_app()
    store = app.store
    await store.set_chat_auth_status(str(GROUP), "left")
    proposal = await store.create_proposal("cross_chat", "Undo", {}, UNDO_SENT_SOURCE, "2026-12-01T00:00:00+00:00")
    with store._tx() as conn:
        for kind, source, target, text, linked, status in (
            ("alert", GROUP, OWNER, "GROUP-SECRET party at the flat", None, "sent"),
            ("message", OWNER, GROUP, "OWNER-TO-GROUP see you there", proposal, "sent"),
            ("alert", FRIEND, OWNER, "FRIEND-KEEP unrelated", None, "sent"),
            ("alert", GROUP, OWNER, "GROUP-SECRET queued", None, "queued"),
            ("message", OWNER, GROUP, "OWNER-TO-GROUP sending", None, "sending"),
        ):
            conn.execute(
                "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, status, created_at, updated_at,"
                " proposal_id) VALUES (?, ?, ?, ?, 'GROUP-SECRET why', ?, 't', 't', ?)",
                (kind, source, target, text, status, linked),
            )
    assert await store.forget_chat(GROUP, delete_history=delete_history)
    left = [tuple(row) for row in store._conn.execute(
        "SELECT text, reason, status, drop_reason FROM cross_chat ORDER BY id",
    )]
    if not delete_history:
        assert len(left) == 5
        return
    assert left == [
        ("FRIEND-KEEP unrelated", "GROUP-SECRET why", "sent", None),
        ("", "", "dropped", "chat forgotten"),
        ("", "", "dropped", "chat forgotten"),
    ]
    body = json.loads(store._conn.execute("SELECT body_json FROM proposals WHERE id = ?", (proposal,)).fetchone()[0])
    assert body["send_outcome"] == {"status": "sent", "drop_reason": None}
    async with browser(app) as client:
        shown = json.dumps([(await client.get(path)).json() for path in ("/api/between-chats", "/api/system/turns")])
    assert "GROUP-SECRET" not in shown and "OWNER-TO-GROUP" not in shown


def test_an_urgent_answer_always_pings_and_an_ask_counts_from_the_shared_cut_off():
    from dom.triage import Triage

    def call(choice, confidence):
        return Triage(None, None, None, False, for_owner=choice, for_owner_confidence=confidence).owner_call

    # live Jev: "URGENT Alex the landlord is at your door" came back urgent at 0.52 and 0.58; a ping goes to him alone
    assert call("urgent", 0.52) == "urgent" and call("urgent", None) == "urgent"
    assert call("asking", 0.76) == "asking" and call("asking", 0.65) == "asking"  # a real ask on Dev scored 0.79
    assert call("asking", 0.6) is None and call("no", 0.95) == "no"


def test_an_answer_counts_from_the_shared_cut_off():
    from dom.answers import _chosen

    assert _chosen({"type": "choice", "choice": "7", "confidence": 0.7}, {"7"}) == 7
    assert _chosen({"type": "choice", "choice": "7", "confidence": 0.6}, {"7"}) is None


async def test_log_uses_bounded_reads_and_never_registers_a_missing_chat(make_app):
    app = make_app()
    await setup(app)
    store, now = app.store, app.dispatch.now()
    await store.resolve_person(FRIEND, "alex", "Alex")
    unknown = FRIEND + 50001
    await store.resolve_person(unknown, "lee", "Lee")
    for n in range(24):
        item_id = await store.add_follow_up(GROUP, now, {
            "source_msg_id": n + 1, "source_scope": "group", "source_title": "The Group",
            "gist": f"News {n}", "said_by": FRIEND, "care": "plain", "why": "why",
            "target_chat_id": unknown, "shadow": False, "due_at": now, "expires_at": now + timedelta(hours=3),
        }, kind="news")
        for status in ("dropped", "sent"):
            store._conn.execute(
                "INSERT INTO cross_chat(kind, source_chat_id, target_chat_id, text, status, mind_id, created_at, updated_at) "
                "VALUES ('message', ?, ?, ?, ?, ?, ?, ?)",
                (GROUP, unknown, f"Private {n}", status, item_id, now.isoformat(), now.isoformat()),
            )

    statements = []
    store._conn.set_trace_callback(statements.append)
    try:
        rows = (await api_between._rows(app, None))["items"]
    finally:
        store._conn.set_trace_callback(None)

    assert len(rows) == 24 and rows[0]["what"] == "News 23"
    for row in rows:
        assert row["who"] == "Alex" and row["target"] == "Lee's DM"
        assert [d["status"] for d in row["deliveries"]] == ["dropped", "sent"]
        assert all("text" not in d for d in row["deliveries"])
    reads = sum(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert reads <= 3, f"read {len(rows)} items with {reads} selects"
    assert store._conn.execute("SELECT 1 FROM chats WHERE chat_id = ?", (str(unknown),)).fetchone() is None
    assert not any(s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements)
