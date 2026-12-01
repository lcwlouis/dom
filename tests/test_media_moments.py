"""v0.9.5: Dom sends voice notes and photos on his own at good moments and in his openers (synthetic chats only)."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from dom import eval_tone
from dom.actions import asks_for_media
from dom.agent import run_turn
from dom.models import StoredMessage
from dom.store import Store
from dom.studio.moments import NUDGE_CHANCE, NUDGE_KEY, NUDGE_SPACING, RELAXED_GAP, NudgeGate, good_moment
from dom.studio.policy import NUDGE_WITHDRAWN, nudge_line, turn_note
from dom.tools import core_tools
from test_agent import Script, call, ctx_for, env, make_client, reply  # noqa: F401  (env is a fixture)
from test_openers import Draw, always_try
from test_studio import connect, studio_server  # noqa: F401  (studio_server is a fixture)
from test_usage import deliver, online
from tghelpers import OWNER, drain_dispatch, tg, turn_requests

TZ = ZoneInfo("Asia/Singapore")
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)  # 8pm local


def said(text, *, minutes=0, role="user", media=None, bot=False):
    return StoredMessage(
        chat_id="5", msg_id=100 + minutes, text=text, role=role, is_bot=bot or role == "assistant",
        visibility_scope="chat:5", media_json=json.dumps(media) if media else None,
        created_at=(NOW + timedelta(minutes=minutes)).isoformat(),
    )


EARLIER_TODAY = [said("yo", minutes=-90), said("hey", minutes=-89, role="assistant")]  # Dom already spoke today


def moment(text, *, window=EARLIER_TODAY, newest=None, **kw):
    newest = newest or said(text)
    return good_moment(newest, text, [*window, newest], NOW, TZ, **kw)


# --- the detector: each good moment -----------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["hey", "Morning!", "gm", "how are you?", "yo what's up"])
def test_a_hello_is_a_good_moment(text):
    assert moment(text) == "greeting"


def test_dom_s_first_exchange_of_the_day_is_a_greeting():
    yesterday = [said("night", minutes=-60 * 22, role="assistant")]
    assert moment("finally done with work", window=yesterday) == "greeting"


@pytest.mark.parametrize("text", ["what are you up to?", "how was your day", "wyd", "what did you do today?"])
def test_being_asked_about_his_day_is_a_good_moment(text):
    assert moment(text) == "day"


def test_someone_sharing_a_photo_is_a_good_moment():
    photo = said("look at this sunset", media={"kind": "photo", "file_id": "x"})
    assert moment(photo.text, newest=photo, last_media=NOW - timedelta(minutes=10)) == "photo"


def test_a_relaxed_chat_with_no_recent_media_is_a_good_moment():
    assert moment("lol that's so true", last_media=None) == "relaxed"
    assert moment("lol that's so true", last_media=NOW - RELAXED_GAP) == "relaxed"
    assert moment("lol that's so true", last_media=NOW - RELAXED_GAP + timedelta(minutes=1)) is None


def test_dom_texting_first_is_a_good_moment():
    assert good_moment(None, "", EARLIER_TODAY, NOW, TZ, opener=True) == "opener"
    assert good_moment(None, "", EARLIER_TODAY, NOW, TZ, opener=True, busy=True) is None  # task mode


# --- the detector: never ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "what time does the mrt close?", "can you check the weather", "hey, what's the capital of france?",
    "explain how mortgages work", "is it raining there",
])
def test_a_factual_question_or_a_request_for_detail_is_never_a_good_moment(text):
    assert moment(text) is None
    assert moment(text, window=[]) is None  # not even as the first exchange of the day


@pytest.mark.parametrize("busy", [{"busy": True}, {"private_offered": True}])
def test_task_mode_and_a_turn_that_may_answer_privately_are_never_a_good_moment(busy):
    assert moment("hey", **busy) is None


def test_asking_for_media_or_a_bot_message_is_never_a_good_moment():
    assert moment("send me a selfie") is None  # he sends it anyway: not a moment of his own
    bot = said("hello", bot=True)
    assert moment("hello", newest=bot) is None
    assert good_moment(None, "", [], NOW, TZ) is None  # no message and not an opener (a noticing follow-up)


@pytest.mark.parametrize(("text", "asked"), [
    ("send me a pic", True), ("can i see your outfit", True), ("selfie?", True), ("voice note pls", True),
    ("lemme hear your voice", True), ("i took a pic today", False), ("your voice note was funny", False),
    ("send it", False),
])
def test_asks_for_media(text, asked):
    assert asks_for_media(text) is asked


# --- the nudge's wording and its rate limit ---------------------------------------------------------------------

def test_the_nudge_names_only_the_kinds_on_offer_and_leads_the_note():
    assert nudge_line("greeting", {"voice"}).startswith("This is a good moment for a voice note: it's a hello")
    assert "a voice note or a photo" in nudge_line("day", {"photo", "voice", "special"})
    assert "special" not in nudge_line("day", {"photo", "special"})
    assert nudge_line("day", {"special"}) == ""
    nudge = nudge_line("relaxed", {"photo"})
    note = turn_note({"photo": 3}, (), spontaneity="often", nudge=nudge)
    assert note.startswith(nudge) and "Never speak private details aloud" in note  # the rules still follow
    assert turn_note({"photo": 3}, (), spontaneity="often").startswith("Send one when it fits")


async def test_the_nudge_is_spaced_per_chat_and_drawn_by_scope(tmp_path):
    store = Store(tmp_path, owner_id=OWNER)
    try:
        gate = NudgeGate(store, Draw(0.3))
        assert await gate.due(5, "friend_dm", NOW)
        assert not await gate.due(-5, "group", NOW)  # 0.3 misses a group's lower chance
        assert NUDGE_CHANCE["group"] < NUDGE_CHANCE["friend_dm"]
        await gate.spent(5, NOW)
        assert not await gate.due(5, "friend_dm", NOW + NUDGE_SPACING - timedelta(minutes=1))
        assert await gate.due(6, "friend_dm", NOW)  # another chat is spaced on its own
        assert await gate.due(5, "friend_dm", NOW + NUDGE_SPACING)
        gate.rng = Draw(0.99)
        assert not await gate.due(7, "owner_dm", NOW)  # a good moment still has to pass the draw
        await store.kv_set(f"{NUDGE_KEY}8", "garbage")
        gate.rng = Draw(0.0)
        assert await gate.due(8, "owner_dm", NOW)  # an unreadable stamp never blocks nudges for good
    finally:
        store.close()


# --- a turn that looks something up drops the nudge -------------------------------------------------------------

@pytest.mark.parametrize("nudged", [False, True])
async def test_a_turn_that_used_tools_hears_the_nudge_no_longer_applies(env, nudged):  # noqa: F811
    script = Script(reply(tool_calls=[call("search", {"query": "banana"})]), reply('{"bubbles":["ok"]}'))
    await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], core_tools(), ctx_for(env), media_nudge=nudged,
    )
    after_tools = script.requests[1]["messages"][-1]["content"]
    assert (NUDGE_WITHDRAWN in after_tools) is nudged


async def test_a_long_voice_note_is_not_a_long_text_reply(env):  # noqa: F811
    from test_agent import turn_style
    answer = json.dumps({"bubbles": [{"text": "hey you"}], "voice": "so today was a whole thing " * 15})
    script = Script(reply(answer))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env),
        media_offered=frozenset({"voice"}), style=turn_style(answered="hey"), media_nudge=True,
    )
    assert len(script.requests) == 1 and actions.voice  # no style put-back over the spoken text


# --- the dispatch: replies --------------------------------------------------------------------------------------

def often(app, level="often"):
    app.config = app.config.model_copy(update={"studio": app.config.studio.model_copy(update={"spontaneity": level})})
    app.dispatch.media_nudges.rng = Draw(0.0)


def studio_note(app, n=0):
    return turn_requests(app)[n]["messages"][1]["content"]


async def test_a_hello_at_often_gets_the_nudge_and_counts_it_once_sent(make_app, studio_server):  # noqa: F811
    app = make_app(contents=('{"bubbles":["hey"]}', '{"bubbles":["haha"]}'))
    await connect(app, studio_server)
    often(app)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey"))
    assert "This is a good moment for a voice note, a photo or a round video note: it's a hello" in studio_note(app)
    assert await app.store.kv_get(f"{NUDGE_KEY}{OWNER}") is not None  # the reply went out: the spacing starts
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey again", msg_id=2))
    assert "This is a good moment" not in studio_note(app, 1)  # within the spacing


@pytest.mark.parametrize("level", ["rarely", "sometimes"])
async def test_other_levels_never_nudge(make_app, studio_server, level):  # noqa: F811
    app = make_app(contents=('{"bubbles":["hey"]}',))
    await connect(app, studio_server)
    often(app, level)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey"))
    assert "This is a good moment" not in studio_note(app)


async def test_no_nudge_when_no_kind_is_on_offer(make_app, studio_server):  # noqa: F811
    app = make_app(contents=('{"bubbles":["hey"]}',))
    await connect(app, studio_server)
    often(app)
    app.config = app.config.model_copy(update={"studio": app.config.studio.model_copy(update={
        "limits": app.config.studio.limits.model_copy(update={"daily": 0}),
    })})
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey"))
    assert "This is a good moment" not in studio_note(app)
    assert await app.store.kv_get(f"{NUDGE_KEY}{OWNER}") is None


# --- the dispatch: openers --------------------------------------------------------------------------------------

async def _open(app):
    openers, now = always_try(app)
    await openers.maybe(now())
    await drain_dispatch(app.dispatch)


async def test_an_opener_at_often_is_nudged_to_open_with_media(make_app, studio_server):  # noqa: F811
    app = make_app(contents=('{"bubbles":["morning"],"voice":"Morning, just got coffee"}',))
    await connect(app, studio_server)
    often(app)
    await _open(app)
    assert "you're texting first, so you can open with one of what you're up to" in studio_note(app)
    assert [c[0] for c in app.bot.calls if c[0] != "action"] == ["send", "voice"]
    assert await app.store.kv_get(f"{NUDGE_KEY}{OWNER}") is not None


async def test_an_opener_offers_media_only_when_the_studio_can_serve_it(make_app, studio_server):  # noqa: F811
    app = make_app(contents=('{"bubbles":["morning"]}',))
    studio_server[3]["/v1/health"] = 503  # set up but away, with no cloud backup
    await connect(app, studio_server)
    often(app)
    await _open(app)
    note = studio_note(app)
    assert "can send:" not in note and "This is a good moment" not in note
    assert "You can't send voice notes" in note


async def test_a_goal_check_in_opener_is_not_nudged(make_app, studio_server):  # noqa: F811
    app = make_app(contents=('{"bubbles":["how is the run going?"]}',))
    await connect(app, studio_server)
    often(app)
    await app.goals.create("Run 5k", category="health", check_in_rhythm="daily")
    openers, now = always_try(app)
    now.advance(days=1)
    assert await app.goals.due_checkin(now()) is not None
    await openers.maybe(now())
    await drain_dispatch(app.dispatch)
    assert "<goal_checkin>" in studio_note(app)
    assert "This is a good moment" not in studio_note(app)


# --- the eval row -----------------------------------------------------------------------------------------------

async def test_eval_counts_studio_media_per_day_asked_and_unprompted(tmp_path):
    store = Store(tmp_path, owner_id=OWNER)
    now = datetime.now(timezone.utc)

    def row(chat, n, text, *, hours, dom=False, media=None, reply_to=None):
        return StoredMessage(
            chat_id=str(chat), msg_id=n, reply_to_msg_id=reply_to, text=text, role="assistant" if dom else "user",
            is_bot=dom, sender_user_id=None if dom else 222, visibility_scope=f"chat:{chat}",
            media_json=json.dumps(media) if media else None, created_at=(now - timedelta(hours=hours)).isoformat(),
        )

    try:
        for message in (
            row(5, 1, "send me a selfie pls", hours=1), row(5, 2, "[photo] a selfie", hours=0.9, dom=True,
                                                                media={"kind": "photo"}, reply_to=1),
            row(5, 3, "lol nice", hours=0.8), row(5, 4, "[voice] haha", hours=0.7, dom=True, media={"kind": "voice"},
                                                   reply_to=3),
            row(5, 5, "[voice] morning", hours=30, dom=True, media={"kind": "voice"}),  # an opener: day 2
            row(5, 6, "[sticker]", hours=0.5, dom=True, media={"kind": "sticker"}),  # never counted
        ):
            await store.record_new_message(message)
        store._conn.execute(
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome) "
            "VALUES (?, '5', 'friend_dm', 1, ?, 'm', 0, 1, 'Replied')",
            ((now - timedelta(hours=0.7)).isoformat(), json.dumps(["Media nudge", "final"])),
        )
        store._conn.commit()
    finally:
        store.close()
    conn = eval_tone.connect(tmp_path)
    try:
        days = eval_tone.media_days(conn, 3, now)
    finally:
        conn.close()
    assert days == [{"asked": 1, "unprompted": 1, "nudges": 1}, {"asked": 0, "unprompted": 1, "nudges": 0},
                    {"asked": 0, "unprompted": 0, "nudges": 0}]
    report = eval_tone.tone_report(tmp_path)
    assert "studio media by Dom per day" in report and "selfie" not in report
