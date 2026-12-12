"""Owner scheduled jobs. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from dom.review import SERVER, Revision, check_proposal

JOB_DRAFT_SCREEN_VERSION = 3
_HELD_NOTICE = "jobs:held-notice:"
_REWRITE = "jobs:rewrite:"


def _run_key(prefix: str, run_id: int) -> str:
    return f"{prefix}{run_id:020d}"


class JobsMixin:
    # ---- owner scheduled jobs ------------------------------------------------

    @staticmethod
    def _job_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        job = dict(row)
        job["queries"] = json.loads(job.pop("queries_json"))
        return job

    @staticmethod
    def _job_stamp(at: str, previous: str) -> str:
        # A rapid pause/resume or edit must invalidate any in-flight snapshot even on the same clock tick.
        return max(datetime.fromisoformat(at), datetime.fromisoformat(previous) + timedelta(microseconds=1)).isoformat()

    @staticmethod
    def _check_job_count(conn: sqlite3.Connection, limit: int | str) -> None:
        if limit != "unlimited" and conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'active'").fetchone()[0] >= limit:
            raise ValueError("Active job limit reached.")

    @staticmethod
    def _insert_job(
        conn: sqlite3.Connection, fields: dict[str, Any], source: str, at: str, *,
        proposal_id: int | None = None, from_approval: bool = False,
    ) -> dict[str, Any]:
        # Imported text is outside content: a job made from it exists only when the owner approves its card,
        # and one card makes one job, so an old approved card cannot carry text the owner never saw.
        if source.startswith("import:") and not (
            from_approval and conn.execute(
                "SELECT 1 FROM proposals WHERE id = ? AND kind = 'job' AND status = 'approved' "
                "AND NOT EXISTS (SELECT 1 FROM jobs WHERE proposal_id = ?)", (proposal_id, proposal_id),
            ).fetchone() is not None
        ):
            raise ValueError("An imported job needs the owner's approval on its card first.")
        row_id = conn.execute(
            "INSERT INTO jobs (title, instruction, queries_json, days, at, source, proposal_id, "
            "active_since, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (fields["title"], fields["instruction"], json.dumps(fields["queries"]), fields["days"], fields["at"],
             source, proposal_id, at, at, at),
        ).lastrowid
        return JobsMixin._job_row(conn.execute("SELECT * FROM jobs WHERE id = ?", (row_id,)).fetchone())

    async def create_job(
        self, fields: dict[str, Any], source: str, at: str, active_limit: int | str, *, proposal_id: int | None = None,
    ) -> dict[str, Any]:
        # Imported text is outside content: a job made from it is saved only by approving its card, never from here.
        if source.startswith("import:"):
            raise ValueError("An imported job is saved only by the owner approving its card.")

        def insert() -> dict[str, Any]:
            with self._tx() as conn:
                self._check_job_count(conn, active_limit)
                return self._insert_job(conn, fields, source, at, proposal_id=proposal_id)

        return await self._run(insert)

    async def approve_job_proposal(
        self,
        proposal_id: int,
        at: str,
        active_limit: int | str,
        prepare: Callable[[dict[str, Any]], tuple[dict[str, Any], str]],
        *, revision: Revision = SERVER,
    ) -> dict[str, Any] | None:
        """Atomically approve a pending job proposal from its committed body, create the job, and log the event. The
        body must still be the `revision` the owner reviewed (`ReviewChanged` otherwise, with nothing written)."""
        def approve() -> tuple[dict[str, Any] | None, str]:
            with self._tx() as conn:
                check_proposal(conn, proposal_id, revision)
                row = conn.execute(
                    "UPDATE proposals SET status = 'approved', decided_at = ? WHERE id = ? AND status = 'pending' "
                    "RETURNING kind, source, body_json",
                    (at, proposal_id),
                ).fetchone()
                if row is None:
                    return None, ""
                if row["kind"] != "job":
                    raise ValueError("This proposal is not a scheduled job.")
                fields, label = prepare(json.loads(row["body_json"]))
                self._check_job_count(conn, active_limit)
                job = self._insert_job(conn, fields, row["source"], at, proposal_id=proposal_id, from_approval=True)
                event = f"Approved job #{job['public_id']}: {fields['title']} ({label})"
                if self.owner_id is not None:
                    self._insert_owner_event(conn, event, at)
                return job, event

        job, event = await self._run(approve)
        if event and self.owner_id is not None:
            self._append_owner_event_transcript(event, at)
        return job

    async def create_job_proposal(
        self, title: str, fields: dict[str, Any], source: str, at: str,
    ) -> tuple[int, bool]:
        """File a pending job proposal, returning the existing id and False if one with the same fields is pending."""
        core = {k: fields.get(k) for k in ("title", "instruction", "queries", "days", "at")}

        def insert() -> tuple[int, bool]:
            with self._tx() as conn:
                for row in conn.execute("SELECT id, body_json FROM proposals WHERE kind = 'job' AND status = 'pending' ORDER BY id"):
                    existing = json.loads(row["body_json"])
                    if {k: existing.get(k) for k in core} == core:
                        return row["id"], False
                row_id = conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('job', ?, ?, ?, ?)",
                    (title, json.dumps(fields), source, at),
                ).lastrowid
                assert row_id is not None
                return row_id, True

        return await self._run(insert)

    @staticmethod
    def _import_job_exists(conn: sqlite3.Connection, keys: Iterable[str]) -> bool:
        key_list = [key for key in dict.fromkeys(keys) if key]
        if not key_list:
            return False
        placeholders = ",".join("?" for _ in key_list)
        return conn.execute(
            f"SELECT 1 FROM proposals WHERE kind = 'job' AND status = 'pending' AND json_extract(body_json, '$.key') IN ({placeholders}) "
            "UNION ALL "
            f"SELECT 1 FROM jobs j JOIN proposals p ON p.id = j.proposal_id WHERE j.status = 'active' AND p.kind = 'job' AND json_extract(p.body_json, '$.key') IN ({placeholders}) "
            "LIMIT 1",
            (*key_list, *key_list),
        ).fetchone() is not None

    async def has_pending_import_job(self, import_key: str | Iterable[str]) -> bool:
        keys = [import_key] if isinstance(import_key, str) else list(import_key)
        return await self._run(lambda: self._import_job_exists(self._conn, keys))

    async def propose_import_job(
        self, title: str, body: dict[str, Any], source: str, at: str, *, keys: Iterable[str] | None = None,
    ) -> str:
        check_keys = list(keys) if keys is not None else [body["key"]]

        def insert() -> str:
            with self._tx() as conn:
                if self._import_job_exists(conn, check_keys):
                    return "existing"
                conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('job', ?, ?, ?, ?)",
                    (title, json.dumps(body), source, at),
                )
                return "proposed"

        return await self._run(insert)

    async def update_job_proposal(self, proposal_id: int, title: str, body: dict[str, Any]) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT body_json FROM proposals WHERE id = ? AND kind = 'job' AND status = 'pending'",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    return False
                existing = json.loads(row["body_json"])
                merged = {k: existing[k] for k in ("source", "key", "outside_content") if k in existing}
                merged.update(body)
                merged.pop("preview", None)
                cursor = conn.execute(
                    "UPDATE proposals SET title = ?, body_json = ? WHERE id = ? AND kind = 'job' AND status = 'pending'",
                    (title, json.dumps(merged), proposal_id),
                )
                return cursor.rowcount == 1

        return await self._run(update)

    async def save_job_proposal_preview(
        self, proposal_id: int, preview: dict[str, Any], expected_fields: dict[str, Any],
    ) -> bool:
        def save() -> bool:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT body_json FROM proposals WHERE id = ? AND kind = 'job' AND status = 'pending'",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    return False
                body = json.loads(row["body_json"])
                if any(body.get(k) != expected_fields.get(k) for k in ("title", "instruction", "queries", "days", "at")):
                    return False
                body["preview"] = preview
                cursor = conn.execute(
                    "UPDATE proposals SET body_json = ? WHERE id = ? AND kind = 'job' AND status = 'pending'",
                    (json.dumps(body), proposal_id),
                )
                return cursor.rowcount == 1

        return await self._run(save)

    async def convert_reminder_to_job(
        self, proposal_id: int, job_title: str, job_body: dict[str, Any], source: str, at: str,
    ) -> str | None:
        """Atomically reject a pending reminder proposal as converted and open a pending job proposal."""
        def convert() -> tuple[str | None, str]:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT public_id, body_json FROM proposals WHERE id = ? AND kind = 'reminder' AND status = 'pending'",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    return None, ""
                new_id = conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('job', ?, ?, ?, ?)",
                    (job_title, json.dumps(job_body), source, at),
                ).lastrowid
                job_ref = self._public_id_in(conn, "p", new_id)
                rem_body = json.loads(row["body_json"])
                rem_body["became_job"] = job_ref
                conn.execute(
                    "UPDATE proposals SET status = 'rejected', decided_at = ?, body_json = ? "
                    "WHERE id = ? AND kind = 'reminder' AND status = 'pending'",
                    (at, json.dumps(rem_body), proposal_id),
                )
                # No title: it is drafted from imported text the owner hasn't approved, and history is read by Dom.
                event = f"Converted reminder #{row['public_id']} to job proposal #{job_ref}"
                if self.owner_id is not None:
                    self._insert_owner_event(conn, event, at)
                return job_ref, event

        job_ref, event = await self._run(convert)
        if event and self.owner_id is not None:
            self._append_owner_event_transcript(event, at)
        return job_ref

    async def get_job(self, key: int | str) -> dict[str, Any] | None:
        column = "id" if isinstance(key, int) else "public_id"
        return await self._run(lambda: self._job_row(
            self._conn.execute(f"SELECT * FROM jobs WHERE {column} = ?", (key,)).fetchone(),
        ))

    async def list_jobs(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        where = " WHERE status = 'active'" if active_only else ""
        return await self._run(lambda: [
            self._job_row(row) for row in self._conn.execute(f"SELECT * FROM jobs{where} ORDER BY id")
        ])

    async def update_job(self, job_id: int, expected: str, fields: dict[str, Any], at: str) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cursor = conn.execute(
                    "UPDATE jobs SET title = ?, instruction = ?, queries_json = ?, days = ?, at = ?, "
                    "active_since = ?, updated_at = ? WHERE id = ? AND updated_at = ?",
                    (fields["title"], fields["instruction"], json.dumps(fields["queries"]), fields["days"], fields["at"],
                     at, self._job_stamp(at, expected), job_id, expected),
                )
                if cursor.rowcount != 1:
                    return False
                conn.execute(
                    "UPDATE job_runs SET state = 'off', detail = 'job edited', draft_json = NULL, "
                    "retry_at = NULL, finished_at = ? WHERE job_id = ? AND state = 'deferred'",
                    (at, job_id),
                )
                return True

        return await self._run(update)

    async def set_job_status(
        self, job_id: int, expected: str, status: str, reason: str, at: str, *,
        active_limit: int | str = "unlimited", event: str = "",
    ) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                row = conn.execute("SELECT status FROM jobs WHERE id = ? AND updated_at = ?", (job_id, expected)).fetchone()
                if row is None:
                    return False
                if status == "active" and row["status"] != "active":
                    self._check_job_count(conn, active_limit)
                cursor = conn.execute(
                    "UPDATE jobs SET status = ?, paused_reason = ?, updated_at = ?, "
                    "active_since = CASE WHEN status = 'paused' AND ? = 'active' THEN ? ELSE active_since END, "
                    "failures = CASE WHEN status = 'paused' AND ? = 'active' THEN 0 ELSE failures END, "
                    "notified_at = CASE WHEN status = 'paused' AND ? = 'active' THEN NULL ELSE notified_at END "
                    "WHERE id = ? AND updated_at = ?",
                    (status, reason, self._job_stamp(at, expected), status, at, status, status, job_id, expected),
                )
                changed = cursor.rowcount == 1
                if changed and status == "paused":
                    conn.execute(
                        "UPDATE job_runs SET state = 'off', detail = ?, draft_json = NULL, retry_at = NULL, finished_at = ? "
                        "WHERE job_id = ? AND state = 'deferred'",
                        (f"paused ({reason})" if reason else "job paused", at, job_id),
                    )
                if changed and event:
                    self._insert_owner_event(conn, event, at)
            if changed and event:
                self._append_owner_event_transcript(event, at)
            return changed

        return await self._run(update)

    async def delete_job(self, job_id: int, expected: str, *, event: str = "", event_at: str = "") -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                if conn.execute("SELECT 1 FROM jobs WHERE id = ? AND updated_at = ?", (job_id, expected)).fetchone() is None:
                    return False
                if conn.execute("SELECT 1 FROM job_runs WHERE job_id = ? AND state = 'delivering'", (job_id,)).fetchone() is not None:
                    raise RuntimeError("delivering")
                run_ids = [row[0] for row in conn.execute(
                    "SELECT id FROM job_runs WHERE job_id = ? AND slot NOT LIKE 'preview:%'", (job_id,),
                )]
                conn.executemany("DELETE FROM kv WHERE key = ?", [(_run_key(_REWRITE, run_id),) for run_id in run_ids])
                # Preview limits are independent of whether their source job still exists.
                conn.execute("UPDATE job_runs SET job_id = NULL WHERE job_id = ? AND slot LIKE 'preview:%'", (job_id,))
                conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                if event:
                    self._insert_owner_event(conn, event, event_at)
            if event:
                self._append_owner_event_transcript(event, event_at)
            return True

        return await self._run(delete)

    async def get_job_run(self, run_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM job_runs WHERE id = ?", (run_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def job_runs(self, job_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM job_runs WHERE job_id = ? ORDER BY id DESC LIMIT ?", (job_id, limit),
        )])

    async def job_run(self, job_id: int, slot: str) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM job_runs WHERE job_id = ? AND slot = ?", (job_id, slot)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def claim_job_run(self, job: dict, slot: str, at: str) -> dict[str, Any] | None:
        """Claim a fresh slot or take a ready deferred claim. The claim counter fences old workers."""
        def claim() -> dict[str, Any] | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM jobs WHERE id = ? AND updated_at = ? AND status = 'active'",
                    (job["id"], job["updated_at"]),
                ).fetchone() is None:
                    return None
                row = conn.execute(
                    "INSERT INTO job_runs (job_id, slot, state, attempts, claim_seq, started_at) "
                    "VALUES (?, ?, 'generating', 1, 1, ?) "
                    "ON CONFLICT(job_id, slot) DO UPDATE SET state = 'generating', attempts = attempts + 1, "
                    "claim_seq = claim_seq + 1, retry_at = NULL, "
                    "started_at = CASE WHEN attempts = 0 THEN excluded.started_at ELSE started_at END "
                    "WHERE state = 'deferred' AND (retry_at IS NULL OR retry_at <= ?) RETURNING *",
                    (job["id"], slot, at, at),
                ).fetchone()
                if row is None:
                    return None
                claimed = dict(row)
                if claimed.get("draft_json"):
                    try:
                        payload = json.loads(claimed["draft_json"])
                        # A draft an older screen passed is kept: the run screens it again before it can go.
                        valid = isinstance(payload, dict) and payload.get("stamp") == job["updated_at"]
                    except ValueError:
                        valid = False
                    if not valid:
                        conn.execute("UPDATE job_runs SET draft_json = NULL WHERE id = ?", (claimed["id"],))
                        claimed["draft_json"] = None
                return claimed

        return await self._run(claim)

    async def defer_job_slot(self, job: dict, slot: str, at: str, reason: str) -> None:
        await self._run(
            self._conn.execute,
            "INSERT INTO job_runs (job_id, slot, state, deferrals, started_at, detail) "
            "SELECT id, ?, 'deferred', 1, ?, ? FROM jobs WHERE id = ? AND updated_at = ? AND status = 'active' "
            "ON CONFLICT(job_id, slot) DO UPDATE SET detail = excluded.detail, deferrals = deferrals + 1 "
            "WHERE job_runs.state = 'deferred' AND job_runs.retry_at IS NULL",
            (slot, at, reason, job["id"], job["updated_at"]),
        )

    async def claim_job_preview(
        self, job_id: int | None, now: datetime, day_start: str, day_end: str, limit: int,
    ) -> dict[str, Any] | None:
        def claim() -> dict[str, Any] | None:
            with self._tx() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) FROM job_runs WHERE started_at >= ? AND started_at < ? AND slot LIKE 'preview:%'",
                    (day_start, day_end),
                ).fetchone()[0]
                if count >= limit:
                    return None
                stamp = now.isoformat()
                slot = f"preview:{stamp}"
                while conn.execute(
                    "SELECT 1 FROM job_runs WHERE job_id IS ? AND slot = ?", (job_id, slot),
                ).fetchone():
                    stamp = (datetime.fromisoformat(stamp) + timedelta(microseconds=1)).isoformat()
                    slot = f"preview:{stamp}"
                row = conn.execute(
                    "INSERT INTO job_runs (job_id, slot, state, attempts, claim_seq, started_at) "
                    "VALUES (?, ?, 'generating', 1, 1, ?) RETURNING *", (job_id, slot, now.isoformat()),
                ).fetchone()
                return dict(row)

        return await self._run(claim)

    async def begin_job_delivery(self, run: dict, job: dict, text: str) -> bool:
        """Cross the irreversible send boundary only for the same claim and unchanged active job."""
        cursor = await self._run(
            self._conn.execute,
            "UPDATE job_runs SET state = 'delivering', output = ?, draft_json = NULL "
            "WHERE id = ? AND claim_seq = ? AND state = 'generating' "
            "AND EXISTS (SELECT 1 FROM jobs WHERE id = job_runs.job_id AND updated_at = ? AND status = 'active')",
            (text, run["id"], run["claim_seq"], job["updated_at"]),
        )
        return cursor.rowcount == 1

    async def reserve_job_rewrite(self, run: dict) -> bool:
        """Spend the slot's one rewrite before asking the model, fenced against stale claims."""
        def reserve() -> bool:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM job_runs WHERE id = ? AND claim_seq = ? AND state = 'generating'",
                    (run["id"], run["claim_seq"]),
                ).fetchone() is None:
                    return False
                return conn.execute(
                    "INSERT OR IGNORE INTO kv (key, value, updated_at) VALUES (?, '1', ?)",
                    (_run_key(_REWRITE, run["id"]), datetime.now(timezone.utc).isoformat()),
                ).rowcount == 1
        return await self._run(reserve)

    async def finish_job_run(
        self, run: dict, state: str, at: str, *, detail: str = "", output: str | None = None,
        turn_id: int | None = None, retry_at: str | None = None, job_stamp: str | None = None, event: str = "",
        waiting: bool = False, draft: list[str] | None = None,
        held_notice: tuple[int, str, str] | None = None,
    ) -> tuple[dict[str, Any] | None, bool, bool]:
        """Settle only the claimed attempt. Return the saved run and whether to notify or announce an auto-pause."""
        def finish() -> tuple[dict[str, Any] | None, bool, bool]:
            notify = paused = False
            draft_json = (
                json.dumps({"stamp": job_stamp, "screen_version": JOB_DRAFT_SCREEN_VERSION, "bubbles": draft})
                if state == "deferred" and draft is not None and job_stamp is not None
                else None
            )
            with self._tx() as conn:
                if waiting and state == "deferred":
                    row = conn.execute(
                        "UPDATE job_runs SET state = 'deferred', detail = ?, output = NULL, "
                        "draft_json = COALESCE(?, draft_json), attempts = MAX(0, attempts - 1), "
                        "deferrals = deferrals + 1, turn_id = COALESCE(?, turn_id), retry_at = NULL, "
                        "cost_usd = (SELECT COALESCE(SUM(cost_usd), 0) FROM usage WHERE job_run_id = job_runs.id), "
                        "finished_at = NULL WHERE id = ? AND claim_seq = ? AND state = 'generating' RETURNING *",
                        (detail, draft_json, turn_id, run["id"], run["claim_seq"]),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "UPDATE job_runs SET state = ?, detail = ?, output = ?, "
                        "draft_json = CASE WHEN ? = 'deferred' THEN COALESCE(?, draft_json) ELSE NULL END, "
                        "turn_id = COALESCE(?, turn_id), retry_at = ?, "
                        "cost_usd = (SELECT COALESCE(SUM(cost_usd), 0) FROM usage WHERE job_run_id = job_runs.id), "
                        "finished_at = ? WHERE id = ? AND claim_seq = ? AND state IN ('generating', 'delivering') RETURNING *",
                        (state, detail, output, state, draft_json, turn_id, retry_at,
                         None if state == "deferred" else at, run["id"], run["claim_seq"]),
                    ).fetchone()
                if row is None:
                    return None, False, False
                job = conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND updated_at = ? AND status = 'active'",
                    (row["job_id"], job_stamp),
                ).fetchone()
                if job is not None and state in ("sent", "nothing"):
                    conn.execute("UPDATE jobs SET failures = 0, notified_at = NULL WHERE id = ?", (job["id"],))
                counts_as_failure = state in ("failed", "held") or (
                    state == "blocked" and detail.startswith("job run budget reached")
                )
                if job is not None and counts_as_failure:
                    failures = job["failures"] + 1
                    notify, paused = job["notified_at"] is None, failures >= 3
                    conn.execute(
                        "UPDATE jobs SET failures = ?, notified_at = COALESCE(notified_at, ?), "
                        "status = ?, paused_reason = ?, updated_at = ? WHERE id = ?",
                        (failures, at, "paused" if paused else "active", "failures" if paused else "",
                         self._job_stamp(at, job_stamp) if paused else job_stamp, job["id"]),
                    )
                if state == "held" and held_notice is not None:
                    owner, public_id, title = held_notice
                    notice = {
                        "run_id": run["id"], "owner_id": str(owner), "job_public_id": public_id,
                        "title": title, "detail": detail, "paused": paused, "attempts": 0,
                        "delivered": False, "created_at": at,
                    }
                    conn.execute(
                        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
                        (_run_key(_HELD_NOTICE, run["id"]), json.dumps(notice), at),
                    )
                events = [event] if event else []
                if paused:
                    events.append(f"Paused job #{job['public_id']} after 3 failed runs.")
                for text in events:
                    self._insert_owner_event(conn, text, at)
            for text in events:
                self._append_owner_event_transcript(text, at)
            return dict(row), notify, paused

        return await self._run(finish)

    async def pending_job_held_notices(self, owner: int) -> list[int]:
        def pending() -> list[int]:
            rows = self._conn.execute(
                "SELECT value FROM kv WHERE key >= ? AND key < ? ORDER BY key", (_HELD_NOTICE, _HELD_NOTICE + "\uffff"),
            )
            notices = (json.loads(row[0]) for row in rows)
            return [notice["run_id"] for notice in notices
                    if notice["owner_id"] == str(owner) and not notice["delivered"] and notice["attempts"] < 2]
        return await self._run(pending)

    async def claim_job_held_notice(self, run_id: int, owner: int) -> dict[str, Any] | None:
        def claim() -> dict[str, Any] | None:
            key = _run_key(_HELD_NOTICE, run_id)
            with self._tx() as conn:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                if row is None:
                    return None
                notice = json.loads(row[0])
                if notice["owner_id"] != str(owner) or notice["delivered"] or notice["attempts"] >= 2:
                    return None
                notice["attempts"] += 1
                self._write_kv(conn, {key: json.dumps(notice)})
                return notice
        return await self._run(claim)

    async def settle_job_held_notice(
        self, run_id: int, owner: int, at: str, *, delivered: bool, event: Callable[[bool], str] | None = None,
    ) -> None:
        """Settle a held notice's outbox once it reaches an end: `delivered`, or out of attempts. Not delivered with an
        attempt left changes nothing. `event(delivered)` is the owner's history line for the run, written once, in
        the same transaction as that end, so a failed first send and a delivered second never both reach it."""
        def settle() -> str | None:
            key = _run_key(_HELD_NOTICE, run_id)
            with self._tx() as conn:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                if row is None:
                    return None
                notice = json.loads(row[0])
                if notice["owner_id"] != str(owner) or notice.get("settled") or not (delivered or notice["attempts"] >= 2):
                    return None
                notice["delivered"], notice["settled"] = delivered, True
                self._write_kv(conn, {key: json.dumps(notice)})
                text = event(delivered) if event is not None else ""
                if text:
                    self._insert_owner_event(conn, text, at)
                return text
        if text := await self._run(settle):
            self._append_owner_event_transcript(text, at)

    async def recover_job_runs(self, at: str) -> list[dict[str, Any]]:
        """Recover interrupted generation and return ambiguous deliveries for permanent failure settlement."""
        def recover() -> list[dict[str, Any]]:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE job_runs SET state = 'deferred', detail = 'interrupted before delivery', retry_at = NULL "
                    "WHERE state = 'generating' AND slot NOT LIKE 'preview:%'",
                )
                conn.execute(
                    "UPDATE job_runs SET state = 'failed', detail = 'preview interrupted', finished_at = ?, "
                    "cost_usd = (SELECT COALESCE(SUM(cost_usd), 0) FROM usage WHERE job_run_id = job_runs.id) "
                    "WHERE state = 'generating' AND slot LIKE 'preview:%'", (at,),
                )
                return [dict(row) for row in conn.execute("SELECT * FROM job_runs WHERE state = 'delivering' ORDER BY id")]

        return await self._run(recover)

    async def job_spend(self, start: str, end: str, *, run_id: int | None = None) -> tuple[float, float]:
        """Job spend today and the whole slot's spend. The daily total already includes this slot's calls today,
        and the calls that draft a job card (a job call with no run), which count against the same daily cap."""
        def select() -> tuple[float, float]:
            daily = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM usage WHERE (job_run_id IS NOT NULL OR kind = 'job') AND at >= ? AND at < ?",
                (start, end),
            ).fetchone()[0]
            run = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM usage WHERE job_run_id = ?", (run_id,),
            ).fetchone()[0] if run_id is not None else 0.0
            return daily, run

        return await self._run(select)

    async def prune_job_runs(self, before: datetime) -> None:
        cutoff = before.astimezone(timezone.utc).isoformat()
        def prune() -> None:
            with self._tx() as conn:
                ids = [row[0] for row in conn.execute(
                    "SELECT id FROM job_runs WHERE started_at < ? AND state NOT IN ('generating', 'delivering')", (cutoff,),
                )]
                conn.executemany("DELETE FROM kv WHERE key = ?", [(_run_key(_REWRITE, run_id),) for run_id in ids])
                conn.execute("DELETE FROM job_runs WHERE started_at < ? AND state NOT IN ('generating', 'delivering')", (cutoff,))
                # Keep unsent notices for recovery; delivered notice snapshots follow job-run retention.
                rows = conn.execute(
                    "SELECT key, value FROM kv WHERE key >= ? AND key < ?", (_HELD_NOTICE, _HELD_NOTICE + "\uffff"),
                ).fetchall()
                keys = [(row[0],) for row in rows if (notice := json.loads(row[1]))["delivered"] and notice["created_at"] < cutoff]
                conn.executemany("DELETE FROM kv WHERE key = ?", keys)
        await self._run(prune)
