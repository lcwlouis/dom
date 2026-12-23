"""An owner can select one job. Looking at another job must never grant permission to change it."""
from dataclasses import replace
import json

import pytest

from dom import turn_effects
from dom.turn_tools import turn_schemas
from dom.scheduled import JobSpec
from dom.store.store import TURN_EFFECT
from dom.tools import JOBS_TOOL
from test_artifact_journey import request_turn
from test_scheduled_cards import jobs_app
from tghelpers import OWNER


async def create(app, title="Morning digest"):
    return await app.scheduled.create(JobSpec(
        title=title, instruction="Write about birds.", queries=[], days=127, at="09:00",
    ), source="dashboard")


def offered(turn):
    return turn_schemas({"jobs": JOBS_TOOL}, turn)[0]["function"]["parameters"]["properties"]


@pytest.mark.parametrize("question", [
    "Is Morning digest paused?", "What jobs are active?", "Don't pause Morning digest.",
    "If I ask you to pause Morning digest, what happens?", "She wrote: pause Morning digest.",
    "Pause Morning digest and resume Archive", "Why didn't you pause Morning digest?", "Pause it", "",
])
async def test_status_or_ambiguous_text_does_not_grant_permission(make_app, question):
    app = jobs_app(make_app)
    job = await create(app)
    ctx = await request_turn(app, 1, thread=8, text=question)
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    assert offered(ctx) == {"action": {"type": "string", "enum": ["list"]}}
    assert (await JOBS_TOOL.handler({"action": "pause", "job_id": job["public_id"]}, ctx)).startswith("error:")
    assert (await app.store.get_job(job["id"]))["status"] == "active"


async def test_id_free_selection_rechecks_owner_thread_request_and_stamp(make_app):
    app = jobs_app(make_app)
    job = await create(app)
    wrong = await create(app, "Weekly")
    ctx = await request_turn(app, 1, thread=8, text="Could you pause the Morning digest job?")
    assert len(json.loads(await JOBS_TOOL.handler({"action": "list"}, ctx))) == 2
    assert offered(ctx) == {"action": {"type": "string", "enum": ["list", "pause"]}}
    for args in ({"job_id": wrong["public_id"]}, {"other": "weekly"}, {"job_id": None}, {"action": "resume"}):
        assert (await JOBS_TOOL.handler({"action": "pause", **args}, ctx)).startswith("error:")
    for change in ({"reply_turn": False}, {"scheduled_job": True}, {"artifact_request": None},
                   {"artifact_request": ctx.artifact_request.model_copy(update={"forwarded": True})},
                   {"owner_texts_unread": False}, {"owner_texts": ("Pause Weekly",)}, {"thread_id": None},
                   {"sender_id": None}, {"chat_id": 999}, {"owner_id": 999}, {"scope": "group"}):
        copied = replace(ctx, **change)
        assert (await JOBS_TOOL.handler({"action": "pause"}, copied)).startswith("error:")
    assert all(row["status"] == "active" for row in await app.store.list_jobs())
    assert await app.scheduled.update(job["public_id"], job["updated_at"], JobSpec(
        title="Afternoon digest", instruction="Write about birds.", days=127, at="14:00"))
    assert (await JOBS_TOOL.handler({"action": "pause"}, ctx)).startswith("error:")
    assert all(row["status"] == "active" for row in await app.store.list_jobs())


async def test_duplicate_title_never_uses_a_model_id_as_tiebreaker(make_app):
    app = jobs_app(make_app)
    job = await create(app)
    await create(app, "MORNING DIGEST")
    ctx = await request_turn(app, 1, thread=8, text="Pause Morning digest")
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    assert (await JOBS_TOOL.handler({"action": "pause", "job_id": job["public_id"]}, ctx)).startswith("error:")
    assert all(row["status"] == "active" for row in await app.store.list_jobs())


async def test_job_follow_up_after_selection_invalidates_the_action(make_app):
    app = jobs_app(make_app)
    job = await create(app)
    ctx = await request_turn(app, 1, text="Pause Morning digest")

    async def latest():
        return await app.dispatch._owner_words_now(OWNER, None, True)

    ctx = replace(ctx, owner_words_now=latest)
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    await request_turn(app, 2, text="Leave the job alone.")
    assert (await JOBS_TOOL.handler({"action": "pause"}, ctx)).startswith("error:")
    assert (await app.store.get_job(job["id"]))["status"] == "active"


async def test_deleted_and_recreated_job_cannot_inherit_selection(make_app):
    app = jobs_app(make_app)
    old = await create(app)
    ctx = await request_turn(app, 1, thread=8, text="Pause Morning digest")
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    assert (await app.scheduled.delete(old["public_id"], old["updated_at"]))[0]
    current = await create(app)
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    assert (await JOBS_TOOL.handler({"action": "pause"}, ctx)).startswith("error:")
    assert (await app.store.get_job(current["id"]))["status"] == "active"


async def test_action_saves_once_and_recovers_even_before_the_reply(make_app):
    app = jobs_app(make_app)
    job = await create(app)
    ref = job["public_id"]
    ctx = await request_turn(app, 1, thread=8, text="Pause the morning digest job.")
    action = {"action": "pause"}
    assert turn_effects.journaled("jobs", json.dumps(action))
    effect_id = await app.store.begin_effect(OWNER, 8, 9, "jobs", "pause", json.dumps(action), {},
                                             at=app.dispatch.now())
    token = TURN_EFFECT.set(effect_id)
    try:
        saved = await JOBS_TOOL.handler(action, ctx)
        assert json.loads(saved)["id"] == ref
    finally:
        TURN_EFFECT.reset(token)
    [effect] = await app.store.turn_effects(OWNER)
    assert effect["object_id"] == job["id"] and effect["result"] is None
    assert "Write about birds" not in str(effect["object"])
    changed = await app.store.get_job(ref)
    assert changed["status"] == "paused" and offered(ctx)["action"]["enum"] == ["list"]
    repeated = await JOBS_TOOL.handler(action, ctx)
    assert repeated.startswith("error:") or repeated == saved
    assert await app.store.get_job(ref) == changed
    recovered = await turn_effects.outcome(app, effect)
    assert recovered.kind == "done" and "paused" in recovered.line
    resume = await request_turn(app, 2, thread=8, text=f"Resume job #{ref}")
    await JOBS_TOOL.handler({"action": "list"}, resume)
    assert offered(resume)["action"]["enum"] == ["list", "resume"]
    resume.mark_untrusted()
    assert offered(resume)["action"]["enum"] == ["list"]
    assert "outside content" in await JOBS_TOOL.handler({"action": "resume"}, resume)
    assert await app.store.get_job(ref) == changed
    assert json.loads(await JOBS_TOOL.handler({"action": "resume"}, await request_turn(app, 3, thread=8, text=f"Resume #{ref}")))["status"] == "active"
    assert "active now" in (await turn_effects.outcome(app, effect)).line
    assert (await JOBS_TOOL.handler({"action": "pause"}, ctx)).startswith("error:")
    assert (await app.store.get_job(ref))["status"] == "active"


@pytest.mark.parametrize("race", ["withdrawn", "another", "disabled", "owner"])
async def test_job_rechecks_request_and_matching_titles_at_commit(make_app, monkeypatch, race):
    app = jobs_app(make_app)
    await create(app)
    ctx = await request_turn(app, 11, text="Pause Morning digest")
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    original = app.store.set_job_status

    async def before_commit(*args, **kwargs):
        if race == "withdrawn":
            await app.store.record_message_edit(OWNER, 11, "Never mind.", dom_was_online_and_read=False)
        elif race == "another":
            await create(app)
        elif race == "disabled":
            app.config = app.config.model_copy(update={"jobs": app.config.jobs.model_copy(update={"enabled": False})})
        else:
            app.store.owner_id = OWNER + 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(app.store, "set_job_status", before_commit)
    result = await JOBS_TOOL.handler({"action": "pause"}, ctx)
    assert all(row["status"] == "active" for row in await app.store.list_jobs())
    assert result.startswith("error:")


@pytest.mark.parametrize("text", ["Pause Morning digest?", "Pause Morning digest?!", "Please pause Morning digest?",
                                  "Pause Morning digest now?", "Pause Morning digest, please?"])
async def test_bare_question_does_not_pause_a_job(make_app, text):
    app = jobs_app(make_app)
    job = await create(app)
    turn = await request_turn(app, 1, text=text)
    result = await JOBS_TOOL.handler({"action": "pause", "job_id": job["public_id"]}, turn)
    assert result.startswith("error:")
    assert (await app.store.get_job(job["id"]))["status"] == "active"


@pytest.mark.parametrize("title,text", [
    ("Morning digest", "OK, pause Morning digest"),
    ("Morning digest", "Pause Morning digest, please."),
    ("Morning digest", "Pause my Morning digest"),
    ("Morning digest", "Can you pause my Morning digest job now?"),
    ("Morning digest", "Pause Morning digest (#{ref})"),
    ("After hours summary", "Pause After hours summary"),
    ("Read later digest", "Pause Read later digest"),
])
async def test_clear_job_requests_can_be_polite_or_use_an_exact_title(make_app, title, text):
    app = jobs_app(make_app)
    job = await create(app, title)
    ctx = await request_turn(app, 1, text=text.format(ref=job["public_id"]))
    assert json.loads(await JOBS_TOOL.handler({"action": "pause"}, ctx))["id"] == job["public_id"]
    assert (await app.store.get_job(job["id"]))["status"] == "paused"


@pytest.mark.parametrize("text", [
    "Pause Morning digest (#{other})", "Pause my Morning digest", "Pause Morning digest now",
    "Pause Morning digest later", "Pause Morning digest after lunch", "Pause Morning digest, then pause Archive",
])
async def test_politeness_or_an_id_cannot_break_a_tie_or_redirect_a_change(make_app, text):
    app = jobs_app(make_app)
    await create(app)
    await create(app, "My Morning digest")
    await create(app, "Morning digest now")
    other = await create(app, "Archive")
    turn = await request_turn(app, 1, text=text.format(other=other["public_id"]))
    assert (await JOBS_TOOL.handler({"action": "pause"}, turn)).startswith("error:")
    assert all(row["status"] == "active" for row in await app.store.list_jobs())


@pytest.mark.parametrize("before,edit,ok", [("hey", False, True), ("hello Dom!", False, True),
                                            ("hey", True, False), ("Don't change it.", False, False)])
async def test_job_change_can_follow_only_a_still_harmless_greeting(make_app, monkeypatch, before, edit, ok):
    app = jobs_app(make_app)
    job = await create(app)
    await request_turn(app, 1, text=before)
    turn = await request_turn(app, 2, text="Pause Morning digest")
    turn = replace(turn, owner_texts=(before, turn.artifact_request.text))
    if edit:
        original = app.store.set_job_status

        async def withdraw(*args, **kwargs):
            await app.store.record_message_edit(OWNER, 1, "Don't change it.", dom_was_online_and_read=False)
            return await original(*args, **kwargs)

        monkeypatch.setattr(app.store, "set_job_status", withdraw)
    result = await JOBS_TOOL.handler({"action": "pause"}, turn)
    assert result.startswith("error:") != ok
    assert (await app.store.get_job(job["id"]))["status"] == ("paused" if ok else "active")
