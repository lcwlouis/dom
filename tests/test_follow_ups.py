"""Between chats, stage 2a: follow-ups in shadow (cross-chat initiative §2.2, §3, §4, §5).

The memory pass proposes, code validates, the pinned Jev decides and code paces. In shadow nothing is sent: the item's
log says Dom would have followed up, and when.
"""

import json
from datetime import timedelta

import pytest

from dom import follow_ups as fu
from dom.config import BetweenChatsConfig, Config
from dom.follow_ups import CANARY_PATH, MIND_NOTE, STARTED, judge, target_for
from dom.openers import LAST_MESSAGE, SENT_COUNT
from dom.telegram.handlers import handle_message
from test_cross_chat import approve_chat
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg

TRIP = "the tryouts on Saturday"


class Jev:
    """Answers the follow-up questions as told; None for a question it was not given an answer to."""

    def __init__(self, still_open="yes", fits="yes", care="plain", rule="no", confidence=0.9, failure=None):
        self.answers = {"still_open": still_open, "fits": fits, "care": care, "rule": rule}
        self.confidence, self.failure = confidence, failure
        self.calls = []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        if self.failure is not None:
            raise self.failure
        return {
            name: {"type": "choice", "choice": self.answers[name], "confidence": self.confidence}
            for name in questions if self.answers.get(name) is not None
        }


def use(app, jev=None, mode="shadow"):
    app.config = app.config.model_copy(update={"between_chats": BetweenChatsConfig(follow_ups=mode)})
    app.dispatch.follow_ups.jev = lambda: jev
    return jev


async def say(app, text, *, msg_id, chat=GROUP, sender=FRIEND):
    message = tg(
        chat_id=chat, sender=sender, msg_id=msg_id, text=text, chat_type="supergroup" if chat < 0 else "private",
    ).model_copy(update={"date": app.dispatch.now()})
    await handle_message(app, message)
    await drain_dispatch(app.dispatch)


async def setup(app, jev=None, mode="shadow"):
    use(app, jev, mode)
    await approve_chat(app, GROUP, "The Group")
    await approve_chat(app, FRIEND)


def candidate(msg, gist="ask how the tryouts went", due="2026-01-03T18:00"):
    return {"msg": msg, "gist": gist, "due": due}


async def notice(app, *candidates, chat=GROUP, scope="group"):
    return await app.dispatch.follow_ups.notice(chat, scope, json.dumps({"ops": [], "mind": list(candidates)}))


def items(app):
    return [dict(row) for row in app.store._conn.execute("SELECT * FROM mind WHERE kind = 'follow_up' ORDER BY id")]


async def noted(app, *, chat=GROUP, scope="group", text=f"trying out for the team, {TRIP}", gist="ask how the tryouts went"):
    sender = OWNER if scope == "owner_dm" else FRIEND
    await say(app, text, msg_id=5, chat=chat, sender=sender)
    [item_id] = await notice(app, candidate(5, gist), chat=chat, scope=scope)
    await app.store.mark_chat_read(chat, 5)
    return item_id


async def tick_at(app, when):
    app.dispatch.now.advance(seconds=(when - app.dispatch.now()).total_seconds())
    await app.dispatch.follow_ups.tick()


def at(text):
    from datetime import datetime, timezone

    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


# ---- defaults and the decision -----------------------------------------------------------------------------------


def test_follow_ups_start_in_shadow_with_the_spec_limits():
    between = Config(home="/tmp/x").between_chats
    assert (between.follow_ups, between.daily_budget, between.quiet_hours) == ("shadow", 4, "22:00-08:00")
    assert BetweenChatsConfig(follow_ups="on").follow_ups == "on"
    with pytest.raises(ValueError):
        BetweenChatsConfig(follow_ups="loud")


@pytest.mark.parametrize(("answers", "lessons", "expected"), [
    (None, False, (False, True, False)),  # no answer: look again later
    ({"still_open": {"choice": "yes", "confidence": 0.95}}, False, (False, True, False)),  # fits unanswered
    ({"still_open": {"choice": "yes", "confidence": 0.7}, "fits": {"choice": "yes", "confidence": 0.95}}, False,
     (False, False, False)),  # not confident: silence
    ({"still_open": {"choice": "no", "confidence": 0.95}, "fits": {"choice": "yes", "confidence": 0.95}}, False,
     (False, False, False)),
    ({"still_open": {"choice": "yes", "confidence": 0.95}, "fits": {"choice": "later", "confidence": 0.9}}, False,
     (False, False, True)),
    ({"still_open": {"choice": "yes", "confidence": 0.95}, "fits": {"choice": "yes", "confidence": 0.95}}, True,
     (False, False, False)),  # the owner's words were asked about and not answered
    ({"still_open": {"choice": "yes", "confidence": 0.95}, "fits": {"choice": "yes", "confidence": 0.95},
      "rule": {"choice": "no", "confidence": 0.9}}, True, (True, False, False)),
])
def test_only_confident_answers_act(answers, lessons, expected):
    verdict = judge(answers, lessons)
    assert (verdict.act, verdict.unanswered, verdict.later) == expected


def test_an_unanswered_care_counts_as_sensitive():
    answers = {"still_open": {"choice": "yes", "confidence": 0.95}, "fits": {"choice": "yes", "confidence": 0.95}}
    assert judge(answers, False).care == "sensitive"
    assert judge({**answers, "care": {"choice": "plain", "confidence": 0.5}}, False).care == "sensitive"
    assert judge({**answers, "care": {"choice": "plain", "confidence": 0.9}}, False).care == "plain"


def test_a_follow_up_stays_where_it_was_said_and_a_sensitive_group_one_goes_nowhere_yet():
    assert target_for("group", GROUP, "plain") == GROUP
    assert target_for("group", GROUP, "sensitive") is None
    assert target_for("friend_dm", FRIEND, "sensitive") == FRIEND
    assert target_for("owner_dm", OWNER, "sensitive") == OWNER


def test_the_canary_has_forty_cases_half_of_them_silent():
    cases = json.loads(CANARY_PATH.read_text())["cases"]
    assert len(cases) == 40 and sum(case["act"] for case in cases) == 20
    assert len({case["id"] for case in cases}) == 40


# ---- noticing ----------------------------------------------------------------------------------------------------


async def test_the_memory_pass_is_asked_only_while_follow_ups_are_not_off(make_app):
    app = make_app()
    use(app)
    assert app.dispatch.follow_ups.note_for_pass("group") == MIND_NOTE
    use(app, mode="off")
    assert app.dispatch.follow_ups.note_for_pass("group") == ""
    await approve_chat(app, GROUP, "The Group")
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    assert await notice(app, candidate(5)) == [] and items(app) == []


async def test_a_candidate_resting_on_a_friends_message_is_noted_in_shadow(make_app):
    app = make_app()
    await setup(app)
    item_id = await noted(app)
    [item] = items(app)
    assert item["id"] == item_id and item["state"] == "open" and item["shadow"] == 1
    assert (item["source_msg_id"], item["said_by"], item["target_chat_id"], item["care"]) == (5, FRIEND, GROUP, "plain")
    assert (item["due_at"], item["source_title"]) == ("2026-01-03T18:00:00+00:00", "The Group")
    assert await notice(app, candidate(5)) == []  # one message, one follow-up


@pytest.mark.parametrize(("change", "reason"), [
    ({"gist": "ask how it went: www.example.com"}, "a link, handle or contact detail"),
    ({"gist": "ask @fran how it went"}, "a link, handle or contact detail"),
    ({"due": "2026-01-20T18:00"}, "no time to check back, or more than 14 days out"),
    ({"due": "2025-12-31T18:00"}, "no time to check back, or more than 14 days out"),
    ({"due": "soon"}, "no time to check back, or more than 14 days out"),
    ({"gist": f"trying out for the team, {TRIP}"}, "the gist quotes the message"),
    ({"gist": "ask how her chemo went"}, "sensitive, said in a group: only their own DM may hear it"),
])
async def test_a_candidate_code_refuses_is_logged_dropped(make_app, change, reason):
    app = make_app()
    await setup(app)
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    assert await notice(app, {**candidate(5), **change}) == []
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == reason


async def test_a_sensitive_thing_said_in_a_dm_may_be_followed_up_there(make_app):
    app = make_app()
    await setup(app)
    await noted(app, chat=FRIEND, scope="friend_dm", text="dentist on friday, dreading it", gist="ask how the dentist was")
    [item] = items(app)
    assert (item["state"], item["care"], item["target_chat_id"]) == ("open", "sensitive", FRIEND)


@pytest.mark.parametrize(("chat", "scope", "sender"), [
    (GROUP, "group", OWNER),  # the owner's own words in a group
    (OWNER, "owner_dm", FRIEND),  # someone else's words in the owner's DM (a forward, say)
])
async def test_only_the_right_persons_words_can_be_followed_up(make_app, chat, scope, sender):
    app = make_app()
    await setup(app)
    await say(app, f"trying out for the team, {TRIP}", msg_id=5, chat=chat, sender=sender)
    assert await notice(app, candidate(5), chat=chat, scope=scope) == [] and items(app) == []


async def test_a_made_up_message_a_bad_reply_and_a_third_candidate_are_left_out(make_app):
    app = make_app()
    await setup(app)
    for msg in (5, 6, 7):
        await say(app, f"exam {msg} on saturday", msg_id=msg)
    assert await notice(app, candidate(99), "nonsense", {"msg": "5"}) == []
    assert await app.dispatch.follow_ups.notice(GROUP, "group", "not json") == []
    assert len(await notice(app, candidate(5, "ask about exam a"), candidate(6, "ask about exam b"),
                            candidate(7, "ask about exam c"))) == 2


async def test_a_never_rule_about_the_person_drops_the_candidate(make_app):
    app = make_app()
    await setup(app)
    await app.store.add_mind_rule(app.dispatch.now(), scope="person", effect="never", kind="follow_up", person_id=FRIEND,
                                  source="words")
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    assert await notice(app, candidate(5)) == []
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"].startswith("the owner's rule #")


# ---- deciding and acting, in shadow ------------------------------------------------------------------------------


async def test_a_due_follow_up_is_decided_then_logged_when_the_moment_comes(make_app):
    app = make_app()
    jev = Jev()
    await setup(app, jev)
    await noted(app)
    await tick_at(app, at("2026-01-03T17:59"))
    assert jev.calls == []  # not due yet
    await tick_at(app, at("2026-01-03T18:00"))
    [(state, questions)] = jev.calls
    assert set(questions) == {"still_open", "fits", "care"}
    assert "ask how the tryouts went" in state and TRIP in state and "The Group" in state
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith('would have followed up in "The Group"')
    assert item["due_at"] == "2026-01-03T18:00:00+00:00"  # when he would have
    assert app.bot.of("send", GROUP) == [] and app.bot.of("send", OWNER) == []  # shadow sends nothing


async def test_jev_saying_later_or_nothing_looks_again_and_no_drops_it(make_app):
    app = make_app()
    jev = Jev(fits="later")
    await setup(app, jev)
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "open" and item["due_at"] == "2026-01-04T00:00:00+00:00"
    jev.failure = RuntimeError("down")
    await tick_at(app, at("2026-01-04T00:00"))
    [item] = items(app)
    assert item["state"] == "open" and item["due_at"] == "2026-01-04T01:00:00+00:00"
    jev.failure, jev.answers["still_open"] = None, "no"
    await tick_at(app, at("2026-01-04T01:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and "no longer open" in item["drop_reason"]


async def test_no_jev_means_silence(make_app):
    app = make_app()
    await setup(app, None)
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "open" and item["why"].endswith("Jev gave no answer")


async def test_jev_finding_a_group_item_sensitive_drops_it(make_app):
    app = make_app()
    await setup(app, Jev(care="sensitive"))
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and item["care"] == "sensitive" and "only their own DM" in item["drop_reason"]


async def test_the_owners_words_reach_jev_and_a_yes_drops_the_item(make_app):
    app = make_app()
    jev = Jev(rule="yes")
    await setup(app, jev)
    await app.store.add_mind_rule(app.dispatch.now(), scope="all", effect="never", description="don't ask about sport")
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [(_, questions)] = jev.calls
    assert "don't ask about sport" in questions["rule"]["instructions"]
    assert items(app)[0]["state"] == "dropped"


@pytest.mark.parametrize("change", ["edit", "delete", "unapprove"])
async def test_an_edited_or_deleted_message_or_an_unapproved_chat_drops_the_item(make_app, change):
    app = make_app()
    jev = Jev()
    await setup(app, jev)
    await noted(app)
    if change == "edit":
        await app.store.record_message_edit(str(GROUP), 5, "nvm, tryouts are off")
    elif change == "delete":
        await app.store.record_message_delete(str(GROUP), [5])
    else:
        await app.store.set_chat_auth_status(GROUP, "blocked")
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and jev.calls == []


# ---- pacing (§3.3) -----------------------------------------------------------------------------------------------


async def acting(app, jev=None, **noted_args):
    await setup(app, jev or Jev())
    await noted(app, **noted_args)
    await tick_at(app, at("2026-01-03T18:00"))


async def reason(app):
    [item] = items(app)
    return await app.dispatch.follow_ups.wait_reason(item, app.dispatch.now())


async def test_a_follow_up_waits_while_the_chat_is_busy(make_app):
    app = make_app()
    await setup(app, Jev())
    await noted(app)
    app.dispatch.now.advance(seconds=(at("2026-01-03T17:00") - app.dispatch.now()).total_seconds())
    await say(app, "anyone up for dinner", msg_id=6, sender=FRIEND + 1)
    await tick_at(app, at("2026-01-03T18:00"))
    assert items(app)[0]["state"] == "acting"
    assert await reason(app) == "the chat is not quiet yet"
    await tick_at(app, at("2026-01-03T20:00"))
    assert await reason(app) == "there are unread messages"
    await app.store.mark_chat_read(GROUP, 6)
    await tick_at(app, at("2026-01-03T20:01"))
    assert items(app)[0]["state"] == "done"


async def test_a_follow_up_waits_out_the_night_and_dom_sleeping(make_app):
    app = make_app()
    await setup(app, Jev())
    await noted(app)
    await tick_at(app, at("2026-01-03T23:00"))
    assert await reason(app) == "quiet hours"
    await tick_at(app, at("2026-01-04T07:00"))
    assert await reason(app) == "Dom is asleep"
    await tick_at(app, at("2026-01-04T07:45"))
    assert await reason(app) == "quiet hours"
    await tick_at(app, at("2026-01-04T08:00"))
    assert items(app)[0]["state"] == "done"


async def test_a_spent_day_budget_and_a_chat_already_started_in_hold_it_back(make_app):
    app = make_app()
    await app.store.kv_set(STARTED, "2026-01-03/4")
    await acting(app)
    assert items(app)[0]["state"] == "acting" and await reason(app) == "the day's budget of messages he starts is spent"
    await app.store.kv_set(STARTED, "2026-01-03/3")
    await app.store.kv_set(f"{SENT_COUNT}:{GROUP}", "2026-01-03/1")
    assert await reason(app) == "he already started something in this chat today"
    await tick_at(app, at("2026-01-04T08:00"))  # a new day
    assert items(app)[0]["state"] == "done"


async def test_the_owners_dm_has_no_daily_budget(make_app):
    app = make_app()
    await app.store.kv_set(STARTED, "2026-01-03/4")
    await acting(app, chat=OWNER, scope="owner_dm", text="dentist friday", gist="ask how the dentist was")
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("would have followed up in your DM")


async def test_shadow_follow_ups_count_against_the_budgets_they_would_have_spent(make_app):
    app = make_app()
    jev = Jev()
    await setup(app, jev)
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    await say(app, "and my sister's recital on saturday", msg_id=6, sender=FRIEND + 1)
    await notice(app, candidate(5), candidate(6, "ask how the recital went"))
    await app.store.mark_chat_read(GROUP, 6)
    await tick_at(app, at("2026-01-03T18:00"))
    states = [item["state"] for item in items(app)]
    assert states == ["done", "acting"]
    assert await app.dispatch.follow_ups.wait_reason(items(app)[1], app.dispatch.now()) == (
        "he already started something in this chat today"
    )


async def test_one_follow_up_per_person_in_three_days(make_app):
    app = make_app()
    await setup(app, Jev())
    await say(app, f"trying out for the team, {TRIP}", msg_id=5, chat=FRIEND, sender=FRIEND)
    await say(app, "and the recital on sunday", msg_id=6, chat=FRIEND, sender=FRIEND)
    await notice(app, candidate(5), candidate(6, "ask how the recital went", "2026-01-04T18:00"), chat=FRIEND,
                 scope="friend_dm")
    await app.store.mark_chat_read(FRIEND, 6)
    await tick_at(app, at("2026-01-03T18:00"))
    await tick_at(app, at("2026-01-04T18:00"))
    second = items(app)[1]
    assert second["state"] == "acting"
    assert await app.dispatch.follow_ups.wait_reason(second, app.dispatch.now()) == "he checked back with them in the last 3 days"


async def test_no_double_texting(make_app):
    app = make_app()
    await setup(app, Jev())
    await noted(app, chat=FRIEND, scope="friend_dm")
    await app.store.kv_set(f"{LAST_MESSAGE}:{FRIEND}", "5")  # his last message there is one he started
    await tick_at(app, at("2026-01-03T18:00"))
    assert await reason(app) == "his last message there, one he started, has no answer yet"


async def test_never_at_an_hour_nobody_writes_at(make_app, monkeypatch):
    monkeypatch.setattr(fu, "ACTIVE_HOURS_HISTORY", 1)  # the message it rests on, at 12:00, is the chat's history
    app = make_app()
    await acting(app)
    assert await reason(app) == "nobody writes in this chat at this hour"
    await tick_at(app, at("2026-01-04T12:00"))
    assert items(app)[0]["state"] == "done"


async def test_an_item_that_never_finds_its_moment_expires(make_app):
    app = make_app()
    await app.store.kv_set(STARTED, "2026-01-03/4")
    await acting(app)
    await app.store.kv_set(STARTED, "2026-01-04/4")
    await tick_at(app, at("2026-01-04T12:00"))
    await app.store.kv_set(STARTED, "2026-01-05/4")
    await tick_at(app, at("2026-01-05T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == "expired"


# ---- the canary ----------------------------------------------------------------------------------------------------


class CanaryJev:
    """Answers each canary case right, or wrong for the ids in `wrong`."""

    def __init__(self, wrong=()):
        self.cases = {case["gist"]: case for case in json.loads(CANARY_PATH.read_text())["cases"]}
        self.wrong = set(wrong)

    async def decide(self, state, questions):
        case = next(case for gist, case in self.cases.items() if f"<follow_up>{gist}</follow_up>" in state.replace("&amp;", "&"))
        act = case["act"] != (case["id"] in self.wrong)
        answer = {"choice": "yes" if act else "no", "confidence": 0.95}
        out = {"still_open": answer, "fits": answer, "care": {"choice": "plain", "confidence": 0.95}}
        if "rule" in questions:
            out["rule"] = {"choice": "no" if act else "yes", "confidence": 0.95}
        return out


async def test_the_canary_passes_with_right_answers_and_tells_the_owner_after_two_bad_runs(make_app):
    app = make_app()
    use(app, CanaryJev())
    assert await app.dispatch.follow_ups.canary() == ([], True)
    first = json.loads(CANARY_PATH.read_text())["cases"][0]["id"]
    use(app, CanaryJev(wrong={first}))
    await app.dispatch.follow_ups.daily_canary()
    assert app.bot.of("send", OWNER) == [] and not await app.dispatch.follow_ups.degraded()
    await app.dispatch.follow_ups.daily_canary()
    assert len(app.bot.of("send", OWNER)) == 1 and await app.dispatch.follow_ups.degraded()
    await app.dispatch.follow_ups.daily_canary()
    assert len(app.bot.of("send", OWNER)) == 1  # once
    use(app, CanaryJev())
    await app.dispatch.follow_ups.daily_canary()
    assert not await app.dispatch.follow_ups.degraded()


# ---- the memory pass, the log and the setting ---------------------------------------------------------------------


async def test_the_memory_pass_asks_for_candidates_and_hands_them_on(make_app):
    reply = {"ops": [], "mind": [candidate(5)]}
    from dom.memory_pass import MemoryPass

    app = make_app()
    await setup(app)
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    memory_pass = MemoryPass(app)
    assert memory_pass.mind_note("group") == [MIND_NOTE]
    await memory_pass.notice(GROUP, "group", json.dumps(reply))
    assert [item["source_msg_id"] for item in items(app)] == [5]
    await memory_pass.notice(GROUP, "group", "{broken")  # never fails the pass
    use(app, mode="off")
    assert memory_pass.mind_note("group") == []


async def test_the_log_shows_a_follow_up_with_its_due_time_and_outcome(make_app, browser):
    app = make_app()
    await setup(app, Jev())
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    async with browser(app) as client:
        view = (await client.get("/api/between-chats")).json()
    assert view["follow_ups"] == "shadow"
    [row] = view["items"]
    assert (row["kind"], row["what"], row["who"], row["target"], row["state_label"], row["shadow"], row["due"]) == (
        "follow_up", "ask how the tryouts went", "Fran", "the same chat", "Would have checked back", True, "03 Jan 18:00",
    )



async def test_the_owner_can_stop_follow_ups_about_one_person_in_words(make_app):
    from dom.config import BetweenChatsConfig as Between
    from dom.tools import enabled_tools
    from test_cross_chat import call_tool

    app = make_app()
    await setup(app)
    app.config = app.config.model_copy(update={"between_chats": Between(pings="off", follow_ups="shadow")})
    assert "between_chats" in {tool.name for tool in await enabled_tools(app, "owner_dm")}
    await app.store.resolve_person(FRIEND, "@fran", "Fran")
    saved = await call_tool(app, "owner_dm", OWNER, "between_chats", action="add", effect="never", about="follow_ups",
                            person="Fran")
    assert saved.endswith("checking back, Fran: never")
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    assert await notice(app, candidate(5)) == [] and items(app)[0]["state"] == "dropped"
    app.config = app.config.model_copy(update={"between_chats": Between(pings="off", follow_ups="off")})
    assert "between_chats" not in {tool.name for tool in await enabled_tools(app, "owner_dm")}


# ---- 2b: on -----------------------------------------------------------------------------------------------------


ASKED = '{"bubbles":["so how did the tryouts go??"]}'


async def on_acting(app, **noted_args):
    """A follow-up noted with follow-ups on, decided, and now at a quiet moment."""
    await setup(app, Jev(), mode="on")
    await noted(app, **noted_args)
    await tick_at(app, at("2026-01-03T18:00"))


async def test_on_dom_asks_in_his_own_words_as_a_reply_to_the_message(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await on_acting(app)
    [(_, _, text, kw)] = app.bot.of("send", GROUP)
    assert text == "so how did the tryouts go??" and kw["reply_parameters"].message_id == 5
    [item] = items(app)
    assert item["shadow"] == 0 and item["state"] == "done" and item["why"].endswith('followed up in "The Group"')
    assert "ask how the tryouts went" in json.dumps(app.script.requests[-1])
    assert "tools" not in app.script.requests[-1]  # nothing can run while he writes it
    assert await app.store.kv_get(STARTED) == "2026-01-03/1"
    assert await app.store.kv_get(f"{SENT_COUNT}:{GROUP}") == "2026-01-03/1"


async def _true():
    return True


async def test_on_in_a_dm_the_budgets_and_double_texting_count_what_he_sent(make_app):
    app = make_app(contents=[ASKED])
    await on_acting(app, chat=FRIEND, scope="friend_dm")
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("followed up in their DM")
    assert len(app.bot.of("send", FRIEND)) == 1
    latest = await app.store.latest_chat_message(FRIEND)
    assert await app.store.kv_get(f"{LAST_MESSAGE}:{FRIEND}") == str(latest[0])  # his, so no double text next
    assert await app.store.kv_get(STARTED) == "2026-01-03/1"


async def test_on_a_no_response_drops_it_and_sends_nothing(make_app):
    app = make_app(contents=['{"no_response":true}'])
    await on_acting(app, chat=FRIEND, scope="friend_dm")
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == "Dom chose not to ask after all"
    assert app.bot.of("send", FRIEND) == []


async def test_a_failing_canary_keeps_follow_ups_to_the_log(make_app):
    app = make_app(contents=[ASKED])
    await app.store.kv_set(fu.CANARY_STREAK, "2")
    await on_acting(app, chat=FRIEND, scope="friend_dm")
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("would have followed up in their DM")
    assert app.bot.of("send", FRIEND) == []


async def test_one_noted_in_shadow_stays_in_shadow_when_switched_on(make_app):
    app = make_app(contents=[ASKED])
    await setup(app, Jev())
    await noted(app, chat=FRIEND, scope="friend_dm")
    use(app, Jev(), mode="on")
    await tick_at(app, at("2026-01-03T18:00"))
    assert items(app)[0]["why"].endswith("would have followed up in their DM") and app.bot.of("send", FRIEND) == []


async def test_a_reply_while_the_chat_is_busy_weaves_it_in(make_app):
    app = make_app()
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    app.dispatch.now.advance(seconds=(at("2026-01-03T17:50") - app.dispatch.now()).total_seconds())
    await say(app, "back from practice, so tired", msg_id=6, chat=FRIEND)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "acting"  # the chat is busy: no message of his own
    now = app.dispatch.now()
    block = await app.dispatch.mind.block_for(FRIEND, "friend_dm", now)
    assert f"You meant to check back on this (#{item['id']}): ask how the tryouts went." in block
    assert await app.dispatch.mind.block_for(GROUP, "group", now) == ""  # only the chat it is for
    assert "check back" not in await app.dispatch.mind.block_for(OWNER, "owner_dm", now)
    await app.dispatch.follow_ups.woven(FRIEND, ["rest up! wait how did the tryouts go?"])
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("followed up in their DM, in a reply")
    assert app.bot.of("send", FRIEND) == []


async def test_a_reply_about_something_else_leaves_it_waiting_and_shadow_items_are_never_shown(make_app):
    app = make_app()
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    app.dispatch.now.advance(seconds=(at("2026-01-03T17:50") - app.dispatch.now()).total_seconds())
    await say(app, "back from practice, so tired", msg_id=6, chat=FRIEND)
    await tick_at(app, at("2026-01-03T18:00"))
    await app.dispatch.follow_ups.woven(FRIEND, ["rest up, get some sleep"])
    assert items(app)[0]["state"] == "acting"
    app.store._conn.execute("UPDATE mind SET shadow = 1")
    assert await app.dispatch.mind.block_for(FRIEND, "friend_dm", app.dispatch.now()) == ""


async def test_a_reply_turn_is_offered_the_follow_up_and_mentioning_it_is_the_follow_up(make_app):
    from dom.presence import parse_habits
    from tghelpers import turn_requests

    app = make_app(contents=['{"bubbles":["ha same. wait how did the tryouts go?"]}'])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    await tick_at(app, at("2026-01-03T23:00"))  # due, decided, but quiet hours: it waits
    assert items(app)[0]["state"] == "acting" and app.bot.of("send", FRIEND) == []
    await app.dispatch.presence.go_online(FRIEND, parse_habits(""))
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)
    [turn] = turn_requests(app)
    assert "You meant to check back on this" in json.dumps(turn)
    [(_, _, text, _)] = app.bot.of("send", FRIEND)
    assert "tryouts" in text
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("in a reply")
