"""Turn log, public ids, usage, linked videos, menu cards and identity. Part of `Store` (dom/store/store.py)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from dom import public_id as opaque
from dom.models import PersonIdentity, Scope
from dom.store.store import (
    _normalize_handle,
)
from dom.store.store import (
    _now_here as _now,
)


class ActivityMixin:
    # ---- turn log ---------------------------------------------------------

    async def record_turn(
        self, at: datetime, chat_id: int, scope: Scope, calls: int, trace: list[str], model: str, fallback: bool,
        duration_ms: int, outcome: str, *, model_calls: list[dict] | None = None,
        first_bubble_ms: int | None = None, last_bubble_ms: int | None = None,
        phase_timings: dict | None = None,
    ) -> int | None:
        """Save a turn and classify build activity at its start from the task timestamps."""
        stamp = at.astimezone(timezone.utc).isoformat()
        cursor = await self._run(
            self._conn.execute,
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, "
            "model_calls, first_bubble_ms, last_bubble_ms, phase_timings, build_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? THEN EXISTS ("
            "SELECT 1 FROM desktop_tasks WHERE project IS NOT NULL AND started_at <= ? "
            "AND (finished_at IS NULL OR finished_at > ?)) END)",
            (stamp, str(chat_id), scope, calls, json.dumps(trace), model,
             int(fallback), duration_ms, outcome, json.dumps(model_calls or []), first_bubble_ms, last_bubble_ms,
             json.dumps(phase_timings) if phase_timings is not None else None, phase_timings is not None, stamp, stamp),
        )
        return cursor.lastrowid

    async def extend_turn(self, turn_id: int, trace: list[str], model_calls: list[dict]) -> None:
        """Add work done after the turn was saved (a Jev call once the bubbles were out) to its row. Its calls are
        marked `after`, so what the reply itself took (the dashboard's tokens for a message) leaves them out."""
        model_calls = [{**call, "after": True} for call in model_calls]

        def extend() -> None:
            with self._tx() as conn:
                row = conn.execute("SELECT trace, model_calls FROM turns WHERE id = ?", (turn_id,)).fetchone()
                if row is None:
                    return
                steps, calls = json.loads(row["trace"]), json.loads(row["model_calls"])
                conn.execute(
                    "UPDATE turns SET calls = calls + ?, trace = ?, model_calls = ? WHERE id = ?",
                    (len(model_calls), json.dumps([*steps, *trace]), json.dumps([*calls, *model_calls]), turn_id),
                )

        await self._run(extend)

    async def turn_counts(self, start: datetime, end: datetime) -> tuple[int, int]:
        """Count turns and replies in the half-open interval [start, end)."""
        bounds = (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())

        def count() -> tuple[int, int]:
            row = self._conn.execute(
                "SELECT COUNT(*), COUNT(CASE WHEN outcome GLOB 'Replied*' THEN 1 END) "
                "FROM turns WHERE at >= ? AND at < ?",
                bounds,
            ).fetchone()
            return row[0], row[1]

        return await self._run(count)

    async def recent_turns(self, chat_id: str | None = None, *, limit: int = 200) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 200))
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM turns WHERE (? IS NULL OR chat_id = ?) ORDER BY at DESC, id DESC LIMIT ?",
                (chat_id, chat_id, capped),
            )
        ])

    async def chat_turns(self, chat_id: str, *, limit: int) -> list[dict[str, Any]]:
        """One chat's latest turns, newest first, straight from the (chat_id, at) index."""
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM turns WHERE chat_id = ? ORDER BY at DESC, id DESC LIMIT ?", (chat_id, max(1, min(limit, 200))),
            )
        ])

    async def chat_topics(self, chat_id: int | str) -> list[int]:
        """The forum topics a chat has messages in, in id order."""
        return await self._run(lambda: [
            row[0] for row in self._conn.execute(
                "SELECT DISTINCT thread_id FROM messages WHERE chat_id = ? AND thread_id IS NOT NULL ORDER BY thread_id",
                (str(chat_id),),
            )
        ])

    async def turns_with_step(self, prefix: str, since: datetime) -> list[dict[str, Any]]:
        """Turns since `since`, newest first, whose steps include one that starts with `prefix` (no SQL wildcards in it): just
        their time, chat and steps."""
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT at, chat_id, trace FROM turns WHERE at >= ? AND trace LIKE ? ORDER BY at DESC, id DESC",
                (since.astimezone(timezone.utc).isoformat(), f'%"{prefix}%'),
            )
        ])

    async def link_usage_to_turn(self, turn_id: int, usage_ids: list[int]) -> None:
        """Mark the usage rows a turn's own calls wrote as that turn's, once its row exists. A row already claimed keeps
        its turn."""
        ids = sorted({int(item) for item in usage_ids})

        def link() -> None:
            with self._tx() as conn:
                for at in range(0, len(ids), 500):
                    chunk = ids[at:at + 500]
                    conn.execute(
                        f"UPDATE usage SET turn_id = ? WHERE turn_id IS NULL AND id IN ({','.join('?' * len(chunk))})",
                        (turn_id, *chunk),
                    )

        if ids:
            await self._run(link)

    async def turns_for_messages(
        self, chat_id: int | str, stamps: list[str], *, lead_hours: float = 6, slack_ms: int = 2000,
    ) -> list[dict[str, Any] | None]:
        """For each UTC ISO stamp, the chat's latest turn that started at or before it, at most `lead_hours` earlier,
        and was still running then (its duration plus `slack_ms`), or None. One indexed lookup per stamp, so a busy
        stretch of turns can't push a message's turn out; and each turn's cost, from the usage rows linked to it."""

        def match() -> list[dict[str, Any] | None]:
            found: list[dict[str, Any] | None] = []
            for stamp in stamps:
                row = self._conn.execute(
                    "SELECT id, at, model, fallback, calls, duration_ms, first_bubble_ms, trace, model_calls FROM turns "
                    "WHERE chat_id = ? AND at <= ? AND at >= strftime('%Y-%m-%dT%H:%M:%f', julianday(?) - ? / 24.0) "
                    "AND julianday(at) + (duration_ms + ?) / 1000.0 / 86400 >= julianday(?) "
                    "ORDER BY at DESC, id DESC LIMIT 1",
                    (str(chat_id), stamp, stamp, lead_hours, slack_ms, stamp),
                ).fetchone()
                found.append(dict(row) if row is not None else None)
            ids = sorted({row["id"] for row in found if row is not None})
            costs: dict[int, tuple[float, int, float]] = {}
            for at in range(0, len(ids), 500):
                chunk = ids[at:at + 500]
                costs.update(
                    (turn, (total, count, estimated)) for turn, total, count, estimated in self._conn.execute(
                        f"SELECT turn_id, TOTAL(cost_usd), COUNT(*), TOTAL(cost_estimated) FROM usage WHERE turn_id IN ({','.join('?' * len(chunk))}) "
                        "GROUP BY turn_id", chunk,
                    )
                )
            for row in found:
                if row is not None:
                    total, count, estimated = costs.get(row["id"], (0.0, 0, 0))
                    row["cost_usd"] = total if count else None
                    row["cost_estimated"] = bool(estimated)
            return found

        return await self._run(match)

    async def recent_attention_turns(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                """SELECT trace, model_calls FROM turns WHERE trace LIKE '%"attention:%'
                   ORDER BY at DESC, id DESC LIMIT 200"""
            )
        ])

    async def recent_turn_errors(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT at, scope, model, outcome FROM turns WHERE outcome LIKE 'Turn failed%' OR outcome LIKE 'Error%' "
                "ORDER BY at DESC, id DESC LIMIT 20"
            )
        ])

    async def prune_turn_history(self, before: datetime) -> None:
        cutoff = before.astimezone(timezone.utc).isoformat()

        def prune() -> None:
            with self._tx() as conn:
                conn.execute("DELETE FROM turns WHERE at < ?", (cutoff,))
                conn.execute("DELETE FROM online_sessions WHERE ends_at < ?", (cutoff,))

        await self._run(prune)

    # ---- public ids (dom/public_id.py) --------------------------------------

    async def resolve(self, kind: str, raw: object) -> int | None:
        """The integer key a button, link, API body or model argument names, or None. `raw` is a public id of this
        kind, or a plain integer from before the update, honoured only up to the table's `id_cutover`."""
        parsed = opaque.parse(kind, raw)
        if parsed is None:
            return None
        table = opaque.KINDS[kind]

        def select() -> int | None:
            if isinstance(parsed, int):
                row = self._conn.execute("SELECT max_id FROM id_cutover WHERE tbl = ?", (table,)).fetchone()
                return parsed if row is not None and parsed <= row[0] else None
            row = self._conn.execute(f"SELECT id FROM {table} WHERE public_id = ?", (parsed,)).fetchone()
            return row[0] if row is not None else None

        return await self._run(select)

    async def public_ids(self, kind: str, ids: Iterable[int]) -> dict[int, str]:
        """The public id of each row key that exists."""
        keys = sorted(set(ids))
        table = opaque.KINDS[kind]

        def select() -> dict[int, str]:
            found: dict[int, str] = {}
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                marks = ", ".join("?" for _ in chunk)
                found |= {row[0]: row[1] for row in self._conn.execute(
                    f"SELECT id, public_id FROM {table} WHERE id IN ({marks})", chunk)}
            return found

        return await self._run(select) if keys else {}

    async def public_id(self, kind: str, row_id: int) -> str:
        """The public id of one row. A row that is gone reads "(gone)", never its key, so a caller naming it in a
        message or an event never fails over a row deleted a moment ago and never lets an integer out."""
        return (await self.public_ids(kind, [row_id])).get(row_id, opaque.GONE)

    def _public_id_in(self, conn: sqlite3.Connection, kind: str, row_id: int) -> str:
        """`public_id` for code already inside a transaction (an event or a history note written with the row)."""
        row = conn.execute(f"SELECT public_id FROM {opaque.KINDS[kind]} WHERE id = ?", (row_id,)).fetchone()
        return row[0] if row is not None else opaque.GONE

    # ---- usage ------------------------------------------------------------

    async def usage_by_day(self, bounds: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        values = ", ".join(["(?, ?, ?)"] * len(bounds))
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                f"WITH days(day, start_at, end_at) AS (VALUES {values}) "
                f"SELECT day, kind, model, COUNT(*) AS calls, TOTAL(cost_usd) AS cost, SUM(cost_estimated) AS estimated, SUM(fallback) AS fallbacks, "
                "SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens "
                "FROM days JOIN usage ON at >= start_at AND at < end_at GROUP BY day, kind, model "
                "ORDER BY day, kind, model",
                [value for day in bounds for value in day],
            )
        ]) if bounds else []

    async def record_usage(
        self, at: str, kind: str, model: str, host: str, chat_id: int | None,
        input_tokens: int, output_tokens: int, cost_usd: float, fallback: int, estimated: bool = False,
        *, job_run_id: int | None = None,
    ) -> int:
        """Store one call. `estimated` says `cost_usd` is a guess (a model with no price), not a price from the table or
        a cost the provider reported."""
        cursor = await self._run(
            self._conn.execute,
            "INSERT INTO usage (at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, "
            "cost_estimated, job_run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (at, kind, model, host, chat_id, input_tokens, output_tokens, cost_usd, fallback, int(estimated), job_run_id),
        )
        return cursor.lastrowid

    async def set_usage_cost(
        self, usage_id: int, cost_usd: float, *, input_tokens: int | None = None, output_tokens: int | None = None,
    ) -> None:
        """Set the reported cost and any token counts that arrived after the call."""
        await self._run(
            self._conn.execute,
            "UPDATE usage SET cost_usd = ?, cost_estimated = 0, settled = 1, input_tokens = COALESCE(?, input_tokens), "
            "output_tokens = COALESCE(?, output_tokens) WHERE id = ?",
            (cost_usd, input_tokens, output_tokens, usage_id),
        )

    async def usage_costs(self, ids: list[int]) -> dict[int, float | None]:
        """The current cost of each usage row that still exists; None while it is still waiting for its cost (0 and
        never set). A cost reported late, even $0, shows as soon as it is set."""
        return await self._run(self._usage_costs, ids)

    def _usage_costs(self, ids: list[int]) -> dict[int, float | None]:
        found: dict[int, float | None] = {}
        for start in range(0, len(ids), 500):  # SQLite's variable limit
            chunk = ids[start:start + 500]
            for row in self._conn.execute(
                f"SELECT id, cost_usd, settled FROM usage WHERE id IN ({','.join('?' * len(chunk))})", chunk,
            ):
                found[row["id"]] = row["cost_usd"] if row["cost_usd"] > 0 or row["settled"] else None
        return found

    async def delete_usage(self, usage_id: int) -> None:
        """Remove a reserved usage row when a request failed before being accepted."""
        await self._run(self._conn.execute, "DELETE FROM usage WHERE id = ?", (usage_id,))

    async def last_usage_id(self) -> int:
        return await self._run(lambda: self._conn.execute("SELECT COALESCE(MAX(id), 0) FROM usage").fetchone()[0])

    async def first_chat_input_tokens(self, chat_id: int, after_usage_id: int) -> int:
        """The prompt size the model reported for the first chat call in this chat after that usage row; 0 if none."""
        return await self._run(
            lambda: (self._conn.execute(
                "SELECT input_tokens FROM usage WHERE id > ? AND chat_id = ? AND kind = 'chat' ORDER BY id LIMIT 1",
                (after_usage_id, chat_id),
            ).fetchone() or (0,))[0]
        )

    # ---- linked videos (dom.video_links) ---------------------------------

    async def video_cached(self, url: str, now: str) -> str | None:
        """What was fetched about a video, while it is fresh. Keyed by the video alone: no chat or person is in it."""
        def read() -> str | None:
            row = self._conn.execute(
                "SELECT report_json FROM video_cache WHERE url = ? AND expires_at > ?", (url, now),
            ).fetchone()
            return row[0] if row is not None else None

        return await self._run(read)

    async def cache_video(self, url: str, report_json: str, expires_at: str, now: str) -> None:
        def write() -> None:
            with self._tx() as conn:
                conn.execute("DELETE FROM video_cache WHERE expires_at <= ?", (now,))
                conn.execute(
                    "INSERT OR REPLACE INTO video_cache (url, report_json, expires_at) VALUES (?, ?, ?)",
                    (url, report_json, expires_at),
                )

        await self._run(write)

    async def count_video_fetch(self, chat_id: int, at: str, *, keep_after: str) -> None:
        """Count a new video fetched for a chat, and drop video history older than `keep_after`."""
        def write() -> None:
            with self._tx() as conn:
                conn.execute("DELETE FROM video_fetches WHERE at < ?", (keep_after,))
                conn.execute("DELETE FROM video_watched WHERE at < ?", (keep_after,))
                conn.execute("INSERT INTO video_fetches (chat_id, at) VALUES (?, ?)", (str(chat_id), at))

        await self._run(write)

    async def video_fetches(self, chat_id: int, since: str) -> tuple[int, int]:
        """New videos fetched since `since`: for this chat, and over all chats."""
        def read() -> tuple[int, int]:
            here, everywhere = self._conn.execute(
                "SELECT COALESCE(SUM(chat_id = ?), 0), COUNT(*) FROM video_fetches WHERE at >= ?", (str(chat_id), since),
            ).fetchone()
            return here, everywhere

        return await self._run(read)

    async def remember_watched(self, chat_id: int, urls: list[str], at: str) -> None:
        def write() -> None:
            with self._tx() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO video_watched (chat_id, url, at) VALUES (?, ?, ?)",
                    [(str(chat_id), url, at) for url in dict.fromkeys(urls)],
                )

        await self._run(write)

    async def watched_videos(self, chat_id: int, urls: list[str]) -> set[str]:
        """Which of these links have been watched in this chat."""
        def read() -> set[str]:
            marks = ",".join("?" * len(urls))
            return {row[0] for row in self._conn.execute(
                f"SELECT url FROM video_watched WHERE chat_id = ? AND url IN ({marks})", (str(chat_id), *urls),
            )}

        return await self._run(read) if urls else set()

    async def usage_totals(self, start: str, end: str) -> tuple[int, float]:
        return await self._run(self._usage_totals, start, end)

    def _usage_totals(self, start: str, end: str) -> tuple[int, float]:
        count, cost = self._conn.execute(
            "SELECT COUNT(*), TOTAL(cost_usd) FROM usage WHERE at >= ? AND at < ?", (start, end),
        ).fetchone()
        return count, cost

    async def usage_cost_by_kind(self, start: str, end: str) -> dict[str, float]:
        """Cost per kind of call in [start, end), for kinds with any spend."""
        return await self._run(lambda: {
            kind: cost for kind, cost in self._conn.execute(
                "SELECT kind, TOTAL(cost_usd) FROM usage WHERE at >= ? AND at < ? GROUP BY kind", (start, end),
            )
        })

    async def usage_estimated_kinds(self, start: str, end: str) -> set[str]:
        """Kinds of call in [start, end) with a row whose cost is an estimate (a model Dom has no price for)."""
        return await self._run(lambda: {
            kind for (kind,) in self._conn.execute(
                "SELECT DISTINCT kind FROM usage WHERE at >= ? AND at < ? AND cost_estimated = 1", (start, end),
            )
        })

    async def usage_cost(
        self, kind: str, chat_id: int, since: str, fallback_per_1k: float = 0.0, free_hosts: tuple[str, ...] = (),
    ) -> float:
        """Cost of a kind's calls in a chat since a time. A call with no reported cost is priced from its tokens,
        unless it went to one of `free_hosts` (the owner's own machines), which cost nothing."""
        free = ",".join("?" * len(free_hosts)) or "NULL"

        def total() -> float:
            return self._conn.execute(
                "SELECT TOTAL(CASE WHEN cost_usd > 0 THEN cost_usd "
                f"WHEN endpoint_host IN ({free}) THEN 0 "
                "ELSE (input_tokens + output_tokens) * ? / 1000.0 END) "
                "FROM usage WHERE kind = ? AND chat_id = ? AND at >= ?",
                (*free_hosts, fallback_per_1k, kind, chat_id, since),
            ).fetchone()[0]

        return await self._run(total)

    # ---- menu cards -----------------------------------------------------------

    async def add_menu_card(self, chat_id: int, message_id: int, sent_at: str, expires_at: str) -> None:
        await self._run(
            self._conn.execute,
            "INSERT OR REPLACE INTO menu_cards (chat_id, message_id, sent_at, expires_at) VALUES (?, ?, ?, ?)",
            (chat_id, message_id, sent_at, expires_at),
        )

    async def due_menu_cards(self, now: str, limit: int) -> list[dict[str, Any]]:
        """The cards whose time is up, oldest first."""
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT chat_id, message_id, sent_at FROM menu_cards WHERE expires_at <= ? "
                "ORDER BY expires_at, message_id LIMIT ?", (now, limit),
            )
        ])

    async def forget_menu_card(self, chat_id: int, message_id: int) -> None:
        await self._run(
            self._conn.execute, "DELETE FROM menu_cards WHERE chat_id = ? AND message_id = ?", (chat_id, message_id),
        )

    async def claim_spend_cap_notice(self, day: str) -> bool:
        return await self._run(self._claim_spend_cap_notice, day)

    def _claim_spend_cap_notice(self, day: str) -> bool:
        return self._conn.execute("INSERT OR IGNORE INTO spend_cap_notices VALUES (?)", (day,)).rowcount == 1

    # ---- identity ---------------------------------------------------------

    async def resolve_person(
        self, telegram_user_id: int, handle: str | None, display_name: str
    ) -> PersonIdentity:
        return await self._run(self._resolve_person, telegram_user_id, handle, display_name)

    def _resolve_person(self, uid: int, handle: str | None, display_name: str) -> PersonIdentity:
        handle = _normalize_handle(handle)
        profile_path = f"memory/people/{uid}.md"
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM people_identities WHERE telegram_user_id = ?", (uid,)).fetchone()
            if row is None and handle:
                # Legacy profile created from a handle only: bind it to the immutable id on first sight
                # and move its notes to the uid-keyed file.
                row = conn.execute(
                    "SELECT * FROM people_identities WHERE telegram_user_id IS NULL "
                    "AND lower(current_handle) = lower(?) LIMIT 1",
                    (handle,),
                ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE people_identities SET telegram_user_id = ? WHERE person_key = ?",
                        (uid, row["person_key"]),
                    )
                    old, new = self.home / row["profile_path"], self.home / profile_path
                    if old.is_file() and not new.exists():
                        new.parent.mkdir(parents=True, exist_ok=True)
                        old.rename(new)

            if row is None:
                return self._create_person(conn, uid, handle, display_name)

            known = json.loads(row["known_handles_json"] or "[]")
            current = row["current_handle"] or ""
            if handle and handle != current:
                current = handle
            if handle and handle not in known:
                known.append(handle)
            name = display_name or row["display_name"] or ""
            conn.execute(
                "UPDATE people_identities SET current_handle = ?, known_handles_json = ?, display_name = ?, "
                "profile_path = ?, updated_at = ? WHERE person_key = ?",
                (current, json.dumps(known), name, profile_path, _now(), row["person_key"]),
            )
            row = conn.execute(
                "SELECT * FROM people_identities WHERE person_key = ?", (row["person_key"],)
            ).fetchone()
        return self._row_to_person(row)

    def _create_person(
        self, conn: sqlite3.Connection, uid: int, handle: str | None, display_name: str
    ) -> PersonIdentity:
        person_key = f"uid_{uid}"
        rel_path = f"memory/people/{uid}.md"
        known = [handle] if handle else []
        name = display_name or handle or str(uid)
        path = self.home / rel_path
        if not path.exists():  # the notes file belongs to Dom: never overwrite it
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {name}" + (f" ({handle})" if handle else "") + "\n", encoding="utf-8")
        conn.execute(
            "INSERT INTO people_identities (person_key, telegram_user_id, current_handle, known_handles_json, "
            "display_name, preferred_name, profile_path, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (person_key, uid, handle or "", json.dumps(known), name, name, rel_path, _now()),
        )
        return PersonIdentity(
            person_key=person_key,
            telegram_user_id=uid,
            current_handle=handle or "",
            known_handles=known,
            display_name=name,
            preferred_name=name,
            profile_path=rel_path,
        )

    @staticmethod
    def _row_to_person(row: sqlite3.Row) -> PersonIdentity:
        return PersonIdentity(
            person_key=row["person_key"],
            telegram_user_id=row["telegram_user_id"],
            current_handle=row["current_handle"] or "",
            known_handles=json.loads(row["known_handles_json"] or "[]"),
            display_name=row["display_name"] or "",
            preferred_name=row["preferred_name"] or "",
            profile_path=row["profile_path"],
        )
