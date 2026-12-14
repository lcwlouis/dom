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

    assert migrate_database(db) == TARGET_VERSION == 81
    assert migrate_database(db) == 81  # idempotent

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
