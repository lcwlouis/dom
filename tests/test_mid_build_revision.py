"""Owner revisions use the real dispatch, task rows and approval claims."""
import asyncio
import json

import pytest

from dom.telegram.handlers import handle_message
from test_desktop_worker import call, task_row, wait_task, worker_for
from test_turn_effects import Jev, owner_message, sent_texts
from test_usage import online
from tghelpers import OWNER, drain_dispatch

DELTA = "Actually, change the heading to indigo."


def judge(choice):
    return Jev(revision={"type": "choice", "choice": choice, "confidence": .99})


async def request(app, text=DELTA, number=1):
    await handle_message(app, owner_message(app, number, text))
    await drain_dispatch(app.dispatch)
    return sent_texts(app)[-1]


async def running(app):
    await online(app, OWNER)
    entered, release = asyncio.Event(), asyncio.Event()

    async def old_plan():
        entered.set()
        await release.wait()
        return call("finish", result="obsolete")

    worker = await worker_for(app, call("read_page"), old_plan, call("finish", result="revised"),
                              {"content": "unstructured"})
    task = await worker.enqueue(OWNER, "Read the page. Keep the caption.")
    await asyncio.wait_for(entered.wait(), 5)
    return worker, task, release


async def test_replan_discards_old_finish_and_keeps_budget(make_app, monkeypatch):
    from dom.desktop.worker import DesktopWorker

    deadlines = []
    step = DesktopWorker._step

    async def capture(self, task_id, chat_id, steps, deadline):
        deadlines.append(deadline)
        await step(self, task_id, chat_id, steps, deadline)

    monkeypatch.setattr(DesktopWorker, "_step", capture)
    app = make_app()
    worker, task, release = await running(app)
    app.dispatch.jev = judge("delta")
    before = await task_row(app, task)
    assert "queued" in (await request(app)).lower()
    assert not await app.store.turn_effects(OWNER)
    release.set()
    await wait_task(worker)
    row = await task_row(app, task)
    assert len(deadlines) == 2 and deadlines[0] == deadlines[1]
    assert row["result"] == "revised" and row["steps"] == 2
    assert row["started_at"] == before["started_at"] and row["steps_budget"] == before["steps_budget"]
    prompt = json.dumps(app.client.requests[2][0])
    assert "Keep the caption" in prompt and prompt.count(DELTA) == 1
    assert "obsolete" not in prompt


@pytest.mark.parametrize("choice", [None, "unclear"])
async def test_clarify_without_mutation(make_app, choice):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge(choice) if choice else None
    before = await task_row(app, task)
    try:
        assert "?" in await request(app, "Replace the footer with the date.")
        assert len(app.client.requests) == 2
        assert await task_row(app, task) == before
        assert not await app.store.pending_proposals("desktop_task")
    finally:
        await worker.close()


@pytest.mark.parametrize("message", [
    "Actually, the bakery opens at noon.",
    "We might switch trains at Ashford.",
    "Remind me to change the batteries on Monday.",
])
async def test_unrelated_messages_reach_composition_during_classifier_outage(make_app, message):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = None
    app.client.replies = iter([{"content": '{"bubbles":[{"text":"I heard you."}]}'}])
    try:
        before = await task_row(app, task)
        assert "I heard you." in await request(app, message)
        _, tools, _ = app.client.requests[2]
        assert not any("revis" in tool["function"]["name"] for tool in tools or [])
        assert await task_row(app, task) == before
        assert not await app.store.pending_proposals("desktop_task")
    finally:
        await worker.close()


@pytest.mark.parametrize("choice", ["delta", "material"])
async def test_public_ref_resolves_ambiguity_without_touching_other_task(make_app, choice):
    app = make_app()
    worker, task, _ = await running(app)
    other = await app.store.enqueue_desktop_task(OWNER, "Sort sample postcards", container="other")
    app.dispatch.jev = judge("unclear")
    try:
        before = await task_row(app, task)
        other_before = await task_row(app, other)
        change = "Replace the footer with the date." if choice == "delta" else "Publish the sample flyer."
        assert "public task ID" in await request(app, change)
        app.dispatch.jev = judge(choice)
        assert "couldn't match" in await request(app, f"For #d0123456789abcde, {change}", 2)
        assert await task_row(app, task) == before
        assert not await app.store.pending_proposals("desktop_task")

        targeted = f"For #{before['public_id']}, {change}"
        reply = await request(app, targeted, 3)
        if choice == "material":
            assert "approval" in reply
            assert not json.loads((await task_row(app, task))["revisions_json"])
            card, = await app.store.pending_proposals("desktop_task")
            assert (await app.proposals.decide(card["id"], True, revision=card["revision"])).approval == "approved"
        else:
            assert "queued" in reply.lower()
        item, = json.loads((await task_row(app, task))["revisions_json"])
        assert item["delta"] == targeted and item["attempt"] == before["attempt"]
        assert await task_row(app, other) == other_before
    finally:
        await worker.close()


@pytest.mark.parametrize("stale", [False, True])
async def test_material_card_single_use_and_attempt_bound(make_app, stale):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge("material")
    ref = (await task_row(app, task))["public_id"]
    await app.store.enqueue_desktop_task(OWNER, "Prepare a sample index", container="other")
    assert "approval" in (await request(app, f"For #{ref}, add a file upload.")).lower()
    card, = await app.store.pending_proposals("desktop_task")
    assert not json.loads((await task_row(app, task))["revisions_json"])
    if stale:
        await app.store.bump_desktop_task_attempt(task, OWNER)
    decision = await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert decision.approval == ("closed" if stale else "approved")
    await app.proposals.decide(card["id"], True, revision=card["revision"])
    assert len(json.loads((await task_row(app, task))["revisions_json"])) == int(not stale)
    assert len(await app.store.desktop_tasks(OWNER)) == 2
    await worker.close()


@pytest.mark.parametrize("end", ["done", "cancelled"])
async def test_task_ends_while_jev_decides(make_app, end):
    app = make_app()
    worker, task, _ = await running(app)

    class Race:
        async def decide(self, state, questions):
            if "revision" in questions:
                await app.store.update_desktop_task(task, OWNER, ("running",), end)
            return await judge("delta").decide(state, questions)

    app.dispatch.jev = Race()
    assert ("finished" if end == "done" else "cancelled") in await request(app)
    assert not json.loads((await task_row(app, task))["revisions_json"])
    await worker.close()


async def test_mid_action_waits_then_skips_rest_of_batch(make_app):
    app = make_app()
    await online(app, OWNER)
    entered, release = asyncio.Event(), asyncio.Event()
    first = call("read_page")
    first["tool_calls"].extend(call("finish", result="obsolete")["tool_calls"])
    worker = await worker_for(app, first, call("finish", result="replanned"), {"content": "unstructured"})
    calls = []

    async def read():
        calls.append("read")
        entered.set()
        await release.wait()
        return {"markdown": "first result"}

    app.sandbox.markdown = read
    task = await worker.enqueue(OWNER, "Read the sample page")
    await asyncio.wait_for(entered.wait(), 5)
    app.dispatch.jev = judge("delta")
    assert "queued" in await request(app)
    item, = json.loads((await task_row(app, task))["revisions_json"])
    assert not item.get("applied_at")
    release.set()
    await wait_task(worker)
    row = await task_row(app, task)
    assert row["result"] == "replanned" and row["steps"] == 2 and calls == ["read"]
    messages = app.client.requests[1][0]
    assert "first result" in messages[-3]["content"] and DELTA in messages[-1]["content"]
    assert messages[-2]["tool_call_id"] == "finish" and messages[-2]["role"] == "tool"


async def test_pending_restart_before_ack_is_reported_never_replayed(make_app, monkeypatch):
    from test_turn_effects import Model, restart, tick

    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge("delta")
    reached = asyncio.Event()
    queue = app.store.queue_desktop_revision

    async def stop_after_commit(body):
        await queue(body)
        reached.set()
        raise asyncio.CancelledError  # simulate a process cut, not a graceful stop

    monkeypatch.setattr(app.store, "queue_desktop_revision", stop_after_commit)
    await handle_message(app, owner_message(app, 1, DELTA))
    await asyncio.wait_for(reached.wait(), 5)
    await worker.close()
    await app.dispatch.close()
    effect, = await app.store.turn_effects(OWNER)
    assert effect["object_id"] == task and not sent_texts(app)
    model = Model()
    restart(app, model, minutes=1)
    await worker.recover()
    await tick(app)
    assert len(sent_texts(app)) == 2  # task termination and the receipt answering the interrupted turn
    assert all("not applied" in text for text in sent_texts(app))
    assert not await app.store.turn_effects(OWNER)
    await worker.recover()
    await tick(app)
    assert len(sent_texts(app)) == 2 and not model.requests
    row = await task_row(app, task)
    item, = json.loads(row["revisions_json"])
    assert row["status"] == "failed" and "applied_at" not in item


async def test_newer_delta_invalidates_unspent_approval(make_app):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge("material")
    await request(app, "Send the file to the group instead.")
    card, = await app.store.pending_proposals("desktop_task")
    app.dispatch.jev = judge("delta")
    assert "queued" in await request(app, DELTA, 2)
    assert (await app.proposals.decide(card["id"], True, revision=card["revision"])).approval == "closed"
    item, = json.loads((await task_row(app, task))["revisions_json"])
    assert item["delta"] == DELTA
    await worker.close()


async def test_declined_revision_does_not_change_brief(make_app):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge("material")
    await request(app, "Increase the spend and share with everyone.")
    card, = await app.store.pending_proposals("desktop_task")
    assert (await app.proposals.decide(card["id"], False, revision=card["revision"])).approval == "rejected"
    assert not json.loads((await task_row(app, task))["revisions_json"])
    assert len(app.client.requests) == 2
    await worker.close()


async def test_jev_extracts_owner_line_and_tasks_shows_change(make_app):
    from dom.telegram.owner import show_tasks

    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge("delta")
    app.dispatch.jev.answers["extract"] = {"type": "choice", "choice": "line2", "confidence": .98}
    assert "queued" in await request(app, "Hey Dom!\nGive the heading a warmer shade.")
    item, = json.loads((await task_row(app, task))["revisions_json"])
    assert item["delta"] == "Give the heading a warmer shade."
    await show_tasks(app)
    assert "Revision 1 · attempt 1" in sent_texts(app)[-1] and item["delta"] in sent_texts(app)[-1]
    await worker.close()


async def test_cancel_after_queue_reports_unapplied_once(make_app):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge("delta")
    assert "queued" in await request(app)
    assert await worker.cancel(OWNER, task)
    assert not await worker.cancel(OWNER, task)
    assert len(sent_texts(app)) == 2 and "not applied" in sent_texts(app)[-1]
    assert (await task_row(app, task))["status"] == "cancelled"


async def test_revision_consent_does_not_override_upload_policy(make_app):
    app = make_app()
    worker, task, release = await running(app)
    await app.store.set_desktop_action_policy("upload", "never", app.dispatch.now().isoformat())
    app.dispatch.jev = judge("material")
    assert "approval" in await request(app, "Actually, upload the file too.")
    card, = await app.store.pending_proposals("desktop_task")
    assert (await app.proposals.decide(card["id"], True, revision=card["revision"])).approval == "approved"
    app.client.replies = iter([call("upload_file", path="/tmp/example.txt", selector="#demo"),
                               call("finish", result="upload blocked", outcome="blocked"), {"content": "unstructured"}])
    release.set()
    await wait_task(worker)
    assert "upload is set to Never" in json.dumps(app.client.requests[3][0])
    assert (await task_row(app, task))["outcome"] == "blocked"


def test_retry_includes_only_adopted_changes():
    from dom.desktop.revisions import effective_brief

    row = {"brief": "Preserve the caption.", "revisions_json": json.dumps([
        {"number": 1, "delta": DELTA, "applied_at": "2026-01-01T12:00:00+00:00"},
        {"number": 2, "delta": "Unapplied change."},
    ])}
    brief = effective_brief(row)
    assert row["brief"] in brief and DELTA in brief and "Unapplied" not in brief


async def test_sort_edit_clarification_and_status(make_app):
    app = make_app()
    worker, task, _ = await running(app)
    before = await task_row(app, task)
    ref = before["public_id"]
    try:
        app.dispatch.jev = judge("unclear")
        reply = await request(app, "Put the latest note at the top.")
        assert f"For #{ref}," in reply and "nothing" in reply.lower()
        app.dispatch.jev = judge("target")
        reply = await request(app, "That task I started earlier", 2)
        assert f"For #{ref}," in reply and "nothing" in reply.lower()
        app.dispatch.jev = judge("progress")
        reply = await request(app, "How is my task doing?", 3)
        assert "attempt 1" in reply.lower() and "No revision" in reply
        assert await task_row(app, task) == before
        app.dispatch.jev = judge("delta")
        reply = await request(app, f"For #{ref}, put the latest note at the top.", 4)
        assert "queued revision 1" in reply
        app.dispatch.jev = judge("progress")
        reply = await request(app, "How is my task doing?", 5)
        assert "Revision 1" in reply and "queued" in reply
    finally:
        await worker.close()


async def test_progress_question_cannot_be_queued_even_when_misclassified(make_app):
    app = make_app()
    worker, task, _ = await running(app)
    try:
        app.dispatch.jev = judge("delta")
        first = await request(app, "How’s the build going?")
        assert "attempt 1" in first and "No revision" in first
        assert "queued revision 1" in await request(app, DELTA, 2)
        reply = await request(app, "How's the build going?", 3)
        assert "Revision 1" in reply and "queued" in reply and "step" in reply
        assert (await task_row(app, task))["revision_version"] == 1
    finally:
        await worker.close()


async def test_change_during_sandbox_start_reaches_first_request(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    worker = await worker_for(app, call("finish", result="revised"), {"content": "unstructured"})
    entered, release = asyncio.Event(), asyncio.Event()
    work = type(worker)._work

    async def preparing(self, row, progress):
        entered.set()
        await release.wait()
        return await work(self, row, progress)

    monkeypatch.setattr(type(worker), "_work", preparing)
    app.dispatch.jev = judge("delta")
    task = await worker.enqueue(OWNER, "Keep the caption.")
    try:
        await asyncio.wait_for(entered.wait(), 5)
        answer = await request(app)
    finally:
        release.set()
        await wait_task(worker)
    assert "queued" in answer.lower()
    row = await task_row(app, task)
    assert row["steps"] == 1 and row["attempt"] == 1
    assert json.loads(row["revisions_json"])[0]["applied_at"]
    prompt = json.dumps(app.client.requests[0][0])
    assert DELTA in prompt and "Keep the caption" in prompt


@pytest.mark.parametrize("options,allowed", [
    ({"build": {"kind": "owner", "name": "sample"}}, True),
    ({"build": {"kind": "owner", "name": "sample", "engine": "subscription"}}, False),
    ({"guest": (111, "Sample chat", "Example")}, False),
    ({"container": "self-work"}, False),
])
async def test_only_owner_loops_accept_changes_on_start(make_app, options, allowed):
    store = make_app().store
    task = await store.enqueue_desktop_task(OWNER, "Example", **options)
    row = await store.update_desktop_task(task, OWNER, ("queued",), "running")
    assert bool(row["revision_open"]) == allowed
    await store.seal_desktop_revisions(task)
    row = await store.update_desktop_task(task, OWNER, ("running",), "running", steps=1)
    assert not row["revision_open"]


@pytest.mark.parametrize("decision", ["option0", "same", "unclear", "option1", "both_terms", None])
async def test_owner_changes_display_priority_only_on_the_applied_attempt(make_app, decision):
    from dom import projects

    app = make_app()
    await online(app, OWNER)
    await worker_for(app)
    records = {
        "fields": ["title", "status"],
        "create": {"values": ["Alpine", "Unread"], "row": "Alpine Unread"},
        "edit": {"values": ["Alpine", "Read"], "row": "Alpine Read"},
        "other": {"values": ["Bay", "Unread"], "row": "Bay Unread"},
    }
    page = projects.check_page_spec({"scope": "group", "shared_state": True, "records": records})
    task = await app.store.enqueue_desktop_task(OWNER, "Create a reading list.",
        build={"kind": "owner", "name": "books", "page": page})
    before = await app.store.update_desktop_task(task, OWNER, ("queued",), "running")
    app.dispatch.jev = judge("delta")
    if decision:
        choice = "option0" if decision == "both_terms" else decision
        app.dispatch.jev.answers["order"] = {"type": "choice", "choice": choice, "confidence": .99}
    text = "Actually, put unread books first. Keep the title and status."
    if decision == "same":
        text = "Actually, change the heading to Unread."
    elif decision == "both_terms":
        text = "Put unread stories first and keep the read status visible."
    reply = await request(app, text)
    state = next(json.loads(data) for data, questions in app.dispatch.jev.calls if "order" in questions)
    expected = {"field": "status", "value": "Unread"}
    options = {"option0": expected}
    if decision == "both_terms":
        options["option1"] = {"field": "status", "value": "Read"}
    assert state["priorities"] == options  # no substring match for Read
    queued = await task_row(app, task)
    if decision not in ("option0", "same", "both_terms"):
        assert "Nothing has been queued" in reply
        assert queued == before
        return
    assert "queued revision" in reply
    assert projects.build_snapshot(queued)["page"] == page
    await app.store.desktop_boundary(task)
    applied = await task_row(app, task)
    assert applied["build_json"] == before["build_json"]
    wanted = page if decision == "same" else projects.with_priority(page, expected)
    assert await projects.retried_page_spec(app.store, "books", projects.build_snapshot(applied)) == wanted
    assert projects.stored_page_spec([applied]) == wanted


async def test_addressed_status_uses_one_inspect_read_without_chat_or_revision(make_app):
    app = make_app()
    worker, task, _ = await running(app)
    try:
        other = await app.store.enqueue_desktop_task(OWNER, "Sort sample cards", container="other")
        before = await task_row(app, task)
        untouched = await task_row(app, other)
        app.dispatch.jev = judge("progress")
        calls = len(app.client.requests)
        reply = await request(app, f"For #{before['public_id']}, how far along are you?")
        assert f"#{before['public_id']} is running on attempt 1" in reply
        assert len(app.client.requests) == calls
        assert await task_row(app, task) == before
        assert await task_row(app, other) == untouched
        assert not await app.store.pending_proposals("desktop_task")
    finally:
        await worker.close()


@pytest.mark.parametrize("choice", [None, "other"])
async def test_mixed_progress_and_edit_cannot_replace_an_active_task(make_app, choice):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = judge(choice) if choice else None
    before = await task_row(app, task)
    app.client.replies = iter([
        call("desktop_task_control", action="cancel", id=before["public_id"]),
        call("start_desktop_task", brief="Start again"),
        {"content": '{"bubbles":[{"text":"Still running. Can you send the change separately?"}]}'},
    ])
    try:
        line = await request(app, "Is the draft ready yet? And make the headings bold while you're at it")
        assert "running" in line and "?" in line
        assert await task_row(app, task) == before
        assert len(app.client.requests) == 5
        assert not any(tools for _, tools, _ in app.client.requests[2:])
        assert len(await app.store.desktop_tasks(OWNER)) == 1
        assert not await app.store.pending_proposals("desktop_task")
    finally:
        await worker.close()


@pytest.mark.parametrize("answer,blocked", [
    ("I'll make the dates bold tomorrow.", True),
    ("Still running. I’ll change the dates later.", True),
    ("I haven't made a change. Can you send it separately?", False),
    ('You asked “I’ll make the dates bold tomorrow”. What should I change?', False),
    ("If you confirm, I'll change the dates.", False),
    ("I'll make sure I understand. Which task?", False),
])
async def test_mixed_edit_never_promises_work_without_a_revision(make_app, answer, blocked):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = None
    before = await task_row(app, task)
    app.client.replies = iter([{"content": json.dumps({"bubbles": [{"text": answer}]})}])
    try:
        line = await request(app, "Is the draft ready yet? And make the dates bold while you're at it")
        if blocked:
            assert "haven't queued" in line and "task ID" in line
        else:
            assert line == answer
        assert await task_row(app, task) == before
        assert not await app.store.pending_proposals("desktop_task")
    finally:
        await worker.close()


ASK_BOTH = "Is the build done? Can you update the footer?"
NOT_QUEUED = "I haven't queued a change. Can you send the task ID and exact edit in a separate message?"


async def mixed(app, answer, *, ask=ASK_BOTH, change=None, **fields) -> str:
    """The reply to a status question with an edit in it, while one task runs. The task itself never changes."""
    worker, task, _ = await running(app)
    app.dispatch.jev = None
    if change:
        app.store._conn.execute(f"UPDATE desktop_tasks SET {change} WHERE id = ?", (task,))
    before = await task_row(app, task)
    bubbles = [{"text": text} for text in ([answer] if isinstance(answer, str) else answer)]
    app.client.replies = iter([{"content": json.dumps({"bubbles": bubbles, **fields})}] * 2)
    try:
        line = await request(app, ask)
        assert await task_row(app, task) == before and len(await app.store.desktop_tasks(OWNER)) == 1
        assert not await app.store.pending_proposals("desktop_task")
        return line
    finally:
        await worker.close()


@pytest.mark.parametrize(("answer", "status"), [
    ("Still running. I'll queue the footer change.", "Still running."),
    ("Still running. I’ll add the footer change to the queue.", "Still running."),
    ("It’s still running, and I'll update the footer after.", "It’s still running."),
    ("I'll update the footer in a bit, but it's still running.", "it's still running."),
    ("Not yet, the build is still running. I'll change the footer once it lands.", "Not yet, the build is still running."),
    ("Nope, still running - I'll queue that edit.", "Nope, still running."),
    (["your build's still going.", "I'll make the footer smaller next."], "your build's still going."),
    ("Still running. I'll get that queued for you.", "Still running."),
    ("Still running, I'm queueing the footer change now.", "Still running."),
    ("Still running. I've queued the footer change.", "Still running."),
    ("Still running. The footer change is queued.", "Still running."),
])
async def test_a_true_status_outlives_a_false_promise_to_queue_the_edit(make_app, answer, status):
    line = await mixed(make_app(), answer)
    assert line == f"{status}\n{NOT_QUEUED}"


async def test_the_status_stays_when_the_edit_reads_as_a_removal(make_app):
    """The removal is also a request the claim check knows: it cut the whole sentence, status and all."""
    line = await mixed(make_app(), "It's still running, and I'll remove the footer now.",
                          ask="Is the build done? And remove the footer")
    assert line == f"It's still running.\n{NOT_QUEUED}"


@pytest.mark.parametrize("answer", [
    # Nothing beside a cut promise may still say yes to the edit, or say more than the task record shows.
    "Yes. I'll update the footer.", "Sure! I'll update the footer.", "On it, I'll update the footer.",
    "Done. I'll update the footer too.", "It's done. I'll update the footer.", "Got it. I'll queue the footer change.",
    "The footer will be smaller by tonight. I'll update it now.", "It's almost there, I'll update the footer.",
    "The build is still queued. I'll update the footer.",  # it is running
    "It's queued. I'll update the footer.",  # reads as the edit
    "The footer update is still running. I'll add the rest.", "The tide-chart build is still running. I'll update it.",
    "Task #d0123456789abcde is still running. I'll update it.", "Is it still running? I'll update the footer.",
    "If it's still running, fine. I'll update the footer.", "It isn't running. I'll update the footer.",
    '"Still running." I\'ll update the footer.',
])
async def test_only_a_status_the_record_backs_outlives_the_promise(make_app, answer):
    line = await mixed(make_app(), answer, react="👍")
    assert line == NOT_QUEUED


async def test_a_kept_status_carries_no_reaction_that_would_say_yes(make_app):
    app = make_app()
    line = await mixed(app, "Still running. I'll queue the footer change.", react="👍")
    assert line == f"Still running.\n{NOT_QUEUED}"
    assert not app.bot.of("react")


@pytest.mark.parametrize(("change", "answer", "status"), [
    ("project = 'owner/reading-log'", "The reading log is still running. I'll update the footer.",
     "The reading log is still running."),
    ("project = 'owner/reading-log'", "the reading-log build isn't ready yet, I'll queue that.",
     "the reading-log build isn't ready yet."),
    ("status = 'waiting_owner'", "It's still waiting on you. I'll update the footer.", "It's still waiting on you."),
    ("status = 'waiting_owner'", "Still running. I'll update the footer.", ""),
    ("status = 'done', finished_at = created_at", "Still running. I'll update the footer.", None),
])
async def test_the_status_is_checked_against_the_named_task(make_app, change, answer, status):
    line = await mixed(make_app(), answer, change=change)
    if status is None:  # nothing is in flight, so this is no edit of running work and the check does not apply
        assert NOT_QUEUED not in line
    else:
        assert line == (f"{status}\n{NOT_QUEUED}" if status else NOT_QUEUED)


async def test_a_task_that_ends_while_dom_composes_is_not_said_to_run(make_app, monkeypatch):
    app = make_app()
    read = app.dispatch._work_now

    async def ended(chat_id):
        tasks, builds = await read(chat_id)
        return (), builds

    monkeypatch.setattr(app.dispatch, "_work_now", ended)
    line = await mixed(app, "Still running. I'll queue the footer change.")
    assert line == NOT_QUEUED


@pytest.mark.parametrize("answer", [
    "Still running. Send me the footer text and the task ID separately?", "Still running. No change is queued.",
    "Still running. I haven't queued the footer change.", "You said “I'll queue it”, but nothing is queued. Which task?",
])
async def test_an_honest_mixed_answer_is_left_alone(make_app, answer):
    line = await mixed(make_app(), answer)
    assert line == answer


@pytest.mark.parametrize(("answer", "sent"), [
    ("Still running. The footer change is queued.", "Still running. The footer change is queued."),
    ("Still running. I'll queue the footer change.", f"Still running.\n{NOT_QUEUED}"),
])
async def test_a_change_recorded_earlier_may_be_said_as_queued_but_not_promised(make_app, answer, sent):
    revisions = json.dumps([{"number": 1, "attempt": 1, "delta": "Change the footer.", "at": "2026-01-01T00:00:00+00:00"}])
    line = await mixed(make_app(), answer, change=f"revisions_json = '{revisions}'")
    assert line == sent


def test_two_tasks_in_different_states_need_a_name():
    from dom.turn_ledger import _progress_said

    tasks = [{"id": "d" + "0" * 15, "status": "running", "project": "owner/tide-chart"},
             {"id": "d" + "1" * 15, "status": "queued", "project": "owner/reading-log"}]
    said = ["Still running.", "The tide chart is still running.", "the reading log is still running.",
            f"#{tasks[1]['id']} is still queued.", "neither is done", "not done yet."]
    assert _progress_said(said, tasks) == "The tide chart is still running. not done yet."


def on_record(delta, applied=False) -> str:
    """One change recorded on the running task, as `desktop_tasks.revisions_json` holds it."""
    item = {"number": 1, "attempt": 1, "delta": delta, "at": "2026-01-01T00:00:00+00:00"}
    return f"revisions_json = '{json.dumps([item | ({'applied_at': item['at']} if applied else {})])}'"


FALSE_YES = [
    # bare, and with a question or the owner's own words around it
    "On it.", "Will do.", "Done.", "OK, done", "Sure, on it!", "Consider it done.", "All sorted.", "No problem.", "Noted!", "Can do.",
    "Changed it.", "I can do that.", "Queued.", "It's queued.", "👍", "Sure, which footer?", "Done, anything else?", "Done?",
    "As you asked.", "As you asked, I'll update the footer.", "You asked and I delivered.", "You asked for a new footer, which I did.",
    "I'll make that change, okay?", "Did you mean the one I updated?", "Should be sorted now, which page is next?",
    "Do you want to see the new footer?", "What a nice new footer, which page is next?", "Never been done faster.",
    # said of the edit, the worker or the future
    "Updated the footer.", "The footer is updated.", "The new footer is in.", "I got the footer change queued.", "I've told the worker to update the footer.",
    "I'll take care of it.", "It'll be in the next version.", "The footer will be in the new build.", "I'll add it as a separate edit.",
    "I'll go ahead and change that.", "I'll make sure it's updated.", "Give me a sec to make the change.", "Let me know what you think.",
    # a condition the owner does not hold, or one that covers something else
    "Once it lands, I'll update the footer.", "When you get back it'll be done.", "I've updated it if you want to look.",
    "Will do, and if you confirm I'll tell you more.", "Send me the task ID, I'll update it now.",
    # an honest start is no cover for the rest
    "I can't change it yet but I'll do it later.", "I haven't forgotten the footer.",
    "Don't worry, it's handled.", "Not only queued, it's done.", "Nothing else changed.", "No changes needed, already in.",
    "Send me the task ID and the footer goes in tonight.", "For the footer, done.",
]
HONEST = [
    "If you confirm, I'll change the footer.", "If you want, I can queue it.", "I said I'd do it after you confirm.",
    "I can do it once you send the task ID.", "I can do it once you send the task ID and the exact edit.", "Will do once you send the task ID.",
    "Once I have the task ID I can queue it.", "Send me the task ID and I'll queue it.", "I won't change it until you send the exact edit.",
    "You asked if I'd update it. I haven't yet.", "You asked me to update the footer. Which one?", "I'm not on it yet.", "I haven't updated it.",
    "It isn't done.", "I can't change it yet.", "I can't change it because the build is still running.", "The update isn't queued.",
    "Nothing is queued.", "No change was queued by this message.", "I've made no changes.", "I don't have the task ID.",
    "Not sure which footer you mean.", "Please send the task ID.", "Send the task ID and change separately.",
    "Can you send the task ID and the exact edit in a separate message?", "Tell me what the footer should say.", "I'll need the exact text.",
    "For the footer, send me the exact text.", "Which task?", "Which one, the blue one?", "Want me to queue the footer change?",
    "Should I update the footer?", "I'll make sure I understand. Which task?", "The footer would be a separate change.",
    "The footer edit needs to go in its own message.", "You said “I'll queue it”, but nothing is queued.",
    "Sorry, no result yet 😅 which footer?",
]


@pytest.mark.parametrize("answer", FALSE_YES)
async def test_no_yes_to_the_withheld_edit_goes_out(make_app, answer):
    assert await mixed(make_app(), answer) == NOT_QUEUED


@pytest.mark.parametrize(("answer", "status"), [
    ("Still running. On it.", "Still running."), ("Still running. Done, anything else?", "Still running."),
    ("Still running. The footer is updated.", "Still running."), ("Still running. It's queued.", "Still running."),
    ("Still running 👍", "Still running."), (["Will do.", "still running"], "still running."),
    ("It isn't done yet but the footer is.", "It isn't done yet."), ("Yep, still running.", "still running."),
])
async def test_a_true_status_outlives_a_yes_beside_it(make_app, answer, status):
    assert await mixed(make_app(), answer) == f"{status}\n{NOT_QUEUED}"


@pytest.mark.parametrize("status", ["", "The build is still running. "])
@pytest.mark.parametrize("answer", HONEST)
async def test_an_answer_that_says_no_yes_goes_out_as_drafted(make_app, answer, status):
    assert await mixed(make_app(), f"{status}{answer}") == f"{status}{answer}"


def test_no_honest_line_covers_a_yes_in_the_same_sentence():
    from dom.turn_ledger import _shows_no_yes

    tasks = [{"id": "d" + "0" * 15, "status": "running"}]

    def stands(text):
        return _shows_no_yes(text, tasks, frozenset({"footer"}), frozenset())

    lines = [line.rstrip(".?") for line in HONEST if ". " not in line] + ["still running", "not yet"]
    assert all(stands(line) or stands(f"{line}?") for line in lines)
    for line in lines:
        for yes in ("done", "on it", "will do", "i've updated it", "the footer is updated", "it's queued"):
            for joined in (f"{line}, {yes}", f"{line} and {yes}", f"{line} - {yes}", f"{yes}, {line}", f"{yes} but {line}", f"{yes}, {line}?"):
                assert not stands(joined), joined


@pytest.mark.parametrize("answer", ["Done.", "Will do.", "Sure, which footer?", "The footer is updated."])
async def test_the_check_is_only_for_a_turn_that_withheld_the_edit(make_app, answer):
    assert await mixed(make_app(), answer, ask="Can you water the ferns later?") == answer


BLUE, RED = "Make the footer blue.", "Is the build done? Can you make the footer red?"


@pytest.mark.parametrize(("change", "ask", "answer", "stands"), [
    # another change is no evidence for the footer, whatever the reply calls it
    (on_record("Change the header to red."), ASK_BOTH, "The footer change is queued.", False),
    (on_record("Change the header to red."), ASK_BOTH, "I already queued the change.", False),
    (on_record("Change the header to red."), ASK_BOTH, "Revision 1 is queued.", False),
    (on_record("Change the header to red."), ASK_BOTH, "The header and footer change is queued.", False),
    (on_record("Change the header to red."), ASK_BOTH, "The header change is queued, the footer too.", False),
    (on_record("Change the header to red."), ASK_BOTH, "The header change is queued.", True),
    (on_record("Change the header to red."), ASK_BOTH, "I queued the header change earlier. Which footer do you mean?", True),
    # nor is an earlier change to the same part that is not the one asked for now
    (on_record(BLUE), RED, "The footer change is queued.", False),
    (on_record(BLUE), RED, "The red footer change is queued.", False),
    (on_record(BLUE), RED, "The blue footer change is queued.", True),
    (on_record(BLUE), f"{ASK_BOTH} Make it red.", "The footer change is queued.", False),
    (on_record("Change the footer."), "Is the build done? And remove the footer", "The footer change is queued.", False),
    (on_record("Make the footer red."), RED, "I've already queued the footer change.", True),
    (on_record("Make the footer 2 columns."), "Is the build done? And make the footer 3 columns", "The footer change is queued.", False),
    # and it is said in the state it has
    (on_record("Change the footer.", applied=True), ASK_BOTH, "The footer change is applied.", True),
    (on_record("Change the footer.", applied=True), ASK_BOTH, "The footer change is queued.", False),
    (on_record("Change the footer."), ASK_BOTH, "The footer change is applied.", False),
    (on_record("Change the footer.", applied=True), ASK_BOTH, "The footer is updated.", False),
    (on_record("Change the footer."), ASK_BOTH, "Done.", False),
])
async def test_only_the_change_on_record_is_said_as_queued(make_app, change, ask, answer, stands):
    line = await mixed(make_app(), f"Still running. {answer}", ask=ask, change=change)
    assert line == (f"Still running. {answer}" if stands else f"Still running.\n{NOT_QUEUED}")


async def test_a_change_that_is_gone_when_the_reply_goes_out_is_no_evidence(make_app, monkeypatch):
    app = make_app()
    read = app.dispatch._work_now

    async def without_changes(chat_id):
        tasks, builds = await read(chat_id)
        return tuple({key: value for key, value in task.items() if key != "revisions"} for task in tasks), builds

    monkeypatch.setattr(app.dispatch, "_work_now", without_changes)
    line = await mixed(app, "Still running. The footer change is queued.", change=on_record("Change the footer."))
    assert line == f"Still running.\n{NOT_QUEUED}"


@pytest.mark.parametrize(("answer", "sent"), [
    ([], NOT_QUEUED), ("Still running. Which footer?", "Still running. Which footer?"),
])
async def test_a_reaction_is_no_yes_either(make_app, answer, sent):
    app = make_app()
    assert await mixed(app, answer, react="👍") == sent
    assert not app.bot.of("react")


@pytest.mark.parametrize(("status", "answer", "kept"), [
    ("running", "It finished yesterday.", ""), ("running", "Still running. It finished yesterday.", "Still running.\n"),
    # Dom's own receipt for a queued build says "it's queued", which must not read as the edit
    ("queued", "finished yesterday", "It's queued. I haven't seen it start yet.\n"), ("queued", "finished yesterday. On it.", ""),
])
async def test_a_false_status_is_corrected_and_the_edit_still_denied(make_app, status, answer, kept):
    line = await mixed(make_app(), answer, change=f"project = 'owner/reading-log', status = '{status}'",
                       ask="Is the reading log done yet? Can you update the footer?")
    assert line == f"{kept}{NOT_QUEUED}"


async def verified(app, texts=(ASK_BOTH,), *, work_now=None, **fields):
    from dataclasses import replace

    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify
    from test_confirmed_action_survives import owner_ctx

    ctx = replace(owner_ctx(app, texts[0]), owner_texts=texts, edit_withheld=True, work_now=work_now,
                  active_desktop_tasks=({"id": "d" + "0" * 15, "title": "Read the page", "status": "running"},))
    fields["bubbles"] = [Bubble(text=text) for text in fields.get("bubbles", ())]
    actions = Actions(**fields)
    return actions, await verify(actions, TurnLedger(), (), ctx, keep_word=True)


@pytest.mark.parametrize("question", [
    "Which color did the updated footer have?", "Do you want me to keep the changes I made?",
    "How should we review the applied edits?", "Should I undo my footer changes?",
    "Which of my edits do you like best?", "Which of those changes went through?",
    "Should I change it back?", "Where did I put the updated footer?",
])
async def test_asking_about_an_edit_as_if_it_happened_is_a_claim(make_app, question):
    _, checked = await verified(make_app(), bubbles=[f"Still running. {question}"])
    assert checked.bubbles[0].text == f"Still running.\n{NOT_QUEUED}"


@pytest.mark.parametrize("question", [
    "What should the updated footer say?", "Would you like me to change the footer?",
    "Do you want a revised footer?", "Which updated wording should I use?",
    "Do you mean the finished draft or the one that's running?",
])
async def test_a_question_about_the_intended_edit_can_stand(make_app, question):
    drafted, checked = await verified(make_app(), bubbles=[f"Still running. {question}"])
    assert checked == drafted


@pytest.mark.parametrize(("name", "recorded"), [
    ("the build", False), ("the reading log", False), ("#d000000000000000", False),
    ("#d000000000000099", False), ("the picnic list", True), ("#d000000000000001", True),
])
async def test_a_queued_edit_must_belong_to_the_build_being_discussed(make_app, name, recorded):
    async def current():
        return [
            {"id": "d000000000000000", "project": "owner/reading-log", "status": "running"},
            {"id": "d000000000000001", "project": "owner/picnic-list", "status": "running",
             "revisions": [{"state": "queued", "delta": "Change the footer."}]},
        ], []

    answer = "The footer change is queued."
    _, checked = await verified(make_app(), (f"Is {name} done? Can you update the footer?",),
                                work_now=current, bubbles=[answer])
    assert checked.bubbles[0].text == (answer if recorded else NOT_QUEUED)


async def test_spoken_words_are_checked_like_written_ones(make_app):
    app = make_app()
    _, sent = await verified(app, voice="Still running. On it.")
    assert sent.voice is None and [bubble.text for bubble in sent.bubbles] == [NOT_QUEUED.join(["Still running.\n", ""])]
    _, sent = await verified(app, bubbles=["still running"], video_note={"text": "will do"})
    assert sent.video_note is None and sent.bubbles[0].text == f"still running.\n{NOT_QUEUED}"
    drafted, sent = await verified(app, voice="Still running. I can't change it yet.")
    assert sent == drafted
    drafted, sent = await verified(app, no_response=True)
    assert sent == drafted  # silence says nothing


MUSEUM = (ASK_BOTH, "What time does the museum open on Sunday?")


@pytest.mark.parametrize(("texts", "answer", "sent"), [
    (MUSEUM, "Still running. The museum opens at nine.", None),
    (MUSEUM, "On it. The museum opens at nine. Still running.", f"The museum opens at nine. Still running.\n{NOT_QUEUED}"),
    (MUSEUM, "The museum opens at nine, done.", NOT_QUEUED),
    (MUSEUM, "The museum footer is updated.", NOT_QUEUED),
    ((ASK_BOTH,), "Still running. The museum opens at nine.", f"Still running.\n{NOT_QUEUED}"),
    ((ASK_BOTH, "What about red?"), "Red it is.", NOT_QUEUED),
    ((ASK_BOTH, "How's the page going?"), "The page looks smart.", NOT_QUEUED),
])
async def test_the_answer_to_another_question_stays(make_app, texts, answer, sent):
    drafted, checked = await verified(make_app(), texts, bubbles=[answer])
    assert checked.bubbles[0].text == (sent or drafted.bubbles[0].text)


def test_a_long_run_of_words_is_no_honest_answer_and_is_read_quickly():
    import time

    from dom.turn_ledger import _shows_no_yes

    start = time.perf_counter()
    for words in ("the ", "once you send ", "not yet ", "it needs a ", "i queued ", "tell me the exact ", "the a-b' c-"):
        assert _shows_no_yes(words * 1500, [], frozenset({"footer"}), frozenset()) is False
    assert time.perf_counter() - start < 2
