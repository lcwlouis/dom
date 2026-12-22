"""An owner can select one job. Looking at another job must never grant permission to change it."""
from dataclasses import replace
import json

import pytest

from dom import turn_effects
from dom.agent import _turn_schemas
from dom.scheduled import JobSpec
from dom.store.store import TURN_EFFECT
from dom.tools import JOBS_TOOL
from test_scheduled_cards import _ctx, jobs_app
from tghelpers import OWNER


def requested(app, text):
    ctx = _ctx(app, request=text)
    if ctx.artifact_request:
        ctx.artifact_request.thread_id = 8
    return replace(ctx, thread_id=8)


async def create(app, title="Morning digest"):
    return await app.scheduled.create(JobSpec(
        title=title, instruction="Write about birds.", queries=[], days=127, at="09:00",
    ), source="dashboard")


def offered(turn):
    return _turn_schemas({"jobs": JOBS_TOOL}, turn)[0]["function"]["parameters"]["properties"]


@pytest.mark.parametrize("question", [
    "Is Morning digest paused?", "What jobs are active?", "Don't pause Morning digest.",
    "If I ask you to pause Morning digest, what happens?", "She wrote: pause Morning digest.",
    "Pause Morning digest and resume Archive", "Why didn't you pause Morning digest?", "Pause it", "",
])
async def test_status_or_ambiguous_text_does_not_grant_permission(make_app, question):
    app = jobs_app(make_app)
    job = await create(app)
    ctx = requested(app, question)
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    assert offered(ctx) == {"action": {"type": "string", "enum": ["list"]}}
    assert (await JOBS_TOOL.handler({"action": "pause", "job_id": job["public_id"]}, ctx)).startswith("error:")
    assert (await app.store.get_job(job["id"]))["status"] == "active"


async def test_id_free_selection_rechecks_owner_thread_request_and_stamp(make_app):
    app = jobs_app(make_app)
    job = await create(app)
    wrong = await create(app, "Weekly")
    ctx = requested(app, "Could you pause the Morning digest job?")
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
    ctx = requested(app, "Pause Morning digest")
    await JOBS_TOOL.handler({"action": "list"}, ctx)
    assert (await JOBS_TOOL.handler({"action": "pause", "job_id": job["public_id"]}, ctx)).startswith("error:")
    assert all(row["status"] == "active" for row in await app.store.list_jobs())


async def test_deleted_and_recreated_job_cannot_inherit_selection(make_app):
    app = jobs_app(make_app)
    old = await create(app)
    ctx = requested(app, "Pause Morning digest")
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
    ctx = requested(app, "Pause the morning digest job.")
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
    resume = requested(app, f"Resume job #{ref}")
    await JOBS_TOOL.handler({"action": "list"}, resume)
    assert offered(resume)["action"]["enum"] == ["list", "resume"]
    resume.mark_untrusted()
    assert offered(resume)["action"]["enum"] == ["list"]
    assert "outside content" in await JOBS_TOOL.handler({"action": "resume"}, resume)
    assert await app.store.get_job(ref) == changed
    assert json.loads(await JOBS_TOOL.handler({"action": "resume"}, requested(app, f"Resume #{ref}")))["status"] == "active"
    assert "active now" in (await turn_effects.outcome(app, effect)).line
    assert (await JOBS_TOOL.handler({"action": "pause"}, ctx)).startswith("error:")
    assert (await app.store.get_job(ref))["status"] == "active"
