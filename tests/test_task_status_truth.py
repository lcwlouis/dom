"""A build's status is one answer, bound to the request it is about (R1): a build held on its start card, one that did
not start, an older build or another project's success, and a partial build are never reported as done; the line Dom
says instead is where that build stands; and a card or button for a version the owner has moved on from goes. Every
failure has a legitimate-success control beside it. Names and data are made up."""

import json

import pytest
from aiogram.types import CallbackQuery, User

from dom import projects, proposals, turn_ledger
from dom.actions import Actions, Bubble, requested_actions
from dom.plugins import tools as plugin_tools
from dom.plugins.tools import DRAFT_PLUGIN_TOOL
from dom.telegram.handlers import handle_callback
from dom.tools import TurnCtx
from test_build_self_check import failed_tally
from test_desktop_worker import worker_for
from tghelpers import OWNER, ref, tg

PROJECT = "owner/plugin-score-board"
ASK = "make a score board page for the group"
WORKED = {"project": PROJECT, "plugin_name": "score_board", "built": True, "tests": "pass", "runs": "none",
          "plugin": "pass", "outcome": "done", "live": True}
FAILED = WORKED | {"plugin": "fail", "outcome": "partial", "live": False}
OTHER = {"project": "owner/kettle-clock", "plugin_name": None, "built": True, "tests": "pass", "runs": "yes",
         "plugin": "none", "outcome": "done"}
HELD_LINE = "the score_board build is waiting on your ok to start. nothing is built yet."
NOT_STARTED_LINE = "the score_board build didn't start, so nothing is built."
FAILED_LINE = "the latest score_board build failed the plugin check, so no plugin card was made and nothing new went live."
STILL_LIVE = " the earlier version is still live."


def record(result: str, tool: str = "draft_plugin", args: dict | None = None) -> turn_ledger.TurnLedger:
    ledger = turn_ledger.TurnLedger()
    ledger.record({"name": tool, "arguments": json.dumps(args or {"name": "score_board", "brief": ASK})}, result,
                  (tool, "", 0))
    return ledger


HELD = record(turn_ledger.HELD_PLUGIN_RESULT)
REFUSED = record("error: Not started: plugins are made by builds on the desktop, and builds are off here.")


async def said(draft: str, ledger=None, builds=(), owner=ASK, **more) -> list[str]:
    ctx = TurnCtx("owner_dm", OWNER, OWNER, None, None, OWNER, owner_texts=(owner,), recent_builds=tuple(builds), **more)
    out = await turn_ledger.verify(Actions(bubbles=[Bubble(text=draft)]), ledger or turn_ledger.TurnLedger(),
                                   requested_actions(owner), ctx, False)
    return [bubble.text for bubble in out.bubbles]


# ---- 1. held: only the start card waits -----------------------------------------------------------------------------


@pytest.mark.parametrize("draft", [
    "the plugin is ready",
    "the plugin is ready, want to try it?",
    "I've built the plugin",
    "score board plugin built into a draft, it's waiting on your OK card.",
    "it's done",
])
async def test_a_held_plugin_build_is_never_reported_made(draft):
    assert await said(draft, HELD) == [HELD_LINE]


async def test_a_held_plugin_build_keeps_a_true_waiting_line():
    assert await said("it's waiting on your OK before I start", HELD) == ["it's waiting on your OK before I start"]


async def test_a_build_held_on_an_earlier_turns_card_is_not_made_either():
    held = {"id": "p1234567890abcde", "project": PROJECT, "plugin_name": "score_board", "state": projects.BUILD_HELD}
    assert await said("I've built the plugin", builds=[held], owner="is it ready?") == [HELD_LINE]


# ---- 2. never someone else's success ---------------------------------------------------------------------------------


@pytest.mark.parametrize("draft", ["the plugin is ready", "it's done", "I've built the plugin"])
async def test_another_projects_success_never_answers_a_held_request(draft):
    out = await said(draft, HELD, [OTHER])
    assert out == [HELD_LINE] and "kettle" not in " ".join(out)


async def test_a_named_other_project_still_reports_its_own_true_success():
    assert await said("kettle-clock is built and the tests pass.", HELD, [OTHER]) == ["kettle-clock is built and the tests pass."]


async def test_a_live_earlier_version_never_makes_a_held_new_one_built():
    assert await said("I've built the plugin", HELD, [WORKED]) == [HELD_LINE + STILL_LIVE]


@pytest.mark.parametrize("draft", ["the plugin is still live", "the earlier version is still live."])
async def test_a_live_earlier_version_is_still_reported_live(draft):
    assert await said(draft, HELD, [WORKED]) == [draft]


@pytest.mark.parametrize("draft", ["the plugin is ready", "it's done"])
async def test_a_build_that_did_not_start_never_claims_or_borrows_success(draft):
    for _ in range(2):  # the same answer every time
        assert await said(draft, REFUSED, [OTHER]) == [NOT_STARTED_LINE]


async def test_a_draft_refused_with_builds_off_claims_nothing_the_same_way_twice(make_app):
    app = make_app()
    await worker_for(app, "not a tool call")
    off = app.config.desktop.builds.model_copy(update={"enabled": False})
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={"builds": off})})
    args = {"name": "score_board", "brief": ASK}
    result = await DRAFT_PLUGIN_TOOL.handler(args, owner_turn(app))
    assert result.startswith("error: Not started")
    ledger = record(result)
    assert [(item.outcome, item.facts.get("project")) for item in ledger.entries] == [("refused", PROJECT)]
    runs = [[await said(draft, ledger, [OTHER]) for draft in ("the plugin is ready", "it's done", "I couldn't start the build.")]
            for _ in range(2)]
    assert runs[0] == runs[1] == [[NOT_STARTED_LINE], [NOT_STARTED_LINE], ["I couldn't start the build."]]


async def test_a_build_that_did_not_start_keeps_the_true_line():
    assert await said("I couldn't start the build.", REFUSED, [OTHER]) == ["I couldn't start the build."]


async def test_a_not_started_build_with_a_name_the_tool_refused_backs_nothing_either():
    ledger = record("error: Not started: name must be lowercase.", args={"name": "Score Board!", "brief": ASK})
    out = await said("the plugin is ready", ledger, [OTHER])
    assert out == ["the Score Board! build didn't start, so nothing is built."]


# ---- 3. partial is not done -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("draft", ["it's done", "the plugin is ready", "the plugin is live"])
async def test_a_partial_plugin_build_is_reported_as_it_stands(draft):
    out = await said(draft, builds=[FAILED], owner="did it work?")
    assert out == [FAILED_LINE] and "approve" not in out[0]  # no card, so nothing to approve


async def test_true_words_beside_a_cut_claim_keep_the_status_with_them():
    out = await said("the plugin is ready. tests passed.", builds=[FAILED, WORKED], owner="did it work?")
    assert out == [f"tests passed.\n{FAILED_LINE}{STILL_LIVE}"]


async def test_a_failed_new_version_is_not_live_while_the_old_one_is():
    out = await said("the plugin is live", builds=[FAILED, WORKED], owner="is the new build live?")
    assert out == [FAILED_LINE + STILL_LIVE]


@pytest.mark.parametrize("draft,builds", [
    ("the plugin is ready", [WORKED | {"live": False, "review": True}]),
    ("the plugin is live", [WORKED]),
    ("it's done", [WORKED]),
    ("the old version is still live", [FAILED, WORKED]),
])
async def test_a_real_success_is_reported_done(draft, builds):
    assert await said(draft, builds=builds, owner="how did it go?") == [draft]


async def test_a_partial_ordinary_build_is_not_done_either():
    partial = OTHER | {"runs": "no", "outcome": "partial"}
    assert await said("it's done", builds=[partial], owner="how's the kettle clock?") == [
        "going by what my own checks found on owner/kettle-clock: built yes, tests pass, runs no, ended partial."]
    assert await said("it's done", builds=[OTHER], owner="how's the kettle clock?") == ["it's done"]


def test_a_worker_report_may_say_done_only_on_a_done_receipt():
    done = {"outcome": "done", "checks": "build_plugin", "plugin": {"hash": "c0ffee", "trial": {"error": None}, "error": None}}
    assert projects.unbacked("It's done.", done) == set()
    assert projects.unbacked("It's done.", done | {"outcome": "partial"}) == {"done"}


def test_the_status_line_of_a_card_waiting_for_review_and_of_one_that_was_not_kept():
    waiting = WORKED | {"live": False, "review": True}
    assert projects.status_line(waiting, [waiting]) == (
        "score_board passed my checks. its card is waiting for your review, and it stays off until you approve it.")
    assert projects.status_line(waiting | {"review": False}, [waiting]) == "score_board passed my checks, but that version isn't live."


# ---- 4. status changes while Dom composes ---------------------------------------------------------------------------


async def test_a_card_filed_while_composing_is_read_before_the_reply_goes():
    held = {"project": PROJECT, "plugin_name": "score_board", "state": projects.BUILD_HELD}

    async def now():
        return (), (held,)

    assert await said("the plugin is ready", owner="is it ready?", work_now=now) == [HELD_LINE]


async def test_a_build_that_passed_while_composing_may_be_called_ready():
    waiting = WORKED | {"live": False, "review": True}
    held = {"project": PROJECT, "plugin_name": "score_board", "state": projects.BUILD_HELD}

    async def now():
        return (), (waiting,)

    assert await said("the plugin is ready", builds=[held], owner="is it ready?", work_now=now) == ["the plugin is ready"]


async def test_a_failed_reread_keeps_the_turns_own_reading():
    async def broken():
        raise OSError("disk")

    assert await said("the plugin is ready", builds=[FAILED], owner="is it ready?", work_now=broken) == [FAILED_LINE]


# ---- 5. no button for a version the owner moved on from -----------------------------------------------------------


def owner_turn(app, *, outside=False):
    turn = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    if outside:
        turn.mark_untrusted()
    return turn


async def test_a_new_brief_closes_the_older_start_card_for_the_same_plugin(make_app):
    app = make_app()
    await worker_for(app, "not a tool call")
    args = {"name": "score_board", "brief": "Keep a score for the group.", "why": "Scores in the group"}
    assert await DRAFT_PLUGIN_TOOL.handler(args, owner_turn(app, outside=True)) == turn_ledger.HELD_PLUGIN_RESULT
    first, = await app.proposals.pending()
    await DRAFT_PLUGIN_TOOL.handler({**args, "brief": "Keep a score; never below zero."}, owner_turn(app, outside=True))
    second, = await app.proposals.pending()
    assert second["id"] != first["id"] and "never below zero" in second["body_json"]
    assert json.loads((await app.store.get_proposal(first["id"]))["body_json"])["closed"] == "superseded"
    decision = await app.proposals.decide(first["id"], True, revision=first["revision"])
    # The old Approve starts nothing, and says why; its card settles as superseded.
    assert (decision.approval, decision.message) == ("handled", proposals.SUPERSEDED)
    assert await app.store.desktop_tasks(OWNER, limit=5) == []
    assert (await app.store.proposal_statuses([first["id"]]))[first["id"]] == "superseded"
    assert proposals.SETTLED_LABELS["superseded"] == "Superseded"
    # A different plugin's card is not touched.
    await DRAFT_PLUGIN_TOOL.handler({**args, "name": "dice_cup"}, owner_turn(app, outside=True))
    assert len(await app.proposals.pending()) == 2


async def test_a_build_started_outright_closes_its_waiting_start_card(make_app):
    app = make_app()
    worker = await worker_for(app, "not a tool call")
    worker._launch = lambda task_id, chat_id, **options: None  # queued is enough
    args = {"name": "score_board", "brief": "Keep a score for the group.", "why": "Scores in the group"}
    await DRAFT_PLUGIN_TOOL.handler(args, owner_turn(app, outside=True))
    card, = await app.proposals.pending()
    started = json.loads(await DRAFT_PLUGIN_TOOL.handler(args, owner_turn(app)))
    assert started["project"] == PROJECT and await app.proposals.pending() == []
    assert json.loads((await app.store.get_proposal(card["id"]))["body_json"])["closed"] == "superseded"


async def test_a_new_plugin_version_supersedes_the_older_card_waiting_for_review(make_app):
    app = make_app()
    at = "2026-12-13T00:00:00+00:00"
    old = await app.store.create_proposal("plugin", "Plugin: score_board", {"name": "score_board", "hash": "a" * 64}, "build", at)
    other = await app.store.create_proposal("plugin", "Plugin: dice_cup", {"name": "dice_cup", "hash": "b" * 64}, "build", at)
    stale = await app.proposals._earlier_versions("plugin", {"name": "score_board", "hash": "c" * 64})
    assert [row["id"] for row in stale] == [old] and other != old


async def test_try_again_is_refused_and_its_button_goes_while_a_newer_brief_waits(make_app):
    row, app = await failed_tally(make_app)
    held = await DRAFT_PLUGIN_TOOL.handler({"name": "tally_mistakes", "brief": "Count mistakes, never below zero."},
                                           owner_turn(app, outside=True))
    assert held == turn_ledger.HELD_PLUGIN_RESULT
    assert await plugin_tools.try_again(app, row["id"]) == (False, plugin_tools.NEWER_BRIEF)
    assert len(await app.store.project_builds(row["project"], limit=10)) == 1  # nothing started
    await handle_callback(app, CallbackQuery(
        id="callback", chat_instance="instance", data=f"desktop:again:{row['public_id']}",
        from_user=User(id=OWNER, is_bot=False, first_name="Owner"), message=tg(OWNER, OWNER),
    ))
    assert "No longer applies" in str(app.bot.calls)


async def test_try_again_starts_the_build_and_closes_nothing_else_when_no_brief_waits(make_app):
    row, app = await failed_tally(make_app)
    ok, message = await plugin_tools.try_again(app, row["id"])
    assert ok and message.startswith("Started again as #")


async def test_recent_builds_put_a_waiting_start_card_first(make_app):
    app = make_app()
    await worker_for(app, "not a tool call")
    await DRAFT_PLUGIN_TOOL.handler({"name": "score_board", "brief": "Keep a score.", "why": "Scores"},
                                    owner_turn(app, outside=True))
    first, *_ = await app.dispatch._recent_builds(OWNER)
    assert (first["project"], first["state"], first["plugin_name"]) == (PROJECT, projects.BUILD_HELD, "score_board")
    assert first["id"] == ref(app, "p", (await app.proposals.pending())[0]["id"])



# ---- review follow-ups: an approval with nothing to approve, "old" in another clause, a card settled mid-reply ------


@pytest.mark.parametrize("bubbles", [
    ["the plugin is ready. approve it now."],
    ["the plugin is ready.", "approve it now."],  # the prompt in a bubble of its own
])
async def test_no_approval_prompt_is_left_when_no_card_was_made(bubbles):
    ctx = TurnCtx("owner_dm", OWNER, OWNER, None, None, OWNER, owner_texts=("did it work?",), recent_builds=(FAILED, WORKED))
    out = await turn_ledger.verify(Actions(bubbles=[Bubble(text=text) for text in bubbles]), turn_ledger.TurnLedger(),
                                   (), ctx, False)
    assert [bubble.text for bubble in out.bubbles] == [FAILED_LINE + STILL_LIVE]


async def test_an_approval_about_something_else_is_kept():
    ledger = record("Queued a job card for the owner's approval.", tool="propose_job", args={"title": "Morning scores"})
    assert ledger.job_proposed()
    out = await said("the plugin is ready. approve the job card when you can.", ledger, [FAILED, WORKED], owner="did it work?")
    assert out == [f"approve the job card when you can.\n{FAILED_LINE}{STILL_LIVE}"]


async def test_an_approval_for_a_card_that_waits_is_kept():
    waiting = WORKED | {"live": False, "review": True}
    assert await said("the plugin is live. approve it on the card.", builds=[waiting], owner="is it live?") == [
        "approve it on the card.\nscore_board passed my checks. its card is waiting for your review, and it stays off "
        "until you approve it."]


async def test_old_in_another_clause_never_makes_the_new_version_live():
    out = await said("the new plugin is live, the old one failed", builds=[FAILED, WORKED], owner="is it live?")
    assert out == [FAILED_LINE + STILL_LIVE]


@pytest.mark.parametrize("draft", ["the old plugin is still live", "it's still live, the earlier one"])
async def test_the_old_version_is_still_said_to_be_live(draft):
    assert await said(draft, builds=[FAILED, WORKED], owner="is it live?") == [draft]


def fresh(tasks=(), builds=()):
    async def now():
        return tuple(tasks), tuple(builds)
    return now


QUEUED = {"project": PROJECT, "status": "queued", "id": "d123456789abcdef", "title": "Make the plugin score_board."}
STARTED_LINE = "you've approved it, so the score_board build is on now. i'll tell you what my checks say when it's done."


CARD = [{"project": PROJECT, "proposal": 7}]


def card(state, **more):
    async def now(proposal_id):
        assert proposal_id == 7  # the very card this turn filed
        return {"state": state, **more}
    return now


async def test_a_held_card_approved_while_composing_is_no_longer_waiting():
    now = card("started", task={"id": QUEUED["id"], "project": PROJECT, "status": "queued"})
    held = dict(held_cards=CARD, card_now=now)
    assert await said("it's waiting on your OK before I start", HELD, **held) == [STARTED_LINE]
    # Approval put the build on the queue. The worker has not yet picked it up.
    assert await said("I started the build", HELD, **held) == ["I've queued it. I'll let you know how it goes."]
    assert await said("the plugin is ready", HELD, **held) == [
        "I've queued it. I'll let you know how it goes."]


async def test_a_held_build_whose_own_task_finished_while_composing_may_be_called_ready():
    new = WORKED | {"id": "d222222222222222", "live": False, "review": True}
    assert await said("the plugin is ready", HELD, held_cards=CARD, card_now=card("finished", build=new)) == [
        "the plugin is ready"]


@pytest.mark.parametrize("changed", [{"review": False}, {"live": True, "review": False}])
async def test_a_changed_earlier_row_is_never_the_held_builds_outcome(changed):
    # v1 (d111…) was there when the turn began and changed meanwhile; this turn's card was declined: no new task.
    old = WORKED | {"id": "d111111111111111", "live": False, "review": True}
    out = await said("the plugin is ready", HELD, [old], work_now=fresh(builds=[old | changed]),
                     held_cards=CARD, card_now=card("closed"))
    assert out[0].startswith(NOT_STARTED_LINE)


async def test_without_its_card_a_project_level_change_proves_nothing_either():
    old = WORKED | {"id": "d111111111111111", "live": False, "review": True}
    out = await said("the plugin is ready", HELD, [old], work_now=fresh(builds=[old | {"review": False}]))
    assert out == [HELD_LINE]  # no word on this card: it is still held as far as Dom knows


async def test_an_earlier_version_never_counts_as_the_held_build_finishing():
    out = await said("the plugin is ready", HELD, [WORKED | {"live": False}], held_cards=CARD, card_now=card("closed"))
    assert out == [NOT_STARTED_LINE]
    assert await said("it's waiting on your OK before I start", HELD, held_cards=CARD, card_now=card("closed")) == [
        NOT_STARTED_LINE]


async def test_a_held_card_still_waiting_after_the_reread_keeps_waiting():
    held = dict(held_cards=CARD, card_now=card("waiting"))
    assert await said("it's waiting on your OK before I start", HELD, **held) == ["it's waiting on your OK before I start"]
    assert await said("I've built the plugin", HELD, **held) == [HELD_LINE]


# ---- review round 2 ------------------------------------------------------------------------------------------------


async def test_approve_on_a_plugin_card_that_was_never_made_is_dropped():
    out = await said("tap approve on the plugin card.", builds=[FAILED, WORKED], owner="did the score board build work?")
    assert out == [FAILED_LINE + STILL_LIVE]


@pytest.mark.parametrize("draft", ["tap approve on the plugin card.", "approve the reminder card when you can."])
async def test_approve_for_a_card_that_exists_is_kept(draft):
    waiting = WORKED | {"live": False, "review": True}
    builds = [waiting] if "plugin" in draft else [FAILED, WORKED]
    assert await said(draft, builds=builds, owner="did the score board build work?") == [draft]


@pytest.mark.parametrize("draft", ["all done!", "finished it, loved the ending", "that's all done, enjoy dinner",
                                   "it's complete, the list has 5 items", "it's done, anything else?", "dinner is ready"])
async def test_plain_words_are_not_build_claims_when_the_build_isnt_the_subject(draft):
    assert await said(draft, builds=[FAILED, WORKED], owner="ok the shopping list is sorted") == [draft]


async def test_done_still_counts_when_the_owner_asks_about_the_build():
    assert await said("all done!", builds=[FAILED, WORKED], owner="is the score board ready?") == [FAILED_LINE + STILL_LIVE]


async def test_done_about_a_change_this_turn_made_is_not_a_build_claim():
    ledger = record(json.dumps({"id": "r0123456789abcdef", "text": "Call the plumber", "when": "2026-12-14T09:00:00+08:00"}),
                    tool="remind", args={"action": "create", "text": "Call the plumber"})
    assert await said("it's done, i set the reminder", ledger, [FAILED, WORKED], owner="did the score board build work?") == [
        "it's done, i set the reminder"]


async def test_nothing_running_is_claimed_about_plain_words():
    running = {"id": "d333333333333333", "project": PROJECT, "status": "running", "title": "Make the plugin score_board."}
    assert await said("all done, enjoy dinner", owner="dinner's here", active_desktop_tasks=(running,)) == [
        "all done, enjoy dinner"]
    assert await said("the plugin is done", owner="dinner's here", active_desktop_tasks=(running,)) == [
        "it's still running, so nothing is built or tested yet. i'll tell you what my checks say when it's done."]


async def test_a_held_v2_still_says_the_live_v1_is_live():
    assert await said("the plugin is live", HELD, [WORKED]) == [HELD_LINE + STILL_LIVE]  # v1, never the held v2
    held = {"project": PROJECT, "plugin_name": "score_board", "state": projects.BUILD_HELD}
    assert projects.status_line(held, [held, WORKED]) == HELD_LINE + STILL_LIVE
    gone = held | {"state": projects.NOT_STARTED}
    assert projects.status_line(gone, [gone, WORKED]) == NOT_STARTED_LINE + STILL_LIVE


async def test_another_projects_held_card_never_answers_an_unnamed_claim_about_the_latest_build():
    dice = {"project": "owner/plugin-dice-cup", "plugin_name": "dice_cup", "state": projects.BUILD_HELD}
    waiting = WORKED | {"live": False, "review": True}
    # Most recently changed first (dispatch sorts by time): score_board passed after dice_cup's card went up.
    assert await said("the plugin is ready", builds=[waiting, dice], owner="how's it going?") == ["the plugin is ready"]
    # The project the owner asks about comes first, whatever changed last.
    assert await said("the plugin is ready", builds=[dice, waiting], owner="is the score board ready?") == [
        "the plugin is ready"]


async def test_the_earlier_version_rule_is_what_backs_still_live():
    assert projects.claimed("the old plugin is still live") == {"live"}  # not vacuous: it is a live claim
    assert projects.summary_backs("the old plugin is still live", [FAILED, WORKED]) is True
    assert projects.summary_backs("the plugin is live", [FAILED, WORKED]) is False


@pytest.mark.parametrize("draft", ["it's ready to use", "it's all set up", "it's good to go", "it's installed",
                                   "the build finished", "score_board is ready",
                                   "the plugin is ready — want to try it?", "the plugin is ready 🎉 want to try it?"])
async def test_more_ways_of_saying_ready_are_checked_in_build_context(draft):
    assert await said(draft, builds=[FAILED, WORKED], owner="did the score board build work?") == [FAILED_LINE + STILL_LIVE]


async def test_ready_words_pass_for_a_build_that_is_ready():
    waiting = WORKED | {"live": False, "review": True}
    assert await said("it's ready to use", builds=[waiting], owner="did the score board build work?") == ["it's ready to use"]


async def test_the_reread_is_skipped_for_a_reply_about_nothing_of_the_kind():
    calls = []

    async def now():
        calls.append(1)
        return (), ()

    assert await said("haha nice, enjoy the movie", work_now=now, owner="movie night") == ["haha nice, enjoy the movie"]
    assert calls == []


async def test_recent_builds_sort_by_change_and_skip_a_start_card_past_its_life(make_app):
    from datetime import timedelta

    from dom.cross_chat import CARD_LIFETIME

    app = make_app()
    await worker_for(app, "not a tool call")
    await DRAFT_PLUGIN_TOOL.handler({"name": "dice_cup", "brief": "Roll dice.", "why": "Dice"}, owner_turn(app, outside=True))
    first, = await app.dispatch._recent_builds(OWNER)
    assert first["project"] == "owner/plugin-dice-cup"
    later = app.dispatch.now() + CARD_LIFETIME + timedelta(minutes=1)
    app.dispatch.now = lambda: later
    assert await app.dispatch._recent_builds(OWNER) == []  # it can only expire now


async def test_an_approved_card_answers_with_the_very_task_it_queued(make_app):
    app = make_app()
    worker = await worker_for(app, "not a tool call")
    worker._launch = lambda task_id, chat_id, **options: None
    turn = owner_turn(app, outside=True)
    await DRAFT_PLUGIN_TOOL.handler({"name": "dice_cup", "brief": "Roll dice.", "why": "Dice"}, turn)
    (held,) = turn.held_cards
    assert await app.dispatch._card_now(held["proposal"]) == {"state": "waiting"}
    row = await app.store.get_proposal(held["proposal"])
    assert (await app.proposals.decide(row["id"], True, revision=row["revision"])).approval == "approved"
    now = await app.dispatch._card_now(held["proposal"])
    task, = await app.store.desktop_tasks(OWNER, limit=5)
    assert now == {"state": "started", "task": {"id": task["public_id"], "project": "owner/plugin-dice-cup",
                                                "status": task["status"]}}


async def test_a_declined_card_is_closed_whatever_else_ran_on_the_project(make_app):
    app = make_app()
    await worker_for(app, "not a tool call")
    turn = owner_turn(app, outside=True)
    await DRAFT_PLUGIN_TOOL.handler({"name": "dice_cup", "brief": "Roll dice.", "why": "Dice"}, turn)
    (held,) = turn.held_cards
    row = await app.store.get_proposal(held["proposal"])
    await app.proposals.decide(row["id"], False, revision=row["revision"])
    assert await app.dispatch._card_now(held["proposal"]) == {"state": "closed"}


# ---- review round 3: short asks about what's in flight, a card mid-start ---------------------------------------------

TERSE = ["how did it go?", "ready yet?", "done yet?", "any update?", "can i use it now?", "so?", "how's it looking", "did it go through?",
         "what's the status", "ok approved, now?"]
CLAIMS = ["yep, all done!", "it's ready", "it's finished and working"]
RUNNING_LINE = "it's still running, so nothing is built or tested yet. i'll tell you what my checks say when it's done."


def ago(**delta) -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


@pytest.mark.parametrize("owner", TERSE)
@pytest.mark.parametrize("draft", CLAIMS)
async def test_a_short_ask_is_about_a_held_build(owner, draft):
    held = {"project": PROJECT, "plugin_name": "score_board", "state": projects.BUILD_HELD, "at": ago(minutes=3)}
    assert await said(draft, builds=[held], owner=owner) == [HELD_LINE]


@pytest.mark.parametrize("owner", TERSE)
async def test_a_short_ask_is_about_a_running_build(owner):
    running = {"id": "d333333333333333", "project": PROJECT, "status": "running", "title": "Make the plugin score_board."}
    assert await said("yep, all done!", owner=owner, active_desktop_tasks=(running,)) == [RUNNING_LINE]


@pytest.mark.parametrize("owner", TERSE)
async def test_a_short_ask_is_about_a_build_that_just_failed(owner):
    assert await said("it's ready", builds=[FAILED | {"at": ago(minutes=10)}], owner=owner) == [FAILED_LINE]


@pytest.mark.parametrize("owner", ["ready yet?", "so?", "any update?"])
@pytest.mark.parametrize("draft", CLAIMS)
async def test_a_short_ask_is_not_about_an_old_build(owner, draft):
    # Failed two days ago and nothing in flight: "ready yet?" is about dinner, not the build.
    assert await said(draft, builds=[FAILED | {"at": ago(days=2)}], owner=owner) == [draft]


@pytest.mark.parametrize("owner", ["my test is tomorrow", "finished my school project", "the commit to the gym is going well",
                                   "the build-up to the game was wild"])
async def test_test_project_commit_and_build_up_are_not_build_talk(owner):
    assert await said("all done!", builds=[FAILED, WORKED], owner=owner) == ["all done!"]
    assert await said("all done with the build-up, phew", builds=[FAILED, WORKED], owner="anyway") == [
        "all done with the build-up, phew"]


async def test_a_card_mid_start_is_starting_never_closed():
    held = dict(held_cards=CARD, card_now=card("starting"))
    assert await said("it's waiting on your OK before I start", HELD, **held) == [
        "you've approved it, so the score_board build is starting. i'll tell you what my checks say when it's done."]
    assert await said("the plugin is ready", HELD, **held) == [
        "you've approved it, so the score_board build is starting. i'll tell you what my checks say when it's done."]
    assert (await said("it's waiting for you to approve", HELD, **held))[0].startswith("you've approved it")
    assert (await said("it needs a tap from you", HELD, **held))[0].startswith("you've approved it")


async def test_card_now_reads_an_approved_card_with_no_task_noted_as_starting(make_app, monkeypatch):
    app = make_app()
    worker = await worker_for(app, "not a tool call")
    worker._launch = lambda task_id, chat_id, **options: None
    turn = owner_turn(app, outside=True)
    await DRAFT_PLUGIN_TOOL.handler({"name": "dice_cup", "brief": "Roll dice.", "why": "Dice"}, turn)
    (held,) = turn.held_cards

    async def broken(key, value):
        raise OSError("disk full")

    monkeypatch.setattr(app.store, "kv_set", broken)  # the task is queued, its note is lost
    row = await app.store.get_proposal(held["proposal"])
    assert (await app.proposals.decide(row["id"], True, revision=row["revision"])).approval == "approved"
    assert await app.dispatch._card_now(held["proposal"]) == {"state": "starting"}
    # Mid-start: the approval is claimed, and no task is noted yet.
    other = owner_turn(app, outside=True)
    await DRAFT_PLUGIN_TOOL.handler({"name": "coin_flip", "brief": "Flip a coin.", "why": "Coins"}, other)
    (mid,) = other.held_cards
    await app.store._run(lambda: app.store._conn.execute("UPDATE proposals SET status = 'approved' WHERE id = ?",
                                                         (mid["proposal"],)))
    assert await app.dispatch._card_now(mid["proposal"]) == {"state": "starting"}


# ---- review round 4: a question with its own subject is not about the build ------------------------------------------


def in_flight_states():
    held = {"project": PROJECT, "plugin_name": "score_board", "state": projects.BUILD_HELD, "at": ago(minutes=3)}
    running = {"id": "d333333333333333", "project": PROJECT, "status": "running", "title": "Make the plugin score_board."}
    return [dict(builds=[held]), dict(active_desktop_tasks=(running,)), dict(builds=[FAILED | {"at": ago(minutes=10)}])]


@pytest.mark.parametrize("owner,draft", [
    ("how's your tea?", "all done!"),
    ("how was the book?", "finished it, loved the ending"),
    ("did you finish the puzzle?", "it's done"),
    ("is dinner ready yet?", "it's ready"),
    ("any update on my parcel?", "yep, all done!"),
])
async def test_a_question_with_its_own_subject_is_not_about_the_build(owner, draft):
    for state in in_flight_states():
        assert await said(draft, owner=owner, **state) == [draft]


# ---- review round 5: switched on, approved or enabled is not a build claim on its own ---------------------------------

STALE = FAILED | {"tests": "fail", "at": "2026-12-01T00:00:00+00:00"}


@pytest.mark.parametrize("draft", ["yep, it's approved and sent", "yep, it's turned on", "yes it's enabled",
                                   "it's approved, saved it", "it's switched on", "I built it from the kit last night"])
async def test_everyday_on_and_approved_words_survive_a_stale_failed_build(draft):
    assert await said(draft, builds=[STALE], owner="did you sort the lamp?") == [draft]


async def test_tests_passing_is_a_build_claim_even_with_nothing_else_about_builds():
    out = await said("the tests pass now", builds=[STALE], owner="anyway")
    assert out != ["the tests pass now"] and "score_board" in out[0]


@pytest.mark.parametrize("draft", ["finished yesterday", "finished", "ready now", "it's all built", "already completed."])
async def test_short_completion_needs_a_receipt_for_a_queued_build(draft):
    assert await said(draft, owner="is the score board ready?", active_desktop_tasks=(QUEUED,)) == [
        turn_ledger.PENDING_REPORT]


@pytest.mark.parametrize("draft", ["finished yesterday?", "it isn't ready now", "finished reading that book", "not done yet"])
async def test_a_question_denial_or_other_subject_can_stand(draft):
    assert await said(draft, owner="is the score board ready?", active_desktop_tasks=(QUEUED,)) == [draft]


@pytest.mark.parametrize("draft", ["finished, and it was a good book", "done, it was fun", "done, milk's on the list"])
async def test_an_old_build_does_not_take_over_a_conversation_about_something_else(draft):
    assert await said(draft, builds=[FAILED | {"at": ago(hours=8)}], owner="how did it go?") == [draft]


async def test_an_actual_build_question_still_checks_an_old_receipt():
    assert await said("finished", builds=[FAILED | {"at": ago(hours=8)}], owner="how did the score board go?") == [FAILED_LINE]
