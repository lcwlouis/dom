"""Owner scheduled jobs. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable

from dom.review import Revision, check_proposal
from dom.store.store import bind_effect

if TYPE_CHECKING:
    from dom.store.messages import RecordHook


JOB_DRAFT_SCREEN_VERSION = 3
_HELD_NOTICE = "jobs:held-notice:"
_REWRITE = "jobs:rewrite:"
# A timed retry follows a known failure. Only an uncharged failure can start over.
_UNSAFE_REPLAY = (
    "work_started = 1 AND draft_json IS NULL AND (retry_at IS NULL OR cost_usd > 0)"
)
_PENDING_DELIVERY = (
    "state = 'deferred' AND retry_at IS NULL "
    "AND (recovered = 1 OR (draft_json IS NOT NULL AND job_revision IS NOT NULL))"
)
# The latest run on each job's schedule, previews left out. Highest id wins, not the newest slot or start time.
_LATEST_RUN_IDS = "SELECT MAX(id) FROM job_runs WHERE slot NOT LIKE 'preview:%' GROUP BY job_id"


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
        *, revision: Revision,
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
        guard: Callable[[sqlite3.Connection], bool] | None = None,
    ) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                row = conn.execute("SELECT status, public_id FROM jobs WHERE id = ? AND updated_at = ?", (job_id, expected)).fetchone()
                if row is None or (guard is not None and not guard(conn)):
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
                if changed:
                    bind_effect(conn, "jobs", job_id, {"public_id": row["public_id"], "status": status})
                if changed and event:
                    self._insert_owner_event(conn, event, at)
            if changed and event:
                self._append_owner_event_transcript(event, at)
            return changed

        return await self._run(update)

    async def delete_job(self, job_id: int, expected: str, *, event: str = "", event_at: str = "") -> bool:
        def delete() -> bool:
            from dom.turn_effects import job_run_outcome

            events = [event] if event else []
            with self._tx() as conn:
                job = conn.execute("SELECT title FROM jobs WHERE id = ? AND updated_at = ?", (job_id, expected)).fetchone()
                if job is None:
                    return False
                if conn.execute("SELECT 1 FROM job_runs WHERE job_id = ? AND state = 'delivering'", (job_id,)).fetchone() is not None:
                    raise RuntimeError("delivering")
                run_ids = [row[0] for row in conn.execute(
                    "SELECT id FROM job_runs WHERE job_id = ? AND slot NOT LIKE 'preview:%'", (job_id,),
                )]
                conn.executemany("DELETE FROM kv WHERE key = ?", [(_run_key(_REWRITE, run_id),) for run_id in run_ids])
                # Preview limits are independent of whether their source job still exists.
                conn.execute("UPDATE job_runs SET job_id = NULL WHERE job_id = ? AND slot LIKE 'preview:%'", (job_id,))
                if self.owner_id is not None:
                    for row in conn.execute(
                        "SELECT * FROM job_runs WHERE job_id = ? AND slot NOT LIKE 'preview:%' "
                        "AND (state = 'generating' OR (state = 'deferred' AND recovered = 1)) "
                        "AND (owner_id IS NULL OR owner_id = ?)",
                        (job_id, self.owner_id),
                    ):
                        run = dict(row)
                        outcome = job_run_outcome(run) if run["state"] == "generating" else None
                        detail = outcome.line if outcome and outcome.kind == "unclear" else "no result was sent"
                        title = run["job_title"] or job["title"]
                        events.append(f"Deleted job “{title}” had an unfinished run for {run['slot']}: {detail}.")
                conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                stamp = event_at or datetime.now(timezone.utc).isoformat()
                for text in events:
                    self._insert_owner_event(conn, text, stamp)
            for text in events:
                self._append_owner_event_transcript(text, stamp)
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

    async def latest_job_runs(self) -> dict[int, dict[str, Any]]:
        """The `slot` and `state` of each job's latest scheduled run, by internal job id. Previews never count, and a
        job with no scheduled run is absent."""
        return await self._run(lambda: {
            row["job_id"]: {"slot": row["slot"], "state": row["state"]}
            for row in self._conn.execute(f"SELECT job_id, slot, state FROM job_runs WHERE id IN ({_LATEST_RUN_IDS})")
        })

    async def job_run_summaries(self, today: str, *, limit: int = 20) -> dict[int, dict[str, Any]]:
        """What the jobs page shows of every job's history, read together, by internal job id: `recent` (the newest
        `limit` runs with previews, newest first: slot, state and cost only), `today` (the run of slot `today`) and
        `latest` (the latest scheduled run). The last two are found however many previews came after them."""
        def select() -> dict[int, dict[str, Any]]:
            found = {
                row[0]: {"recent": [], "today": None, "latest": None} for row in self._conn.execute("SELECT id FROM jobs")
            }
            # `+id` keeps each job's lookup on the (job_id, slot) index instead of walking every job's runs by id.
            for row in self._conn.execute(
                "SELECT r.job_id, r.slot, r.state, r.cost_usd FROM jobs j JOIN job_runs r ON r.id IN "
                "(SELECT id FROM job_runs WHERE job_id = j.id ORDER BY +id DESC LIMIT ?) ORDER BY r.id DESC", (limit,),
            ):
                found[row["job_id"]]["recent"].append(dict(row))
            # CROSS JOIN makes SQLite start from the jobs, so each is one index lookup, not a scan of every run.
            for row in self._conn.execute(
                "SELECT r.job_id, r.slot, r.state, r.retry_at FROM jobs j CROSS JOIN job_runs r "
                "WHERE r.job_id = j.id AND r.slot = ?", (today,),
            ):
                found[row["job_id"]]["today"] = dict(row)
            for row in self._conn.execute(
                "SELECT id, job_id, slot, state, detail, output, turn_id, cost_usd, started_at, finished_at, retry_at "
                f"FROM job_runs WHERE id IN ({_LATEST_RUN_IDS})",
            ):
                found[row["job_id"]]["latest"] = dict(row)
            return found

        return await self._run(select)

    async def job_card_bodies(self) -> dict[int, str]:
        """The stored card body (JSON text) each job was approved from, by internal job id. A job with no card is absent."""
        return await self._run(lambda: {
            row["id"]: row["body_json"] for row in self._conn.execute(
                "SELECT j.id, p.body_json FROM jobs j JOIN proposals p ON p.id = j.proposal_id",
            )
        })

    async def job_run(self, job_id: int, slot: str) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM job_runs WHERE job_id = ? AND slot = ?", (job_id, slot)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def claim_job_run(
        self, job: dict, slot: str, at: str, *, due: datetime | None = None, owner: int | None = None,
    ) -> dict[str, Any] | None:
        """Claim a fresh slot or take a ready deferred claim. The claim counter fences old workers."""
        def claim() -> dict[str, Any] | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM jobs WHERE id = ? AND updated_at = ? AND status = 'active'",
                    (job["id"], job["updated_at"]),
                ).fetchone() is None:
                    return None
                row = conn.execute(
                    "INSERT INTO job_runs (job_id, slot, state, attempts, claim_seq, started_at, "
                    "job_revision, job_title, owner_id, due_at) "
                    "VALUES (?, ?, 'generating', 1, 1, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(job_id, slot) DO UPDATE SET state = 'generating', attempts = attempts + 1, "
                    "claim_seq = claim_seq + 1, retry_at = NULL, "
                    "work_started = CASE WHEN retry_at IS NULL THEN work_started ELSE 0 END, "
                    "job_revision = excluded.job_revision, job_title = excluded.job_title, "
                    "owner_id = excluded.owner_id, due_at = COALESCE(due_at, excluded.due_at), "
                    "started_at = CASE WHEN attempts = 0 AND recovered = 0 THEN excluded.started_at ELSE started_at END "
                    "WHERE state = 'deferred' AND (retry_at IS NULL OR retry_at <= ?) "
                    f"AND NOT ({_UNSAFE_REPLAY}) "
                    "AND (job_revision IS NULL OR job_revision = excluded.job_revision) "
                    "AND (owner_id IS NULL OR owner_id = excluded.owner_id) RETURNING *",
                    (job["id"], slot, at, job["updated_at"], job["title"], owner if owner is not None else self.owner_id,
                     due.isoformat() if due is not None else None, at),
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

    async def start_job_work(self, run: dict) -> bool:
        """Fence the first paid or external call of this attempt, including re-screening an old draft."""
        cursor = await self._run(
            self._conn.execute,
            "UPDATE job_runs SET work_started = 1, draft_json = NULL "
            "WHERE id = ? AND claim_seq = ? AND state = 'generating' "
            "AND EXISTS (SELECT 1 FROM jobs WHERE id = job_runs.job_id AND updated_at = job_runs.job_revision "
            "AND status = 'active')",
            (run["id"], run["claim_seq"]),
        )
        return cursor.rowcount == 1

    async def save_job_draft(self, run: dict, bubbles: list[str]) -> bool:
        """Persist vetted output before it can be sent, or before any later interruption can lose it."""
        cursor = await self._run(
            self._conn.execute,
            "UPDATE job_runs SET draft_json = ? WHERE id = ? AND claim_seq = ? AND state = 'generating' "
            "AND EXISTS (SELECT 1 FROM jobs WHERE id = job_runs.job_id AND updated_at = job_runs.job_revision "
            "AND status = 'active')",
            (json.dumps({"stamp": run["job_revision"], "screen_version": JOB_DRAFT_SCREEN_VERSION, "bubbles": bubbles}),
             run["id"], run["claim_seq"]),
        )
        return cursor.rowcount == 1

    async def begin_job_delivery(self, run: dict, job: dict, text: str, *, expected: int = 1) -> bool:
        """Cross the irreversible send boundary only for the same claim and unchanged active job."""
        cursor = await self._run(
            self._conn.execute,
            "UPDATE job_runs SET state = 'delivering', output = ?, draft_json = NULL, delivery_expected = ? "
            "WHERE id = ? AND claim_seq = ? AND state = 'generating' "
            "AND job_revision = ? "
            "AND EXISTS (SELECT 1 FROM jobs WHERE id = job_runs.job_id AND updated_at = ? AND status = 'active')",
            (text, expected, run["id"], run["claim_seq"], job["updated_at"], job["updated_at"]),
        )
        return cursor.rowcount == 1

    def job_send_progress(self, run: dict, owner: int) -> RecordHook:
        """Bind each Telegram receipt in the transaction that records its assistant message."""
        def advance(conn, message):
            conn.execute(
                "UPDATE job_runs SET delivery_ids = json_insert(delivery_ids, '$[#]', ?) "
                "WHERE id = ? AND claim_seq = ? AND state = 'delivering' AND owner_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM json_each(delivery_ids) WHERE value = ?)",
                (message.msg_id, run["id"], run["claim_seq"], owner, message.msg_id),
            )
        return advance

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
        held_notice: tuple[int, str, str] | None = None, event_owner: int | None = None,
    ) -> tuple[dict[str, Any] | None, bool, bool]:
        """Settle only the claimed attempt. Return the saved run and whether to notify or announce an auto-pause."""
        def finish() -> tuple[dict[str, Any] | None, bool, bool]:
            notify = paused = False
            settled_state, settled_detail = state, detail
            draft_json = (
                json.dumps({"stamp": job_stamp, "screen_version": JOB_DRAFT_SCREEN_VERSION, "bubbles": draft})
                if state == "deferred" and draft is not None and job_stamp is not None
                else None
            )
            with self._tx() as conn:
                if state == "deferred" and conn.execute(
                    "SELECT 1 FROM jobs WHERE id = ? AND updated_at = ? AND status = 'active'",
                    (run["job_id"], job_stamp),
                ).fetchone() is None:
                    settled_state, settled_detail = "off", "job changed or turned off"
                if waiting and settled_state == "deferred":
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
                        # A legacy run can outlive its usage records. Preserve its recorded spend in that case.
                        "cost_usd = COALESCE((SELECT SUM(cost_usd) FROM usage WHERE job_run_id = job_runs.id), cost_usd), "
                        "finished_at = ? WHERE id = ? AND claim_seq = ? "
                        "AND (state IN ('generating', 'delivering') OR (state = 'deferred' AND ? = 'deferred')) RETURNING *",
                        (settled_state, settled_detail, output, settled_state, draft_json, turn_id,
                         retry_at if settled_state == "deferred" else None,
                         None if settled_state == "deferred" else at, run["id"], run["claim_seq"], run["state"]),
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
                        "delivered": False, "in_flight": False, "created_at": at,
                    }
                    conn.execute(
                        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
                        (_run_key(_HELD_NOTICE, run["id"]), json.dumps(notice), at),
                    )
                events = [event] if event and (event_owner is None or self.owner_id == event_owner) else []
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
                    if notice["owner_id"] == str(owner) and not (notice["delivered"] or notice.get("settled"))]
        return await self._run(pending)

    async def job_held_notice(self, run_id: int, owner: int) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (_run_key(_HELD_NOTICE, run_id),)).fetchone()
            if row is None:
                return None
            notice = json.loads(row[0])
            if notice["owner_id"] != str(owner) or notice["delivered"] or notice.get("settled"):
                return None
            # Older outbox entries cannot distinguish interrupted sends from returned errors.
            notice.setdefault("in_flight", notice["attempts"] > 0)
            return notice
        return await self._run(read)

    async def begin_job_held_notice(self, run_id: int, owner: int) -> bool:
        def begin() -> bool:
            key = _run_key(_HELD_NOTICE, run_id)
            with self._tx() as conn:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                if row is None:
                    return False
                notice = json.loads(row[0])
                if (notice["owner_id"] != str(owner) or notice["delivered"] or notice.get("settled")
                        or notice.get("in_flight", notice["attempts"] > 0) or notice["attempts"] >= 2):
                    return False
                notice["attempts"] += 1
                notice["in_flight"] = True
                self._write_kv(conn, {key: json.dumps(notice)})
                return True
        return await self._run(begin)

    async def settle_job_held_notice(
        self, run_id: int, owner: int, at: str, *, delivery: str, event: Callable[[str], str],
    ) -> None:
        """Persist a receipt, an explicit refusal, or an ambiguous notice send. Only refusals can be retried."""
        def settle() -> str | None:
            key = _run_key(_HELD_NOTICE, run_id)
            with self._tx() as conn:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                if row is None:
                    return None
                notice = json.loads(row[0])
                if notice["owner_id"] != str(owner) or notice.get("settled"):
                    return None
                notice["in_flight"] = False
                notice["delivered"] = delivery == "sent"
                notice["settled"] = delivery != "refused" or notice["attempts"] >= 2
                self._write_kv(conn, {key: json.dumps(notice)})
                text = event(delivery) if notice["settled"] else ""
                if text and self.owner_id == owner:
                    self._insert_owner_event(conn, text, at)
                    return text
                return None
        if text := await self._run(settle):
            self._append_owner_event_transcript(text, at)

    async def interrupted_job_runs(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM job_runs WHERE state IN ('generating', 'delivering') "
            f"OR (state = 'deferred' AND {_UNSAFE_REPLAY}) ORDER BY id",
        )])

    async def requeue_interrupted_job(self, run: dict) -> bool:
        """Release a safe interrupted claim without using another attempt or losing its vetted draft."""
        cursor = await self._run(
            self._conn.execute,
            "UPDATE job_runs SET state = 'deferred', recovered = 1, claim_seq = claim_seq + 1, "
            "detail = 'waiting to continue after restart', retry_at = NULL, attempts = MAX(0, attempts - 1) "
            "WHERE id = ? AND claim_seq = ? AND state = 'generating' AND (work_started = 0 OR draft_json IS NOT NULL) "
            "AND EXISTS (SELECT 1 FROM jobs WHERE id = job_runs.job_id AND updated_at = job_runs.job_revision "
            "AND status = 'active')",
            (run["id"], run["claim_seq"]),
        )
        return cursor.rowcount == 1

    async def pending_job_deliveries(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            f"SELECT * FROM job_runs WHERE {_PENDING_DELIVERY} ORDER BY id",
        )])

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
                # Recovery settles unfinished results even when the outage outlasted history retention.
                expired = f"started_at < ? AND state NOT IN ('generating', 'delivering') AND NOT ({_PENDING_DELIVERY})"
                ids = [row[0] for row in conn.execute(f"SELECT id FROM job_runs WHERE {expired}", (cutoff,))]
                conn.executemany("DELETE FROM kv WHERE key = ?", [(_run_key(_REWRITE, run_id),) for run_id in ids])
                conn.execute(f"DELETE FROM job_runs WHERE {expired}", (cutoff,))
                # Keep unsettled notices for recovery; settled snapshots follow job-run retention.
                rows = conn.execute(
                    "SELECT key, value FROM kv WHERE key >= ? AND key < ?", (_HELD_NOTICE, _HELD_NOTICE + "\uffff"),
                ).fetchall()
                keys = [(row[0],) for row in rows if ((notice := json.loads(row[1]))["delivered"] or notice.get("settled")) and notice["created_at"] < cutoff]
                conn.executemany("DELETE FROM kv WHERE key = ?", keys)
        await self._run(prune)
