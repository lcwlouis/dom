import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from dom.config import OpenersConfig
from dom.models import StoredMessage
from dom.presence import parse_habits
from test_usage import chat, completion, online, usage_rows
from tghelpers import FINAL, FRIEND, GROUP, OWNER, turn_requests

NO_RESPONSE = '{"no_response": true}'


class Draw:
    def __init__(self, value):
        self.value = value

    def random(self):
        return self.value


async def record(app, msg_id, *, chat_id=OWNER, role="user", minutes_ago=60):
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), msg_id=msg_id, role=role, is_bot=role == "assistant",
        sender_user_id=chat_id if role == "user" else None,
        visibility_scope=app.store.visibility_for(chat_id),
        text="book chat", created_at=(app.dispatch.now() - timedelta(minutes=minutes_ago)).isoformat(),
    ))


def always_try(app, **settings):
    app.config = app.config.model_copy(update={"openers": OpenersConfig(**(settings or {"enabled": True}))})
    openers = app.dispatch.openers
    openers.rng = Draw(0)
    return openers, app.dispatch.now


def test_openers_are_off_by_default_and_in_the_starter_config():
    from dom.config import starter_config

    for switch in ("enabled", "groups", "friends"):
        assert getattr(OpenersConfig(), switch) is False
        assert starter_config()["openers"][switch] is False


@pytest.mark.parametrize("reason", ["disabled", "blocked", "sleep", "spacing", "activity", "random", "unanswered"])
async def test_each_opener_condition_blocks_on_its_own(make_app, reason):
    app = make_app()
    await online(app, OWNER)
    openers, now = always_try(app)
    if reason == "disabled":
        app.config = app.config.model_copy(update={"openers": OpenersConfig(enabled=False)})
    elif reason == "blocked":
        await app.store.set_chat_auth_status(OWNER, "blocked")
    elif reason == "sleep":
        await app.dispatch.presence.sleep(OWNER, parse_habits(""))
    elif reason == "spacing":
        await app.store.kv_set("opener:last_attempt", (now() - timedelta(hours=2, minutes=59)).isoformat())
    elif reason == "activity":
        await record(app, 100, minutes_ago=44)
    elif reason == "random":
        openers.rng = Draw(0.9)
    elif reason == "unanswered":
        await record(app, 100, role="assistant", minutes_ago=240)
        await app.store.kv_set("opener:last_msg_id", "100")

    await openers.maybe(now())
    assert app.script.requests == []
    assert app.bot.of("send") == []
    if reason != "spacing":
        assert await app.store.kv_get("opener:last_attempt") is None


async def test_owner_only_normal_turn_with_daily_cap_and_persisted_unanswered_check(make_app):
    app = make_app()
    await ready_chat(app, GROUP)
    await ready_chat(app, FRIEND)
    openers, now = always_try(app)
    await openers.maybe(now())
    first = await app.store.kv_get("opener:last_msg_id")
    assert first is not None
    messages = await app.store.get_recent_chat_window(OWNER)
    assert [(m.role, m.msg_id) for m in messages] == [("assistant", int(first))]
    assert "Nobody has written for a while." in turn_requests(app)[0]["messages"][1]["content"]
    assert app.bot.of("send", GROUP) == app.bot.of("send", FRIEND) == []

    now.advance(hours=3)
    await openers.maybe(now())  # last owner DM message is still the opener
    assert len(app.script.requests) == 1
    await record(app, 6000, minutes_ago=45)  # answer the opener
    await app.store.mark_chat_read(OWNER, 6000)
    app.bot._next_id = 6000
    await openers.maybe(now())
    second = await app.store.kv_get("opener:last_msg_id")
    assert second != first
    await record(app, 6002, minutes_ago=45)
    await app.store.mark_chat_read(OWNER, 6002)
    now.advance(hours=3)
    await openers.maybe(now())
    assert len(app.script.requests) == len(app.bot.of("send", OWNER)) == 2

    now.advance(days=1)
    await openers.maybe(now())
    assert len(app.bot.of("send", OWNER)) == 3


async def test_opener_waits_while_the_owner_has_unread_messages(make_app):
    app = make_app()
    await online(app, OWNER)
    await record(app, 100, minutes_ago=50)  # quiet long enough, but Dom has not read it yet
    openers, now = always_try(app)
    await openers.maybe(now())
    assert app.script.requests == [] and app.bot.of("send") == []
    assert await app.store.kv_get("opener:last_attempt") is None

    await app.store.mark_chat_read(OWNER, 100)
    await openers.maybe(now())
    assert len(app.script.requests) == 1


async def test_shutdown_finishes_an_opener_that_started_sending(make_app, monkeypatch):
    app = make_app()
    openers, now = always_try(app)
    sent, release = asyncio.Event(), asyncio.Event()
    send = app.bot.send_message

    async def send_then_pause(*args, **kwargs):
        result = await send(*args, **kwargs)
        sent.set()
        await release.wait()
        return result

    monkeypatch.setattr(app.bot, "send_message", send_then_pause)
    opener = app.dispatch._spawn(openers.maybe(now()))
    await asyncio.wait_for(sent.wait(), timeout=2)
    closing = asyncio.create_task(app.dispatch.close())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(closing, timeout=2)

    assert not opener.cancelled()
    assert len(app.bot.of("send", OWNER)) == 1
    [stored] = await app.store.get_recent_chat_window(OWNER)
    assert await app.store.kv_get("opener:last_msg_id") == str(stored.msg_id)
    assert await app.store.kv_get("opener:sent") == f"{openers._day(now())}/1"


async def test_opener_no_response_counts_as_attempt_only(make_app):
    app = make_app(contents=(NO_RESPONSE, NO_RESPONSE, FINAL))
    openers, now = always_try(app)
    await openers.maybe(now())
    assert not app.bot.of("send")
    assert await app.store.kv_get("opener:last_msg_id") is None
    assert await app.store.kv_get("opener:last_attempt") == now().isoformat()
    await openers.maybe(now())
    assert len(app.script.requests) == 1
    now.advance(hours=3)
    await openers.maybe(now())
    now.advance(hours=3)
    await openers.maybe(now())
    assert len(app.script.requests) == 3
    assert len(app.bot.of("send", OWNER)) == 1


async def test_opener_only_goes_online_once_it_actually_texts(make_app):
    app = make_app(contents=(NO_RESPONSE, FINAL))
    openers, now = always_try(app)
    before = await app.store.get_presence(OWNER)
    await openers.maybe(now())
    assert len(app.script.requests) == 1 and not app.bot.of("send")
    assert await app.store.get_presence(OWNER) == before

    now.advance(hours=3)
    await openers.maybe(now())
    assert len(app.bot.of("send", OWNER)) == 1
    habits = parse_habits("")
    state, until = app.dispatch.presence.peek(await app.store.get_presence(OWNER), habits)
    assert state == "online" and until > now()


async def test_openers_never_use_other_chat_if_owner_missing(make_app):
    app = make_app(owner_id=None)
    await online(app, GROUP)
    openers, now = always_try(app)
    await openers.maybe(now())
    assert not app.script.requests and not app.bot.of("send")


async def test_opener_model_runs_without_turn_lock_and_discards_when_owner_writes(make_app):
    app = make_app()
    openers, now = always_try(app)

    async def respond(request):
        assert not app.locks[OWNER].locked()
        await record(app, 100, minutes_ago=0)
        return completion(FINAL, {"cost": 0.01})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        await openers.maybe(now())

    assert not app.bot.of("send", OWNER)
    assert usage_rows(app)[-1][0] == "chat"
    assert usage_rows(app)[-1][3] == OWNER


async def test_opener_records_partial_delivery(make_app):
    app = make_app(contents=('{"bubbles": [{"text": "one"}, {"text": "two"}]}',))
    openers, now = always_try(app)
    original = app.bot.send_message

    async def send(chat_id, text, **kwargs):
        if text == "two":
            raise RuntimeError("delivery failed")
        return await original(chat_id, text, **kwargs)

    app.bot.send_message = send
    await openers.maybe(now())
    [first] = await app.store.get_recent_chat_window(OWNER)
    assert first.text == "one"
    assert await app.store.kv_get("opener:last_msg_id") == str(first.msg_id)


async def usual_hour(app, chat_id, *, minutes_ago=180, msg_id=100):
    """The talk before `msg_id` that makes now a natural moment for a group: 20 messages at this hour over ten days
    and two more today."""
    ages = [day * 24 * 60 + extra for day in range(10, 0, -1) for extra in (10, 0)]
    for offset, age in enumerate([*ages, minutes_ago + 10, minutes_ago + 5]):
        # below every id a test gives its own messages, and rising with time
        await record(app, msg_id * 30 + offset - 1_000_000, chat_id=chat_id, minutes_ago=age)


async def ready_chat(app, chat_id, *, minutes_ago=180, msg_id=100):
    await online(app, chat_id)
    if chat_id == GROUP:
        await usual_hour(app, chat_id, minutes_ago=minutes_ago, msg_id=msg_id)
    await record(app, msg_id, chat_id=chat_id, minutes_ago=minutes_ago)
    await app.store.mark_chat_read(chat_id, msg_id)


def group_permissions(app, monkeypatch, *, status="member", may_send=True):
    async def get_chat_member(chat_id, user_id, **options):
        assert not app.locks[chat_id].locked()
        return SimpleNamespace(status=status, is_member=True, can_send_messages=may_send)

    async def get_chat(chat_id, **options):
        assert not app.locks[chat_id].locked()
        return SimpleNamespace(type="supergroup", permissions=SimpleNamespace(can_send_messages=may_send))

    monkeypatch.setattr(app.bot, "get_chat_member", get_chat_member, raising=False)
    monkeypatch.setattr(app.bot, "get_chat", get_chat, raising=False)


@pytest.mark.parametrize(("chat_id", "setting", "minutes"), [(FRIEND, "friends", 45), (GROUP, "groups", 180)])
@pytest.mark.parametrize("reason", ["eligible", "recent", "offline", "sleep", "left", "pending", "unread"])
async def test_non_owner_opener_eligibility(make_app, monkeypatch, chat_id, setting, minutes, reason):
    app = make_app()
    openers, now = always_try(app, **{setting: True})
    group_permissions(app, monkeypatch)
    await ready_chat(app, chat_id, minutes_ago=minutes - (reason == "recent"))
    other = GROUP if chat_id == FRIEND else FRIEND
    await ready_chat(app, other)
    if reason == "offline":  # the session ended long ago: no deadlines left, as a chat looks hours later
        await app.store.set_presence(
            chat_id, is_sleeping=False, sleep_until=None, is_offline=True, offline_until=None, online_until=None,
        )
    elif reason == "sleep":
        await app.dispatch.presence.sleep(chat_id, parse_habits(""))
    elif reason in ("left", "pending"):
        await app.store.set_chat_auth_status(chat_id, "left" if reason == "left" else "pending_approval")
    elif reason == "unread":
        await record(app, 101, chat_id=chat_id, minutes_ago=minutes)

    await openers.maybe(now())

    # An online session lasts minutes, far shorter than the quiet stretch, so offline is the usual case: the opener
    # brings Dom online. Asleep never opens.
    expected = int(reason in ("eligible", "offline"))
    assert len(app.script.requests) == len(app.bot.of("send", chat_id)) == expected
    assert app.bot.of("send", other) == app.bot.of("send", OWNER) == []
    if reason == "offline":
        state, _ = app.dispatch.presence.peek(await app.store.get_presence(chat_id), parse_habits(""))
        assert state == "online"


@pytest.mark.parametrize("status", ["member", "restricted", "left"])
async def test_group_opener_checks_telegram_send_permissions(make_app, monkeypatch, status):
    app = make_app()
    openers, now = always_try(app, groups=True)
    await ready_chat(app, GROUP)
    group_permissions(app, monkeypatch, status=status, may_send=False)
    await openers.maybe(now())
    assert not app.script.requests and not app.bot.of("send")


async def test_opener_caps_and_spacing_are_per_chat(make_app, monkeypatch):
    app = make_app(contents=(FINAL, NO_RESPONSE, FINAL, FINAL))
    group_permissions(app, monkeypatch)
    openers, now = always_try(app, groups=True, friends=True, max_per_day=1)
    await ready_chat(app, GROUP)
    await ready_chat(app, FRIEND)
    await openers.maybe(now())  # group sends
    await openers.maybe(now())  # friend passes
    assert await app.store.kv_get(f"opener:sent:{GROUP}") == f"{openers._day(now())}/1"
    assert await app.store.kv_get(f"opener:sent:{FRIEND}") is None

    await openers.maybe(now())  # wrap the cursor
    await openers.maybe(now())  # friend's attempt spacing still applies
    assert len(app.script.requests) == 2

    now.advance(hours=3)
    app.bot._next_id = 6000
    await ready_chat(app, GROUP, msg_id=6000)
    await ready_chat(app, FRIEND)
    await openers.maybe(now())
    assert len(app.bot.of("send", GROUP)) == len(app.bot.of("send", FRIEND)) == 1
    assert len(app.script.requests) == 3

    now.advance(days=1)
    await ready_chat(app, GROUP, msg_id=6100)
    await openers.maybe(now())  # wrap at the end of the page
    await openers.maybe(now())
    assert len(app.bot.of("send", GROUP)) == 2


async def test_friend_opener_uses_friend_scope_and_attributes_spend(make_app):
    app = make_app()
    openers, now = always_try(app, enabled=True, friends=True)
    await ready_chat(app, FRIEND)
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "Confidential owner preference")
    prompts = []

    def respond(request):
        assert not app.locks[FRIEND].locked()
        prompts.append(request.content.decode())
        return completion(FINAL, {"cost": 0.01})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        await openers.maybe(now())

    owner_prompt, friend_prompt = prompts
    assert "Confidential owner preference" in owner_prompt
    assert "Confidential owner preference" not in friend_prompt
    assert "book chat" in friend_prompt and "(friend_dm)" in friend_prompt
    assert usage_rows(app)[-1][3] == FRIEND
    assert len(app.bot.of("send", FRIEND)) == 1


async def test_non_owner_opener_obeys_spend_cap(make_app):
    app = make_app()
    openers, now = always_try(app, friends=True)
    await ready_chat(app, FRIEND)
    app.config = app.config.model_copy(update={"daily_spend_cap_usd": 0.01})
    await app.store.record_usage(now().isoformat(), "chat", "model", "example.org", FRIEND, 0, 0, 0.01, 0)
    await openers.maybe(now())
    assert not app.script.requests and not app.bot.of("send", FRIEND)


async def test_group_opener_cancels_if_muted_during_compose(make_app, monkeypatch):
    app = make_app()
    openers, now = always_try(app, groups=True)
    await ready_chat(app, GROUP)
    group_permissions(app, monkeypatch)

    def respond(request):
        group_permissions(app, monkeypatch, status="restricted", may_send=False)
        return completion(FINAL, {"cost": 0.01})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = chat(http, app)
        await openers.maybe(now())
    assert not app.bot.of("send", GROUP)
    assert await app.store.kv_get(f"opener:sent:{GROUP}") is None


async def test_an_owner_opener_is_a_turn_dom_started_so_no_subscription_agent_serves_it(make_app, monkeypatch):
    from dom.usage import request_unprompted
    app = make_app()
    openers, now = always_try(app)
    seen = []
    real = app.dispatch._compose_turn

    async def spy(*args, **kwargs):
        seen.append(request_unprompted())
        return await real(*args, **kwargs)

    monkeypatch.setattr(app.dispatch, "_compose_turn", spy)
    await openers.maybe(now())
    assert seen == [True]


def _turn_off(app):
    app.config = app.config.model_copy(update={"openers": OpenersConfig(enabled=False)})


@pytest.mark.parametrize("pending", ["noticing", "nothing"])
async def test_openers_turned_off_while_dom_comes_online_send_nothing(make_app, pending):
    """The switch is read again right before each send: turned off while Dom comes online, the noticing card or the
    composed opener he was about to send never goes out."""
    app = make_app(contents=(FINAL,))
    openers, now = always_try(app)
    if pending == "noticing":
        await app.store.create_noticings(now().date().isoformat(), [{
            "kind": "idea", "title": "Other", "body": "Something else", "action_kind": "chat",
            "action_payload_json": "{}", "source_kind": "memory", "source_chat_id": None, "source_msg_id": None,
            "source_label": "Memory",
        }], now().isoformat())
    go_online = app.dispatch.presence.go_online

    async def then_off(*args, **kwargs):
        await go_online(*args, **kwargs)
        _turn_off(app)

    app.dispatch.presence.go_online = then_off
    await openers.maybe(now())
    assert app.bot.of("send", OWNER) == []


async def test_openers_turned_off_between_bubbles_stop_the_rest(make_app):
    app = make_app(contents=(json.dumps({"bubbles": [{"text": "hey"}, {"text": "you around?"}]}),))
    openers, now = always_try(app)
    send = app.bot.send_message

    async def then_off(*args, **kwargs):
        sent = await send(*args, **kwargs)
        _turn_off(app)
        return sent

    app.bot.send_message = then_off
    await openers.maybe(now())
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["hey"]


@pytest.mark.parametrize("chat_id", [OWNER, FRIEND, GROUP])
async def test_dom_sending_another_message_is_not_an_answer_to_his_opener(make_app, monkeypatch, chat_id):
    app = make_app()
    await ready_chat(app, chat_id, msg_id=90, minutes_ago=400)
    openers, now = always_try(app, enabled=chat_id == OWNER, friends=chat_id == FRIEND, groups=chat_id == GROUP)
    group_permissions(app, monkeypatch)
    key = "opener:last_msg_id" + ("" if chat_id == OWNER else f":{chat_id}")
    await record(app, 100, chat_id=chat_id, role="assistant", minutes_ago=300)
    await app.store.kv_set(key, "100")
    await record(app, 101, chat_id=chat_id, role="assistant", minutes_ago=240)
    await openers.maybe(now())
    assert not app.script.requests
    assert not app.bot.of("send")
    assert await app.store.kv_get(key) == "100"

    # A later human turn, even followed by another routine message, leaves room for initiative.
    await record(app, 102, chat_id=chat_id, minutes_ago=210)
    await app.store.mark_chat_read(chat_id, 102)
    await record(app, 103, chat_id=chat_id, role="assistant", minutes_ago=190)
    await openers.maybe(now())
    [request] = turn_requests(app)
    assert "even without a reply" in request["messages"][1]["content"]
    assert len(app.bot.of("send", chat_id)) == 1


async def test_declining_a_second_social_opener_does_not_cancel_an_invited_goal_checkin(make_app):
    app = make_app()
    openers, now = always_try(app, enabled=True)
    goal = await app.goals.create("Learn pottery", category="interests", check_in_rhythm="daily")
    now.advance(days=1)
    await record(app, 100, role="assistant", minutes_ago=300)
    await app.store.kv_set("opener:last_msg_id", "100")
    await record(app, 101, role="assistant", minutes_ago=240)
    await openers.maybe(now())
    [request] = app.script.requests
    assert not request.get("tools")
    assert "<goal_checkin>" in request["messages"][1]["content"]
    assert (await app.goals.get(goal["id"]))["last_checkin_at"] is not None


class Jev:
    """Scripted decisions: `answers` by question key (a prefix ending in "_" answers every key it starts); any other
    key has no answer."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        return {key: self.answers.get(key) or next(
            (answer for prefix, answer in self.answers.items() if prefix.endswith("_") and key.startswith(prefix)),
            None,
        ) for key in questions}


CHECK_IN = json.dumps({"bubbles": [{"text": "Survived the afternoon yet?"}]})


def substance(choice, confidence):
    return {"type": "choice", "choice": choice, "confidence": confidence}


async def opener_steps(app):
    [row] = [row for row in await app.store.recent_turns() if row["chat_id"] == str(OWNER)]
    return [step for step in json.loads(row["trace"]) if "@" not in step], row


async def test_an_opener_with_nothing_real_to_say_is_dropped(make_app):
    """Bench baseline (composed.opener-nothing): "Survived the afternoon yet?" went out with nothing behind it. Jev
    reads the composed opener; a sure "empty" drops it, and the turn says why for turn_report."""
    from dom.openers import NOTHING_REAL

    app = make_app(contents=(CHECK_IN,))
    await record(app, 100, minutes_ago=360)
    await app.store.mark_chat_read(OWNER, 100)
    app.dispatch.jev = jev = Jev(substance=substance("empty", 0.9))
    openers, now = always_try(app)
    await openers.maybe(now())
    assert app.bot.of("send", OWNER) == []
    assert await app.store.kv_get("opener:last_msg_id") is None and await app.store.kv_get("opener:sent") is None
    [(state, questions)] = jev.calls
    assert "Survived the afternoon yet?" in state and "book chat" in state  # the opener and what came before
    assert set(questions["substance"]["criteria"]) == {"plan", "new", "rehash", "silence", "empty"}
    steps, row = await opener_steps(app)
    assert NOTHING_REAL in steps and row["outcome"] == "Stayed quiet"


@pytest.mark.parametrize("answer", [
    substance("new", 0.9), substance("empty", 0.5), substance("rehash", 0.6), None,
], ids=["new", "unsure empty", "unsure rehash", "no answer"])
async def test_in_a_dm_an_opener_goes_unless_jev_is_sure_it_should_not(make_app, answer):
    app = make_app(contents=(CHECK_IN,))
    app.dispatch.jev = Jev(substance=answer)
    openers, now = always_try(app)
    await openers.maybe(now())
    assert len(app.bot.of("send", OWNER)) == 1
    steps, _ = await opener_steps(app)
    assert "Opener dropped: nothing real" not in steps


async def test_an_opener_goes_as_before_when_jev_is_down(make_app):
    from dom.jev import JevUnavailable

    class Down:
        async def decide(self, state, questions):
            raise JevUnavailable("down", transport=True)

    app = make_app(contents=(CHECK_IN,))
    app.dispatch.jev = Down()
    openers, now = always_try(app)
    await openers.maybe(now())
    assert len(app.bot.of("send", OWNER)) == 1


async def test_a_goal_check_in_is_not_asked_about(make_app):
    """A goal check-in is about the owner's goal by design: Jev is not asked whether it says something."""
    app = make_app(contents=(json.dumps({"bubbles": [{"text": "how's the 5k training going?"}]}),))
    app.dispatch.jev = jev = Jev(substance=substance("empty", 0.99))
    await app.goals.create("Run a 5k", check_in_rhythm="weekly")
    app.dispatch.now.advance(days=8)
    openers, now = always_try(app)
    await openers.maybe(now())
    assert jev.calls == [] and len(app.bot.of("send", OWNER)) == 1


# ---- when a group is opened at all -------------------------------------------------------------------------------

PLAN_OPENER = json.dumps({"bubbles": [{"text": "board games tonight, still on for eight?"}]})


def split(**chances):
    """An answer with each choice's probability, as Jev gives them."""
    best = max(chances, key=chances.get)
    return {"type": "choice", "choice": best, "confidence": chances[best] - 0.05, "probabilities": chances}


async def group_app(make_app, monkeypatch, *, answer=None, contents=(PLAN_OPENER,), jev=True, usual=True):
    """A quiet group, its last message three hours old; `usual` seeds the talk that makes now a natural moment."""
    app = make_app(contents=contents)
    group_permissions(app, monkeypatch)
    openers, now = always_try(app, groups=True)
    if usual:
        await ready_chat(app, GROUP)
    else:
        await online(app, GROUP)
        await record(app, 100, chat_id=GROUP, minutes_ago=180)
        await app.store.mark_chat_read(GROUP, 100)
    if jev:
        app.dispatch.jev = Jev(substance=answer)
    return app, openers, now


async def group_steps(app):
    return [step for row in await app.store.recent_turns() if row["chat_id"] == str(GROUP)
            for step in json.loads(row["trace"]) if step.startswith("Opener dropped")]


def note_of(app):
    return turn_requests(app)[0]["messages"][1]["content"]


async def test_at_a_usual_hour_in_a_lively_group_something_new_goes(make_app, monkeypatch):
    app, openers, now = await group_app(make_app, monkeypatch, answer=substance("new", 0.9))
    await openers.maybe(now())
    assert len(app.bot.of("send", GROUP)) == 1
    assert "write only about a dated plan" not in note_of(app)


@pytest.mark.parametrize(("answer", "step"), [
    (substance("plan", 0.9), None),
    (substance("new", 0.9), "Opener dropped: not a plan, at a quiet time"),
    (substance("rehash", 0.9), "Opener dropped: old talk again"),
    (split(plan=0.45, new=0.5, empty=0.05), "Opener dropped: not a plan, at a quiet time"),
], ids=["plan", "new", "rehash", "plan or new"])
async def test_outside_the_usual_hours_only_a_plan_goes(make_app, monkeypatch, answer, step):
    app, openers, now = await group_app(make_app, monkeypatch, answer=answer, usual=False)
    await openers.maybe(now())
    assert "write only about a dated plan" in note_of(app)
    assert len(app.bot.of("send", GROUP)) == (step is None)
    assert await group_steps(app) == ([] if step is None else [step])


async def test_without_jev_a_group_is_not_opened_outside_its_usual_hours(make_app, monkeypatch):
    app, openers, now = await group_app(make_app, monkeypatch, jev=False, usual=False)
    await openers.maybe(now())
    assert app.script.requests == [] and app.bot.of("send", GROUP) == []
    assert await app.store.kv_get(f"opener:last_attempt:{GROUP}") is None  # nothing was tried: the next hour may do


async def test_without_jev_a_group_at_its_usual_hour_is_opened_as_before(make_app, monkeypatch):
    app, openers, now = await group_app(make_app, monkeypatch, jev=False)
    await openers.maybe(now())
    assert len(app.bot.of("send", GROUP)) == 1


@pytest.mark.parametrize(("answer", "step"), [
    (split(plan=0.35, new=0.35, rehash=0.3), None),  # neither alone, together clearly
    (split(plan=0.3, new=0.25, rehash=0.25, empty=0.2), "Opener dropped: not clearly worth it"),
    (substance("rehash", 0.5), "Opener dropped: old talk again"),
    (substance("silence", 0.9), "Opener dropped: about the quiet"),
    (substance("empty", 0.9), "Opener dropped: nothing real"),
    (None, "Opener dropped: could not check it"),
], ids=["plan and new", "split", "rehash", "silence", "empty", "no answer"])
async def test_a_group_opener_has_to_be_clearly_worth_sending(make_app, monkeypatch, answer, step):
    app, openers, now = await group_app(make_app, monkeypatch, answer=answer)
    await openers.maybe(now())
    assert len(app.bot.of("send", GROUP)) == (step is None)
    assert await group_steps(app) == ([] if step is None else [step])


async def test_with_jev_down_a_group_opener_waits(make_app, monkeypatch):
    from dom.jev import JevUnavailable

    class Down:
        async def decide(self, state, questions):
            raise JevUnavailable("down", transport=True)

    app, openers, now = await group_app(make_app, monkeypatch, jev=False)
    app.dispatch.jev = Down()
    await openers.maybe(now())
    assert app.bot.of("send", GROUP) == []
    assert await group_steps(app) == ["Opener dropped: could not check it"]


async def test_a_sticker_alone_is_not_sent_to_a_group_jev_judges(make_app):
    from dom.actions import Actions
    from dom.openers import NOTHING_REAL

    app = make_app()
    app.dispatch.jev = jev = Jev(substance=substance("new", 0.9))

    async def allowed():
        return True

    why = await app.dispatch.openers._not_worth_it(
        GROUP, "group", None, [], Actions(bubbles=[], sticker="wave"), allowed, [], True,
    )
    assert why == NOTHING_REAL and jev.calls == []


@pytest.mark.parametrize(("choice", "step"), [
    ("rehash", "Opener dropped: old talk again"), ("silence", "Opener dropped: about the quiet"),
])
async def test_in_a_dm_a_sure_rehash_or_silence_remark_is_dropped(make_app, choice, step):
    app = make_app(contents=(CHECK_IN,))
    app.dispatch.jev = Jev(substance=substance(choice, 0.9))
    openers, now = always_try(app)
    await openers.maybe(now())
    assert app.bot.of("send", OWNER) == []
    steps, _ = await opener_steps(app)
    assert step in steps


async def test_in_a_dm_the_chances_of_every_reason_to_drop_count_together(make_app):
    app = make_app(contents=(CHECK_IN,))
    app.dispatch.jev = Jev(substance=split(rehash=0.4, silence=0.35, new=0.25))
    openers, now = always_try(app)
    await openers.maybe(now())
    assert app.bot.of("send", OWNER) == []


async def test_jev_reads_who_wrote_what_and_how_long_ago(make_app):
    app = make_app(contents=(CHECK_IN,))
    for n in range(25):
        await record(app, 100 + n, minutes_ago=600 - n, role="assistant" if n == 23 else "user")
    await app.store.mark_chat_read(OWNER, 124)
    app.dispatch.jev = jev = Jev(substance=substance("new", 0.9))
    openers, now = always_try(app)
    await openers.maybe(now())
    [(state, _)] = jev.calls
    assert state.count("<msg ") == 20
    assert '<msg from="them" sent="9 h ago">' in state and '<msg from="dom" sent="9 h ago">' in state
    assert "<quiet_for>9 h</quiet_for>" in state and "<now>Thu 1 Jan 2026, 12:00</now>" in state


def test_ages_read_in_plain_words():
    from dom.openers import _span

    assert [_span(timedelta(minutes=m)) for m in (0, 59, 60, 47 * 60, 48 * 60)] == [
        "0 min", "59 min", "1 h", "47 h", "2 days"]


async def test_the_note_keeps_him_off_talk_that_has_ended(make_app):
    app = make_app()
    openers, now = always_try(app)
    await openers.maybe(now())
    note = note_of(app)
    assert "Never go back to talk that has ended" in note and "Never say the chat is quiet" in note
    assert "invited you to come back to" in note


# ---- counting a group's talk -------------------------------------------------------------------------------------


async def counted(app, at, *, msg_id, **fields):
    row = {"chat_id": str(GROUP), "msg_id": msg_id, "role": "user", "is_bot": False, "sender_user_id": FRIEND,
           "visibility_scope": app.store.visibility_for(GROUP), "text": "hi", "created_at": at.isoformat()}
    await app.store.record_new_message(StoredMessage(**{**row, **fields}))


@pytest.mark.parametrize(("zone", "near"), [("UTC", 1), ("Asia/Singapore", 1)])
async def test_the_usual_hour_is_the_owners_and_wraps_midnight(make_app, zone, near):
    from zoneinfo import ZoneInfo

    app = make_app()
    app.config = app.config.model_copy(update={"timezone": zone})
    tz = ZoneInfo(zone)
    now = datetime(2026, 3, 10, 0, 30, tzinfo=tz)  # just past midnight, the owner's time
    await counted(app, datetime(2026, 3, 8, 23, 10, tzinfo=tz).astimezone(timezone.utc), msg_id=1)  # the hour before
    await counted(app, datetime(2026, 3, 8, 22, 50, tzinfo=tz).astimezone(timezone.utc), msg_id=2)  # two before
    total, today, around = await app.dispatch.openers._activity(GROUP, now.astimezone(timezone.utc))
    assert (total, today, around) == (2, 0, near)


async def test_only_people_talking_counts(make_app):
    app = make_app()
    now = app.dispatch.now()
    await counted(app, now - timedelta(hours=1), msg_id=1)
    await counted(app, now - timedelta(hours=1), msg_id=2, is_bot=True)
    await counted(app, now - timedelta(hours=1), msg_id=3, role="assistant", is_bot=True)
    await counted(app, now - timedelta(hours=1), msg_id=4, is_command=True)
    await counted(app, now - timedelta(hours=1), msg_id=5)
    await counted(app, now - timedelta(days=15), msg_id=6)
    app.store._conn.execute("UPDATE messages SET is_deleted = 1 WHERE msg_id = 5")
    app.store._conn.commit()
    assert await app.dispatch.openers._activity(GROUP, now) == (1, 1, 1)


@pytest.mark.parametrize(("total", "today", "around", "natural"), [
    (20, 3, 1, True), (19, 3, 19, False), (40, 2, 40, False), (41, 3, 2, False), (40, 3, 2, True),
])
async def test_what_makes_a_natural_moment(make_app, monkeypatch, total, today, around, natural):
    app = make_app()

    async def activity(*args):
        return total, today, around

    monkeypatch.setattr(app.store, "group_activity", activity)
    assert await app.dispatch.openers._natural(GROUP, app.dispatch.now()) is natural


async def test_counting_a_group_uses_the_time_index(make_app):
    app = make_app()
    seen = []
    app.store._conn.set_trace_callback(seen.append)
    await app.dispatch.openers._activity(GROUP, app.dispatch.now())
    app.store._conn.set_trace_callback(None)
    [query] = [sql for sql in seen if "FROM messages" in sql]
    plan = " ".join(row[3] for row in app.store._conn.execute(f"EXPLAIN QUERY PLAN {query}"))
    assert "idx_messages_chat_created" in plan


async def test_jev_also_reads_his_own_lines_a_groups_prompt_leaves_out(make_app):
    from dom.actions import Actions

    app = make_app()
    app.dispatch.jev = jev = Jev(substance=substance("new", 0.9))

    async def allowed():
        return True

    trimmed = StoredMessage(
        chat_id=str(GROUP), msg_id=1, role="assistant", is_bot=True, text="the market opens at nine",
        visibility_scope=app.store.visibility_for(GROUP), created_at=app.dispatch.now().isoformat(), prompt_hidden=True,
    )
    await app.dispatch.openers._not_worth_it(
        GROUP, "group", None, [trimmed], Actions(bubbles=[{"text": "market at nine!"}]), allowed, [], True,
    )
    [(state, _)] = jev.calls
    assert "the market opens at nine" in state
