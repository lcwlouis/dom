"""Desktop tasks, self-directed tasks and plugins. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any, Collection

from dom import allowances
from dom.deletion import hash_matches, stamp_matches
from dom.projects import OWN_CONTAINER
from dom.store.store import (
    ACTIVE_BUILD,
    _plugin_kv,
    bind_effect,
)
from dom.store.store import (
    _now_here as _now,
)


class TasksMixin:
    # ---- desktop tasks -----------------------------------------------------

    async def enqueue_desktop_task(
        self, chat_id: int, brief: str, container: str = "default", *, guest: tuple[int, str, str] | None = None,
        build: dict | None = None,
    ) -> int | None:
        """Queue a task on a container; None if that container already has an active task. `guest` is (chat id, chat
        title, who asked) for a task that a group or a friend asked for: it is still the owner's row. `build` is the
        snapshot of a build (dom.projects.prepare)."""
        def enqueue() -> int | None:
            if chat_id != self.owner_id or (guest and build):
                return None
            project = f"{build['kind']}/{build['name']}" if build else None
            # One build per project at a time, whichever container: a second one is refused in the same statement.
            row = self._conn.execute(
                "INSERT INTO desktop_tasks (chat_id, brief, status, created_at, container, guest_chat_id, guest_chat_title, guest_asker, "
                "artifact_token, project, build_json) SELECT ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ? "
                "WHERE ? IS NULL OR NOT EXISTS (SELECT 1 FROM desktop_tasks WHERE project = ? "
                f"AND status IN {ACTIVE_BUILD}) ON CONFLICT DO NOTHING RETURNING id",
                (chat_id, brief, _now(), container, *(guest or (None, None, None)), secrets.token_hex(8) if guest else None,
                 project, json.dumps(build, ensure_ascii=False) if build else None, project, project),
            ).fetchone()
            return row["id"] if row else None

        return await self._run(enqueue)

    def approve_desktop_revision(self, body: dict) -> None:
        """Called by the proposal's synchronous apply hook under the existing claim transaction."""
        assert self._conn.in_transaction
        self._revise_desktop(self._conn, body)

    def _revise_desktop(self, conn, body: dict, *, reserve: bool = False) -> None:
        """Compare and change in the same transaction as the turn binding or proposal claim.
        Reserving a card invalidates all earlier cards, even before the new one is approved."""
        target = body["revision"]
        row = conn.execute(
            "SELECT * FROM desktop_tasks WHERE id=? AND chat_id=? AND public_id=? AND attempt=? "
            "AND revision_version=? AND revision_open AND status='running' AND guest_chat_id IS NULL "
            "AND (? OR (SELECT count(*) FROM desktop_tasks WHERE chat_id=? AND guest_chat_id IS NULL "
            f"AND status IN {ACTIVE_BUILD})=1)",
            (target["id"], self.owner_id, target["ref"], target["attempt"], target["version"],
             target.get("explicit_target") is True, self.owner_id),
        ).fetchone()
        if not row:
            raise ValueError("The task or attempt changed. Nothing was queued.")
        history = json.loads(row["revisions_json"])
        if history and not history[-1].get("applied_at"):
            raise ValueError("A change is already queued. Try again after the next step.")
        if len(history) >= 8:
            raise ValueError("This task already has eight changes. Start a new task for further changes.")
        if not reserve:
            item = dict(number=len(history) + 1, attempt=row["attempt"], at=_now(), delta=body["brief"])
            if "show_first" in target:
                item["show_first"] = target["show_first"]
            history.append(item)
        conn.execute("UPDATE desktop_tasks SET revision_version=revision_version+1, revisions_json=? WHERE id=?",
                     (json.dumps(history, ensure_ascii=False), row["id"]))
        if not reserve:
            bind_effect(conn, "desktop_revision", row["id"], {"ref": target["ref"], "number": len(history)})

    async def queue_desktop_revision(self, body: dict) -> None:
        def queue():
            with self._tx() as conn:
                self._revise_desktop(conn, body)
        await self._run(queue)

    async def seal_desktop_revisions(self, task_id: int) -> bool:
        def seal():
            row = self._conn.execute(
                "UPDATE desktop_tasks SET revision_open=0 WHERE id=? AND chat_id=? RETURNING revisions_json",
                (task_id, self.owner_id),
            ).fetchone()
            history = json.loads(row["revisions_json"]) if row else []
            return bool(history and not history[-1].get("applied_at"))
        return await self._run(seal)

    async def desktop_boundary(self, task_id: int, *, closing: bool = False) -> dict | None:
        """Consume one queued change or seal the old plan before finish, never both."""
        def boundary():
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT attempt, revision_open, revisions_json FROM desktop_tasks "
                    "WHERE id=? AND chat_id=? AND status='running' AND guest_chat_id IS NULL",
                    (task_id, self.owner_id),
                ).fetchone()
                if not row:
                    return None
                history = json.loads(row["revisions_json"])
                if history and not history[-1].get("applied_at"):
                    item = history[-1]
                    if item["attempt"] != row["attempt"]:
                        raise ValueError("The task changed attempts before the revision could apply.")
                    item["applied_at"] = _now()
                    conn.execute("UPDATE desktop_tasks SET revisions_json=? WHERE id=?",
                                 (json.dumps(history, ensure_ascii=False), task_id))
                    return item
                if row["revision_open"] != int(not closing):
                    conn.execute("UPDATE desktop_tasks SET revision_open=? WHERE id=?", (int(not closing), task_id))
                return None
        return await self._run(boundary)

    async def desktop_tasks(
        self, chat_id: int, *, active: bool = False, container: str | None = None, limit: int = 10,
    ) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            if chat_id != self.owner_id:
                return []
            condition = "AND status IN ('queued', 'running', 'waiting_owner')" if active else ""
            if container is not None:
                condition += " AND container = ?"
            return [dict(row) for row in self._conn.execute(
                f"SELECT * FROM desktop_tasks WHERE chat_id = ? {condition} ORDER BY id DESC LIMIT ?",
                (chat_id, *([container] if container is not None else []), limit),
            )]

        return await self._run(select)

    async def get_desktop_task(self, chat_id: int, task_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            if chat_id != self.owner_id:
                return None
            row = self._conn.execute(
                "SELECT * FROM desktop_tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def desktop_task_by_token(self, chat_id: int, token: str) -> dict[str, Any] | None:
        """The guest task whose kept screenshots carry this token, if its row still exists."""
        def select() -> dict[str, Any] | None:
            if chat_id != self.owner_id:
                return None
            row = self._conn.execute(
                "SELECT * FROM desktop_tasks WHERE artifact_token = ? AND chat_id = ?", (token, chat_id),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def delete_desktop_task(
        self, chat_id: int, task_id: int, expected_created_at: str, event_text: str, event_at: str,
    ) -> str:
        """Verify identity and delete one finished desktop task + record owner event in a single transaction."""
        def delete() -> str:
            if chat_id != self.owner_id:
                return "not_found"
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM desktop_tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id),
                ).fetchone()
                if row is None:
                    return "not_found"
                if row["status"] in ("queued", "running", "waiting_owner"):
                    return "active"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                conn.execute("DELETE FROM desktop_tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

    async def update_desktop_task(
        self, task_id: int, chat_id: int, expected: tuple[str, ...], status: str, *,
        steps: int | None = None, result: str | None = None, error: str | None = None, outcome: str | None = None,
        expected_steps: int | None = None, expected_ref: str | None = None,
    ) -> dict[str, Any] | None:
        def update() -> dict[str, Any] | None:
            if chat_id != self.owner_id:
                return None
            now = _now()
            placeholders = ", ".join("?" for _ in expected)
            row = self._conn.execute(
                "UPDATE desktop_tasks SET status = ?, steps = coalesce(?, steps), result = ?, error = ?, "
                "outcome = coalesce(?, outcome), "
                # Publish the first revision window with the running state, before sandbox preparation.
                # Later boundaries (including the final seal) own it for the rest of this attempt.
                "revision_open = CASE WHEN status='queued' AND ?='running' THEN "
                "guest_chat_id IS NULL AND container<>? AND CASE WHEN build_json IS NULL THEN 1 "
                "WHEN json_valid(build_json) THEN coalesce(json_extract(build_json,'$.engine'),'dom')='dom' "
                "ELSE 0 END WHEN ? IN ('done','failed','cancelled') THEN 0 ELSE revision_open END, "
                "started_at = CASE WHEN ? = 'running' THEN coalesce(started_at, ?) ELSE started_at END, "
                "finished_at = CASE WHEN ? IN ('done', 'failed', 'cancelled') THEN ? ELSE finished_at END "
                f"WHERE id = ? AND chat_id = ? AND status IN ({placeholders}) "
                "AND (? IS NULL OR steps = ?) AND (? IS NULL OR public_id = ?) RETURNING *",
                (status, steps, result, error, outcome, status, OWN_CONTAINER, status, status, now, status, now,
                 task_id, chat_id, *expected,
                 expected_steps, expected_steps, expected_ref, expected_ref),
            ).fetchone()
            return dict(row) if row else None

        return await self._run(update)

    async def set_desktop_receipt(self, task_id: int, receipt_json: str) -> None:
        """Keep a running build's receipt: what Dom's own code checked once the engine stopped."""
        await self._run(lambda: self._conn.execute(
            "UPDATE desktop_tasks SET receipt_json = ? WHERE id = ? AND project IS NOT NULL "
            "AND status IN ('running', 'waiting_owner')",
            (receipt_json, task_id),
        ))

    async def set_build_end(self, task_id: int, end_json: str) -> None:
        """Keep what a build left: the fingerprints of its project's test files once it was moved out of the container."""
        await self._run(lambda: self._conn.execute(
            "UPDATE desktop_tasks SET build_end_json = ? WHERE id = ? AND project IS NOT NULL", (end_json, task_id),
        ))

    async def last_container_build(self, container: str) -> dict[str, Any] | None:
        """The latest build row on a container: the one project its staging folder may hold after a crash."""
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM desktop_tasks WHERE container = ? AND chat_id = ? AND project IS NOT NULL ORDER BY id DESC LIMIT 1",
                (container, self.owner_id),
            ).fetchone()
            return dict(row) if row else None

        return await self._run(select)

    async def active_build(self, project: str) -> dict[str, Any] | None:
        """The build on a project ("owner/<name>") that is queued, running or waiting for the owner, or None."""
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                f"SELECT * FROM desktop_tasks WHERE project = ? AND chat_id = ? AND status IN {ACTIVE_BUILD} LIMIT 1",
                (project, self.owner_id),
            ).fetchone()
            return dict(row) if row else None

        return await self._run(select)

    async def project_builds(self, project: str, limit: int = 5) -> list[dict[str, Any]]:
        """The latest builds on a project ("owner/<name>"), newest first."""
        def select() -> list[dict[str, Any]]:
            return [dict(row) for row in self._conn.execute(
                "SELECT * FROM desktop_tasks WHERE project = ? AND chat_id = ? ORDER BY id DESC LIMIT ?",
                (project, self.owner_id, limit),
            )]

        return await self._run(select)

    async def set_desktop_budget(
        self, task_id: int, steps_budget: int, extra_steps: int = 0, auto_extra_steps: int | None = None,
    ) -> None:
        """Record a running task's step budget: the one it started with, the steps added since, and how many of those
        the task added by itself."""
        await self._run(lambda: self._conn.execute(
            "UPDATE desktop_tasks SET steps_budget = ?, extra_steps = ?, auto_extra_steps = coalesce(?, auto_extra_steps) "
            "WHERE id = ? AND status IN ('running', 'waiting_owner')",
            (steps_budget, extra_steps, auto_extra_steps, task_id),
        ))

    async def record_inspect_event(
        self,
        *,
        chat_id: int,
        task_id: int,
        attempt: int,
        kind: str,
        phase: str,
        outcome: str,
        artifact_kind: str | None = None,
        reason: str | None = None,
        recorded_at: str,
        max_keep: int = 50,
    ) -> dict[str, Any]:
        """Append one typed inspector observation for ``(task_id, attempt)`` with a monotonic ``seq`` and prune
        older rows beyond ``max_keep`` in the same transaction. Enforces owner ``chat_id`` scope."""
        def insert() -> dict[str, Any]:
            if isinstance(chat_id, bool) or not isinstance(chat_id, int) or self.owner_id is None or chat_id != self.owner_id:
                raise ValueError("invalid owner chat scope")
            if (
                isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0
                or isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0
                or isinstance(max_keep, bool) or not isinstance(max_keep, int) or max_keep <= 0
            ):
                raise ValueError("task_id, attempt, and max_keep must be positive integers")
            with self._tx() as conn:
                task_row = conn.execute(
                    "SELECT id FROM desktop_tasks WHERE id = ? AND chat_id = ?",
                    (task_id, chat_id),
                ).fetchone()
                if task_row is None:
                    raise ValueError("desktop task not found in chat scope")
                next_seq = int(conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM inspect_events WHERE task_id = ? AND attempt = ?",
                    (task_id, attempt),
                ).fetchone()[0])
                row = conn.execute(
                    "INSERT INTO inspect_events "
                    "(chat_id, task_id, attempt, seq, kind, phase, outcome, artifact_kind, reason, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *",
                    (chat_id, task_id, attempt, next_seq, kind, phase, outcome, artifact_kind, reason, recorded_at),
                ).fetchone()
                conn.execute(
                    "DELETE FROM inspect_events WHERE task_id = ? AND attempt = ? "
                    "AND seq <= ("
                    "SELECT seq FROM inspect_events WHERE task_id = ? AND attempt = ? "
                    "ORDER BY seq DESC LIMIT 1 OFFSET ?"
                    ")",
                    (task_id, attempt, task_id, attempt, max_keep),
                )
            return dict(row)

        return await self._run(insert)

    async def recent_inspect_events(
        self,
        task_id: int,
        attempt: int,
        limit: int = 50,
        *,
        chat_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read up to ``limit`` newest-first inspector observations for ``(task_id, attempt)`` in owner scope."""
        def select() -> list[dict[str, Any]]:
            owner_id = self.owner_id
            if owner_id is None:
                return []
            if chat_id is not None and (isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id != owner_id):
                return []
            if (
                isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0
                or isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0
                or isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
            ):
                return []
            return [dict(row) for row in self._conn.execute(
                "SELECT e.id, e.chat_id, e.task_id, e.attempt, e.seq, e.kind, e.phase, e.outcome, "
                "e.artifact_kind, e.reason, e.recorded_at "
                "FROM inspect_events e "
                "JOIN desktop_tasks t ON t.id = e.task_id AND t.chat_id = e.chat_id "
                "WHERE e.chat_id = ? AND e.task_id = ? AND e.attempt = ? "
                "ORDER BY e.seq DESC LIMIT ?",
                (owner_id, task_id, attempt, limit),
            )]

        return await self._run(select)

    async def bump_desktop_task_attempt(self, task_id: int, chat_id: int) -> int | None:
        """Increment and return the attempt counter for a desktop task in owner ``chat_id`` scope, or None if missing."""
        def bump() -> int | None:
            if isinstance(chat_id, bool) or not isinstance(chat_id, int) or self.owner_id is None or chat_id != self.owner_id:
                return None
            if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
                return None
            row = self._conn.execute(
                "UPDATE desktop_tasks SET attempt = attempt + 1 WHERE id = ? AND chat_id = ? RETURNING attempt",
                (task_id, chat_id),
            ).fetchone()
            return int(row["attempt"]) if row is not None else None

        return await self._run(bump)

    # ---- self-directed tasks (W13) ----------------------------------------

    async def add_self_tasks(
        self, tasks: list[dict[str, Any]], announced_at: datetime, not_before: datetime, *, origin: str = "own",
    ) -> list[dict[str, Any]]:
        """Record a new plan. Tasks of an earlier plan that never started expire: one plan is live at a time. `origin`
        is "own" for Dom's own curiosity, "owner" for a task for the owner's goals (#211)."""
        def add() -> list[dict[str, Any]]:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE self_tasks SET status = 'expired', finished_at = ? WHERE status = 'planned'", (_now(),),
                )
                # Read the row back: RETURNING shows it before the trigger that gives it its public id.
                return [dict(conn.execute("SELECT * FROM self_tasks WHERE id = ?", (conn.execute(
                    "INSERT INTO self_tasks (goal, why, tools_json, sites_json, minutes, steps_budget, announced_at, "
                    "not_before, origin, build_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (task["goal"], task["why"], json.dumps(task["tools"]), json.dumps(task["sites"]), task["minutes"],
                     task["steps"], announced_at.isoformat(), not_before.isoformat(), origin,
                     json.dumps(task["build"], ensure_ascii=False) if task.get("build") else None),
                ).fetchone()[0],)).fetchone()) for task in tasks]

        return await self._run(add)

    async def start_own_build(self, self_task_id: int, brief: str, snapshot: dict) -> dict[str, Any] | None:
        """The build a build night runs as: a desktop task on Dom's own container, already running (nothing queues it, so
        no restart can start it as an owner task), linked from the night's row. None when a build on that project is
        queued or running, or the night is no longer running."""
        def start() -> dict[str, Any] | None:
            project = f"{snapshot['kind']}/{snapshot['name']}"
            with self._tx() as conn:
                if conn.execute("SELECT 1 FROM self_tasks WHERE id = ? AND status = 'running'", (self_task_id,)).fetchone() is None:
                    return None
                now = _now()
                row = conn.execute(
                    "INSERT INTO desktop_tasks (chat_id, brief, status, created_at, started_at, container, project, build_json) "
                    "SELECT ?, ?, 'running', ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM desktop_tasks WHERE project = ? "
                    f"AND status IN {ACTIVE_BUILD}) RETURNING id",
                    (self.owner_id, brief, now, now, OWN_CONTAINER, project, json.dumps(snapshot, ensure_ascii=False), project),
                ).fetchone()
                if row is None:
                    return None
                conn.execute("UPDATE self_tasks SET build_task_id = ? WHERE id = ?", (row["id"], self_task_id))
                return dict(conn.execute("SELECT * FROM desktop_tasks WHERE id = ?", (row["id"],)).fetchone())

        if self.owner_id is None:
            return None
        return await self._run(start)

    async def schedule_self_tasks(self, task_ids: list[int], not_before: datetime) -> None:
        """Set the start time of announced tasks that are still planned."""
        placeholders = ", ".join("?" for _ in task_ids)
        await self._run(lambda: self._conn.execute(
            f"UPDATE self_tasks SET not_before = ? WHERE status = 'planned' AND id IN ({placeholders})",
            (not_before.isoformat(), *task_ids),
        ))

    async def self_tasks(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        condition = "WHERE status = ?" if status is not None else ""
        params = (status, limit) if status is not None else (limit,)
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            f"SELECT * FROM self_tasks {condition} ORDER BY id DESC LIMIT ?", params,
        )])

    async def update_self_task(
        self, task_id: int, expected: tuple[str, ...], status: str, *, steps: int | None = None,
        result: str | None = None, error: str | None = None, files: list[str] | None = None, expected_ref: str | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any] | None:
        """Move a task from one of `expected` to `status`; None if it was not in one of them."""
        def update() -> dict[str, Any] | None:
            now = _now()
            placeholders = ", ".join("?" for _ in expected)
            row = self._conn.execute(
                "UPDATE self_tasks SET status = ?, steps = coalesce(?, steps), result = coalesce(?, result), "
                "error = coalesce(?, error), files_json = coalesce(?, files_json), outcome = coalesce(?, outcome), "
                "started_at = CASE WHEN ? = 'running' THEN coalesce(started_at, ?) ELSE started_at END, "
                "finished_at = CASE WHEN ? NOT IN ('planned', 'running') THEN ? ELSE finished_at END "
                f"WHERE id = ? AND status IN ({placeholders}) AND (? IS NULL OR public_id = ?) RETURNING *",
                (status, steps, result, error, None if files is None else json.dumps(files), outcome, status, now, status, now,
                 task_id, *expected, expected_ref, expected_ref),
            ).fetchone()
            return dict(row) if row else None

        return await self._run(update)

    async def expire_self_tasks(self, announced_before: datetime, keep: Collection[str] = ()) -> None:
        """Expire planned tasks announced before `announced_before`, except those whose public ids are in `keep`."""
        placeholders = ", ".join("?" for _ in keep)
        await self._run(lambda: self._conn.execute(
            "UPDATE self_tasks SET status = 'expired', finished_at = ? WHERE status = 'planned' AND announced_at < ? "
            f"AND public_id NOT IN ({placeholders})",
            (_now(), announced_before.isoformat(), *keep),
        ))

    async def owner_last_wrote(self) -> str | None:
        """When the owner last wrote in any chat, or None. Only the newest messages are looked at: enough to tell
        whether they are talking now."""
        def select() -> str | None:
            row = self._conn.execute(
                "SELECT created_at FROM (SELECT chat_id, sender_user_id, role, is_deleted, created_at FROM messages "
                "ORDER BY id DESC LIMIT 500) WHERE role = 'user' AND is_deleted = 0 AND (sender_user_id = ? OR chat_id = ?) "
                "ORDER BY julianday(created_at) DESC LIMIT 1",
                (self.owner_id, str(self.owner_id)),
            ).fetchone()
            return row[0] if row else None

        return await self._run(select)

    async def get_self_task(self, task_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM self_tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def delete_self_task(
        self, task_id: int, expected_announced_at: str, event_text: str, event_at: str,
    ) -> str:
        """Verify identity and delete one finished self-directed task + record owner event in a single transaction."""
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM self_tasks WHERE id = ?", (task_id,)).fetchone()
                if row is None:
                    return "not_found"
                if row["status"] in ("planned", "running"):
                    return "active"
                if not stamp_matches(row["announced_at"], expected_announced_at):
                    return "stale"
                conn.execute("DELETE FROM self_tasks WHERE id = ?", (task_id,))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

    # ---- plugins ---------------------------------------------------------

    def _plugin_rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._conn.execute("SELECT * FROM plugins ORDER BY name")]

    async def stage_plugins(self, manifests: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        """Return the staged inventory under the same store lock. A fresh scan usually sees no changes."""
        def stage() -> list[dict[str, Any]]:
            if not manifests:
                return self._plugin_rows()
            rows = self._plugin_rows()
            known = {row["name"]: (row["hash"], row["manifest_json"]) for row in rows}
            if all(known.get(name) == (digest, manifest) for name, digest, manifest in manifests):
                # A proposal could have arrived since the last scan, even at unchanged hashes.
                hashes = {name: digest for name, digest, _ in manifests}
                cards = self._conn.execute(
                    "SELECT json_extract(body_json, '$.name'), json_extract(body_json, '$.hash') "
                    "FROM proposals WHERE kind = 'plugin' AND status = 'pending'"
                ).fetchall()
                if not any(name in hashes and digest is not None and hashes[name] != digest for name, digest in cards):
                    return rows
            with self._tx() as conn:
                # Older versions ignored the storage manifest key. Require a new review if those
                # exact bytes previously received approval without this capability.
                for name, digest, manifest in manifests:
                    if json.loads(manifest).get("storage") and conn.execute(
                        "UPDATE plugins SET status = 'pending', manifest_json = ?, test_run_json = NULL, "
                        "updated_at = ? WHERE name = ? AND hash = ? AND status != 'disabled' "
                        "AND json_type(manifest_json, '$.storage') IS NULL",
                        (manifest, _now(), name, digest),
                    ).rowcount:
                        conn.execute("DELETE FROM kv WHERE key = ?", (f"plugin-reviewed:{name}:{digest}",))
                conn.executemany(
                    "INSERT INTO plugins (name, status, hash, manifest_json, updated_at) "
                    "VALUES (?, 'pending', ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
                    "status = CASE WHEN plugins.status IN ('approved', 'disabled') THEN 'pending' ELSE plugins.status END, "
                    "hash = excluded.hash, manifest_json = excluded.manifest_json, updated_at = excluded.updated_at, "
                    "test_run_json = NULL "
                    "WHERE plugins.hash != excluded.hash",
                    [(name, digest, manifest, _now()) for name, digest, manifest in manifests],
                )
                conn.executemany(
                    "UPDATE proposals SET status = 'expired', decided_at = ? WHERE kind = 'plugin' "
                    "AND status = 'pending' AND json_extract(body_json, '$.name') = ? "
                    "AND json_extract(body_json, '$.hash') != ?",
                    [(_now(), name, digest) for name, digest, _ in manifests],
                )
                return self._plugin_rows()

        return await self._run(stage)

    async def list_plugins(self) -> list[dict[str, Any]]:
        return await self._run(self._plugin_rows)

    async def set_plugin_test_run(self, name: str, digest: str, result: dict) -> None:
        await self._run(lambda: self._conn.execute(
            "UPDATE plugins SET test_run_json = ? WHERE name = ? AND hash = ?",
            (json.dumps(result), name, digest),
        ))

    def read_plugin_storage(self, name: str, digest: str, *, chat: int | None = None) -> str | None:
        """Read state for a pinned approved version, from the sandbox worker thread: the owner's partition (his DM and
        panels) when `chat` is None, else that chat's own, which no other chat's call reads."""
        with self._lock:
            if chat is None:
                row = self._conn.execute(
                    "SELECT plugin_storage.value_json FROM plugins LEFT JOIN plugin_storage USING (name) "
                    "WHERE name = ? AND hash = ? AND approved_hash = ? AND status = 'approved'",
                    (name, digest, digest),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT s.value_json FROM plugins p LEFT JOIN plugin_chat_storage s ON s.name = p.name "
                    "AND s.chat_id = ? WHERE p.name = ? AND p.hash = ? AND p.approved_hash = ? AND p.status = 'approved'",
                    (str(chat), name, digest, digest),
                ).fetchone()
            if row is None:
                raise ValueError("Plugin is no longer approved.")
            return row[0]

    def write_plugin_storage(self, name: str, digest: str, value_json: str, *, chat: int | None = None) -> None:
        """Commit state only if this exact version is still approved, to the partition `read_plugin_storage` read."""
        with self._lock:
            if chat is None:
                updated = self._conn.execute(
                    "INSERT INTO plugin_storage (name, value_json) SELECT name, ? FROM plugins "
                    "WHERE name = ? AND hash = ? AND approved_hash = ? AND status = 'approved' "
                    "ON CONFLICT(name) DO UPDATE SET value_json = excluded.value_json",
                    (value_json, name, digest, digest),
                )
            else:
                updated = self._conn.execute(
                    "INSERT INTO plugin_chat_storage (name, chat_id, value_json) SELECT name, ?, ? FROM plugins "
                    "WHERE name = ? AND hash = ? AND approved_hash = ? AND status = 'approved' "
                    "ON CONFLICT(name, chat_id) DO UPDATE SET value_json = excluded.value_json",
                    (str(chat), value_json, name, digest, digest),
                )
            if updated.rowcount != 1:
                raise ValueError("Plugin is no longer approved.")

    async def drop_plugin_storage(self, name: str) -> None:
        def drop() -> None:
            with self._tx() as conn:
                conn.execute("DELETE FROM plugin_storage WHERE name = ?", (name,))
                conn.execute("DELETE FROM plugin_chat_storage WHERE name = ?", (name,))

        await self._run(drop)

    async def set_plugin_status(self, name: str, digest: str, status: str) -> bool:
        return await self._run(self._set_plugin_status, name, digest, status)

    def _set_plugin_status(self, name: str, digest: str, status: str) -> bool:
        now = _now()
        cursor = self._conn.execute(
            "UPDATE plugins SET status = ?, updated_at = ?, "
            "approved_hash = CASE WHEN ? = 'approved' THEN hash ELSE approved_hash END, "
            "approved_at = CASE WHEN ? = 'approved' THEN ? ELSE approved_at END "
            "WHERE name = ? AND hash = ? AND status != ?",
            (status, now, status, status, now, name, digest, status),
        )
        return cursor.rowcount == 1

    async def decide_plugin(
        self, name: str, digest: str, decision: str, snapshot: dict[str, str] | None = None,
        secrets: tuple[str, ...] = (),
    ) -> bool:
        """Approving also makes the allowance for each saved secret `secrets` names, and drops the rest, in the same
        transaction: a plugin is never approved without the allowances its card named."""
        def decide() -> bool:
            status = "approved" if decision == "approve" else "disabled"
            with self._tx() as conn:
                row = conn.execute("SELECT status FROM plugins WHERE name = ? AND hash = ?", (name, digest)).fetchone()
                if row is None or (decision != "disable" and row["status"] != "pending"):
                    return False
                if not self._set_plugin_status(name, digest, status):
                    return False
                if status == "disabled":  # how it ended: an approved plugin is retired, a pending one rejected
                    ended = "retired" if row["status"] == "approved" else "rejected"
                    self._write_kv(conn, {f"plugin-ended:{name}:{digest}": ended})
                    self._stop_plugin_shares(conn, name)
                if snapshot is not None:
                    self._write_kv(conn, {f"plugin-files:{name}": json.dumps(snapshot)})
                if decision == "approve":
                    allowances.grant_plugin(conn, name, secrets)
                conn.execute(
                    "UPDATE proposals SET status = ?, decided_at = ? WHERE kind = 'plugin' AND status = 'pending' "
                    "AND json_extract(body_json, '$.name') = ? AND json_extract(body_json, '$.hash') = ?",
                    ("approved" if decision == "approve" else "rejected", _now(), name, digest),
                )
                return True

        return await self._run(decide)

    async def reopen_plugin(self, name: str, digest: str) -> bool:
        """Put a rejected or retired plugin version back to pending, as unreviewed: approving it again needs a fresh
        "I've read this code" and a fresh approval of this exact hash."""
        def reopen() -> bool:
            with self._tx() as conn:
                row = conn.execute("SELECT status FROM plugins WHERE name = ? AND hash = ?", (name, digest)).fetchone()
                if row is None or row["status"] != "disabled" or not self._set_plugin_status(name, digest, "pending"):
                    return False
                conn.execute(
                    "DELETE FROM kv WHERE key IN (?, ?)", (f"plugin-reviewed:{name}:{digest}", f"plugin-ended:{name}:{digest}"),
                )
                # A live check counts for the review it followed, so its result goes; its tries are the hash's and stay.
                conn.execute(
                    "UPDATE kv SET value = json_object('tries', COALESCE(json_extract(value, '$.tries'), 0)) "
                    "WHERE key = ? AND json_valid(value)",
                    (f"plugin-live:{name}:{digest}",),
                )
                return True

        return await self._run(reopen)

    async def restore_plugin(self, name: str, rejected: str, approved: str, manifest_json: str, test_run_json: str | None) -> bool:
        """Reject a pending update and put the approved version it replaced back, in one transaction: the row is that
        version's again, approved, with its manifest and test run. Only while the row is still that pending update of
        that approved hash; the caller writes the approved bytes back to plugins/<name>/ after this."""
        def restore() -> bool:
            with self._tx() as conn:
                changed = conn.execute(
                    "UPDATE plugins SET hash = ?, status = 'approved', manifest_json = ?, test_run_json = ?, updated_at = ? "
                    "WHERE name = ? AND hash = ? AND status = 'pending' AND approved_hash = ?",
                    (approved, manifest_json, test_run_json, _now(), name, rejected, approved),
                ).rowcount
                if changed != 1:
                    return False
                self._write_kv(conn, {f"plugin-ended:{name}:{rejected}": "rejected"})
                conn.execute(
                    "UPDATE proposals SET status = 'rejected', decided_at = ? WHERE kind = 'plugin' AND status = 'pending' "
                    "AND json_extract(body_json, '$.name') = ? AND json_extract(body_json, '$.hash') = ?",
                    (_now(), name, rejected),
                )
                return True

        return await self._run(restore)

    async def plugin_state_snapshot(self, name: str) -> dict[str, Any]:
        """Read a plugin's DB row, KV entries, and pending proposals for its deletion archive."""
        def snapshot() -> dict[str, Any]:
            plugin_row = self._conn.execute("SELECT * FROM plugins WHERE name = ?", (name,)).fetchone()
            where, params = _plugin_kv(name)
            kv_rows = [dict(r) for r in self._conn.execute(f"SELECT * FROM kv WHERE {where}", params)]
            proposals = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM proposals WHERE kind = 'plugin' AND status = 'pending' "
                    "AND json_extract(body_json, '$.name') = ?",
                    (name,),
                )
            ]
            storage = [  # the plugin's stored state goes with its row (ON DELETE CASCADE), so archive it too
                dict(r) for r in self._conn.execute("SELECT * FROM plugin_storage WHERE name = ?", (name,))
            ]
            chat_storage = [
                dict(r) for r in self._conn.execute("SELECT * FROM plugin_chat_storage WHERE name = ?", (name,))
            ]
            return {
                "plugin": dict(plugin_row) if plugin_row is not None else None,
                "kv": kv_rows,
                "storage": storage,
                "chat_storage": chat_storage,
                "pending_proposals": proposals,
            }

        return await self._run(snapshot)

    async def delete_plugin(
        self, name: str, expected_hash: str, event_text: str, event_at: str, *, allow_missing_row: bool = False,
    ) -> str:
        """Verify plugin hash and remove DB row, KV state, pending proposals, and record owner event in one tx."""
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM plugins WHERE name = ?", (name,)).fetchone()
                if row is None and not allow_missing_row:
                    return "not_found"
                if row is not None and not hash_matches(row["hash"], expected_hash):
                    return "stale"
                conn.execute("DELETE FROM plugins WHERE name = ?", (name,))
                self._stop_plugin_shares(conn, name)
                where, params = _plugin_kv(name)
                conn.execute(f"DELETE FROM kv WHERE {where}", params)
                conn.execute(
                    "UPDATE proposals SET status = 'rejected', decided_at = ? WHERE kind = 'plugin' "
                    "AND status = 'pending' AND json_extract(body_json, '$.name') = ?",
                    (event_at, name),
                )
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)
