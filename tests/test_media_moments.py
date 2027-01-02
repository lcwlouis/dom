"""v0.9.5: Dom sends voice notes and photos on his own at good moments and in his openers (synthetic chats only)."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from dom import eval_tone, preferred_name
from dom.actions import asks_for_media
from dom.agent import TurnRepairState, run_turn
from dom.models import StoredMessage
from dom.store import Store
from dom.studio.moments import NUDGE_KEY, RELAXED_GAP, NudgeGate, good_moment
from dom.studio.policy import NUDGE_PACE, NUDGE_WITHDRAWN, nudge_line, turn_note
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
    "explain how mortgages work", "is it raining there", "hey, quick question: what is the capital of France",
    "btw where do you live", "oh and, can you check my flight", "lol ok so is it raining there",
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
    ("send it", False), ("don't send me a pic", False), ("please do not send any selfies", False),
    ("no need to show your outfit lol", False), ("never send a voice note at night", False),
    ("don't worry, send me a pic", True),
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


def test_nudge_pace_table_scales_monotonically_from_rarely_to_often():
    rarely, sometimes, often_pace = NUDGE_PACE["rarely"], NUDGE_PACE["sometimes"], NUDGE_PACE["often"]
    assert (often_pace.dm_chance, often_pace.group_chance, often_pace.spacing) == (0.50, 0.25, timedelta(hours=3))
    assert (sometimes.dm_chance, sometimes.group_chance, sometimes.spacing) == (0.35, 0.15, timedelta(hours=4))
    assert (rarely.dm_chance, rarely.group_chance, rarely.spacing) == (0.20, 0.10, timedelta(hours=6))
    assert rarely.dm_chance < sometimes.dm_chance < often_pace.dm_chance
    assert rarely.group_chance < sometimes.group_chance < often_pace.group_chance
    assert rarely.spacing > sometimes.spacing > often_pace.spacing
    for pace in NUDGE_PACE.values():
        assert pace.chance("group") < pace.chance("friend_dm") == pace.chance("owner_dm")


@pytest.mark.parametrize("level", ["rarely", "sometimes", "often"])
async def test_the_nudge_is_spaced_per_chat_and_drawn_by_scope_and_pace(tmp_path, level):
    pace = NUDGE_PACE[level]
    store = Store(tmp_path, owner_id=OWNER)
    try:
        gate = NudgeGate(store, Draw(pace.dm_chance - 0.01))
        assert await gate.claim(5, "friend_dm", NOW, level)
        assert await store.kv_get(f"{NUDGE_KEY}5") == NOW.isoformat()  # the claim itself starts the spacing
        assert not await gate.claim(-5, "group", NOW, level)  # misses a group's lower chance
        assert await store.kv_get(f"{NUDGE_KEY}-5") is None  # and a missed draw claims nothing
        gate.rng = Draw(pace.group_chance - 0.01)
        assert await gate.claim(-5, "group", NOW, level)  # passes the group's draw
        gate.rng = Draw(pace.dm_chance - 0.01)
        assert not await gate.claim(5, "friend_dm", NOW + pace.spacing - timedelta(minutes=1), level)
        assert await gate.claim(6, "friend_dm", NOW, level)  # another chat is spaced on its own
        assert await gate.claim(5, "friend_dm", NOW + pace.spacing, level)
        gate.rng = Draw(pace.dm_chance)
        assert not await gate.claim(7, "owner_dm", NOW, level)  # draw >= chance misses
        await store.kv_set(f"{NUDGE_KEY}8", "garbage")
        gate.rng = Draw(0.0)
        assert await gate.claim(8, "owner_dm", NOW, level)  # an unreadable stamp never blocks nudges for good
    finally:
        store.close()


@pytest.mark.parametrize("stamp", [None, (NOW - NUDGE_PACE["often"].spacing).isoformat()])
async def test_two_turns_at_once_never_both_claim_the_nudge(tmp_path, stamp):
    """An opener and a reply (or a reply composed again after it was superseded) racing for the same window."""
    store = Store(tmp_path, owner_id=OWNER)
    try:
        if stamp is not None:
            await store.kv_set(f"{NUDGE_KEY}5", stamp)
        gate = NudgeGate(store, Draw(0.0))
        claims = await asyncio.gather(*(gate.claim(5, "owner_dm", NOW, "often") for _ in range(4)))
        assert sorted(claims) == [False, False, False, True]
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


async def test_a_media_promise_after_the_nudge_was_withdrawn_is_cut_not_offered(env):  # noqa: F811
    promise = json.dumps({"bubbles": ["found it, the mrt runs till midnight", "i'll send you a voice note about it"]})
    script = Script(reply(tool_calls=[call("search", {"query": "mrt hours"})]), reply(promise))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], core_tools(), ctx_for(env),
        media_offered=frozenset({"voice"}), media_nudge=True,
    )
    assert len(script.requests) == 2  # no repair round asking to add the voice note
    assert [b.text for b in actions.bubbles] == ["found it, the mrt runs till midnight"] and not actions.voice


@pytest.mark.parametrize("requested", [False, True])
async def test_recomposition_carries_the_withdrawal_and_honors_an_explicit_request(env, requested):  # noqa: F811
    repair_state = TurnRepairState()
    messages = [{"role": "user", "content": "hey"}]
    tools = core_tools()
    voice = '{"bubbles":["found it", "[voice] here it is"]}'
    script = Script(reply(tool_calls=[call("search", {"query": "train hours"})]), reply(voice))
    await run_turn(make_client(script), messages, tools, ctx_for(env), media_nudge=True, repair_state=repair_state)

    if requested:
        messages = [{"role": "user", "content": "send me a voice note"}]
    actions = await run_turn(
        make_client(Script(reply(voice))), messages, tools, ctx_for(env), media_requested=requested,
        media_offered=frozenset({"voice"}), repair_state=repair_state,
    )
    assert actions.voice == ("here it is" if requested else None)
    assert actions.inferred_media == ("voice" if requested else None)
    assert [bubble.text for bubble in actions.bubbles] == ["found it"]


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

def often(app, level="often", *, proactive=True, draw=0.0):
    app.config = app.config.model_copy(update={
        "studio": app.config.studio.model_copy(update={"spontaneity": level, "proactive": proactive}),
    })
    app.dispatch.media_nudges.rng = Draw(draw)


def studio_note(app, n=0):
    return turn_requests(app)[n]["messages"][1]["content"]


@pytest.mark.parametrize(("requested", "media"), [
    (False, {"voice": "Here's what I found"}),
    (False, {"image": "A park"}),
    (False, {"video_note": {"text": "Here's what I found"}}),
    (False, {"video_note": {"text": "Here's what I found", "special": True}}),
    (True, {"voice": "Here's what I found"}),
])
async def test_only_requested_studio_media_reaches_delivery_after_search(make_app, studio_server, requested, media):
    app = make_app()
    await connect(app, studio_server)
    often(app)
    script = app.script = Script(
        reply(tool_calls=[call("search", {"query": "train hours"})]),
        reply(json.dumps({"bubbles": ["found it. i'll send you a voice note"], **media})),
    )
    app.client = make_client(script)
    await online(app, OWNER)
    text = "hey, send me a voice note" if requested else "hey"
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text=text))

    assert ("This is a good moment" in studio_note(app)) is not requested
    assert (NUDGE_WITHDRAWN in script.requests[1]["messages"][-1]["content"]) is not requested
    assert len(script.requests) == 2
    assert [entry[0] for entry in app.bot.calls if entry[0] != "action"] == (
        ["send", "voice"] if requested else ["send"]
    )
    if not requested:
        assert app.bot.of("send", OWNER)[-1][2] == "found it."


@pytest.mark.parametrize(("level", "calls_name_tool", "proactive"), [
    ("often", True, True), ("often", False, True), ("sometimes", True, True), ("often", True, False),
])
async def test_the_name_tool_gets_the_only_put_back(make_app, studio_server, level, calls_name_tool, proactive):
    app = make_app()
    await connect(app, studio_server)
    often(app, level, proactive=proactive)
    draft = reply(json.dumps({"bubbles": ["okay. i'll send you a voice note"]}))
    tool_round = [reply(tool_calls=[call("set_preferred_name", {"name": "Lou"})])] if calls_name_tool else []
    script = app.script = Script(draft, *tool_round, draft, reply('{"bubbles":["extra repair"]}'))
    app.client = make_client(script)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey, call me Lou"))

    assert ("This is a good moment" in studio_note(app)) is proactive
    assert script.requests[1]["messages"][-1]["content"] == preferred_name.NAME_REQUEST
    assert len(script.requests) == 2 + len(tool_round)
    assert app.bot.of("send", OWNER)[-1][2] == "okay."


async def test_the_nudge_is_claimed_before_the_model_hears_it(make_app, studio_server):  # noqa: F811
    """The spacing starts with the claim, not with a sent reply: a turn composed at the same time (an opener, or this
    reply composed again after a newer message superseded it) finds the window taken."""
    app = make_app(contents=('{"bubbles":["hey"]}', '{"bubbles":["haha"]}'))
    await connect(app, studio_server)
    often(app)
    await online(app, OWNER)
    seen = []

    def record(request):
        with app.store._lock:
            seen.append(app.store._kv_get(f"{NUDGE_KEY}{OWNER}"))
        return app.script(request)

    app.client.http._transport.handler = record  # what the stamp holds when each model request goes out
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey"))
    assert "This is a good moment" in studio_note(app)
    assert seen and seen[0] is not None  # already claimed while the nudged turn was being composed


@pytest.mark.parametrize("level", ["rarely", "sometimes", "often"])
async def test_all_three_paces_nudge_when_proactive_is_on(make_app, studio_server, level):  # noqa: F811
    app = make_app(contents=('{"bubbles":["hey"]}', '{"voice":"kettle just clicked off"}', '{"bubbles":["haha"]}'))
    await connect(app, studio_server)
    often(app, level, proactive=True, draw=NUDGE_PACE[level].dm_chance - 0.01)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey"))
    assert "This is a good moment for a voice note, a photo or a round video note: it's a hello" in studio_note(app)
    assert await app.store.kv_get(f"{NUDGE_KEY}{OWNER}") is not None  # the reply went out: the spacing starts
    # the first answer took no media, so it was put back once and the second answer carried the voice note
    assert "a sticker is not one" in app.script.requests[1]["messages"][-1]["content"]
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey again", msg_id=2))
    assert "This is a good moment" not in studio_note(app, 1)  # within this pace's spacing (the put-back offers no tools)


@pytest.mark.parametrize(("level", "draw", "expected"), [
    ("rarely", 0.25, False), ("sometimes", 0.25, True), ("often", 0.25, True),
    ("rarely", 0.40, False), ("sometimes", 0.40, False), ("often", 0.40, True),
])
async def test_pace_controls_the_nudge_draw_threshold(make_app, studio_server, level, draw, expected):  # noqa: F811
    app = make_app(contents=('{"bubbles":["hey"],"voice":"hi"}',))
    await connect(app, studio_server)
    often(app, level, proactive=True, draw=draw)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey"))
    assert ("This is a good moment" in studio_note(app)) is expected


@pytest.mark.parametrize("level", ["rarely", "sometimes", "often"])
async def test_proactive_off_stops_nudges_at_every_pace_but_keeps_requested_and_own_media(
    make_app, studio_server, level,
):  # noqa: F811
    app = make_app(contents=(
        '{"bubbles":["hey"]}',
        '{"bubbles":["here you go"],"voice":"hey from me"}',
        '{"bubbles":["oh nice"],"image":"sunny park"}',
    ))
    await connect(app, studio_server)
    often(app, level, proactive=False, draw=0.0)
    await online(app, OWNER)
    # 1. A hello gets no nudge, no store claim, and no untaken-nudge put-back.
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey", msg_id=1))
    assert "This is a good moment" not in studio_note(app, 0)
    assert "can send:" in studio_note(app, 0)
    assert len(app.script.requests) == 1
    assert await app.store.kv_get(f"{NUDGE_KEY}{OWNER}") is None
    # 2. Explicit media request still works under normal limits.
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="send me a voice note", msg_id=2))
    assert "This is a good moment" not in studio_note(app, 1)
    assert [c[0] for c in app.bot.calls if c[0] != "action"][-2:] == ["send", "voice"]
    # 3. Media the model adds on its own in a reply still works once the gap clears.
    app.dispatch.now.advance(hours=3)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="nice weather today", msg_id=3))
    assert "This is a good moment" not in studio_note(app, 2)
    assert [c[0] for c in app.bot.calls if c[0] != "action"][-2:] == ["send", "photo"]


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

def messages(app):
    """The kinds of message sent, without the typing or the Good and Not this buttons put under an opener."""
    return [c[0] for c in app.bot.calls if c[0] not in ("action", "markup")]


async def _open(app):
    openers, now = always_try(app)
    await openers.maybe(now())
    await drain_dispatch(app.dispatch)


@pytest.mark.parametrize("level", ["rarely", "sometimes", "often"])
async def test_an_opener_nudges_and_sends_media_at_every_pace_when_proactive_is_on(
    make_app, studio_server, level,
):  # noqa: F811
    app = make_app(contents=('{"bubbles":["morning"],"voice":"Morning, just got coffee"}',))
    await connect(app, studio_server)
    often(app, level, proactive=True)
    await _open(app)
    assert "you're texting first, so you can open with one of what you're up to" in studio_note(app)
    assert messages(app) == ["send", "voice"]
    assert await app.store.kv_get(f"{NUDGE_KEY}{OWNER}") is not None


@pytest.mark.parametrize("level", ["rarely", "sometimes", "often"])
async def test_an_opener_sends_no_media_or_nudge_when_proactive_is_off(
    make_app, studio_server, level,
):  # noqa: F811
    # Even if the model ignores the note and sets a studio field, no media is offered or delivered.
    app = make_app(contents=('{"bubbles":["morning"],"voice":"Morning, just got coffee"}',))
    await connect(app, studio_server)
    often(app, level, proactive=False)
    await _open(app)
    note = studio_note(app)
    assert "can send:" not in note and "This is a good moment" not in note
    assert "You can't send voice notes" in note
    assert messages(app) == ["send"]
    assert await app.store.kv_get(f"{NUDGE_KEY}{OWNER}") is None


async def test_openers_turned_off_while_the_media_is_made_drop_it(make_app, studio_server):  # noqa: F811
    """Media is made after the opener's text went out: openers turned off meanwhile, it is never sent."""
    from dom.config import OpenersConfig

    app = make_app(contents=('{"bubbles":["morning"],"voice":"Morning, just got coffee"}',))
    await connect(app, studio_server)
    often(app, "often", proactive=True)
    openers, now = always_try(app)
    await openers.maybe(now())
    app.config = app.config.model_copy(update={"openers": OpenersConfig(enabled=False)})
    await drain_dispatch(app.dispatch)
    assert messages(app) == ["send"]


async def test_a_media_only_opener_sends_nothing_when_proactive_is_off(make_app, studio_server):  # noqa: F811
    app = make_app(contents=('{"voice":"Morning, just got coffee"}',))
    await connect(app, studio_server)
    often(app, "often", proactive=False)
    await _open(app)
    assert messages(app) == []


async def test_a_goal_check_in_opener_sends_no_media_when_proactive_is_off(make_app, studio_server):  # noqa: F811
    app = make_app(contents=('{"bubbles":["how is the run going?"],"voice":"Checking in"}',))
    await connect(app, studio_server)
    often(app, "often", proactive=False)
    await app.goals.create("Run 5k", category="health", check_in_rhythm="daily")
    openers, now = always_try(app)
    now.advance(days=1)
    assert await app.goals.due_checkin(now()) is not None
    await openers.maybe(now())
    await drain_dispatch(app.dispatch)
    note = app.script.requests[0]["messages"][1]["content"]
    assert "<goal_checkin>" in note and "can send:" not in note and "This is a good moment" not in note
    assert messages(app) == ["send"]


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
    note = app.script.requests[0]["messages"][1]["content"]
    assert "<goal_checkin>" in note
    assert "This is a good moment" not in note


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
    assert "asked vs unprompted is a 15-minute word-match estimate" in report


async def test_eval_counts_a_request_only_from_the_trigger_s_sender_and_topic(tmp_path):
    """In a group, one person asking for a selfie doesn't make the photo Dom sends someone else asked for, nor does a
    request in another forum topic."""
    store = Store(tmp_path, owner_id=OWNER)
    now = datetime.now(timezone.utc)

    def row(n, text, *, minutes, sender=None, topic=None, media=None, reply_to=None):
        return StoredMessage(
            chat_id="-9", msg_id=n, reply_to_msg_id=reply_to, text=text, role="user" if sender else "assistant",
            is_bot=sender is None, sender_user_id=sender, thread_id=topic, visibility_scope="chat:-9",
            media_json=json.dumps(media) if media else None, created_at=(now - timedelta(minutes=minutes)).isoformat(),
        )

    try:
        for message in (
            row(1, "send me a selfie", minutes=10, sender=111),  # someone else asks
            row(2, "look at my sunset", minutes=9, sender=222),
            row(3, "[photo] mine", minutes=8, media={"kind": "photo"}, reply_to=2),  # answers 222: unprompted
            row(4, "voice note pls", minutes=6, sender=333, topic=7),  # asked in topic 7
            row(5, "hey", minutes=5, sender=333, topic=8),
            row(6, "[voice] hi", minutes=4, media={"kind": "voice"}, reply_to=5, topic=8),  # answers topic 8: unprompted
            row(7, "lemme hear your voice", minutes=3, sender=333, topic=8),
            row(8, "[voice] hello", minutes=2, media={"kind": "voice"}, reply_to=7, topic=8),  # asked for
        ):
            await store.record_new_message(message)
    finally:
        store.close()
    conn = eval_tone.connect(tmp_path)
    try:
        assert eval_tone.media_days(conn, 1, now) == [{"asked": 1, "unprompted": 2, "nudges": 0}]
    finally:
        conn.close()


@pytest.mark.parametrize("first", ['{"bubbles":["hey"]}', '{"bubbles":["hey"],"sticker":"wave"}'])
async def test_a_good_moment_taken_with_text_or_a_sticker_is_put_back_once_for_media(make_app, studio_server, first):  # noqa: F811
    """Dominic Dev check (2026-12-01): nudged at a hello, the model sent text and a sticker. Such an answer is put back
    once to send the voice note or photo; a second answer still without one goes out as it is."""
    app = make_app(contents=(first, '{"voice":"kettle just clicked off"}'))
    await connect(app, studio_server)
    often(app)
    await online(app, OWNER)
    await deliver(app, tg(chat_id=OWNER, sender=OWNER, text="hey"))
    assert len(app.script.requests) == 2 and "a sticker is not one" in app.script.requests[1]["messages"][-1]["content"]
    assert [c[2] for c in app.bot.of("send", OWNER)] == ["hey"] and app.bot.of("voice", OWNER)


async def test_a_pace_change_inside_a_window_uses_the_new_spacing(tmp_path):
    """Review of #180: the spacing is read from the current pace against the stored stamp, so slowing down blocks and
    speeding up allows, without a double nudge or a wedged gate."""
    store = Store(tmp_path, owner_id=OWNER)
    try:
        gate = NudgeGate(store, Draw(0.0))
        assert await gate.claim(7, "friend_dm", NOW, "often")
        later = NOW + NUDGE_PACE["often"].spacing + timedelta(minutes=1)
        assert later - NOW < NUDGE_PACE["rarely"].spacing
        assert not await gate.claim(7, "friend_dm", later, "rarely")  # slowed down: still inside the rarer spacing
        assert await gate.claim(7, "friend_dm", later, "often")  # back to often: the old spacing has passed
    finally:
        store.close()


# --- the media put-back only adds the media (keep good answers) --------------------------------------------------

CONSIDERED = "honestly the bus is the safer bet today, maybe leave a little early since the roads look slow"


async def nudged(env, second, *, first=None):  # noqa: F811
    script = Script(reply(first or json.dumps({"bubbles": [CONSIDERED]})), reply(second))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], core_tools(), ctx_for(env),
        media_offered=frozenset({"voice", "image"}), media_nudge=True,
    )
    assert len(script.requests) == 2
    assert "tools" not in script.requests[1]  # only media is wanted: nothing else can happen
    return actions, script


async def test_the_media_put_back_only_adds_the_media(env):  # noqa: F811
    second = json.dumps({"bubbles": ["sending it now!"], "voice": "my kettle just clicked off, tea time", "react": "👍"})
    actions, _ = await nudged(env, second)
    assert [b.text for b in actions.bubbles] == [CONSIDERED]
    assert actions.voice == "my kettle just clicked off, tea time"
    assert actions.react is None


@pytest.mark.parametrize("second", [
    "sure, sending media now",  # not an answer Dom can read
    json.dumps({"bubbles": ["keeping any text short"]}),  # no media at all
])
async def test_a_media_put_back_that_adds_nothing_leaves_the_first_answer(env, second):  # noqa: F811
    actions, _ = await nudged(env, second)
    assert [b.text for b in actions.bubbles] == [CONSIDERED] and not actions.voice and not actions.image


async def test_media_the_put_back_wrote_as_text_is_still_never_sent_as_text(env):  # noqa: F811
    actions, _ = await nudged(env, json.dumps({"bubbles": ["[voice] kettle just clicked off"]}))
    assert actions.voice == "kettle just clicked off" and actions.inferred_media == "voice"
    assert [b.text for b in actions.bubbles] == [CONSIDERED]


async def test_a_failed_media_put_back_leaves_the_first_answer(env):  # noqa: F811
    script = Script(reply(json.dumps({"bubbles": [CONSIDERED]})), httpx.Response(400, json={"error": "no"}))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env),
        media_offered=frozenset({"voice"}), media_nudge=True,
    )
    assert [b.text for b in actions.bubbles] == [CONSIDERED] and not actions.voice


async def test_a_voice_note_that_only_says_the_text_again_is_not_added(env):  # noqa: F811
    again = "the bus is the safer bet today, leave early, the roads look slow"
    actions, _ = await nudged(env, json.dumps({"voice": again}))
    assert [b.text for b in actions.bubbles] == [CONSIDERED] and not actions.voice  # words go as text, once


@pytest.mark.parametrize("echo", ["This was a good moment for a voice note", "say something your text doesn't"])
async def test_an_echo_of_the_request_never_reaches_the_chat(env, echo):  # noqa: F811
    actions, _ = await nudged(env, json.dumps({"voice": echo}))
    assert [b.text for b in actions.bubbles] == [CONSIDERED] and not actions.voice


async def test_the_media_put_back_can_add_a_photo_with_its_outfit(env):  # noqa: F811
    actions, _ = await nudged(env, json.dumps({"image": "a rainy bus stop from under the shelter", "outfit": "raincoat"}))
    assert actions.image == "a rainy bus stop from under the shelter" and actions.outfit == "raincoat"
