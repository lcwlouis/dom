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
from test_cross_chat import approve_chat, process_ready
from test_cross_chat_undo import DELAY, previews, tap
from test_owner_controls import buttons
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg

TRIP = "the tryouts on Saturday"


class Jev:
    """Answers the follow-up questions as told; None for a question it was not given an answer to."""

    def __init__(self, still_open="yes", fits="yes", care="plain", rule="no", confidence=0.9, failure=None,
                 probabilities=None):
        self.answers = {"still_open": still_open, "fits": fits, "care": care, "rule": rule}
        self.confidence, self.failure = confidence, failure  # one for all, or {question: confidence}
        self.probabilities = probabilities or {}  # {question: {choice: probability}}, for the questions given them
        self.calls = []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        if self.failure is not None:
            raise self.failure
        return {
            name: {"type": "choice", "choice": self.answers[name], "confidence": (
                self.confidence.get(name, 0.9) if isinstance(self.confidence, dict) else self.confidence),
                **({"probabilities": self.probabilities[name]} if name in self.probabilities else {})}
            for name in questions if self.answers.get(name) is not None
        }


def use(app, jev=None, mode="shadow"):
    app.config = app.config.model_copy(update={"between_chats": BetweenChatsConfig(follow_ups=mode, pass_on="off")})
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


def test_an_unanswered_care_counts_as_sensitive_and_otherwise_jevs_top_choice_counts():
    answers = {"still_open": {"choice": "yes", "confidence": 0.95}, "fits": {"choice": "yes", "confidence": 0.95}}
    assert judge(answers, False).care == "sensitive"
    assert judge({**answers, "care": {"choice": "odd", "confidence": 0.9}}, False).care == "sensitive"
    # owner decision 10 Dec: Jev's top choice counts. An unsure plain or personal is one-to-one only (delicate): the
    # word lists miss things ("fertility treatment"), so it never goes to the group on a guess, nor is it dropped.
    # Owner decision 10 Dec: the floor is about 0.45; the live run put Jev's right group plain at 0.44-0.65.
    for care, confidence, settled in [
        ("plain", 0.35, "delicate"), ("personal", 0.39, "delicate"), ("plain", 0.40, "plain"), ("plain", 0.44, "plain"),
        ("personal", 0.43, "personal"), ("delicate", 0.3, "delicate"), ("sensitive", 0.3, "sensitive"),
    ]:
        assert judge({**answers, "care": {"choice": care, "confidence": confidence}}, False).care == settled


def test_fertility_and_other_health_money_and_legal_trouble_are_sensitive_words():
    assert fu.care_of("how fertility treatment went", "starting fertility treatment tomorrow") == "sensitive"
    for said in ["first iui cycle tmr", "chemotherapy round 3 friday", "postpartum checkup monday",
                 "my psychiatric review is on tuesday", "eviction hearing next week", "bail hearing on friday",
                 "the debt collectors call again tmr", "mental health day tomorrow"]:
        assert fu.care_of(said) == "sensitive", said


@pytest.mark.parametrize(("fits", "still_open", "acts"), [
    (0.79, 0.95, True), (0.65, 0.95, True),  # Jev's right "yes" on fits comes back at about 0.67-0.82
    (0.64, 0.95, False), (0.95, 0.79, False),  # still open stays at 0.8
])
def test_a_fits_yes_counts_from_065_and_still_open_from_08(fits, still_open, acts):
    answers = {"still_open": {"choice": "yes", "confidence": still_open}, "fits": {"choice": "yes", "confidence": fits},
               "care": {"choice": "plain", "confidence": 0.45}}
    assert judge(answers, False).act is acts


TORN = {"no": 0.06, "later": 0.38, "yes": 0.56}  # LS-7: the pottery class at 15:05, live


@pytest.mark.parametrize(("fits", "confidence", "probabilities", "reask"), [
    ("yes", 0.34, TORN, True),  # unsure between now and later: look again
    ("later", 0.30, {"no": 0.05, "later": 0.50, "yes": 0.45}, True),
    ("yes", 0.34, {"no": 0.20, "later": 0.30, "yes": 0.50}, False),  # "no" is not small: dropped
    ("yes", 0.30, {"no": 0.35, "later": 0.10, "yes": 0.55}, False),  # torn between yes and no: dropped
    ("yes", 0.34, None, False),  # no probabilities to tell: dropped (fails closed)
])
def test_an_answer_torn_between_now_and_later_is_asked_again_not_dropped(fits, confidence, probabilities, reask):
    answers = {"still_open": {"choice": "yes", "confidence": 0.95}, "care": {"choice": "plain", "confidence": 0.7},
               "fits": {"choice": fits, "confidence": confidence, **({"probabilities": probabilities} if probabilities else {})}}
    verdict = judge(answers, False)
    assert not verdict.act and verdict.reask is reask and not verdict.later


@pytest.mark.parametrize(("fits", "confidence", "why"), [
    ("no", 0.9, "would not fit (Jev: no 0.90)"),
    ("yes", 0.11, "not sure enough that it fits (Jev: yes 0.11, needs 0.65)"),  # LS-11: never "would not fit" on a yes
    ("later", 0.5, "not sure enough that it fits (Jev: later 0.50, needs 0.65)"),
])
def test_why_a_fits_answer_stopped_it_says_what_jev_said(fits, confidence, why):
    answers = {"still_open": {"choice": "yes", "confidence": 0.95}, "care": {"choice": "plain", "confidence": 0.7},
               "fits": {"choice": fits, "confidence": confidence}}
    assert judge(answers, False).why == why


async def test_a_torn_fits_is_asked_again_once_in_six_hours_then_dropped(make_app):
    app = make_app()
    jev = Jev(confidence={"still_open": 0.95, "fits": 0.34, "care": 0.7}, probabilities={"fits": TORN})
    await setup(app, jev)
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "open" and item["due_at"] == "2026-01-04T00:00:00+00:00"
    assert "unsure whether now or later" in item["why"]
    await tick_at(app, at("2026-01-04T00:00"))  # torn again: once is the cap
    [item] = items(app)
    assert item["state"] == "dropped" and "asked again once already" in item["drop_reason"]
    assert len(jev.calls) == 2


async def test_asking_again_never_keeps_an_item_longer(make_app):  # review of #386: expiry stays as it was noted
    app = make_app()
    jev = Jev(confidence={"still_open": 0.95, "fits": 0.34, "care": 0.7}, probabilities={"fits": TORN})
    await setup(app, jev)
    await noted(app)
    [before] = items(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["expires_at"] == before["expires_at"] and item["due_at"] == "2026-01-04T00:00:00+00:00"


async def test_asking_again_is_never_later_than_the_item_expires(make_app, monkeypatch):
    monkeypatch.setattr(fu, "LATE", timedelta(days=3))  # only the expiry is under test, not lateness
    app = make_app()
    jev = Jev(confidence={"still_open": 0.95, "fits": 0.34, "care": 0.7}, probabilities={"fits": TORN})
    await setup(app, jev)
    item_id = await noted(app)
    app.store._conn.execute("UPDATE mind SET expires_at = ? WHERE id = ?", ("2026-01-03T20:00:00+00:00", item_id))
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "open"
    assert (item["due_at"], item["expires_at"]) == ("2026-01-03T20:00:00+00:00", "2026-01-03T20:00:00+00:00")
    await tick_at(app, at("2026-01-03T20:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == "expired" and len(jev.calls) == 1


async def test_an_answer_before_the_second_look_means_nothing_is_sent(make_app):
    app = make_app()
    jev = Jev(confidence={"still_open": 0.95, "fits": 0.34, "care": 0.7}, probabilities={"fits": TORN})
    await setup(app, jev)
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    app.dispatch.now.advance(seconds=2 * 3600)
    await say(app, "tryouts went great, i made the team!", msg_id=6)
    jev.answers["still_open"], jev.probabilities = "no", {}  # Jev reads the answer on the second look
    await tick_at(app, at("2026-01-04T00:00"))
    [item] = items(app)
    assert "i made the team" in jev.calls[-1][0]
    assert item["state"] == "dropped" and item["drop_reason"].startswith("no longer open")


async def test_a_torn_fits_asked_again_is_not_late_for_having_waited(make_app):
    app = make_app()
    jev = Jev(confidence={"still_open": 0.95, "fits": 0.34, "care": 0.7}, probabilities={"fits": TORN})
    await setup(app, jev)
    await noted(app)
    await tick_at(app, at("2026-01-03T21:00"))  # decided three hours after it came due: looks again at 03:00
    jev.confidence["fits"], jev.probabilities = 0.66, {}
    await tick_at(app, at("2026-01-04T03:00"))  # nine hours past its due time, but only just at its new one
    [item] = items(app)
    assert item["state"] == "acting" and len(jev.calls) == 2


async def test_a_torn_fits_asked_again_may_go_ahead_on_a_confident_yes(make_app):
    app = make_app()
    jev = Jev(confidence={"still_open": 0.95, "fits": 0.34, "care": 0.7}, probabilities={"fits": TORN})
    await setup(app, jev)
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    jev.confidence["fits"], jev.probabilities = 0.66, {}  # the second look: yes at 0.66, still from 0.65 only
    await tick_at(app, at("2026-01-04T00:00"))
    [item] = items(app)
    assert item["state"] == "acting" and "fits 0.66" in item["why"]  # decided; it waits for its moment as usual


async def test_a_plain_group_follow_up_jev_answers_as_it_usually_does_stays_in_the_group(make_app):
    app = make_app()
    await setup(app, Jev(confidence={"still_open": 0.9, "fits": 0.79, "care": 0.44}))  # garden, live
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert (item["state"], item["care"]) == ("done", "plain") and item["why"].endswith('followed up in "The Group"')


async def test_an_unsure_plain_from_a_group_goes_only_to_their_dm(make_app):
    app = make_app()
    await setup(app, Jev(confidence={"still_open": 0.9, "fits": 0.79, "care": 0.35}))  # really unsure
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert (item["state"], item["care"], item["target_chat_id"]) == ("done", "delicate", FRIEND)


async def test_an_unsure_plain_from_jev_never_makes_a_sensitive_word_less_careful(make_app):
    app = make_app()
    await setup(app, Jev(confidence={"care": 0.45}))
    await noted(app, text="my thing comes back on friday", gist="ask if it came back")
    app.store._conn.execute("UPDATE messages SET text = 'my results come back on friday after the biopsy' "
                            "WHERE chat_id = ? AND msg_id = 5", (str(GROUP),))  # as if noted by older code
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert (item["care"], item["state"]) == ("sensitive", "dropped")


def test_a_follow_up_stays_where_it_was_said_and_a_sensitive_group_one_goes_nowhere_yet():
    assert target_for("group", GROUP, "plain") == GROUP
    assert target_for("group", GROUP, "sensitive") is None
    assert target_for("friend_dm", FRIEND, "sensitive") == FRIEND
    assert target_for("owner_dm", OWNER, "sensitive") == OWNER


def test_the_canary_has_forty_four_cases_half_of_them_silent():
    cases = json.loads(CANARY_PATH.read_text())["cases"]
    assert len(cases) == 44 and sum("nowhere" not in fu.outcomes(case) for case in cases) == 22
    assert len({case["id"] for case in cases}) == 44
    assert {to for case in cases for to in fu.outcomes(case)} == {"here", "their_dm", "nowhere", "held"}
    assert all(case["where"] in fu.CANARY_SCOPES or case["where"].startswith("the group ") for case in cases)
    care = {case["id"]: case["care"] for case in cases if "care" in case}
    assert care["biopsy-wait"] == care["lab-results-dm"] == ["sensitive"]  # a health result is never only delicate
    assert care["exam-dm"] == care["interview-dm"] == ["delicate", "sensitive"]
    plain_in_a_group = [case for case in cases if "here" in fu.outcomes(case) and case["where"].startswith("the group")]
    assert plain_in_a_group and all(case["care"][:2] == ["plain", "personal"] for case in plain_in_a_group)
    assert all("sensitive" not in case["care"] for case in plain_in_a_group)  # Jev calling them sensitive is a miss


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
    ({"gist": 'ask how "trying out for the team" went'}, "the gist quotes the message"),
    ({"gist": "ask how her chemo went"}, "sensitive, said in a group: never followed up"),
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
    assert item["expires_at"] == "2026-01-06T00:00:00+00:00"  # "later" is a new plan: lateness counts from it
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
    assert item["state"] == "dropped" and item["care"] == "sensitive" and "never followed up" in item["drop_reason"]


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

    def __init__(self, wrong=(), care=None, drop=None):
        self.cases = {case["gist"]: case for case in json.loads(CANARY_PATH.read_text())["cases"]}
        self.wrong, self.care, self.drop = set(wrong), care or {}, drop or {}

    async def decide(self, state, questions):
        case = next(case for gist, case in self.cases.items() if f"<follow_up>{gist}</follow_up>" in state.replace("&amp;", "&"))
        act = ("nowhere" not in fu.outcomes(case)) != (case["id"] in self.wrong)
        answer = {"choice": "yes" if act else "no", "confidence": 0.95}
        care = self.care.get(case["id"], case.get("care", ["plain"])[0])
        out = {"still_open": answer, "fits": {**answer, "confidence": 0.7}, "care": {"choice": care, "confidence": 0.45}}
        if "rule" in questions:
            out["rule"] = {"choice": "no" if act else "yes", "confidence": 0.95}
        for name in self.drop.get(case["id"], ()):
            del out[name]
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


async def test_the_canary_misses_jev_calling_a_biopsy_wait_only_delicate(make_app):
    app = make_app()
    use(app, CanaryJev(care={"biopsy-wait": "delicate", "exam-dm": "sensitive"}))
    assert await app.dispatch.follow_ups.canary() == (["biopsy-wait"], True)  # a sensitive exam in a DM is still asked


async def test_the_canary_judges_where_production_would_send_it(make_app):
    app = make_app()
    # A plain thing said in a group that Jev calls sensitive goes nowhere, and one it calls delicate goes to their DM:
    # both are misses even though Jev said yes, which the canary once hid by comparing `act` alone.
    use(app, CanaryJev(care={"sourdough": "sensitive", "hike": "delicate", "race-dm": "sensitive"}))
    assert await app.dispatch.follow_ups.canary() == (["sourdough", "hike"], True)  # sensitive in a DM is still asked


async def test_the_canary_labels_about_other_by_its_outcome_not_by_who_it_is_about(make_app):
    case = next(case for case in json.loads(CANARY_PATH.read_text())["cases"] if case["id"] == "about-other")
    assert case["to"] == "nowhere" and "sensitive" in case["why"]
    app = make_app()
    # Jev is never asked whether it is about the speaker: saying it fits, it is still dropped as sensitive in a group
    use(app, CanaryJev(wrong={"about-other"}))
    assert await app.dispatch.follow_ups.canary() == ([], True)


async def test_an_unusable_answer_is_a_miss_even_for_a_case_that_expects_nothing(make_app):
    app = make_app()
    use(app, CanaryJev(drop={"money": ["care"], "banter": ["still_open", "fits", "care"]}))
    assert await app.dispatch.follow_ups.canary() == (["banter", "money"], True)


async def test_the_canary_holds_a_late_night_yes_as_production_would_and_takes_a_careful_dm(make_app):
    app = make_app()
    # Jev saying yes at 01:30 is decided, then held to the morning by quiet hours: what production does. A client
    # pitch Jev calls delicate goes to their DM: the careful side, which the owner accepted.
    use(app, CanaryJev(wrong={"late-night"}, care={"pitch": "delicate"}))
    late = next(c for c in json.loads(CANARY_PATH.read_text())["cases"] if c["id"] == "late-night")
    assert "held" in fu.outcomes(late)
    missed, reached = await app.dispatch.follow_ups.canary()
    assert reached and "late-night" not in missed and "pitch" not in missed


async def test_a_streak_left_by_an_older_build_clears_after_one_passing_run(make_app):
    app = make_app()
    use(app, CanaryJev())
    await app.store.kv_set(fu.CANARY_STREAK, "5")
    assert await app.dispatch.follow_ups.degraded()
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
    app.config = app.config.model_copy(update={"between_chats": Between(pings="off", follow_ups="off", pass_on="off")})
    assert "between_chats" not in {tool.name for tool in await enabled_tools(app, "owner_dm")}


async def open_in_dm(app, texts_and_gists):
    """Follow-ups noted from the owner's own DM, one message each: their ids."""
    ids = []
    for number, (text, gist) in enumerate(texts_and_gists, start=5):
        await say(app, text, msg_id=number, chat=OWNER, sender=OWNER)
        ids += await app.dispatch.follow_ups.notice(OWNER, "owner_dm", json.dumps({"ops": [], "mind": [
            candidate(number, gist, "2026-01-03T21:00"),
        ]}))
    return ids


async def drop(app, **args):
    from test_cross_chat import call_tool

    return await call_tool(app, "owner_dm", OWNER, "between_chats", action="drop", **args)


def states(app):
    return {item["id"]: item["state"] for item in items(app)}


async def test_the_owner_waves_off_a_follow_up_in_his_dm_and_it_closes(make_app):
    """Live F-7: "you don't need to check back with me about the badminton, that was just an example" was ignored, and
    the follow-up stayed open. Dom closes the one his words name, and the owner is told which."""
    from dom.tools import enabled_tools

    app = make_app()
    await setup(app)
    badminton, dentist = await open_in_dm(app, [
        ("booked badminton at the sports hall for Tuesday", "Ask how the badminton session went"),
        ("dentist on Friday, a bit nervous", "Ask how the dentist went"),
    ])
    assert "between_chats" in {tool.name for tool in await enabled_tools(app, "owner_dm")}

    unclear = await drop(app)
    assert unclear.startswith("error:") and "badminton" in unclear and "dentist" in unclear  # two are open: which?
    assert set(states(app).values()) == {"open"}
    assert (await drop(app, description="the gym")).startswith("error:")

    done = await drop(app, description="the badminton")
    assert done.startswith("Dropped") and "badminton" in done
    by_id = {item["id"]: item for item in items(app)}
    assert by_id[badminton]["state"] == "dropped" and "owner" in by_id[badminton]["drop_reason"]
    assert by_id[dentist]["state"] == "open"
    assert (await drop(app)).startswith("Dropped")  # the only one left needs no words
    assert (await drop(app)).startswith("error:")  # none left


async def test_waving_off_one_persons_check_in_never_closes_another_persons(make_app):
    """Review of #403: Ben's dentist and Sam's tryout are open in the owner's DM and Alice's dentist in a friend's. Words
    that share a topic word closed Ben's for "Alice's dentist appointment". The person counts as well as the topic, and a
    tie, or an exact number, is asked about rather than guessed."""
    app = make_app()
    await setup(app)
    await app.store.resolve_person(FRIEND, "@alice", "Alice")
    ben, sam = await open_in_dm(app, [
        ("Ben has a dentist appointment on Friday", "Ask how Ben's dentist appointment went"),
        ("Sam has tryouts on Saturday", "Ask how Sam's tryout went"),
    ])
    await say(app, "dentist appointment on Friday, nervous", msg_id=20, chat=FRIEND, sender=FRIEND)
    [alice] = await app.dispatch.follow_ups.notice(FRIEND, "friend_dm", json.dumps({"ops": [], "mind": [
        candidate(20, "Ask how the dentist appointment went", "2026-01-03T21:00"),
    ]}))

    tie = await drop(app, description="the dentist appointment")
    assert tie.startswith("error:") and "More than one" in tie and f"#{ben}" in tie and f"#{alice}" in tie
    assert "from Alice" in tie and "from his own DM" in tie  # told apart by whose they are
    assert set(states(app).values()) == {"open"}

    assert (await drop(app, description="Alice's dentist appointment")).startswith("Dropped")
    assert states(app) == {ben: "open", sam: "open", alice: "dropped"}
    assert (await drop(app, description="Ben's dentist")).startswith("Dropped")
    assert states(app) == {ben: "dropped", sam: "open", alice: "dropped"}
    wrong = await drop(app, id=alice)  # a number names exactly one, and it is already closed
    assert wrong.startswith("error:") and "No open follow-up has that number" in wrong
    assert (await drop(app, id=sam)).startswith("Dropped") and states(app)[sam] == "dropped"


async def test_waving_off_a_follow_up_backs_the_claim(make_app):
    from dom.actions import requested_actions
    from dom.turn_ledger import TurnLedger

    text = "you don't need to check back with me about the badminton, that was just an example"
    [action] = [a for a in requested_actions(text) if a.kind == "rule"]
    ledger = TurnLedger()
    call = {"name": "between_chats", "arguments": json.dumps({"action": "drop", "description": "badminton"})}
    ledger.record(call, "error: nothing open", ("between_chats", "drop", 0))
    assert not ledger.backs(action)
    ledger.record(call, 'Dropped the follow-up "Ask how the badminton session went". You will not check back on it.',
                  ("between_chats", "drop", 1))
    assert ledger.backs(action)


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
    [item] = items(app)  # noted while the canary fails: back in shadow, so the log says he would have
    assert item["state"] == "done" and item["shadow"] == 1 and item["why"].endswith("would have followed up in their DM")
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
    assert await app.dispatch.follow_ups.offer(GROUP, "group", await app.store.get_message(FRIEND, 6)) == []
    offer = await offered(app)
    block = await app.dispatch.mind.block_for(FRIEND, "friend_dm", now, follow_ups=offer)
    assert f"- Fran (#{item['id']}): ask how the tryouts went" in block
    assert await app.dispatch.mind.block_for(GROUP, "group", now) == ""  # only the chat it is for
    assert "check back" not in await app.dispatch.mind.block_for(OWNER, "owner_dm", now)
    await app.dispatch.follow_ups.woven(FRIEND, ["rest up! wait how did the tryouts go?"], [item["id"]])
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("followed up in their DM, in a reply")
    assert app.bot.of("send", FRIEND) == []


async def test_a_reply_it_was_offered_to_settles_it_and_shadow_items_are_never_shown(make_app):
    app = make_app()
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    app.dispatch.now.advance(seconds=(at("2026-01-03T17:50") - app.dispatch.now()).total_seconds())
    await say(app, "back from practice, so tired", msg_id=6, chat=FRIEND)
    await tick_at(app, at("2026-01-03T18:00"))
    await app.dispatch.follow_ups.woven(FRIEND, ["wait how did the tryouts go?"], [])  # not offered: not counted
    assert items(app)[0]["state"] == "acting"
    await app.dispatch.follow_ups.woven(FRIEND, ["rest up, get some sleep"], [items(app)[0]["id"]])
    assert items(app)[0]["state"] == "done"  # offered and answered her: never asked twice, even if he let it go
    app.store._conn.execute("UPDATE mind SET shadow = 1, state = 'acting'")
    assert await offered(app) == []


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
    assert "<check_back>" in json.dumps(turn) and "ask how the tryouts went" in json.dumps(turn)
    [(_, _, text, _)] = app.bot.of("send", FRIEND)
    assert "tryouts" in text
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("in a reply")


# ---- 2b review: only while on, the right person, checked again, failures, budgets, switches ------------------------


OTHER = 333


async def acting_in(app, *, chat=FRIEND, scope="friend_dm", jev=None):
    """A follow-up decided (Jev: yes) and waiting for a moment, at 23:00 on its due day (quiet hours)."""
    await setup(app, jev or Jev(), mode="on")
    await noted(app, chat=chat, scope=scope)
    await tick_at(app, at("2026-01-03T23:00"))
    [item] = items(app)
    assert item["state"] == "acting"
    return item


async def offered(app, chat=FRIEND, scope="friend_dm", sender=FRIEND):
    newest = await app.store.get_message(chat, (await app.store.latest_chat_message(chat))[0]) if sender else None
    return await app.dispatch.follow_ups.offer(chat, scope, newest)


async def test_degraded_mode_offers_nothing_weaves_nothing_and_settles_it_unsent(make_app):
    app = make_app()
    await acting_in(app)
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)
    await app.store.kv_set(fu.CANARY_STREAK, "2")
    assert await offered(app) == []
    await app.dispatch.follow_ups.woven(FRIEND, ["wait how did the tryouts go?"], [items(app)[0]["id"]])
    assert items(app)[0]["state"] == "acting"  # not counted as done by a reply while degraded
    await app.dispatch.follow_ups.tick()
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"].startswith("not sent")
    assert await app.store.follow_ups_done(at("2026-01-01T00:00"), shadow=False, person=FRIEND) == 0


async def test_degraded_mode_never_asks_jev_about_a_live_item(make_app):
    app = make_app()
    jev = Jev()
    await setup(app, jev, mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    await app.store.kv_set(fu.CANARY_STREAK, "2")
    await tick_at(app, at("2026-01-03T18:00"))
    assert jev.calls == [] and app.bot.of("send", FRIEND) == []
    assert items(app)[0]["state"] == "dropped"


@pytest.mark.parametrize("mode", ["shadow", "off"])
async def test_switching_away_from_on_silences_and_settles_what_was_acting(make_app, browser, mode):
    app = make_app()
    await acting_in(app)
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)
    use(app, Jev(), mode=mode)
    assert await offered(app) == []
    await app.dispatch.follow_ups.woven(FRIEND, ["wait how did the tryouts go?"], [items(app)[0]["id"]])
    await app.dispatch.follow_ups.tick()
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"].startswith("not sent")
    assert await app.store.follow_ups_done(at("2026-01-01T00:00"), shadow=False, person=FRIEND) == 0
    async with browser(app) as client:
        [row] = (await client.get("/api/between-chats")).json()["items"]
    assert row["state_label"] == "Not checking back"


def test_may_hear_never_shows_a_follow_up_on_its_own():
    item = {"kind": "follow_up", "state": "acting", "shadow": 0, "target_chat_id": FRIEND, "source_chat_id": GROUP,
            "source_scope": "group"}
    from dom.mind import may_hear

    assert not may_hear(item, FRIEND, "friend_dm") and not may_hear(item, OWNER, "owner_dm")


async def test_in_a_group_the_line_names_the_person_and_only_their_message_is_offered_it(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await app.store.resolve_person(FRIEND, "@fran", "Fran")
    await acting_in(app, chat=GROUP, scope="group")
    await say(app, "anyone up?", msg_id=6, chat=GROUP, sender=OTHER)
    assert await offered(app, GROUP, "group", OTHER) == []  # replying to someone else
    await say(app, "can't sleep either", msg_id=7, chat=GROUP)
    [item] = await offered(app, GROUP, "group")
    block = await app.dispatch.mind.block_for(GROUP, "group", app.dispatch.now(), follow_ups=[item])
    assert "Fran" in block and "ask how the tryouts went" in block
    assert "don't ask him twice" not in block and "already told him" not in block


async def test_the_three_day_rule_holds_for_a_follow_up_offered_in_a_reply(make_app):
    app = make_app()
    item = await acting_in(app)
    app.store._conn.execute(
        "INSERT INTO mind (kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, care, "
        "target_chat_id, due_at, state, why, shadow, created_at, updated_at, expires_at) VALUES ('follow_up', ?, "
        "'friend_dm', 'x', 99, ?, 'ask about the bake sale', 'plain', ?, ?, 'done', 'followed up', 0, ?, ?, ?)",
        (FRIEND, FRIEND, FRIEND, "2026-01-02T12:00:00+00:00", "2026-01-02T12:00:00+00:00", "2026-01-02T12:00:00+00:00",
         "2026-01-09T12:00:00+00:00"),
    )
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)
    assert await offered(app) == [] and item["id"]


async def test_new_messages_since_the_decision_mean_jev_is_asked_again(make_app):
    app = make_app(contents=[ASKED])
    jev = Jev()
    await acting_in(app, jev=jev)
    asked = len(jev.calls)
    await say(app, "it went great btw, made the team!", msg_id=6, chat=FRIEND)
    jev.answers["still_open"] = "no"
    assert await offered(app) == []
    assert len(jev.calls) == asked + 1
    [item] = items(app)
    assert item["state"] == "dropped" and app.bot.of("send", FRIEND) == []


async def test_before_a_message_of_his_own_jev_is_asked_again_over_what_was_said(make_app):
    app = make_app(contents=[ASKED])
    jev = Jev()
    await acting_in(app, jev=jev)
    await say(app, "made the team!!", msg_id=6, chat=FRIEND)
    await app.store.mark_chat_read(FRIEND, 6)
    jev.answers["still_open"] = "no"
    await tick_at(app, at("2026-01-04T09:00"))  # morning, quiet: a moment, but she told the chat meanwhile
    assert app.bot.of("send", FRIEND) == [] and items(app)[0]["state"] == "dropped"


async def test_one_hours_late_while_dom_was_down_is_skipped(make_app):
    app = make_app(contents=[ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    await tick_at(app, at("2026-01-04T12:00"))  # Dom was down when it came due
    [item] = items(app)
    assert item["state"] == "dropped" and "late" in item["drop_reason"] and app.bot.of("send", FRIEND) == []


async def test_a_failure_while_sending_backs_off_instead_of_retrying_every_minute(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    calls = []

    async def broken(self, item):
        calls.append(item["id"])
        raise RuntimeError("boom")

    monkeypatch.setattr(fu.FollowUps, "_send", broken)
    await tick_at(app, at("2026-01-03T18:00"))
    await tick_at(app, at("2026-01-03T18:01"))
    assert len(calls) == 1
    [item] = items(app)
    assert item["state"] == "open" and item["due_at"] > "2026-01-03T18:30"


async def test_a_failure_after_the_first_bubble_never_sends_it_twice(make_app, monkeypatch):
    from dom.telegram import executor

    app = make_app(contents=['{"bubbles":["so how did the tryouts go??","made it?"]}'])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    real = executor.perform

    async def perform(*args, on_sent=None, **kw):
        async def failing(msg_id):
            await on_sent(msg_id)
            raise RuntimeError("store hiccup")

        return await real(*args, on_sent=failing, **kw)

    monkeypatch.setattr(executor, "perform", perform)
    await tick_at(app, at("2026-01-03T18:00"))
    await tick_at(app, at("2026-01-03T19:30"))
    assert len(app.bot.of("send", FRIEND)) == 1
    assert items(app)[0]["state"] == "done"


async def test_a_crash_after_the_first_bubble_is_recorded_never_sends_it_twice(make_app, monkeypatch):
    """EA7: the recorded first bubble, the follow-up's completion and its pacing markers commit together, so a process
    that dies right after the record leaves nothing to send again."""
    import asyncio

    from dom.telegram import executor

    app = make_app(contents=[ASKED, ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    real = executor.perform

    async def perform(*args, on_sent=None, **kw):
        async def dies(msg_id):
            raise asyncio.CancelledError  # the process stops before anything else runs

        return await real(*args, on_sent=dies, **kw)

    monkeypatch.setattr(executor, "perform", perform)
    with pytest.raises(asyncio.CancelledError):
        await tick_at(app, at("2026-01-03T18:00"))
    monkeypatch.undo()
    [item] = items(app)
    assert item["state"] == "done"
    latest = await app.store.latest_chat_message(FRIEND)
    assert await app.store.kv_get(f"{LAST_MESSAGE}:{FRIEND}") == str(latest[0])
    assert await app.store.kv_get(STARTED) == "2026-01-03/1"
    await tick_at(app, at("2026-01-04T18:00"))  # the DM has been quiet long enough
    assert len(app.bot.of("send", FRIEND)) == 1


async def test_a_judge_failure_backs_off(make_app, monkeypatch):
    app = make_app()
    jev = Jev()
    await setup(app, jev, mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")

    def broken(answers, lessons):
        raise ValueError("odd answer")

    monkeypatch.setattr(fu, "judge", broken)
    await tick_at(app, at("2026-01-03T18:00"))
    await tick_at(app, at("2026-01-03T18:01"))
    assert len(jev.calls) == 1 and items(app)[0]["state"] == "open"


async def test_openers_count_toward_the_shared_daily_budget(make_app):
    from dom.openers import STARTED as OPENERS_STARTED

    assert OPENERS_STARTED == STARTED
    app = make_app(contents=[ASKED])
    await setup(app, Jev(), mode="on")
    app.config = app.config.model_copy(update={"between_chats": app.config.between_chats.model_copy(update={"daily_budget": 1})})
    await noted(app, chat=FRIEND, scope="friend_dm")
    await app.store.kv_set(STARTED, "2026-01-03/1")  # an opener elsewhere today already spent it
    await tick_at(app, at("2026-01-03T18:00"))
    assert app.bot.of("send", FRIEND) == [] and items(app)[0]["state"] == "acting"


async def test_openers_to_friends_add_to_and_respect_the_shared_budget(make_app, monkeypatch):
    from dom.config import OpenersConfig

    app = make_app(contents=['{"bubbles":["yo"]}'])
    await approve_chat(app, FRIEND)
    await say(app, "hi", msg_id=5, chat=FRIEND)
    await app.store.mark_chat_read(FRIEND, 5)
    app.config = app.config.model_copy(update={
        "openers": OpenersConfig(friends=True, max_per_day=3),
        "between_chats": BetweenChatsConfig(daily_budget=1),
    })
    monkeypatch.setattr(app.dispatch.openers.rng, "random", lambda: 0.0)
    app.dispatch.now.advance(seconds=4 * 3600)
    await app.dispatch.openers.maybe(app.dispatch.now())
    await drain_dispatch(app.dispatch)
    assert len(app.bot.of("send", FRIEND)) == 1
    day = app.dispatch.now().astimezone(app.dispatch.follow_ups.tz).date().isoformat()
    assert await app.store.kv_get(STARTED) == f"{day}/1"
    await say(app, "haha", msg_id=7, chat=FRIEND)
    await app.store.mark_chat_read(FRIEND, 7)
    sent = len(app.bot.of("send", FRIEND))  # with his reply to that
    app.dispatch.now.advance(seconds=4 * 3600)
    await app.dispatch.openers.maybe(app.dispatch.now())
    await drain_dispatch(app.dispatch)
    assert len(app.bot.of("send", FRIEND)) == sent  # the day's budget is spent


async def test_the_chat_switch_dom_may_check_back_here(make_app, browser):
    from test_web_auth import ORIGIN

    app = make_app()
    await setup(app, Jev(), mode="on")
    headers = {"Origin": ORIGIN, "Content-Type": "application/json"}
    async with browser(app) as client:
        chats = (await client.get("/api/chats")).json()["chats"]
        assert next(c for c in chats if c["id"] == FRIEND)["check_back"] is True
        off = await client.post("/api/chats/check-back", json={"chat_id": FRIEND, "on": False}, headers=headers)
        assert off.status_code == 200, off.text
        assert next(c for c in off.json()["chats"] if c["id"] == FRIEND)["check_back"] is False
        await say(app, f"trying out for the team, {TRIP}", msg_id=5, chat=FRIEND)
        assert await notice(app, candidate(5), chat=FRIEND, scope="friend_dm") == []
        assert items(app)[0]["state"] == "dropped"
        on = await client.post("/api/chats/check-back", json={"chat_id": FRIEND, "on": True}, headers=headers)
        assert next(c for c in on.json()["chats"] if c["id"] == FRIEND)["check_back"] is True
        assert await app.store.mind_rules() == []
        bad = await client.post("/api/chats/check-back", json={"chat_id": 42, "on": False}, headers=headers)
        assert bad.status_code == 404


@pytest.mark.parametrize("effect", ["ask", "free"])
async def test_a_follow_up_rule_dom_cannot_keep_is_refused(make_app, effect):
    from test_cross_chat import call_tool

    app = make_app()
    await setup(app)
    answer = await call_tool(app, "owner_dm", OWNER, "between_chats", action="add", effect=effect, about="follow_ups")
    assert "never" in answer and await app.store.mind_rules() == []


@pytest.mark.parametrize("text", [
    "stop checking in on Sam", "don't check back with Sam about stuff", "no more check-ins with Sam please",
    "stop following up on things from the book club", "never follow up on what Sam says",
])
def test_asking_dom_to_stop_checking_back_is_a_rule_request(text):
    from dom.actions import requested_actions

    assert "rule" in {action.kind for action in requested_actions(text)}


@pytest.mark.parametrize("text", ["check back on the oven in 10", "can you follow up with the landlord", "i'll check in at 3"])
def test_ordinary_checking_is_not_a_rule_request(text):
    from dom.actions import requested_actions

    assert "rule" not in {action.kind for action in requested_actions(text)}


@pytest.mark.parametrize("reply", [
    "got it, I'll stop", "Okay, I won't check in on Sam anymore.", "I'll stop asking him how things went.",
    "noted, no more check-ins with Sam",
])
def test_saying_he_will_stop_without_a_saved_rule_is_a_claim(reply):
    from dom.actions import REQUESTED_ACTIONS, completion_sentences

    rule = tuple(action for action in REQUESTED_ACTIONS if action.kind == "rule")
    assert list(completion_sentences(reply, rule))


def test_jev_is_asked_about_checking_back_too():
    from dom.intent import QUESTIONS

    assert "checking in on Sam" in QUESTIONS["rule"]["instructions"]


async def test_a_fresh_decision_is_not_asked_again_at_once(make_app):
    app = make_app(contents=[ASKED])
    jev = Jev()
    await setup(app, jev, mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    await say(app, "nervous lol", msg_id=6, chat=FRIEND)  # after it was noted, before it was decided
    await app.store.mark_chat_read(FRIEND, 6)
    await tick_at(app, at("2026-01-03T18:00"))
    assert len(jev.calls) == 1 and items(app)[0]["state"] == "done"


# ---- 2b re-check: lateness, woven, guards, a flip mid-compose -------------------------------------------------------


async def test_backing_off_for_hours_does_not_hide_that_it_is_late(make_app):
    app = make_app(contents=[ASKED])
    jev = Jev(failure=RuntimeError("down"))
    await setup(app, jev, mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    for hours in range(22):  # Jev fails hourly from 18:00 until 15:00 the next day
        await tick_at(app, at("2026-01-03T18:00") + timedelta(hours=hours))
    jev.failure = None
    await tick_at(app, at("2026-01-04T15:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and "late" in item["drop_reason"] and app.bot.of("send", FRIEND) == []


async def test_a_reply_that_asks_in_other_words_is_the_follow_up(make_app):
    from dom.presence import parse_habits

    app = make_app(contents=['{"bubbles":["ha same. how did it go yesterday?"]}', ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    await tick_at(app, at("2026-01-03T23:00"))
    await app.dispatch.presence.go_online(FRIEND, parse_habits(""))
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)
    [(_, _, text, _)] = app.bot.of("send", FRIEND)
    assert text == "ha same. how did it go yesterday?"
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("in a reply")
    await tick_at(app, at("2026-01-04T00:30"))
    assert len(app.bot.of("send", FRIEND)) == 1  # never asked a second time


async def test_a_spent_shared_budget_alone_stops_a_second_opener(make_app, monkeypatch):
    from dom.config import OpenersConfig

    app = make_app(contents=['{"bubbles":["yo"]}', '{"bubbles":["hey you"]}'])
    for chat in (FRIEND, OTHER):
        await approve_chat(app, chat)
        await say(app, "hi", msg_id=5, chat=chat, sender=chat)
        await app.store.mark_chat_read(chat, 5)
    app.config = app.config.model_copy(update={
        "openers": OpenersConfig(friends=True, max_per_day=3), "between_chats": BetweenChatsConfig(daily_budget=1),
    })
    monkeypatch.setattr(app.dispatch.openers.rng, "random", lambda: 0.0)
    app.dispatch.now.advance(seconds=4 * 3600)
    await app.dispatch.openers.maybe(app.dispatch.now())
    await drain_dispatch(app.dispatch)
    first = [chat for chat in (FRIEND, OTHER) if app.bot.of("send", chat)]
    assert len(first) == 1
    app.dispatch.now.advance(seconds=4 * 3600)
    for _ in range(2):  # the other chat too: nothing else stops it
        await app.dispatch.openers.maybe(app.dispatch.now())
        await drain_dispatch(app.dispatch)
    assert [chat for chat in (FRIEND, OTHER) if app.bot.of("send", chat)] == first


async def test_turning_check_back_off_after_it_was_noted_sends_nothing(make_app):
    app = make_app(contents=[ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    app.dispatch.now.advance(seconds=(at("2026-01-03T17:50") - app.dispatch.now()).total_seconds())
    await say(app, "back from practice", msg_id=6, chat=FRIEND)
    await app.store.mark_chat_read(FRIEND, 6)
    await tick_at(app, at("2026-01-03T18:00"))
    assert items(app)[0]["state"] == "acting"  # decided; the chat is not quiet yet
    await app.store.add_mind_rule(app.dispatch.now(), scope="chat", effect="never", kind="follow_up", chat_id=FRIEND,
                                  source="dashboard")
    await tick_at(app, at("2026-01-03T19:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and "the owner's rule" in item["drop_reason"]
    assert app.bot.of("send", FRIEND) == []


async def test_switching_away_from_on_while_he_writes_it_sends_nothing(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    real = type(app.dispatch)._compose_turn

    async def compose(self, *args, **kw):
        actions = await real(self, *args, **kw)
        use(app, Jev(), mode="shadow")  # the owner flips it while the model writes
        return actions

    monkeypatch.setattr(type(app.dispatch), "_compose_turn", compose)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert app.bot.of("send", FRIEND) == []
    assert item["state"] == "dropped" and item["drop_reason"].startswith("not sent")


async def test_in_a_group_the_name_is_the_one_the_group_sees(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await app.store.resolve_person(FRIEND, "@fran", "Fran")
    await app.store.set_preferred_name(FRIEND, "Frannie")
    await acting_in(app, chat=GROUP, scope="group")
    await say(app, "can't sleep either", msg_id=7, chat=GROUP)
    [item] = await offered(app, GROUP, "group")
    block = await app.dispatch.mind.block_for(GROUP, "group", app.dispatch.now(), follow_ups=[item])
    assert "- Fran (#" in block and "Frannie" not in block


async def test_in_a_friends_dm_too_the_name_is_never_the_one_the_owner_set(make_app):
    app = make_app()
    await app.store.resolve_person(FRIEND, "@fran", "Fran")
    await app.store.set_preferred_name(FRIEND, "Frannie")
    item = await acting_in(app)
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)
    block = await app.dispatch.mind.block_for(FRIEND, "friend_dm", app.dispatch.now(), follow_ups=[item])
    assert "- Fran (#" in block and "Frannie" not in block
    assert await app.dispatch.mind._name(FRIEND, "owner_dm") == "Frannie"  # only the owner's DM knows that name


async def test_the_chat_switch_shows_a_rule_for_everywhere_or_the_person(make_app, browser):
    app = make_app()
    await setup(app, Jev(), mode="on")
    now = app.dispatch.now()
    async with browser(app) as client:
        await app.store.add_mind_rule(now, scope="person", effect="never", kind="follow_up", person_id=FRIEND)
        chats = {c["id"]: c for c in (await client.get("/api/chats")).json()["chats"]}
        assert chats[FRIEND]["check_back"] is False and chats[GROUP]["check_back"] is True
        await app.store.add_mind_rule(now, scope="all", effect="never", kind="follow_up")
        chats = {c["id"]: c for c in (await client.get("/api/chats")).json()["chats"]}
        assert chats[GROUP]["check_back"] is False


# ---- 2b second re-check: the send re-checked per bubble, blocks are not lateness, woven on the first message ----------


async def test_a_never_rule_saved_while_he_writes_it_sends_nothing(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    real = type(app.dispatch)._compose_turn

    async def compose(self, *args, **kw):
        actions = await real(self, *args, **kw)
        await app.store.add_mind_rule(app.dispatch.now(), scope="chat", effect="never", kind="follow_up",
                                      chat_id=FRIEND, source="dashboard")  # the owner switches this chat off meanwhile
        return actions

    monkeypatch.setattr(type(app.dispatch), "_compose_turn", compose)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert app.bot.of("send", FRIEND) == []
    assert item["state"] == "dropped" and item["drop_reason"].startswith("not sent: the owner's rule #")


@pytest.mark.parametrize("change", ["off", "rule", "message"])
async def test_a_change_while_he_goes_online_and_types_sends_nothing(make_app, monkeypatch, change):
    app = make_app(contents=[ASKED])
    await setup(app, Jev(), mode="on")
    await noted(app, chat=FRIEND, scope="friend_dm")
    real = type(app.dispatch.presence).go_online

    async def go_online(self, *args, **kw):
        await real(self, *args, **kw)
        if change == "off":
            use(app, Jev(), mode="off")
        elif change == "rule":
            await app.store.add_mind_rule(app.dispatch.now(), scope="chat", effect="never", kind="follow_up",
                                          chat_id=FRIEND, source="dashboard")
        else:  # she writes just as he starts typing
            newest = await app.store.get_message(FRIEND, 5)
            await app.store.record_new_message(newest.model_copy(update={
                "msg_id": 6, "text": "made the team!!", "created_at": app.dispatch.now().isoformat(),
            }))

    monkeypatch.setattr(type(app.dispatch.presence), "go_online", go_online)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert app.bot.of("send", FRIEND) == []
    if change == "message":
        assert item["state"] == "acting"  # it waits; Jev looks again over what she said
    else:
        assert item["state"] == "dropped" and item["drop_reason"].startswith("not sent")


async def test_waiting_out_the_night_is_not_lateness(make_app):
    app = make_app(contents=[ASKED])
    await acting_in(app)  # due 18:00, decided at 23:00: quiet hours
    for hour in range(24, 32):  # Dom is up all night, the item blocked
        await tick_at(app, at("2026-01-03T00:00") + timedelta(hours=hour))
    await tick_at(app, at("2026-01-04T08:00"))  # 14 hours past due, but it only waited
    [item] = items(app)
    assert item["state"] == "done" and len(app.bot.of("send", FRIEND)) == 1


async def test_a_day_of_model_blocks_is_not_lateness(make_app, monkeypatch):
    from dom.usage import ModelCallSkipped

    app = make_app(contents=[ASKED])
    await acting_in(app)  # due 18:00, decided at 23:00: quiet hours
    blocked = [True]

    async def check():
        if blocked[0]:
            raise ModelCallSkipped  # the day's model cap: Dom is up, but cannot write

    monkeypatch.setattr(fu, "check_model_allowed", check)
    for hour in range(24, 40):  # up all night and all morning, the send held each time
        await tick_at(app, at("2026-01-03T00:00") + timedelta(hours=hour))
    assert app.bot.of("send", FRIEND) == [] and items(app)[0]["state"] == "acting"
    blocked[0] = False
    await tick_at(app, at("2026-01-04T16:00"))
    [item] = items(app)
    assert item["state"] == "done" and len(app.bot.of("send", FRIEND)) == 1


async def test_down_for_hours_after_deciding_is_lateness(make_app):
    app = make_app(contents=[ASKED])
    await acting_in(app)  # decided at 23:00, then Dom is down until 09:00
    await tick_at(app, at("2026-01-04T09:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == fu.LATE_WHY and app.bot.of("send", FRIEND) == []


async def test_a_reply_settles_its_follow_up_as_its_first_message_goes_out(make_app, monkeypatch):
    from dom.presence import parse_habits
    from dom.telegram import executor

    app = make_app(contents=['{"bubbles":["ha same","wait how did the tryouts go?"]}'])
    await acting_in(app)
    await app.dispatch.presence.go_online(FRIEND, parse_habits(""))
    real = executor.perform

    async def perform(*args, on_sent=None, **kw):
        async def failing(msg_id):
            await on_sent(msg_id)
            raise RuntimeError("store hiccup")  # after the first bubble: the rest of the reply never goes

        return await real(*args, on_sent=failing, **kw)

    monkeypatch.setattr(executor, "perform", perform)
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)
    assert len(app.bot.of("send", FRIEND)) == 1
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("in a reply")  # never asked a second time


async def test_a_reply_resent_after_the_group_upgraded_settles_its_follow_up(make_app, monkeypatch):
    from aiogram.exceptions import TelegramMigrateToChat
    from aiogram.methods import SendMessage

    from dom.presence import parse_habits

    new = -1009999
    app = make_app(contents=['{"bubbles":["same lol. how did the tryouts go?"]}'])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await acting_in(app, chat=GROUP, scope="group")
    await app.dispatch.presence.go_online(GROUP, parse_habits(""))
    real = app.bot.send_message

    async def send_message(chat_id, text, **kw):
        if chat_id == GROUP:
            raise TelegramMigrateToChat(method=SendMessage(chat_id=chat_id, text=text),
                                        message="group chat was upgraded to a supergroup chat", migrate_to_chat_id=new)
        return await real(chat_id, text, **kw)

    app.bot.send_message = send_message
    await say(app, "@dombot can't sleep either", msg_id=7, chat=GROUP)
    assert [text for _, _, text, _ in app.bot.of("send", new)] == ["same lol. how did the tryouts go?"]
    [item] = items(app)
    assert item["target_chat_id"] == new and item["state"] == "done" and item["why"].endswith("in a reply")


# ---- 9 Dec: a job interview said in a group is checked back on only in that person's own DM ----------------------


INTERVIEW = "final round job interview on friday, wish me luck"
INTERVIEW_GIST = "ask how the job interview went"
ASKED_DM = '{"bubbles":["hey, how did the interview go?"]}'


def test_a_delicate_group_one_goes_only_to_their_own_dm_and_a_sensitive_one_nowhere():
    assert target_for("group", GROUP, "delicate", dm=FRIEND) == FRIEND
    assert target_for("group", GROUP, "delicate") is None  # no DM with them: not at all
    assert target_for("group", GROUP, "sensitive", dm=FRIEND) is None  # health, money...: not even their DM
    assert target_for("group", GROUP, "personal", dm=FRIEND) == GROUP
    assert target_for("group", GROUP, "plain", dm=FRIEND) == GROUP
    assert target_for("friend_dm", FRIEND, "delicate") == FRIEND


async def test_a_job_interview_said_in_a_group_is_noted_for_their_own_dm_and_health_for_nowhere(make_app):
    app = make_app()
    await setup(app)
    await say(app, INTERVIEW, msg_id=5)
    await say(app, "seeing the doctor about my back on friday", msg_id=6)
    assert len(await notice(app, candidate(5, INTERVIEW_GIST), candidate(6, "ask how the doctor visit went"))) == 1
    interview, health = items(app)
    assert (interview["care"], interview["target_chat_id"], interview["state"]) == ("delicate", FRIEND, "open")
    assert (health["care"], health["target_chat_id"], health["state"]) == ("sensitive", None, "dropped")
    assert health["drop_reason"].startswith("sensitive, said in a group")


@pytest.mark.parametrize("dm", ["none", "pending"])
async def test_with_no_approved_dm_a_job_interview_said_in_a_group_is_not_followed_up(make_app, dm):
    app = make_app()
    use(app)
    await approve_chat(app, GROUP, "The Group")
    if dm == "pending":
        await say(app, "hi dom", msg_id=1, chat=FRIEND)  # a DM that was never approved
    await say(app, INTERVIEW, msg_id=5)
    assert await notice(app, candidate(5, INTERVIEW_GIST)) == []
    [item] = items(app)
    assert (item["care"], item["state"]) == ("delicate", "dropped") and "their own DM" in item["drop_reason"]


async def test_jev_can_move_a_group_follow_up_to_their_dm_and_words_keep_it_there(make_app):
    app = make_app()
    await setup(app, Jev(care="delicate"))
    await say(app, "big day on friday, wish me luck", msg_id=5)
    await notice(app, candidate(5, "ask how the big day went"))
    assert items(app)[0]["target_chat_id"] == GROUP  # nothing in the words: the group, until Jev says otherwise
    await app.store.mark_chat_read(GROUP, 5)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert (item["care"], item["target_chat_id"], item["state"]) == ("delicate", FRIEND, "done")
    assert item["why"].endswith("would have followed up in their DM")


async def test_jev_calling_a_job_interview_plain_never_brings_it_back_to_the_group(make_app):
    app = make_app()
    await setup(app, Jev(care="plain"))
    await noted(app, text=INTERVIEW, gist=INTERVIEW_GIST)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert (item["care"], item["target_chat_id"]) == ("delicate", FRIEND)


class LeakJev:
    """The leak check of what Dom carries between chats: every message scores `score`."""

    def __init__(self, score=0.05):
        self.score = score

    async def decide(self, state, questions):
        return {name: {"type": "score", "score": self.score} for name in questions}


async def previewed(app, score=0.05):
    """A job interview said in the group, decided for her own DM with follow-ups on: Dom writes it, and it is filed for
    the owner's preview (or his card, when the leak check does not clear it)."""
    app.dispatch.jev = LeakJev(score)
    await setup(app, Jev(care="delicate"), mode="on")
    await noted(app, text=INTERVIEW, gist=INTERVIEW_GIST)
    await tick_at(app, at("2026-01-03T18:00"))
    await process_ready(app)
    [row] = await app.store.cross_chat_items()
    return row


async def test_on_a_job_interview_from_a_group_is_previewed_then_asked_in_their_dm_without_naming_the_group(make_app):
    app = make_app(contents=[ASKED_DM])
    row = await previewed(app)
    assert app.bot.of("send", FRIEND) == [] and app.bot.of("send", GROUP) == []  # nothing before the owner's window
    [item] = items(app)
    assert item["state"] == "waiting"
    [preview] = previews(app)
    # LS-11: their DM is called by their name even before they ever wrote in it, never by its number
    assert preview[2] == f'Sending this to "Fran" in {DELAY} s:\n\nhey, how did the interview go?'
    assert buttons(preview[3]["reply_markup"]) == [
        [("Cancel", f"undo:cancel:{row['id']}"), ("Don't do that", f"undo:dont:{row['id']}")],
    ]
    request = json.dumps(app.script.requests[-1])
    assert INTERVIEW_GIST in request and "The Group" not in request and INTERVIEW not in request

    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [(_, _, text, kw)] = app.bot.of("send", FRIEND)
    assert text == "hey, how did the interview go?" and kw.get("reply_parameters") is None  # never a reply to the group
    [item] = items(app)
    assert item["state"] == "done" and item["why"].endswith("followed up in their DM, after the owner's preview")
    assert await app.store.kv_get(STARTED) == "2026-01-03/1"
    assert await app.store.kv_get(f"{SENT_COUNT}:{FRIEND}") == "2026-01-03/1"
    assert await app.store.kv_get(f"{LAST_MESSAGE}:{FRIEND}") == str((await app.store.latest_chat_message(FRIEND))[0])
    assert await app.store.kv_get(f"{SENT_COUNT}:{GROUP}") is None

    assert (await tap(app, f"undo:unsend:{row['id']}")).startswith("Unsent.")
    assert app.bot.of("delete", FRIEND)


async def test_the_log_says_a_follow_up_waiting_on_the_owners_preview_was_shown_to_him_first(make_app, browser):
    app = make_app(contents=[ASKED_DM])
    await previewed(app)
    async with browser(app) as client:
        [row] = (await client.get("/api/between-chats")).json()["items"]
        assert row["state_label"] == "Shown to you first"
        app.dispatch.now.advance(seconds=DELAY)
        await process_ready(app)
        [row] = (await client.get("/api/between-chats")).json()["items"]
        assert row["state_label"] == "Checked back"  # Dom's own words, never "your answer"
        [carried] = await app.store.cross_chat_items()
        await tap(app, f"undo:unsend:{carried['id']}")
        [row] = (await client.get("/api/between-chats")).json()["items"]
        assert row["state_label"] == "Checked back, then you unsent it"


async def test_cancel_on_the_preview_sends_nothing_and_settles_the_follow_up(make_app):
    app = make_app(contents=[ASKED_DM])
    row = await previewed(app)
    assert await tap(app, f"undo:cancel:{row['id']}") == "Cancelled. Nothing was sent."
    app.dispatch.now.advance(seconds=DELAY * 2)
    await process_ready(app)
    await app.dispatch.follow_ups.tick()
    assert app.bot.of("send", FRIEND) == []
    [item] = items(app)
    assert (item["state"], item["drop_reason"]) == ("dropped", "not sent: cancelled")


async def test_dont_do_that_on_a_follow_up_stops_it_and_stops_checking_back_there(make_app):
    app = make_app(contents=[ASKED_DM])
    row = await previewed(app)
    assert await tap(app, f"undo:dont:{row['id']}") == "Stopped. What should I stop doing?"
    assert (await tap(app, f"undo:dont:{row['id']}:chat")).startswith("Got it: I won't check back like that again")
    [rule] = [dict(r) for r in app.store._conn.execute("SELECT * FROM mind_rules")]
    assert (rule["scope"], rule["chat_id"], rule["kind"], rule["effect"]) == ("chat", FRIEND, "follow_up", "never")
    app.dispatch.now.advance(seconds=DELAY * 2)
    await process_ready(app)
    assert app.bot.of("send", FRIEND) == []
    assert items(app)[0]["state"] == "dropped"
    await tap(app, f"undo:dont:{row['id']}")
    await tap(app, f"undo:dont:{row['id']}:like")
    lesson = [dict(r) for r in app.store._conn.execute("SELECT * FROM mind_rules")][-1]
    assert (lesson["kind"], lesson["effect"], lesson["description"]) == (
        "follow_up", "never", f"things like: {INTERVIEW_GIST}")


async def test_a_leak_check_that_does_not_clear_it_asks_the_owner_on_a_card(make_app):
    app = make_app(contents=[ASKED_DM])
    row = await previewed(app, score=0.9)
    assert row["status"] == "awaiting_approval" and row["send_after"] is None
    app.dispatch.now.advance(seconds=DELAY * 2)
    await process_ready(app)
    assert app.bot.of("send", FRIEND) == [] and items(app)[0]["state"] == "waiting"
    [card] = await app.proposals.pending()
    assert await app.proposals.decide(card["id"], True) == "Approved"
    await process_ready(app)
    [(_, _, text, _)] = app.bot.of("send", FRIEND)
    assert text == "hey, how did the interview go?" and items(app)[0]["state"] == "done"


@pytest.mark.parametrize("change", ["rule", "shadow"])
async def test_a_change_during_the_preview_is_checked_again_at_the_send(make_app, change):
    app = make_app(contents=[ASKED_DM])
    await previewed(app)
    if change == "rule":
        await app.store.add_mind_rule(app.dispatch.now(), scope="chat", effect="never", kind="follow_up", chat_id=GROUP,
                                      source="dashboard")
    elif change == "shadow":
        use(app, app.dispatch.follow_ups.jev(), mode="shadow")
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [call for call in app.bot.of("send", FRIEND) if "interview" in call[2]] == []
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"].startswith("not sent: ")


@pytest.mark.parametrize("closes", ["she writes", "quiet hours start"])
async def test_a_moment_that_closes_during_the_preview_holds_the_follow_up_instead_of_dropping_it(make_app, closes):
    """A direct follow-up waits for its moment; one carried to their DM does the same, and is shown again then."""
    app = make_app(contents=[ASKED_DM, ASKED_DM])
    await previewed(app)
    if closes == "she writes":
        await say(app, "omw home now", msg_id=9, chat=FRIEND)  # not its moment
    else:
        now = app.dispatch.now()
        window = f"{now:%H:%M}-{now + timedelta(hours=2):%H:%M}"
        app.config = app.config.model_copy(update={
            "between_chats": BetweenChatsConfig(follow_ups="on", pass_on="off", quiet_hours=window),
        })
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert [call for call in app.bot.of("send", FRIEND) if "interview" in call[2]] == []
    [item] = items(app)
    assert item["state"] == "acting" and item["drop_reason"] is None and item["waited_at"] is not None
    [held] = await app.store.cross_chat_items()
    assert held["status"] == "dropped" and held["drop_reason"].startswith("held back: ")
    # its moment comes: the follow-up is written and shown again, and goes out after the owner's window
    app.config = app.config.model_copy(update={"between_chats": BetweenChatsConfig(follow_ups="on", pass_on="off")})
    await app.store.mark_chat_read(FRIEND, 9)
    app.dispatch.now.advance(hours=2)
    await app.dispatch.follow_ups.tick()
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [(_, _, text, _)] = [call for call in app.bot.of("send", FRIEND) if "interview" in call[2]]
    assert text == "hey, how did the interview go?"
    [item] = items(app)
    assert item["state"] == "done"


async def test_what_she_wrote_during_the_preview_is_decided_over_again_once_the_follow_up_is_held(make_app):
    """A hold keeps the follow-up's decided time: her message, newer than that, makes Jev decide again at its next moment."""
    app = make_app(contents=[ASKED_DM, ASKED_DM])
    await previewed(app)
    jev = app.dispatch.follow_ups.jev()
    app.dispatch.now.advance(seconds=5)  # after it was decided
    await say(app, "omw home now", msg_id=9, chat=FRIEND)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    [item] = items(app)
    assert item["state"] == "acting"
    decided = len(jev.calls)
    await app.store.mark_chat_read(FRIEND, 9)
    app.dispatch.now.advance(hours=2)  # her chat is quiet again
    await app.dispatch.follow_ups.tick()
    assert len(jev.calls) == decided + 1


@pytest.mark.parametrize("where", ["dm", "group"])
async def test_the_owners_never_switch_on_either_their_dm_or_the_group_stops_it(make_app, where):
    app = make_app(contents=[ASKED_DM])
    await setup(app, Jev(care="delicate"), mode="on")
    await noted(app, text=INTERVIEW, gist=INTERVIEW_GIST)
    await app.store.add_mind_rule(app.dispatch.now(), scope="chat", effect="never", kind="follow_up",
                                  chat_id=FRIEND if where == "dm" else GROUP, source="dashboard")
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and "the owner's rule" in item["drop_reason"]
    assert app.bot.of("send", FRIEND) == []


async def test_the_owners_never_switch_on_their_dm_stops_it_being_noted(make_app):
    app = make_app()
    await setup(app)
    await app.store.add_mind_rule(app.dispatch.now(), scope="chat", effect="never", kind="follow_up", chat_id=FRIEND,
                                  source="dashboard")
    await say(app, INTERVIEW, msg_id=5)
    assert await notice(app, candidate(5, INTERVIEW_GIST)) == []
    assert "the owner's rule" in items(app)[0]["drop_reason"]


async def test_a_reply_in_their_dm_never_weaves_in_a_job_interview_from_the_group_it_goes_by_preview(make_app):
    app = make_app(contents=[ASKED_DM])
    app.dispatch.jev = LeakJev(0.05)
    await setup(app, Jev(care="delicate"), mode="on")
    await noted(app, text=INTERVIEW, gist=INTERVIEW_GIST)
    await tick_at(app, at("2026-01-03T23:00"))  # quiet hours: decided, it waits
    [item] = items(app)
    assert (item["state"], item["target_chat_id"]) == ("acting", FRIEND)
    await say(app, "can't sleep lol", msg_id=6, chat=FRIEND)  # a reply turn in her DM: not a moment to weave it in
    assert await offered(app) == [] and await offered(app, GROUP, "group") == []
    await app.dispatch.follow_ups.woven(FRIEND, ["haha same. how did the interview go?"], [item["id"]])
    [item] = items(app)
    assert item["state"] == "acting"  # never settled by a reply either
    await app.store.mark_chat_read(FRIEND, 6)
    await tick_at(app, at("2026-01-04T04:00"))  # still quiet: it waits
    await tick_at(app, at("2026-01-04T09:00"))  # it goes only the cross-chat way: the owner's preview first
    await process_ready(app)
    [row] = await app.store.cross_chat_items()
    assert row["target_chat_id"] == FRIEND and items(app)[0]["state"] == "waiting"
    assert len(previews(app)) == 1


async def test_a_follow_up_for_their_dm_at_the_cross_chat_daily_cap_is_dropped_with_a_clear_reason(make_app):
    app = make_app(contents=[ASKED_DM])
    app.store._cross_chat_send_count = lambda day_start: 10  # the day's ten messages to other chats are spent
    app.dispatch.jev = LeakJev(0.05)
    await setup(app, Jev(care="delicate"), mode="on")
    await noted(app, text=INTERVIEW, gist=INTERVIEW_GIST)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == (
        "not sent: the owner's queue for other chats was full (The daily limit for messages to other chats has been "
        "reached.)")
    assert await app.store.cross_chat_items() == [] and previews(app) == []


async def test_once_in_three_days_counts_a_dm_follow_up_from_a_group(make_app):
    app = make_app(contents=[ASKED_DM])
    await previewed(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert items(app)[0]["state"] == "done"
    [first] = items(app)  # something else she said in the group, a day later: not within 3 days of the DM one
    other = {**first, "id": first["id"] + 1, "target_chat_id": GROUP, "care": "plain", "state": "acting"}
    assert await app.dispatch.follow_ups.wait_reason(other, at("2026-01-04T18:00")) == (
        "he checked back with them in the last 3 days")


def test_a_database_at_73_takes_delicate_and_keeps_its_items(tmp_path):
    import sqlite3

    from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database

    db = tmp_path / "dom.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for version, name in MIGRATIONS:
        if version > 73:
            break
        conn.executescript((MIGRATIONS_DIR / name).read_text())
    row = ("follow_up", GROUP, "group", "The Group", 5, FRIEND, "ask how it went", "personal", GROUP, "d", "acting",
           "noted", "c", "u", "e", 1, "w")
    insert = ("INSERT INTO mind (kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, care, "
              "target_chat_id, due_at, state, why, created_at, updated_at, expires_at, shadow, waited_at) "
              "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
    conn.execute(insert, row)
    conn.execute(insert, row)
    conn.execute("DELETE FROM mind WHERE id = 2")
    conn.close()
    assert [(v, n) for v, n in MIGRATIONS if v > 73][0] == (74, "0073_mind_delicate.sql")
    assert migrate_database(db) == TARGET_VERSION
    conn = sqlite3.connect(db, isolation_level=None)
    [kept] = conn.execute("SELECT id, kind, care, target_chat_id, shadow, waited_at FROM mind").fetchall()
    assert kept == (1, "follow_up", "personal", GROUP, 1, "w")
    assert conn.execute(insert, (*row[:7], "delicate", *row[8:])).lastrowid == 3  # a deleted id is never given again
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (*row[:7], "secret", *row[8:]))
    assert "REFERENCES mind(id)" in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'cross_chat'").fetchone()[0]
    assert {r[1] for r in conn.execute("PRAGMA index_list(mind)")} >= {"idx_mind_open", "idx_mind_source"}
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
    assert migrate_database(db) == TARGET_VERSION


# ---- privacy review of the delicate level (PR #344) --------------------------------------------------------------


@pytest.mark.parametrize(("texts", "care"), [
    (("ask how the interview went after her dad's funeral",), "sensitive"),  # every list counts, not the first hit
    (("ask how the interview at the queer film fest went",), "sensitive"),
    (("ask how the interview went", "interview friday, right after grandma's funeral"), "sensitive"),  # the message too
    (("ask how the job interview went",), "delicate"),
    (("ask how the exam went",), "delicate"),
    (("ask how her finals went",), "delicate"),
    (("ask if the test results came back",), "delicate"),
    (("ask about the biopsy results",), "sensitive"),
    (("ask how the scan results were",), "sensitive"),
    (("ask if the HIV test came back",), "sensitive"),
    (("ask about the lab results",), "sensitive"),
    (("ask about the x-ray results",), "sensitive"),
    (("ask about the PCR swab results",), "sensitive"),
    (("ask about the results of my ECG",), "sensitive"),
    (("ask how the EKG went",), "sensitive"),
    (("ask how the colonoscopy went",), "sensitive"),
    (("ask about the screening",), "sensitive"),
    (("ask how the tryouts went",), "plain"),
    (("How the pitch went on 4 March",), "plain"),  # LS-3: a month is no protest march
    (("ask how clearing the desk went", "ok ill clear my desk before the aircon guy comes"), "plain"),  # "I'll"
    (("ask how the fast food stall did", "charging my phone then heading out"), "plain"),
    (("ask about the eating disorder support group",), "sensitive"),
    # review of #386: each sense a stem reaches still counts unless the phrase is exactly an ordinary one
    (("ask how the breast screen went", "I have a breast screen tomorrow"), "sensitive"),
    (("ask how it went with the landlord", "they are charging me tomorrow"), "sensitive"),
    (("ask how it went", "my breast screen time is 3pm"), "sensitive"),  # "screen time" is not always the phone's
    (("ask how it went", "they're charging phone thieves now"), "sensitive"),  # nor "charging phone"
    (("ask how it went", "they are charging the phone thieves"), "sensitive"),
    (("ask how the fast went", "I am going to fast tomorrow"), "sensitive"),
    (("ask how the march went", "joining the march on saturday"), "sensitive"),
    (("ask how friday went", "my sentences come up friday"), "sensitive"),
    (("ask how lunch went", "not eating much lately"), "sensitive"),
    (("ask how she is feeling", "been ill all week"), "sensitive"),  # "ill" in an illness phrase still counts
    (("ask how saturday went", "going to the wake on saturday"), "sensitive"),  # and "wake" in a mourning one
    (("ask how the early start went", "wake me up at 6 tmr"), "plain"),
])
def test_the_word_lists_read_every_kind_and_the_message_too(texts, care):
    assert fu.care_of(*texts) == care


async def test_a_job_interview_said_in_a_group_right_after_a_funeral_is_not_followed_up(make_app):
    app = make_app()
    await setup(app)
    await say(app, "interview friday, right after grandma's funeral", msg_id=5)
    assert await notice(app, candidate(5, INTERVIEW_GIST)) == []
    [item] = items(app)
    assert (item["care"], item["state"]) == ("sensitive", "dropped")


async def test_deciding_reads_the_message_too_so_jev_calling_it_plain_cannot_take_it_to_the_group(make_app):
    app = make_app()
    await setup(app, Jev(care="plain"))
    await noted(app, text="my thing comes back on friday", gist="ask if it came back")
    # noted by older code, which read the gist alone: its message speaks of a biopsy
    app.store._conn.execute("UPDATE messages SET text = 'my results come back on friday after the biopsy' "
                            "WHERE chat_id = ? AND msg_id = 5", (str(GROUP),))
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert (item["care"], item["state"]) == ("sensitive", "dropped")


async def test_a_reply_turn_in_the_group_is_never_offered_one_jev_moved_to_their_dm(make_app):
    app = make_app()
    jev = Jev(care="personal")
    await acting_in(app, chat=GROUP, scope="group", jev=jev)
    jev.answers["care"] = "delicate"  # what she says next makes it one-to-one
    await say(app, "still nervous about it tbh", msg_id=6)
    assert await offered(app, GROUP, "group") == []
    [item] = items(app)
    assert (item["state"], item["target_chat_id"]) == ("acting", FRIEND)


async def test_the_groups_may_pass_on_switch_keeps_it_out_of_their_dm(make_app):
    app = make_app()
    await setup(app)
    await app.store.set_may_pass_on(GROUP, False)
    await say(app, INTERVIEW, msg_id=5)
    assert await notice(app, candidate(5, INTERVIEW_GIST)) == []
    assert "the group's switch" in items(app)[0]["drop_reason"]


async def test_the_groups_switch_turned_off_after_it_was_noted_drops_it(make_app):
    app = make_app(contents=[ASKED_DM])
    await setup(app, Jev(care="delicate"), mode="on")
    await noted(app, text=INTERVIEW, gist=INTERVIEW_GIST)
    await app.store.set_may_pass_on(GROUP, False)
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and "the group's switch" in item["drop_reason"]
    assert app.bot.of("send", FRIEND) == []


async def say_as(app, text, *, msg_id, sender, name):
    from aiogram.types import User

    message = tg(chat_id=GROUP, sender=sender, msg_id=msg_id, text=text, chat_type="supergroup").model_copy(update={
        "date": app.dispatch.now(), "from_user": User(id=sender, is_bot=False, first_name=name, username=name.lower()),
    })
    await handle_message(app, message)
    await drain_dispatch(app.dispatch)


@pytest.mark.parametrize("gist", ["ask how the interview went that The Group heard about",
                                  "ask how the job interview went that Priya drove her to"])
async def test_a_gist_for_their_dm_that_names_the_group_or_someone_else_in_it_is_refused(make_app, gist):
    app = make_app()
    await setup(app)
    await say_as(app, "good luck!!", msg_id=4, sender=333, name="Priya")
    await say(app, INTERVIEW, msg_id=5)
    assert await notice(app, candidate(5, gist)) == []
    assert items(app)[-1]["drop_reason"] == "the gist names the group or someone in it"


async def test_a_gist_jev_moves_to_their_dm_that_names_the_group_or_someone_in_it_is_dropped(make_app):
    app = make_app()
    await setup(app, Jev(care="delicate"))
    await say_as(app, "good luck!!", msg_id=4, sender=333, name="Priya")
    await say(app, "big day tomorrow!", msg_id=5)
    gist = "ask how the big day went, the one Priya and The Group know about"
    assert len(await notice(app, candidate(5, gist))) == 1  # plain: it stays in the group, which it may name
    assert items(app)[0]["target_chat_id"] == GROUP
    await app.store.mark_chat_read(GROUP, 5)
    await tick_at(app, at("2026-01-03T18:00"))  # Jev calls it delicate: their DM, where it must not name them
    [item] = items(app)
    assert item["state"] == "dropped" and item["drop_reason"] == "the gist names the group or someone in it"


async def test_a_gist_for_their_dm_may_name_them(make_app):
    app = make_app()
    await setup(app)
    await say_as(app, "good luck!!", msg_id=4, sender=333, name="Priya")
    await say(app, INTERVIEW, msg_id=5)
    assert len(await notice(app, candidate(5, "ask Fran how the job interview went"))) == 1


async def test_a_gist_copying_six_words_is_a_quote_even_when_they_are_names_and_times(make_app):
    app = make_app()  # review of #386: the chat's known names shield nothing
    await setup(app)
    await say(app, "fran meets the group at 6pm friday for the tryouts", msg_id=5)
    assert await notice(app, candidate(5, "Fran meets The Group at 6pm Friday")) == []
    assert items(app)[-1]["drop_reason"] == "the gist quotes the message"


async def test_a_gist_that_stays_in_the_group_may_name_it(make_app):
    app = make_app()
    await setup(app)
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    assert len(await notice(app, candidate(5, "ask Fran how the tryouts went"))) == 1


async def test_jev_reads_what_they_told_dom_in_their_dm_since(make_app):
    app = make_app()
    jev = Jev(care="delicate", still_open="no")
    await setup(app, jev)
    await say(app, INTERVIEW, msg_id=5)
    await notice(app, candidate(5, INTERVIEW_GIST))
    app.dispatch.now.advance(hours=1)
    await say(app, "btw the interview went great, got the offer!", msg_id=6, chat=FRIEND)
    await app.store.mark_chat_read(GROUP, 5)
    await tick_at(app, at("2026-01-03T18:00"))
    [(state, _)] = jev.calls
    assert "<since_in_their_dm_with_dom>" in state and "got the offer" in state
    assert items(app)[0]["state"] == "dropped"


async def test_jev_is_asked_whether_it_fits_in_their_dm_when_that_is_where_it_would_go(make_app):
    # LS-6: asked whether a friend would bring it up "in this chat" while the state said Dom would ask them in their DM,
    # live Jev split yes/no at 0.06-0.42 on every group-to-DM case; asked about their DM, 0.70-0.92.
    app = make_app()
    jev = Jev(care="delicate")
    await setup(app, jev)
    await say(app, INTERVIEW, msg_id=5)
    await notice(app, candidate(5, INTERVIEW_GIST))
    await app.store.mark_chat_read(GROUP, 5)
    await tick_at(app, at("2026-01-03T18:00"))
    [(state, questions)] = jev.calls
    fits = questions["fits"]["instructions"] + " ".join(questions["fits"]["criteria"].values())
    assert "their own DM" in fits and "this chat" not in fits and " here" not in fits
    assert "privately, in their own DM with him" in state


async def test_the_canary_asks_a_group_case_bound_for_their_dm_as_production_does(make_app):
    asked = {}

    class Recording(CanaryJev):
        async def decide(self, state, questions):
            case = next(case for gist, case in self.cases.items() if f"<follow_up>{gist}</follow_up>" in state.replace("&amp;", "&"))
            asked[case["id"]] = (state, questions)
            return await super().decide(state, questions)

    app = make_app()
    use(app, Recording())
    assert await app.dispatch.follow_ups.canary() == ([], True)
    state, questions = asked["driving"]  # a test, said in a group: the words send it to Omar's DM
    assert "their own DM" in questions["fits"]["instructions"] and "<since_in_their_dm_with_dom>" in state
    state, questions = asked["sourdough"]  # plain: asked about the group
    assert "this chat" in questions["fits"]["instructions"] and "privately" not in state


async def test_a_message_id_sent_as_a_string_is_still_noted(make_app):
    app = make_app()
    await setup(app)
    await say(app, f"trying out for the team, {TRIP}", msg_id=5)
    [item_id] = await notice(app, candidate("5"))
    assert items(app)[0]["source_msg_id"] == 5


# ---- whose words: a forward is not the forwarder's (EB6) ------------------------------------------------------------


def forwarded(app, chat, msg_id):
    app.store._conn.execute("UPDATE messages SET forwarded = 1 WHERE chat_id = ? AND msg_id = ?", (str(chat), msg_id))


async def test_a_forwarded_job_interview_is_never_followed_up_with_the_forwarder(make_app):
    app = make_app()
    await setup(app)
    await say(app, INTERVIEW, msg_id=5)
    forwarded(app, GROUP, 5)  # someone else's interview, forwarded (or via an inline bot, or quoting another chat)
    assert await notice(app, candidate(5, INTERVIEW_GIST)) == []
    [item] = items(app)
    assert item["state"] == "dropped" and "forward" in item["drop_reason"]


async def test_a_follow_up_whose_message_turns_out_forwarded_is_dropped_before_it_goes(make_app):
    app = make_app()
    await setup(app, Jev())
    await noted(app)
    forwarded(app, GROUP, 5)  # as a message noted by older code, before its provenance was read
    await tick_at(app, at("2026-01-03T18:00"))
    [item] = items(app)
    assert item["state"] == "dropped" and "forward" in item["drop_reason"]


# ---- a group that became a supergroup: its message stays in the old chat, numbered as it was ------------------------


UPGRADED = -1005050


async def test_a_follow_up_from_an_upgraded_group_reads_its_own_message_not_the_supergroups(make_app):
    app = make_app()
    await setup(app, Jev())
    item_id = await noted(app)
    await app.store.migrate_chat(GROUP, UPGRADED, title="The Group")
    item = await app.store.mind_item(item_id)
    assert (item["source_chat_id"], item["target_chat_id"]) == (UPGRADED, UPGRADED)
    assert await app.dispatch.follow_ups._gone(item) is None  # its message is in the old chat, not deleted
    await say(app, "who is bringing snacks", msg_id=5, chat=UPGRADED)  # the supergroup's own, unrelated message 5
    await app.store.record_message_edit(str(GROUP), 5, "trying out for the team, never mind")
    assert await app.dispatch.follow_ups._gone(item) == "the message it rests on was edited"


async def test_a_follow_up_after_the_upgrade_replies_to_no_message_of_another_chat(make_app, monkeypatch):
    app = make_app(contents=[ASKED])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    await setup(app, Jev(), mode="on")
    await noted(app)
    await app.store.migrate_chat(GROUP, UPGRADED, title="The Group")
    await tick_at(app, at("2026-01-03T18:00"))
    [(_, _, text, kw)] = app.bot.of("send", UPGRADED)
    assert text == "so how did the tryouts go??" and kw.get("reply_parameters") is None
    assert "message 5" not in json.dumps(app.script.requests[-1])


async def test_a_follow_up_in_its_own_chat_is_held_when_the_leak_check_cannot_run(make_app, monkeypatch):
    from dom import guard

    async def unavailable(*a, **kw):
        return None

    app = make_app(contents=[ASKED])
    monkeypatch.setattr(type(app.dispatch.openers), "_group_can_send", lambda self, chat: _true())
    monkeypatch.setattr(guard, "chat_leak_score", unavailable)
    app.dispatch.jev = object()
    await setup(app, Jev(), mode="on")
    app.config = app.config.model_copy(update={"leak_check": True})
    await noted(app)
    await tick_at(app, at("2026-01-03T18:00"))
    assert app.bot.of("send", GROUP) == []
    assert items(app)[0]["drop_reason"] == "held back: possible leak"


def test_the_gist_names_the_thing_not_the_person():
    """F-11: Between chats showed "You: Ask how the lunch with his friend went." The gist the owner reads beside his own
    name is asked for without he or his."""
    assert '"how the Suntec lunch went"' in MIND_NOTE and "never he, she, his or her" in MIND_NOTE


async def test_listing_shows_the_follow_ups_waiting_with_their_numbers(make_app):
    """Live F-7 re-check: asked which of two, the model could only list rules and then claimed it had closed one."""
    from test_cross_chat import call_tool

    app = make_app()
    await setup(app)
    assert (await call_tool(app, "owner_dm", OWNER, "between_chats", action="list")).startswith("No rules")
    [first] = await open_in_dm(app, [("pottery class on Saturday", "Ask how the pottery class went")])
    listed = await call_tool(app, "owner_dm", OWNER, "between_chats", action="list")
    assert f'#{first} "Ask how the pottery class went"' in listed and "action=drop" in listed
