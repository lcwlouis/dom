"""Unit and migration tests for dom.desktop.inspect_events (PR 1, i151)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dom.desktop import inspect_events
from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, Store, migrate_database
from tghelpers import FRIEND, OWNER


def _make_store(tmp_path) -> Store:
    return Store(tmp_path, owner_id=OWNER)


async def test_migration_0080_upgrades_existing_db_and_adds_attempt(tmp_path):
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        for version, filename in MIGRATIONS:
            if version < 81:
                conn.executescript((MIGRATIONS_DIR / filename).read_text(encoding="utf-8"))
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 80
    finally:
        conn.close()

    assert migrate_database(db) == TARGET_VERSION
    assert migrate_database(db) == TARGET_VERSION  # idempotent

    store = Store(tmp_path, owner_id=OWNER)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Build plugin")
        assert task_id is not None
        row = await store.get_desktop_task(OWNER, task_id)
        assert row is not None and row["attempt"] == 1
    finally:
        store.close()


async def test_allowlist_rejects_raw_paths_shell_output_secrets_and_unlisted_values(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Inspect sample app")
        assert task_id is not None

        bad_inputs = [
            {"kind": "/etc/passwd"},
            {"kind": "shell: pytest -q && rm -rf /"},
            {"phase": "Progress.note: clicking secret button"},
            {"outcome": "passed_with_warnings"},
            {"artifact_kind": "/home/user/.ssh/id_rsa"},
            {"reason": "unlisted-secret-token-value"},
            {"at": "not-a-timestamp"},
        ]
        for override in bad_inputs:
            kwargs = {
                "chat_id": OWNER,
                "task_id": task_id,
                "attempt": 1,
                "kind": "run_check",
                "phase": "check",
                "outcome": "ok",
                **override,
            }
            with pytest.raises(ValueError) as exc_info:
                await inspect_events.record(store, **kwargs)
            # Errors must never echo untrusted raw input back.
            for raw in override.values():
                assert str(raw) not in str(exc_info.value)

        assert await inspect_events.recent(store, task_id, 1, 50) == []
    finally:
        store.close()


async def test_bounded_history_and_monotonic_sequence_order(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Run 65 checks")
        assert task_id is not None
        base = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

        for index in range(65):
            obs = await inspect_events.record(
                store,
                chat_id=OWNER,
                task_id=task_id,
                attempt=1,
                kind="accept" if index == 64 or index % 2 == 1 else "run_check",
                phase="group_sync" if index == 64 or index % 2 == 1 else "unit_tests",
                outcome="changed" if index == 64 else "ok",
                artifact_kind="window_a" if index == 64 else "tests",
                at=base + timedelta(seconds=index),
            )
            assert obs.seq == index + 1

        got = await inspect_events.recent(store, task_id, 1, 100)
        assert len(got) == inspect_events.MAX_HISTORY == 50
        assert [item.seq for item in got] == list(range(65, 15, -1))
        assert got[0].summary == "Testing group sync · Window A changed"
        assert got[-1].seq == 16

        # Limit parameter restricts result count to newest N.
        top_three = await inspect_events.recent(store, task_id, 1, 3)
        assert [item.seq for item in top_three] == [65, 64, 63]
    finally:
        store.close()


async def test_attempt_task_and_chat_scope_isolation(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_a = await store.enqueue_desktop_task(OWNER, "Task A", "default")
        task_b = await store.enqueue_desktop_task(OWNER, "Task B", "shop")
        assert task_a is not None and task_b is not None

        await inspect_events.record(
            store, chat_id=OWNER, task_id=task_a, attempt=1,
            kind="run_check", phase="unit_tests", outcome="failed", artifact_kind="tests", reason="tests",
        )
        await inspect_events.record(
            store, chat_id=OWNER, task_id=task_a, attempt=2,
            kind="accept", phase="group_sync", outcome="changed", artifact_kind="window_a",
        )
        await inspect_events.record(
            store, chat_id=OWNER, task_id=task_b, attempt=1,
            kind="browse", phase="explore", outcome="ok", artifact_kind="page",
        )

        # Attempt isolation on the same task: attempt 2 never shows attempt 1's events, and vice versa.
        att1 = await inspect_events.recent(store, task_a, 1, 50)
        att2 = await inspect_events.recent(store, task_a, 2, 50)
        assert len(att1) == 1 and att1[0].attempt == 1 and att1[0].outcome == "failed" and att1[0].reason == "tests"
        assert len(att2) == 1 and att2[0].attempt == 2 and att2[0].outcome == "changed"
        assert await inspect_events.recent(store, task_a, 3, 50) == []

        # Task isolation: task B never sees task A's events.
        b_events = await inspect_events.recent(store, task_b, 1, 50)
        assert len(b_events) == 1 and b_events[0].task_id == task_b and b_events[0].kind == "browse"

        # Non-owner chat scope is rejected on write and returns empty on read.
        with pytest.raises(ValueError):
            await inspect_events.record(
                store, chat_id=FRIEND, task_id=task_a, attempt=1,
                kind="read", phase="explore", outcome="ok",
            )
        assert await inspect_events.recent(store, task_a, 1, 50, chat_id=FRIEND) == []
    finally:
        store.close()


async def test_failed_checks_remain_visible_after_retry_and_summary_copy_needs_no_model(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Build tally plugin")
        assert task_id is not None
        t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

        empty = inspect_events.build_inspect_summary([], attempt=1, now=t0)
        assert empty["headline"] == "No activity reported yet"
        assert empty["summary"] == "No activity reported yet."

        await inspect_events.record(
            store, chat_id=OWNER, task_id=task_id, attempt=1,
            kind="run_check", phase="unit_tests", outcome="failed", artifact_kind="tests", reason="tests", at=t0,
        )
        await inspect_events.record(
            store, chat_id=OWNER, task_id=task_id, attempt=1,
            kind="retry", phase="fix", outcome="ok", artifact_kind="tests", reason="fix_round",
            at=t0 + timedelta(seconds=18),
        )
        obs = await inspect_events.recent(store, task_id, 1, 50)
        assert len(obs) == 2
        assert obs[0].kind == "retry" and obs[0].reason_label == "Retrying after a failed self-check"
        assert obs[1].outcome == "failed" and obs[1].reason_label == "Project tests failed"

        summary = inspect_events.build_inspect_summary(obs, attempt=1, now=t0 + timedelta(seconds=30))
        assert summary["headline"] == "Retrying after failed check · Tests confirmed"
        assert summary["last_outcome"] == "ok"
        assert summary["age_seconds"] == 12
        assert summary["age_label"] == "12s ago"
        assert len(summary["observations"]) == 2
    finally:
        store.close()


async def test_guest_task_uses_owner_scope_and_rejects_guest_chat_id(tmp_path):
    from tghelpers import GROUP

    store = _make_store(tmp_path)
    try:
        guest_task_id = await store.enqueue_desktop_task(
            OWNER, "Check harbour tide table", "guest", guest=(GROUP, "Weekend crew", "Sam"),
        )
        assert guest_task_id is not None

        with pytest.raises(ValueError):
            await inspect_events.record(
                store, chat_id=GROUP, task_id=guest_task_id, attempt=1,
                kind="browse", phase="explore", outcome="ok", artifact_kind="page",
            )

        obs = await inspect_events.record(
            store, chat_id=OWNER, task_id=guest_task_id, attempt=1,
            kind="browse", phase="explore", outcome="ok", artifact_kind="page",
        )
        assert obs.task_id == guest_task_id
        assert len(await inspect_events.recent(store, guest_task_id, 1, 50)) == 1
        assert await inspect_events.recent(store, guest_task_id, 1, 50, chat_id=OWNER)
        assert await inspect_events.recent(store, guest_task_id, 1, 50, chat_id=GROUP) == []
    finally:
        store.close()


async def test_recent_inspect_events_enforces_task_owner_join(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Task A")
        assert task_id is not None
        await inspect_events.record(
            store, chat_id=OWNER, task_id=task_id, attempt=1,
            kind="read", phase="explore", outcome="ok",
        )
        assert len(await store.recent_inspect_events(task_id, 1, 50)) == 1

        # Simulate a task row owned by another chat while inspect_events still carries OWNER.
        # Dropping the JOIN desktop_tasks t ON t.id = e.task_id AND t.chat_id = e.chat_id would leak this row.
        with store._tx() as conn:
            conn.execute("UPDATE desktop_tasks SET chat_id = ? WHERE id = ?", (FRIEND, task_id))
        assert await store.recent_inspect_events(task_id, 1, 50) == []
        assert await inspect_events.recent(store, task_id, 1, 50) == []
    finally:
        store.close()


async def test_unknown_tokens_fall_back_safely_and_http_payload_omits_task_id(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Rollback compatibility")
        assert task_id is not None
        with store._tx() as conn:
            conn.execute(
                "INSERT INTO inspect_events "
                "(chat_id, task_id, attempt, seq, kind, phase, outcome, artifact_kind, reason, recorded_at) "
                "VALUES (?, ?, 1, 1, 'future_kind', 'future_phase', 'future_outcome', 'future_artifact', 'future_reason', '2026-12-01T12:00:00+00:00')",
                (OWNER, task_id),
            )
        got = await inspect_events.recent(store, task_id, 1, 50)
        assert len(got) == 1
        obs = got[0]
        assert obs.action_label == "Working"
        assert obs.outcome_label == "Outcome unconfirmed"
        assert obs.summary == "Working · Outcome unconfirmed"
        assert obs.reason_label is None

        payload = obs.to_dict()
        assert "task_id" not in payload
        summary = inspect_events.build_inspect_summary(got, attempt=1)
        assert "task_id" not in summary["observations"][0]
    finally:
        store.close()


async def test_positive_int_and_store_methods_reject_booleans(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Bool check")
        assert task_id is not None

        for flag in (True, False):
            with pytest.raises(ValueError, match="invalid inspect_events task_id"):
                inspect_events._require_positive_int(flag, "task_id")
        with pytest.raises(ValueError, match="invalid inspect_events task_id"):
            await inspect_events.record(
                store, chat_id=OWNER, task_id=True, attempt=1,
                kind="read", phase="explore", outcome="ok",
            )
        with pytest.raises(ValueError, match="invalid inspect_events attempt"):
            await inspect_events.record(
                store, chat_id=OWNER, task_id=task_id, attempt=True,
                kind="read", phase="explore", outcome="ok",
            )
        with pytest.raises(ValueError):
            await store.record_inspect_event(
                chat_id=OWNER, task_id=True, attempt=True,
                kind="read", phase="explore", outcome="ok",
                recorded_at="2026-12-01T12:00:00+00:00", max_keep=True,
            )
    finally:
        store.close()


async def test_bump_desktop_task_attempt_helper(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Retryable build")
        assert task_id is not None
        assert (await store.get_desktop_task(OWNER, task_id))["attempt"] == 1

        assert await store.bump_desktop_task_attempt(task_id, FRIEND) is None
        assert await store.bump_desktop_task_attempt(task_id, OWNER) == 2
        assert await store.bump_desktop_task_attempt(task_id, OWNER) == 3
        assert (await store.get_desktop_task(OWNER, task_id))["attempt"] == 3
        assert await store.bump_desktop_task_attempt(True, OWNER) is None
    finally:
        store.close()


@pytest.mark.parametrize(("exit_code", "outcome"), [(0, "ok"), (1, "failed")])
async def test_worker_test_result_changes_inspection_summary(make_app, monkeypatch, exit_code, outcome):
    import asyncio

    from dom import projects
    from dom.desktop import build
    from test_desktop_worker import call, wait_task, worker_for

    app = make_app()
    checked, release = asyncio.Event(), asyncio.Event()

    async def finish_after_read():
        checked.set()
        await release.wait()
        return call("finish", result="Done", outcome="blocked")

    worker = await worker_for(
        app, call("run_tests"), finish_after_read, {"content": '{"bubbles":[{"text":"done"}]}'},
    )
    project = build.Build("owner", "fixture", "build_test", projects.Manifest("fixture", "synthetic", test="synthetic tests"), "public")

    async def open_build(*args):
        return project

    async def close_build(*args):
        return ()

    async def return_build(*args):
        pass

    async def helper(*args):
        return {"exit": exit_code, "timed_out": False, "seconds": 0, "tail": "raw test output marker"}

    monkeypatch.setattr(worker, "_open_build", open_build)
    monkeypatch.setattr(worker, "_close_build", close_build)
    monkeypatch.setattr(worker, "_return_build", return_build)
    monkeypatch.setattr(build, "helper", helper)

    task_id = await worker.enqueue(OWNER, "Build the fixture")
    try:
        async with asyncio.timeout(3):
            await checked.wait()
        events = await inspect_events.recent(app.store, task_id)
        assert (events[0].kind, events[0].phase, events[0].outcome) == ("run_tests", "unit_tests", outcome)
        summary = inspect_events.build_inspect_summary(events, attempt=1)
        assert summary["last_outcome"] == outcome
        assert "raw test output marker" not in str(summary)
        assert "synthetic tests" not in str(summary)
    finally:
        release.set()
        await wait_task(worker)


async def test_build_fix_round_records_new_attempt_and_preserves_old_checks(make_app, monkeypatch):
    from dom import projects
    from dom.desktop import build
    from test_desktop_worker import call, task_row, wait_task, worker_for

    app = make_app()
    worker = await worker_for(
        app, call("finish", result="First try"), call("finish", result="Fixed"),
        {"content": '{"bubbles":[{"text":"done"}]}'},
    )
    project = build.Build("owner", "fixture", "build_test", projects.Manifest("fixture", "synthetic", test="synthetic tests"), "public")
    exits = iter((1, 0))

    async def open_build(*args):
        return project

    async def close_build(*args):
        return ()

    async def return_build(*args):
        pass

    async def helper(*args):
        return {"exit": next(exits), "timed_out": False, "seconds": 0, "tail": "raw test output marker"}

    monkeypatch.setattr(worker, "_open_build", open_build)
    monkeypatch.setattr(worker, "_close_build", close_build)
    monkeypatch.setattr(worker, "_return_build", return_build)
    monkeypatch.setattr(build, "helper", helper)

    task_id = await worker.enqueue(OWNER, "Build the fixture")
    await wait_task(worker)
    row = await task_row(app, task_id)
    assert (row["status"], row["attempt"]) == ("done", 2)
    first = await inspect_events.recent(app.store, task_id, attempt=1)
    second = await inspect_events.recent(app.store, task_id, attempt=2)
    assert [(event.kind, event.outcome) for event in reversed(first)] == [
        ("start", "ok"), ("run_tests", "failed"), ("run_check", "failed"),
    ]
    assert [(event.kind, event.outcome) for event in reversed(second)] == [
        ("retry", "ok"), ("run_tests", "ok"), ("finish", "unknown"),
    ]


async def test_recorder_failure_does_not_fail_worker_or_log_payload(make_app, monkeypatch, caplog):
    from test_desktop_worker import call, task_row, wait_task, worker_for

    app = make_app()
    worker = await worker_for(app, call("read_page"), call("finish", result="Finished"),
                              {"content": '{"bubbles":[{"text":"done"}]}'})

    async def broken(*args, **kwargs):
        raise RuntimeError("raw recorder failure marker")

    monkeypatch.setattr(inspect_events, "record", broken)
    task_id = await worker.enqueue(OWNER, "Read local fixture")
    await wait_task(worker)
    row = await task_row(app, task_id)
    assert row["status"] == "done"
    assert row["result"] == "Finished"
    summary = inspect_events.build_inspect_summary(await inspect_events.recent(app.store, task_id), attempt=1)
    assert summary["headline"] == "No activity reported yet"
    assert "Could not record desktop inspection observation (RuntimeError)" in caplog.text
    assert "raw recorder failure marker" not in caplog.text


async def test_headless_build_records_worker_observations_without_browser_tools(make_app, monkeypatch):
    from dom import projects
    from dom.desktop import build, subscription
    from test_desktop_worker import wait_task, worker_for

    app = make_app()
    worker = await worker_for(app, {"content": '{"bubbles":[{"text":"done"}]}'})
    desktop = app.config.desktop
    settings = desktop.builds.subscription.model_copy(update={"enabled": True})
    builds = desktop.builds.model_copy(update={"subscription": settings})
    app.config = app.config.model_copy(update={"desktop": desktop.model_copy(update={"builds": builds})})

    project = build.Build(
        "owner", "fixture", "build_test", projects.Manifest("fixture", "synthetic"), "public",
        home=app.home.root, engine=projects.SUBSCRIPTION, approved=True,
        limits={"minutes": 1, "steps": 5}, policy=settings.policy(),
    )

    async def open_build(*args):
        return project

    async def close_build(*args):
        return ()

    async def no_op(*args, **kwargs):
        pass

    async def drive(*args, **kwargs):
        return subscription.Result(claim="done", error="raw headless error marker")

    async def discard(*args, **kwargs):
        return True

    async def network(*args, **kwargs):
        return {}

    monkeypatch.setattr(worker, "_open_build", open_build)
    monkeypatch.setattr(worker, "_close_build", close_build)
    monkeypatch.setattr(worker, "_return_build", no_op)
    monkeypatch.setattr(subscription, "open_sandbox", no_op)
    monkeypatch.setattr(subscription, "launch", lambda *args: ())
    monkeypatch.setattr(subscription, "drive", drive)
    monkeypatch.setattr(subscription, "discard", discard)
    monkeypatch.setattr(subscription, "network", network)

    task_id = await worker.enqueue(OWNER, "Build the headless fixture")
    await wait_task(worker)
    events = await inspect_events.recent(app.store, task_id)
    assert [(event.phase, event.outcome) for event in reversed(events) if event.kind == "build"] == [
        ("prepare", "ok"), ("act", "failed"),
    ]
    assert "raw headless error marker" not in str([event.to_dict() for event in events])
    assert all(not schemas for _, schemas, _ in app.client.requests)


async def test_slow_handoff_record_cannot_delay_the_owner_card(make_app, monkeypatch):
    import asyncio

    from test_desktop_worker import call, task_row, wait_task, worker_for

    app = make_app()
    worker = await worker_for(
        app, call("handoff", reason="Sign in"), call("read_page"), call("finish", result="Finished"),
        {"content": '{"bubbles":[{"text":"done"}]}'}, handoff_seconds=0.3,
    )
    original = inspect_events.record
    recorder_entered = asyncio.Event()

    async def slow_record(*args, **kwargs):
        if kwargs["kind"] == "handoff" and kwargs["outcome"] == "waiting_owner":
            recorder_entered.set()
            await asyncio.Future()
        return await original(*args, **kwargs)

    async def resume_from_card(task_id, steps, chat_id, *args):
        await recorder_entered.wait()
        assert await worker.resume(chat_id, task_id, steps)

    monkeypatch.setattr(inspect_events, "record", slow_record)
    monkeypatch.setattr(app.dispatch, "desktop_handoff", resume_from_card)
    task_id = await worker.enqueue(OWNER, "Sign in to the local fixture")
    await wait_task(worker)
    assert (await task_row(app, task_id))["status"] == "done"


async def test_guest_room_polling_does_not_start_or_advance_attempt(make_app, monkeypatch):
    import asyncio

    from dom.desktop import network, worker as worker_module
    from dom.desktop.sandbox import Refused
    from test_desktop_worker import task_row, wait_task, worker_for

    app = make_app()
    worker = await worker_for(app)
    fourth_poll = asyncio.Event()
    room_available = asyncio.Event()
    polls = 0

    async def ensure_running():
        nonlocal polls
        polls += 1
        if polls <= 3:
            raise Refused("synthetic room contention")
        fourth_poll.set()
        await room_available.wait()
        return worker.sandbox

    async def stop():
        pass

    async def verify(*args):
        return "synthetic guard refusal after acquisition"

    monkeypatch.setattr(worker_module, "GUEST_POLL_SECONDS", 0)
    monkeypatch.setattr(worker.sandbox, "ensure_running", ensure_running)
    monkeypatch.setattr(worker.sandbox, "stop", stop, raising=False)
    monkeypatch.setattr(network, "verify_inside", verify)
    task_id = await worker.enqueue_guest("Read a fixture", FRIEND, "Friend", "Fixture")
    try:
        async with asyncio.timeout(3):
            await fourth_poll.wait()
        assert polls == 4
        assert (await task_row(app, task_id))["attempt"] == 1
        assert await inspect_events.recent(app.store, task_id, attempt=1) == []
        assert await inspect_events.recent(app.store, task_id, attempt=2) == []
    finally:
        room_available.set()
        await wait_task(worker)
    assert (await task_row(app, task_id))["attempt"] == 1
    events = await inspect_events.recent(app.store, task_id)
    assert [(event.kind, event.outcome) for event in reversed(events)] == [("start", "ok"), ("finish", "failed")]


@pytest.mark.parametrize("previously_observed", [False, True])
async def test_recovery_advances_only_queued_attempts_with_observations(make_app, monkeypatch, previously_observed):
    from test_desktop_worker import task_row, worker_for

    app = make_app()
    worker = await worker_for(app)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Resume the queued fixture")
    if previously_observed:
        await inspect_events.record(app.store, chat_id=OWNER, task_id=task_id, attempt=1,
                                    kind="start", phase="prepare", outcome="ok")
    launched = []
    monkeypatch.setattr(worker, "_launch", lambda task, chat_id, **kwargs: launched.append((task, chat_id)))
    await worker.recover([await task_row(app, task_id)])
    assert launched == [(task_id, OWNER)]
    row = await task_row(app, task_id)
    assert row["attempt"] == (2 if previously_observed else 1)
    events = await inspect_events.recent(app.store, task_id, attempt=2)
    assert [event.kind for event in events] == (["retry"] if previously_observed else [])


async def test_recovery_of_ended_task_reports_that_the_container_stopped(make_app):
    from test_desktop_worker import task_row, worker_for

    app = make_app()
    worker = await worker_for(app, {"content": '{"bubbles":[{"text":"done"}]}'})
    task_id = await app.store.enqueue_desktop_task(OWNER, "Interrupted fixture")
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    await worker.recover([await task_row(app, task_id)])
    row = await task_row(app, task_id)
    assert (row["attempt"], row["status"]) == (1, "failed")
    events = await inspect_events.recent(app.store, task_id)
    assert [(event.kind, event.outcome, event.reason) for event in events] == [
        ("finish", "failed", "container_stopped"),
    ]


@pytest.mark.parametrize("committed", [True, False])
async def test_attempt_bump_timeout_rechecks_persisted_attempt(make_app, monkeypatch, committed):
    from dom.desktop import inspection

    app = make_app()
    store = app.store
    task_id = await store.enqueue_desktop_task(OWNER, "Retry fixture")
    row = await store.get_desktop_task(OWNER, task_id)
    observer = inspection.Task.from_row(store, row)
    await observer.record("start", "prepare", "ok")

    bump = store.bump_desktop_task_attempt
    read_row = store.get_desktop_task
    rereads = []

    async def bump_then_timeout(task_id, chat_id):
        if committed:
            await bump(task_id, chat_id)
        raise TimeoutError

    async def read_attempt(chat_id, task_id):
        rereads.append((chat_id, task_id))
        return await read_row(chat_id, task_id)

    monkeypatch.setattr(store, "bump_desktop_task_attempt", bump_then_timeout)
    monkeypatch.setattr(store, "get_desktop_task", read_attempt)
    await observer.retry("fix", "fix_round")
    await observer.record("run_check", "check", "ok")
    assert rereads == [(OWNER, task_id)]
    assert observer.attempt == (2 if committed else None)
    first = await inspect_events.recent(store, task_id, attempt=1)
    second = await inspect_events.recent(store, task_id, attempt=2)
    assert [event.kind for event in first] == ["start"]
    assert [event.kind for event in second] == (["run_check", "retry"] if committed else [])


def test_recorder_allows_acceptance_reasons_including_i152():
    from dom import projects

    reasons = set(projects.ACCEPTANCE_REASONS) | {
        "picker", "record", "validation", "conflict", "record_retry", "record_leak",
    }
    assert reasons <= inspect_events.REASONS
    assert all(inspect_events.describe_observation("accept", "accept", "failed", reason=reason)[3] for reason in reasons)


async def test_failed_self_check_names_repeated_cause(tmp_path):
    store = _make_store(tmp_path)
    try:
        task_id = await store.enqueue_desktop_task(OWNER, "Build a book list")
        async def record(kind, phase, outcome, reason=None):
            await inspect_events.record(store, chat_id=OWNER, task_id=task_id, attempt=1,
                                        kind=kind, phase=phase, outcome=outcome, reason=reason)
        for _ in range(3):
            await record("edit", "edit", "unknown")
            await record("run_tests", "unit_tests", "ok")
            await record("accept", "accept", "failed", "validation")
            await record("run_check", "check", "failed", "self_check_failed")
        obs = await inspect_events.recent(store, task_id, 1)
        summary = inspect_events.build_inspect_summary(obs, attempt=1)
        assert "3" in summary["headline"] and "validation" in summary["headline"].lower()
        assert "Project tests passed" in summary["summary"]
        assert "3" in summary["summary"]
        await record("edit", "edit", "unknown")
        editing = inspect_events.build_inspect_summary(await inspect_events.recent(store, task_id, 1), attempt=1)
        assert "unconfirmed" in editing["summary"].lower() and "3" in editing["summary"]
        assert "Project tests passed" not in editing["summary"]
        await record("run_tests", "unit_tests", "ok")
        retrying = inspect_events.build_inspect_summary(await inspect_events.recent(store, task_id, 1), attempt=1)
        assert "Project tests passed" in retrying["summary"] and "3" in retrying["summary"]
        await record("accept", "accept", "ok")
        after = await inspect_events.recent(store, task_id, 1)
        assert "validation" not in inspect_events.build_inspect_summary(after, attempt=1)["summary"].lower()
    finally:
        store.close()
