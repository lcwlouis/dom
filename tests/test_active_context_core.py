"""Protected Active Context: the pure parts. The picker mapping (§3.2), the draft checks V1-V9 with Appendix A's
word lists (§3.3), rendering (§3.1, §3.6) and the read call's inputs (§5.1, I2)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from dom.active_context import canary, checks, picker, reading, render
from dom.active_context import words as W
from dom.active_context.seeds import SEED_FAMILIES
from dom.active_context.sensitive_words import SENSITIVE_KINDS, TIME_WORDS

UTC = timezone.utc


def ans(choice: str, confidence: float | None = 0.9, probabilities: dict | None = None) -> dict:
    answer = {"type": "choice", "choice": choice}
    if confidence is not None:
        answer["confidence"] = confidence
    if probabilities is not None:
        answer["probabilities"] = probabilities
    return answer


def answers(**kw) -> dict:
    base = {"subject": ans("owner_now"), "sensitive": ans("none"), "family": ans("f_out")}
    base.update(kw)
    return base


# ---- the picker (§3.2) ---------------------------------------------------------------------------------------------

def test_subject_gate_keeps_the_pick():  # T5: "my mum's on a flight"
    assert picker.stage1(answers(subject=ans("someone_else"))).outcome == "unchanged"
    assert picker.stage1(answers(subject=ans("owner_now", 0.79))).outcome == "unchanged"


def test_back_from_the_dentist_clears_without_consulting_sensitive():  # SF-1
    result = picker.stage1(answers(family=ans("done", 0.9), sensitive=ans("health", 0.95)))
    assert result.outcome == "clear"


def test_remind_me_to_pay_rent_changes_nothing():
    result = picker.stage1(answers(family=ans("no_change", 0.7), sensitive=ans("money", 0.9)))
    assert result.outcome == "unchanged"


def test_no_change_below_its_floor_clears_to_say_less():  # N-5
    assert picker.stage1(answers(family=ans("no_change", 0.4))).outcome == "clear"


def test_done_below_confidence_changes_nothing():
    assert picker.stage1(answers(family=ans("done", 0.7))).outcome == "unchanged"


def test_sensitive_lets_a_pick_through_only_as_a_confident_none():  # S1, T4
    low = answers(sensitive=ans("health", 0.45, {"health": 0.45, "none": 0.35}))
    assert picker.stage1(low).outcome == "busy"
    assert picker.stage1(answers(sensitive=ans("none", 0.79))).outcome == "busy"
    assert picker.stage1(answers(sensitive=ans("none", 0.8))).outcome == "stage2"


def test_answers_are_used_by_their_own_confidence_never_summed_probabilities():
    # A single reported probability is insufficient to relax the floor.
    result = picker.stage1(answers(family=ans("f_out", 0.6, {"f_out": 0.95})))
    assert result.outcome == "busy" and result.reason == "unsure"


def test_family_margin_is_shared_by_canary_and_live_picker():
    read = answers(family=ans("f_out", 0.55, {"f_out": 0.60, "f_errands": 0.35, "no_change": 0.05}))
    case = {"expect": {"family": "f_out"}}
    assert canary.judge(case, read)
    assert picker.stage1(read) == picker.Stage1("stage2", family="out")
    for key, value, alternative in (("subject", "owner_now", "none"), ("sensitive", "none", "health")):
        guarded = {**read, key: ans(value, 0.79, {value: 0.95, alternative: 0.05})}
        assert not canary.judge({"expect": {key: value}}, guarded)
        assert picker.stage1(guarded).outcome != "stage2"


@pytest.mark.parametrize(("confidence", "probabilities"), [
    (0.54, {"f_out": 0.9, "f_errands": 0.1}),
    (0.60, {"f_out": 0.60, "f_errands": 0.36}),
    (0.60, {"f_out": 0.45, "f_errands": 0.55}),
    (0.60, {"f_errands": 0.10, "f_busy": 0.15}),
    (0.60, {"f_out": 0.65, "f_errands": float("nan")}),
    (0.60, None),
])
def test_subthreshold_family_requires_a_valid_winning_margin(confidence, probabilities):
    read = answers(family=ans("f_out", confidence, probabilities))
    assert not canary.judge({"expect": {"family": "f_out"}}, read)
    assert picker.stage1(read).outcome == "busy"


@pytest.mark.parametrize(("question", "value"), [
    ("family", "f_working"), ("family", "f_at_home"), ("family", "done"), ("family", "none_fits"),
    ("correction", "more"), ("entry", "e101"), ("declining", "yes"), ("declining", "no"),
])
def test_other_answers_keep_standard_floor(question, value):
    assert not picker.accepts(question, ans(value, 0.79, {value: 0.9, "alternative": 0.1}))
    assert picker.accepts(question, ans(value, 0.8))


def test_canary_expect_abstain_rejects_a_confident_choice():
    case = {"expect_abstain": ["family"]}
    low = answers(family=ans("none_fits", 0.4))
    assert canary.judge(case, low)
    assert picker.stage1(low) == picker.Stage1("busy", reason="unsure")  # no draft under the live floor
    assert canary.judge(case, answers(family=ans("f_busy", 0.4)))
    assert not canary.judge(case, answers(family=ans("none_fits", 0.8)))
    assert not canary.judge(case, answers(family=ans("f_busy", 0.99)))
    assert not canary.judge(case, {})
    assert not canary.judge(case, None)


def test_declining_cover_keeps_the_standard_floor_however_far_ahead_yes_is():
    from dom.active_context.plan import ReadPlan, plan_cover

    case = {"expect": {"declining": "yes"}}
    for conf, accepted in ((0.8, True), (0.79, False)):
        read = {"declining": ans("yes", conf, {"yes": 0.99, "no": 0.01})}
        plan = ReadPlan(seq=1, source_ids=[1], epoch=0)
        assert canary.judge(case, read) == accepted
        plan_cover(plan, read, covers_on=True, current_family="at_home")
        assert plan.cover == ("tired" if accepted else None)


def test_missing_confidence_counts_as_zero():
    assert picker.stage1(answers(subject=ans("owner_now", None))).outcome == "unchanged"
    assert picker.stage1(answers(sensitive=ans("none", None))).outcome == "busy"


def test_busy_family_runs_no_stage_two_and_drafts_nothing():  # N-6
    result = picker.stage1(answers(family=ans("f_busy")))
    assert result.outcome == "busy" and not result.draft


def test_none_fits_is_busy_with_a_draft():
    result = picker.stage1(answers(family=ans("none_fits")))
    assert result.outcome == "busy" and result.draft


def test_stage_two_mapping():
    assert picker.stage2(ans("e12")).entry == 12
    other = picker.stage2(ans("other"))
    assert other.entry is None and other.draft
    assert picker.stage2(ans("e12", 0.79)).entry is None
    assert picker.stage2(None).entry is None and not picker.stage2(None).draft  # a stage-2 failure: the general entry


# ---- the checks (§3.3) ---------------------------------------------------------------------------------------------

def inputs(**kw) -> checks.CheckInputs:
    base = dict(sources=[], names=frozenset(), private=(frozenset(), True), common=W.common_words(), entries=[],
                secret_check=lambda text: True)
    base.update(kw)
    return checks.CheckInputs(**base)


@pytest.mark.parametrize("predicate", ["Is at a concert", "at a concert", "is at concert 2", "is", "is a b c d e f g h",
                                       "is at the café", "is at a concert!"])
def test_v1_shape_refuses(predicate):
    assert checks.code_checks(predicate, inputs()).stage == "V1"


def test_v2_refuses_a_known_name_and_a_failed_read():  # T3
    assert checks.code_checks("is out with marlow", inputs(names=frozenset({"Marlow Quist"}))).stage == "V2"
    assert checks.code_checks("is at a concert", inputs(names=None)).stage == "V2"


def test_v3_refuses_copied_words_and_a_missing_list():  # T3
    copied = inputs(sources=["off to the zephyr hall tonight"])
    assert checks.code_checks("is off to the zephyr hall", copied).stage == "V3"
    rare = inputs(sources=["at the quillbrook"])
    assert checks.code_checks("is at quillbrook", rare).stage == "V3"
    assert checks.code_checks("is at a concert", inputs(common=None)).stage == "V3"


def test_v4_refuses_a_private_term_and_an_incomplete_set():
    assert checks.code_checks("is at ferngully", inputs(private=(frozenset({"ferngully"}), True))).stage == "V4"
    assert checks.code_checks("is at a concert", inputs(private=(frozenset(), False))).stage == "V4"


@pytest.mark.parametrize("kind", sorted(SENSITIVE_KINDS))
def test_v5_word_lists_refuse_each_kind(kind):  # T4
    word = SENSITIVE_KINDS[kind][0]
    assert checks.code_checks(f"is at the {word}", inputs()).stage == "V5"


def test_v5_matches_stems_on_both_sides():  # N-2
    assert W.sensitive_kind("is at masses") == "religion"
    assert W.sensitive_kind("is on dates") == "relationships"


@pytest.mark.parametrize("text", [
    "dinner on 5 March", "Saturday 6 March at 4pm", "Thursday 4 March 2027", "march 5th", "5th march", "March 2027",
    "did you hear", "did u hear the news", "i hear you", "the fast food place", "phone charging", "charging my phone",
])
def test_v5_a_list_word_in_an_exact_ordinary_phrase_is_not_sensitive(text):  # LS-3
    assert W.sensitive_kind(text) is None
    assert "march" in TIME_WORDS  # a month is still a time word


@pytest.mark.parametrize("text", [
    "booked court 12 at east coast park", "Court 3 at 7pm", "court 12", "court 12 at 7pm", "court 4 is free", "the tennis court is free", "tennis courts by the pool",
    "badminton court", "basketball courts", "squash court", "volleyball court", "netball court", "futsal court",
    "pickleball courts", "padel court", "meet at the food court", "the food courts near work",
])
def test_v5_a_sports_or_food_court_is_not_legal(text):  # owner decision 2026-12-11
    assert W.sensitive_kind(text) is None


@pytest.mark.parametrize("text", [
    "court date next week", "he was in court", "court hearing on monday", "the court ruled", "going to court",
    "a court order", "court date at court 3", "the tennis coach's court case", "a food fight in court",
    # a number then a time unit is a span of time in court, not a court's number (follow-up to #396)
    "in court 12 days ago", "court 3 hours", "in court 2 weeks later", "court 6 months", "court 1 year", "court 10 min",
    "court 2 hrs", "court 1 hr", "court 3 d", "court 5 wk", "court 2 mo", "court 1 yr", "court 9 mins", "court 4 yrs",
    "court 3 minutes",
])
def test_v5_every_other_court_stays_legal(text):  # only the exact forms above are ordinary
    assert "court" in W.sensitive_hits(text, SENSITIVE_KINDS["legal"])  # "court date" lists under "date" first


@pytest.mark.parametrize("text", [
    "ok ill clear my desk", "ill be there at 7", "ill check with him", "wake me up at 7", "the wake up call",
    "his wake up time is 6", "i wake early", "a wake-up call", "wake up!",
])
def test_v5_ill_and_wake_are_off_the_lists(text):  # owner decision 2026-12-11: "ill" is "I'll", "wake" is waking up
    assert W.sensitive_kind(text) is None


@pytest.mark.parametrize(("text", "kind"), [
    ("I'm ill", "health"), ("I\u2019m ill today", "health"), ("im ill", "health"), ("I am ill", "health"),
    ("feeling ill", "health"), ("she felt ill at work", "health"), ("he's been ill all week", "health"),
    ("his mum fell ill", "health"), ("ill with a bad cold", "health"), ("ILL WITH SOMETHING", "health"),
    ("seriously ill", "health"), ("terminally ill", "health"), ("mentally ill", "health"),
    ("the wake is on friday", "bereavement"), ("going to the wake", "bereavement"), ("a wake for his dad", "bereavement"),
    ("her wake", "bereavement"), ("at their wake tonight", "bereavement"), ("his wake", "bereavement"),
    ("wake is on sunday", "bereavement"),
])
def test_v5_the_illness_and_mourning_phrases_still_hit(text, kind):  # owner: "ill" and "wake" only lost the chat-speak
    assert W.sensitive_kind(text) == kind


@pytest.mark.parametrize(("text", "kind"), [
    ("I'm sick", "health"), ("feeling unwell", "health"), ("the funeral is friday", "bereavement"),
    ("a date tonight", "relationships"), ("court on monday", "legal"), ("pride parade", "identity"),
])
def test_v5_the_other_ordinary_sense_words_stay(text, kind):  # only "ill" and "wake" were dropped
    assert W.sensitive_kind(text) == kind


@pytest.mark.parametrize(("text", "kind"), [
    ("the protest march on saturday", "politics"), ("join the march on saturday", "politics"),
    ("the climate march", "politics"), ("march for climate on 5 March", "politics"),  # one month use, one march
    ("in march for climate", "politics"), ("we march 5 miles tomorrow", "politics"), ("march 20 on parliament", "politics"),
    ("dinner on March 5", "politics"),  # a bare day after the month could be a count: errs sensitive (round 4)
    ("thousands march 1000 strong", "politics"), ("by mid march", "politics"), ("see you in march", "politics"),
    # no date: a month without a day could be a march, so it errs sensitive (review of #386)
    ("I am going to fast tomorrow", "religion"), ("fasting for ramadan", "religion"), ("we fast for lent", "religion"),
    ("the hearing is friday", "legal"), ("did you hear his hearing got moved", "legal"), ("he got fired", "job_change"),
])
def test_v5_the_sensitive_sense_still_hits(text, kind):  # review of #386: fail-safe toward sensitive
    assert W.sensitive_kind(text) == kind


def test_v6_refuses_time_words():
    for word in ("tomorrow", "tonight", "saturday", "week", "december"):
        assert checks.code_checks(f"is out {word}", inputs()).stage == "V6", word
    assert checks.code_checks("is working late", inputs()) is None  # "late" pins no time


def test_v7_refuses_a_secret_and_an_unreadable_config():
    assert checks.code_checks("is at a concert", inputs(secret_check=lambda text: False)).stage == "V7"

    def unreadable(text):
        raise OSError("no")

    assert checks.code_checks("is at a concert", inputs(secret_check=unreadable)).stage == "V7"


V8_FIXTURES = [
    ("is at a concert", "is at the concert", True), ("is at a concert", "is at concerts", True),
    ("is out to eat", "is out eating", True), ("is out for drinks", "is out drinking", True),
    ("is at a show", "is at a concert", False), ("is out", "is out to eat", False),
]


@pytest.mark.parametrize("a,b,dup", V8_FIXTURES)
def test_v8_fixture_table(a, b, dup):
    assert W.similar(a, b) is dup


def test_v8_refuses_a_duplicate_in_any_status():
    rejected = [checks.Entry(7, "out", "specific", "is at a concert", "rejected")]
    refusal = checks.code_checks("is at concerts", inputs(entries=rejected))
    assert refusal.stage == "V8" and refusal.duplicate == 7


def test_v9_family_rules():
    entries = [checks.Entry(1, "out", "general", "is out", "active"), checks.Entry(2, "busy", "general", "is busy", "active")]
    assert checks.family_check("busy", entries).stage == "V9"
    assert checks.family_check("nowhere", entries).stage == "V9"
    assert checks.family_check("out", entries) is None
    assert checks.family_check("new", entries).stage == "V9"  # a new family needs a general predicate
    full = entries + [checks.Entry(10 + i, "out", "specific", f"is at spot {i}", "active") for i in range(12)]
    assert checks.family_check("out", full).stage == "V9"


def test_only_the_failing_stage_fires():
    # A predicate failing only V6 reports V6, not an earlier stage.
    assert checks.code_checks("is out tomorrow", inputs()).stage == "V6"


def test_every_seed_passes_the_code_checks():
    for seed in SEED_FAMILIES:
        for predicate in (seed.general, *(p for p, _ in seed.specifics)):
            assert checks.code_checks(predicate, inputs()) is None, predicate


def test_common_word_list_is_bundled():
    words = W.common_words()
    assert words is not None and len(words) >= 3000 and "eat" in words
    assert not any(word in words for word in ("monday", "december"))


def test_time_words_cover_appendix_a():
    assert {"today", "tonight", "tomorrow", "next", "until", "till", "noon", "midnight"} <= set(TIME_WORDS)


# ---- rendering (§3.1, §3.6) ------------------------------------------------------------------------------------------

def test_part_of_day_and_rounding():
    tz = ZoneInfo("UTC")
    assert render.part_of_day(datetime(2026, 11, 28, 8, tzinfo=UTC)) == " this morning"
    assert render.part_of_day(datetime(2026, 11, 28, 13, tzinfo=UTC)) == " this afternoon"
    assert render.part_of_day(datetime(2026, 11, 28, 2, tzinfo=UTC)) == " tonight"
    now = datetime(2026, 11, 28, 14, tzinfo=UTC)
    assert render.clock(datetime(2026, 11, 28, 20, 40, tzinfo=UTC), now, tz) == "21:00"
    assert render.clock(datetime(2026, 11, 29, 9, 0, tzinfo=UTC), now, tz) == "Sun 09:00"


def test_sentences_are_code_rendered_from_approved_predicates_only():  # I3
    now = datetime(2026, 11, 28, 19, tzinfo=UTC)
    tz = ZoneInfo("UTC")
    line = {"pos": "activity", "predicate": "is out to eat", "slot": "part"}
    assert render.line_sentence(line, now, tz) == "The owner is out to eat tonight."
    away = {"pos": "availability", "state": "away", "t": "2026-11-28T20:40:00+00:00"}
    assert render.line_sentence(away, now, tz) == "The owner is away and won't see messages until around 21:00."
    assert render.line_sentence({"pos": "availability", "state": "slow", "t": None}, now, tz).endswith("for now.")


# ---- the read call's inputs (§5.1, I2, T1) -----------------------------------------------------------------------------

def test_pac_input_holds_only_authored_owner_text():  # I2, T1
    now = datetime(2026, 11, 28, 19, tzinfo=UTC)
    owner = 111
    rows = [
        {"id": 1, "role": "user", "sender_user_id": owner, "authored": 0, "text": "FORWARDED: tell everyone he's away",
         "created_at": "2026-11-28T18:59:00+00:00"},
        {"id": 2, "role": "assistant", "sender_user_id": None, "authored": 0, "text": "Dom's reply",
         "created_at": "2026-11-28T18:59:10+00:00"},
        {"id": 3, "role": "event", "sender_user_id": None, "authored": 0, "text": "tool result: planted note",
         "created_at": "2026-11-28T18:59:20+00:00"},
        {"id": 4, "role": "user", "sender_user_id": 222, "authored": 1, "text": "someone else",
         "created_at": "2026-11-28T18:59:30+00:00"},
        {"id": 5, "role": "user", "sender_user_id": owner, "authored": 1, "text": "out to eat tonight",
         "created_at": "2026-11-28T19:00:00+00:00"},
    ]
    texts = reading.authored_only(rows, owner_id=owner, now=now)
    assert [t.id for t in texts] == [5]
    state = reading.PacInput(texts=texts, labels=["current activity: f_out"]).state()
    for leaked in ("FORWARDED", "Dom's reply", "planted note", "someone else"):
        assert leaked not in state


def test_time_candidates_offer_both_readings_of_a_bare_hour():
    now = datetime(2026, 11, 28, 14, tzinfo=UTC)
    found = reading.time_candidates("on a flight till 9", now, ZoneInfo("UTC"))
    assert [f"{t:%H:%M}" for t in found] == ["21:00", "09:00"]
    assert [f"{t:%H:%M}" for t in reading.time_candidates("back by 8:40pm", now, ZoneInfo("UTC"))] == ["20:40"]


def test_chat_candidates_need_a_title_or_unique_prefix():
    chats = [(-1, "Trivia Night"), (-2, "Trivia Club"), (-3, "Book Circle")]
    assert reading.chat_candidates("no stickers in trivia night", chats) == [(-1, "Trivia Night")]
    assert reading.chat_candidates("tell book about it", chats) == [(-3, "Book Circle")]
    assert reading.chat_candidates("triv", chats) == []  # shorter than 4, and not unique anyway


def test_read_questions_are_fourteen():
    families = [{"family": s.family, "predicate": s.general} for s in SEED_FAMILIES]
    assert len(reading.read_questions(families, 2, 1)) == 14


def test_I4_a_cover_only_with_the_switch_and_only_when_consistent():
    from dom.active_context.plan import ReadPlan, plan_cover

    declining = {"declining": ans("yes"), "declining_reason": ans("obligations")}

    def cover(**kw):
        plan = ReadPlan(seq=1, source_ids=[1], epoch=0, **{k: v for k, v in kw.items() if k not in ("current", "covers_on")})
        plan_cover(plan, declining, covers_on=kw.get("covers_on", True), current_family=kw.get("current"))
        return plan.cover

    assert cover(pick="set", pick_family="at_home") == "lot_on"
    assert cover(pick="unchanged", current=None) == "lot_on"  # no pick at all
    assert cover(pick="set", pick_family="out") is None  # never replaces an out pick
    assert cover(pick="set", pick_family="busy") is None
    assert cover(pick="set", pick_family="at_home", availability=("away", None)) is None
    plan = ReadPlan(seq=1, source_ids=[1], epoch=0, pick="set", pick_family="at_home")
    plan_cover(plan, declining, covers_on=False, current_family=None)
    assert plan.cover is None
