"""
Dom store: SQLite (WAL + FTS5) as the queryable index, append-only
``<home>/transcripts/<chat_id>.jsonl`` as the audit log, and
``<home>/memory/people/<uid>.md`` as per-person notes.

Salvaged from the V2 hybrid store. The owner is a constructor argument, never a constant.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, NamedTuple, Sequence, TypeVar
from xml.sax.saxutils import escape, quoteattr

from dom.secret_patterns import mask_shapes
from dom.style import Line
from dom.models import (
    VISIBILITY_OWNER_PRIVATE,
    Scope,
    StoredMessage,
)

try:
    import sqlite_vec
except ImportError:  # meaning search then falls back to keywords
    sqlite_vec = None

log = logging.getLogger("dom.store")
T = TypeVar("T")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
AUTO_SENT_SOURCE = "message_chat_auto"  # a proposal source: the owner's own /relay, sent without a card
UNDO_SENT_SOURCE = "message_chat_undo"  # a proposal source: a message Dom drafted in the owner's DM, sent after an undo window
CARD_AFTER_UNDO_SOURCE = "message_chat_undo_card"  # a proposal source: an undo send that could not go out by itself and became a card
UNDO_GRACE = timedelta(seconds=30)  # a pending send overdue by more than this is never sent: the owner could not cancel it
PREVIEW_PATIENCE = timedelta(minutes=10)  # a draft the owner was not shown for this long is stale: it becomes a card instead
MAX_PENDING_SENDS = 3
# (target PRAGMA user_version, file). 0001-0003 are the V2 migrations, unchanged so existing
# databases keep working; each file sets its own version.
MIGRATIONS: list[tuple[int, str]] = [
    (2, "0001_init.sql"),
    (3, "0002_offline_edit_tracking.sql"),
    (4, "0003_chat_auth_and_outbox.sql"),
    (5, "0004_dom_core.sql"),
    (6, "0005_memory_cursor.sql"),
    (7, "0006_usage.sql"),
    (8, "0007_phase3.sql"),
    (9, "0008_proposals_reminders.sql"),
    (10, "0009_turn_log.sql"),
    (11, "0010_desktop_tasks.sql"),
    (12, "0011_plugins.sql"),
    (13, "0012_t3_audit.sql"),
    (14, "0013_lan_address_proposals.sql"),
    (15, "0014_desktop_containers.sql"),
    (16, "0015_self_work.sql"),
    (17, "0016_turn_timings.sql"),
    (19, "0018_plugin_storage.sql"),
    (20, "0019_memory_edit_proposals.sql"),
    (21, "0020_topics_and_migrations.sql"),
    (22, "0021_topic_reads_and_cooldowns.sql"),
    (23, "0022_cross_chat.sql"),
    (24, "0023_escalation_usage.sql"),
    (25, "0024_desktop_step_budget.sql"),
    (26, "0025_studio_usage.sql"),
    (27, "0026_chat_reachability.sql"),
    (28, "0027_autoincrement_ids.sql"),
    (29, "0028_goals_noticings.sql"),
    (30, "0029_menu_cards.sql"),
    (31, "0030_knowledge_index.sql"),
    (32, "0031_event_days.sql"),
    (33, "0032_usage_settled.sql"),
    (34, "0033_credentials_and_permissions.sql"),
    (35, "0034_message_origin.sql"),
    (36, "0035_assistant_usage.sql"),
    (37, "0036_news_usage.sql"),
    (38, "0037_usage_turn.sql"),
    (39, "0038_subscription_usage.sql"),
    (40, "0039_bookings.sql"),
    (41, "0040_guest_desktop.sql"),
    (42, "0041_guest_artifact_token.sql"),
    (43, "0042_reminder_source.sql"),
    (44, "0043_usage_unpriced.sql"),
    (45, "0044_cross_chat_undo.sql"),
    (46, "0045_active_context.sql"),
    (47, "0046_memory_doctor.sql"),
    (48, "0047_public_ids.sql"),
    (49, "0048_import_reminder_proposals.sql"),
    (50, "0049_goal_checkin_dates.sql"),
    (51, "0050_command_messages.sql"),
    (52, "0051_reminder_delivery.sql"),
    (53, "0052_desktop_task_proposals.sql"),
    (54, "0053_video_links.sql"),
    (55, "0054_desktop_outcome.sql"),
    (56, "0055_scheduled_jobs.sql"),
    (57, "0056_builds.sql"),
    (58, "0057_mind.sql"),
    (59, "0058_mind_asks.sql"),
    (60, "0059_mind_answers.sql"),
    (61, "0060_mind_rules.sql"),
    (62, "0061_plugin_pitches.sql"),
    (63, "0062_plugin_shares.sql"),
    (64, "0063_plugin_chat_storage.sql"),
    (65, "0064_plugin_uploads.sql"),
    (66, "0065_side_threads.sql"),
    (67, "0066_memory.sql"),
    (68, "0067_self_task_origin.sql"),
    (69, "0068_build_nights.sql"),
    (70, "0069_allowances.sql"),
    (71, "0070_message_window_index.sql"),
    (72, "0071_follow_up_waited.sql"),
    (73, "0072_authored_from.sql"),
    (74, "0073_mind_delicate.sql"),
    (75, "0074_forwarded.sql"),
    (76, "0075_reminder_wall_time.sql"),
    (77, "0076_mind_message_chat.sql"),
    (78, "0077_memory_fact_uses.sql"),
    (79, "0078_pending_sends.sql"),
    (80, "0079_turn_effects.sql"),
    (81, "0080_inspect_events.sql"),
    (82, "0081_turn_phase_timings.sql"),
    (83, "0082_job_recovery.sql"),
    (84, "0083_desktop_revisions.sql"),
    (85, "0084_private_artifacts.sql"),
    (86, "0085_thread_messages.sql"),
    (87, "0086_started_messages.sql"),
    (88, "0087_questions.sql"),
]
TARGET_VERSION = MIGRATIONS[-1][0]
UNSEND_WINDOW = timedelta(hours=48)  # Telegram lets a bot delete its own message for this long
ANSWER_PASSED = "passed on the owner's answer"
FOLLOWED_UP_IN_DM = "followed up in their DM, after the owner's preview"

_PRESENCE_COLUMNS = ("is_sleeping", "sleep_until", "is_offline", "offline_until", "online_until")
_CHAT_AUTH_STATUSES = {"approved", "pending_approval", "ignored", "left", "blocked"}
_CHAT_AUTH_COLUMNS = "chat_id, authorization_status, title, invited_by_handle, approval_prompt_sent"
# Visibility labels that mark owner-only rows ("admin_private" comes from V2 databases).
_PRIVATE_SCOPES = (VISIBILITY_OWNER_PRIVATE, "admin_private")
ANSWERED_MOST = 12  # the most unread messages one turn answers, for the style gates
_PRIVATE_SCOPES_SQL = "(" + ", ".join(f"'{s}'" for s in _PRIVATE_SCOPES) + ")"


def _roles(include_events: bool) -> str:
    """The message roles a dashboard read shows: what people and Dom wrote, plus the chat's event notes if asked."""
    return "('user', 'assistant', 'event')" if include_events else "('user', 'assistant')"


_ADD_COLUMN_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+(\w+)", re.IGNORECASE
)
_MESSAGE_COLUMNS = (
    "id, chat_id, msg_id, reply_to_msg_id, thread_id, sender_user_id, sender_handle, sender_name, "
    "is_bot, role, visibility_scope, text, media_json, is_edited, original_seen_before_edit, "
    "previous_seen_text, is_deleted, created_at, updated_at, origin, authored, pac_seen, is_command, forwarded"
)
REMOVED_REPLY = "[an earlier message from Dom, removed]"  # a reply composed under a withdrawn status (PAC §6.5)
_MESSAGE_COLUMNS_M = ", ".join(f"m.{col.strip()}" for col in _MESSAGE_COLUMNS.split(","))
_UNREAD_SQL = (
    "m.msg_id > CASE "
    "WHEN EXISTS (SELECT 1 FROM chat_topic_reads ctr_any WHERE ctr_any.chat_id = m.chat_id) "
    "THEN COALESCE((SELECT ctr.last_read_msg_id FROM chat_topic_reads ctr "
    "WHERE ctr.chat_id = m.chat_id AND ctr.thread_id = COALESCE(m.thread_id, 0)), 0) "
    "ELSE COALESCE((SELECT c.last_read_msg_id FROM chats c WHERE c.chat_id = m.chat_id), 0) "
    "END"
)


# A new bot's message ids restart from 1 in every chat. The ids the old bot gave are moved this far below zero, in order
# and clear of every Telegram id, so the two runs never meet in the (chat_id, msg_id) index. A message with a negative
# id is never unread, never memorised and can't be replied to: the new bot can't reach it. A chat is only ever moved
# for a real bot change (the bot id differs from the stored one), or once, from the data, when none was stored yet.
_ALL_ROWS = 1 << 62  # an era start after every row there is
PENDING_ERA = "pending_era:"  # kv key prefix: a chat to move when its first message from the new bot arrives
ERA_SUSPECT = "era_suspect:"  # kv key prefix: a chat that looks switched but is not yet proven; looked at again each start
# kv key prefix, by local message id: how many edits changed a message's words or attachment. `updated_at` also moves
# when Dom describes or evicts an attachment, so it can't say whether the sender changed anything.
MESSAGE_REVISION = "msgrev:"
RECOVERY_MIN_ROWS = 3  # the new run must have at least this many rows to be believed
RECOVERY_DROP = 10  # and its first id must be under a tenth of the old run's newest


SUPERGROUP_ID = re.compile(r"-100\d{10}")  # Telegram's supergroup and channel ids: -100 and then ten digits


def bot_numbered(chat_id: str) -> bool:
    """Whether Telegram numbers this chat's messages per bot, so a new bot restarts them: private chats and basic
    groups do; a supergroup or channel (id -100…) keeps one numbering for every bot in it."""
    return SUPERGROUP_ID.fullmatch(str(chat_id)) is None


def _when(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def judge_eras(
    conn: sqlite3.Connection, only: set[str] | None = None, *, proven: bool = False, ceiling: int = 0,
) -> tuple[dict[str, tuple[int, str]], list[str]]:
    """Chats whose history shows a bot change nobody recorded, and chats where it is suspected but not yet proven.

    The first is chat -> (first row, its time) of the new run. Message ids only go up, so a drop is a candidate, but
    a late edit or one odd row also looks like one. A chat's rows after its latest drop count as a new bot's only if
    every one of them was created after every row before, there are at least `RECOVERY_MIN_ROWS`, none climbs back
    above the old run's newest id, and the first is under a tenth of it.

    The second is a candidate that has not climbed back or been created earlier, yet fails the rest (too few rows,
    equal or unreadable times): more messages may still prove it, or end it by climbing back. Anything else is left
    alone. `only` limits the look to those chats. With `proven` (another chat already proved the bot changed) such a
    candidate is taken as switched too when its run stays within `ceiling`, the new bot's highest id seen: the rest of
    the evidence only had to rule out an odd row, and the change is known. (One late low id that also fits under the
    ceiling, an edit of a message never stored, would still be taken; that is accepted against a friend's first one or
    two messages to the new bot never being read.)
    Supergroups are never candidates: a new bot does not restart their numbering."""
    candidates = [row[0] for row in conn.execute(
        "SELECT DISTINCT chat_id FROM (SELECT chat_id, msg_id, LAG(msg_id) OVER (PARTITION BY chat_id ORDER BY id) AS before "
        f"FROM messages WHERE msg_id > 0) WHERE msg_id * {RECOVERY_DROP} < before"
    ) if (only is None or row[0] in only) and bot_numbered(row[0])]
    found: dict[str, tuple[int, str]] = {}
    unproven: list[str] = []
    for chat_id in candidates:
        rows = conn.execute(
            "SELECT id, msg_id, created_at FROM messages WHERE chat_id = ? AND msg_id > 0 ORDER BY id", (chat_id,),
        ).fetchall()
        start, run_max, old_max = None, 0, 0
        for index, (_, msg_id, _) in enumerate(rows):
            if run_max and msg_id * RECOVERY_DROP < run_max:
                start, old_max, run_max = index, run_max, msg_id
            run_max = max(run_max, msg_id)
        if start is None:
            continue
        run = rows[start:]
        if max(msg_id for _, msg_id, _ in run) > old_max:
            continue
        times = [_when(at) for _, _, at in rows]
        if None not in times and min(times[start:]) < max(times[:start]):
            continue  # made before the old rows: not a later bot
        if proven and max(msg_id for _, msg_id, _ in run) > ceiling:
            unproven.append(chat_id)  # numbered past the new bot's counter: not its rows
            continue
        if not proven and (None in times or len(run) < RECOVERY_MIN_ROWS or min(times[start:]) == max(times[:start])):
            unproven.append(chat_id)
            continue
        found[chat_id] = (run[0][0], run[0][2])
    return found, unproven


def recover_eras(conn: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """The chats `judge_eras` proves switched."""
    return judge_eras(conn)[0]


def begin_eras(conn: sqlite3.Connection, starts: dict[str, tuple[int, str]], now: str) -> list[str]:
    """Move each chat's rows before its era start (a messages.id; `starts` also gives the time it began) out of the
    new bot's id range; returns the chats that had any. Their reply links and the noticings made before the era move
    the same distance. (What only the old bot could answer is dropped by `forget_old_bot_cards`.)

    The markers are recomputed, never compared (the numbers overlap): the read marker and each topic marker go to
    Dom's latest reply in the new run (what he answered is read; 0 when he has not replied in it), and the memory
    cursor to 0 so the memory pass catches up. The full-text trigger would delete index entries of rows that are
    already out of it (soft-deleted ones), and the index does not hold ids, so it is dropped while the rows move."""
    moved = []
    trigger = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'messages_au'").fetchone()
    if trigger is not None:
        conn.execute("DROP TRIGGER messages_au")
    try:
        for chat_id, (era_row, began) in starts.items():
            top = conn.execute(
                "SELECT MAX(msg_id) FROM messages WHERE chat_id = ? AND id < ? AND msg_id > 0", (chat_id, era_row),
            ).fetchone()[0]
            if top is None:
                continue  # nothing before it is left to move: already done
            floor = conn.execute(
                "SELECT COALESCE(MIN(msg_id), 0) FROM messages WHERE chat_id = ? AND msg_id < 0", (chat_id,)
            ).fetchone()[0]
            shift = top - floor + 1  # the newest old id lands just under the oldest one moved before
            conn.execute(
                "UPDATE messages SET msg_id = msg_id - ?, reply_to_msg_id = reply_to_msg_id - ? "
                "WHERE chat_id = ? AND id < ? AND msg_id > 0", (shift, shift, chat_id, era_row),
            )
            _move_noticing_sources(conn, chat_id, shift, _when(began))
            _reset_markers(conn, chat_id, now)
            moved.append(chat_id)
    finally:
        if trigger is not None:
            conn.execute(trigger[0])
    return moved


def _move_noticing_sources(conn: sqlite3.Connection, chat_id: str, shift: int, before: datetime | None) -> None:
    """A noticing made before the era points at an old row; one made in the new run points at a new one."""
    if before is None:
        return
    for noticing_id, made in conn.execute(
        "SELECT id, created_at FROM noticings WHERE source_chat_id = ? AND source_msg_id > 0", (chat_id,),
    ).fetchall():
        if (when := _when(made)) is not None and when < before:
            conn.execute("UPDATE noticings SET source_msg_id = source_msg_id - ? WHERE id = ?", (shift, noticing_id))


def forget_old_bot_cards(conn: sqlite3.Connection, chats: Iterable[str], now: str, owner_chat: str | None) -> None:
    """Drop what only the old bot could answer in these chats, the moment they are marked, whenever their rows move:
    open turns and menu cards, the Telegram id of a cross-chat send, and (in the owner's chat) open requests and noticing
    cards. They were sent by the old bot, which the new one can neither edit nor answer, and their ids may now name an
    unrelated new message: the requests behind them expire and nothing keeps their message ids."""
    for chat_id in chats:
        conn.execute("DELETE FROM pending_turns WHERE chat_id = ?", (chat_id,))
        conn.execute("DELETE FROM pending_sends WHERE chat_id = ?", (chat_id,))
        conn.execute("DELETE FROM turn_effects WHERE chat_id = ?", (chat_id,))
        conn.execute("DELETE FROM menu_cards WHERE chat_id = ?", (chat_id,))
        conn.execute("UPDATE cross_chat SET sent_msg_id = NULL WHERE target_chat_id = ?", (chat_id,))
        conn.execute(  # a new bot can't see taps on the old one's buttons
            "UPDATE questions SET state = 'cancelled', updated_at = ? "
            "WHERE chat_id = ? AND state IN ('filed', 'open', 'withheld')", (now, chat_id),
        )
        if chat_id == owner_chat:
            _forget_owner_cards(conn, now)


def _forget_owner_cards(conn: sqlite3.Connection, now: str) -> None:
    conn.execute(
        "UPDATE desktop_permission_history SET status = 'expired', decided_via = 'bot-change', decided_at = ? "
        "WHERE status = 'pending'", (now,),
    )
    conn.execute("UPDATE desktop_permission_history SET card_message_id = NULL")
    conn.execute("UPDATE secret_requests SET status = 'expired', resolved_at = ? WHERE status = 'pending'", (now,))
    conn.execute("UPDATE secret_requests SET card_message_id = NULL")
    conn.execute("UPDATE noticings SET opener_msg_id = NULL")
    conn.execute("UPDATE started_messages SET buttons_msg_id = NULL")
    conn.execute("DELETE FROM artifact_cards")
    conn.execute("DELETE FROM artifact_selections")


# kv key prefix, per chat: "<memory cursor>:<failed tries in a row>" for the batch past the cursor (store/memory.py)
MEMORY_FAILURES = "memory-unreadable:"


def _reset_markers(conn: sqlite3.Connection, chat_id: str, now: str) -> None:
    replied = (
        "SELECT COALESCE(MAX(msg_id), 0) FROM messages WHERE chat_id = ? AND role = 'assistant' AND msg_id > 0"
    )
    conn.execute("UPDATE chats SET memory_cursor_msg_id = 0 WHERE chat_id = ?", (chat_id,))
    conn.execute("DELETE FROM kv WHERE key = ?", (MEMORY_FAILURES + chat_id,))  # its tries were for the old batch
    topics = conn.execute("SELECT thread_id FROM chat_topic_reads WHERE chat_id = ?", (chat_id,)).fetchall()
    for (thread_id,) in topics:
        conn.execute(
            "UPDATE chat_topic_reads SET updated_at = ?, last_read_msg_id = ("
            f"{replied} AND COALESCE(thread_id, 0) = ?) WHERE chat_id = ? AND thread_id = ?",
            (now, chat_id, thread_id, chat_id, thread_id),
        )
    # With topic rows the chat's marker is their newest (a chat marker past them would be read back into them).
    conn.execute(
        "UPDATE chats SET updated_at = ?, last_read_msg_id = COALESCE("
        "(SELECT MAX(last_read_msg_id) FROM chat_topic_reads WHERE chat_id = ?), "
        f"({replied})) WHERE chat_id = ? AND last_read_msg_id IS NOT NULL",
        (now, chat_id, chat_id, chat_id),
    )


def _topic_key(thread_id: int | None) -> int:
    return 0 if thread_id is None else int(thread_id)


PLUGIN_KV_PREFIXES = (
    "plugin-reviewed", "plugin-storage", "plugin-ended", "plugin-build", "plugin-update", "plugin-live", "plugin-page-shots",
)


def _plugin_kv(name: str) -> tuple[str, tuple]:
    """The kv rows that belong to a plugin (its approved snapshot, storage and per-version records), as a WHERE clause."""
    prefixes = [f"{prefix}:{name}:" for prefix in PLUGIN_KV_PREFIXES]
    where = "key IN (?, ?)" + " OR substr(key, 1, ?) = ?" * len(prefixes)
    return where, (f"plugin-files:{name}", f"plugin-storage:{name}",
                   *(item for prefix in prefixes for item in (len(prefix), prefix)))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_here() -> str:
    """`_now` as the mixins call it: looked up here on every call, so patching `dom.store.store._now` reaches them."""
    return _now()


# The confirmed change (a `turn_effects` row, dom.turn_effects) whose tool runs in this task, if any. The reminder or
# follow-up the tool writes is bound to it inside that write's own transaction (`bind_effect`), so after a crash the
# row says exactly which object the change made, or that it made none. `asyncio.to_thread` carries it into `_run`.
TURN_EFFECT: ContextVar[int | None] = ContextVar("turn_effect", default=None)
OWNER_EVENT_EFFECT: ContextVar[tuple[int, str] | None] = ContextVar("owner_event_effect", default=None)


def bind_effect(conn: sqlite3.Connection, tool: str, object_id: int, snapshot: dict[str, Any]) -> None:
    """In the change's transaction: the running turn effect made this object, which stood as `snapshot` after it. Only
    an effect of `tool`'s own kind is bound, and only once, so neither a write of another kind nor a second write made in
    the same task (or one it spawned) ever stands in for the change."""
    effect = TURN_EFFECT.get()
    if effect is not None:
        conn.execute(
            "UPDATE turn_effects SET object_id = ?, object_json = ? WHERE id = ? AND tool = ? AND object_id IS NULL",
            (object_id, json.dumps(snapshot, ensure_ascii=False, default=str), effect, tool),
        )


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat()


def _is_blank(sql: str) -> bool:
    return all(not ln.strip() or ln.lstrip().startswith("--") for ln in sql.splitlines())


def _split_statements(sql: str) -> Iterator[str]:
    buf = ""
    for line in sql.splitlines(keepends=True):
        if not buf and _is_blank(line):
            continue  # leading comments/blank lines are not part of the next statement
        buf += line
        if sqlite3.complete_statement(buf):
            if not _is_blank(buf):
                yield buf.strip()
            buf = ""
    if not _is_blank(buf):
        raise ValueError(f"Incomplete SQL statement in migration: {buf.strip()[:80]!r}")


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1].lower() == column.lower() for r in conn.execute(f"PRAGMA table_info({table})"))


FILE_MODE = 0o600  # the database, its WAL files and its snapshots hold every chat: the owner's user alone reads them
SNAPSHOTS_KEPT = 3


def _owner_only(*paths: Path) -> None:
    for path in paths:
        try:
            os.chmod(path, FILE_MODE)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("could not make %s owner-only (%s)", path.name, exc)


def _prune_snapshots(db_path: Path, taken: Path | None) -> None:
    """Keep the newest SNAPSHOTS_KEPT pre-migration snapshots (by the version they were taken at), and always the one
    this start took, owner-only; older ones go. Each is a full copy of the chats, so keeping them all would keep what
    was forgotten long after, and grow with every release that migrates. A pre-update archive in backups/ is the copy
    to roll back further with."""
    pattern = re.compile(re.escape(db_path.name) + r"\.v([0-9]+)\.bak")
    try:
        found = sorted(
            ((int(match.group(1)), path) for path in db_path.parent.iterdir()
             if (match := pattern.fullmatch(path.name)) and path.is_file() and not path.is_symlink()),
            reverse=True,
        )
    except OSError as exc:
        log.warning("could not list the database snapshots (%s)", exc)
        return
    for rank, (_, path) in enumerate(found):
        if rank < SNAPSHOTS_KEPT or path == taken:
            _owner_only(path)
            continue
        try:
            path.unlink()
        except OSError as exc:
            log.warning("could not remove the old snapshot %s (%s)", path.name, exc)


def migrate_database(db_path: Path) -> int:
    """Bring ``db_path`` up to ``TARGET_VERSION``; returns the final ``user_version``.

    Before the first pending migration, a consistent snapshot is written to
    ``<db>.v{current_version}.bak`` (never overwriting an existing snapshot); only the newest few are kept
    (`_prune_snapshots`). Each migration runs in one transaction, so a failure leaves the DB at the previous version.
    The database, its WAL files and the snapshots are owner-only (FILE_MODE): SQLite gives the WAL files the database
    file's mode, so the file is made with it before SQLite opens it, and an older install's files are tightened.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(db_path, os.O_CREAT | os.O_RDWR, FILE_MODE))
    _owner_only(db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm"))
    taken = None
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        pending = [(v, f) for v, f in MIGRATIONS if v > current]
        if not pending:
            if current >= TOPIC_READS_VERSION:
                _reconcile_topic_reads(conn)
            return current

        if db_path.stat().st_size > 0 and conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            bak_path = taken = db_path.with_name(f"{db_path.name}.v{current}.bak")
            if not bak_path.exists():
                tmp_path = bak_path.with_name(f"{bak_path.name}.{uuid.uuid4().hex}.tmp")
                try:
                    os.close(os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, FILE_MODE))
                    dest = sqlite3.connect(tmp_path)
                    try:
                        conn.backup(dest)
                    finally:
                        dest.close()
                    try:
                        bak_path.hardlink_to(tmp_path)
                    except FileExistsError:
                        pass
                finally:
                    tmp_path.unlink(missing_ok=True)

        for version, filename in pending:
            sql = (MIGRATIONS_DIR / filename).read_text(encoding="utf-8")
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute("PRAGMA user_version").fetchone()[0] < version:
                    for stmt in _split_statements(sql):
                        m = _ADD_COLUMN_RE.match(stmt)
                        if m and _column_exists(conn, m.group(1), m.group(2)):
                            continue
                        conn.execute(stmt)
                    applied = conn.execute("PRAGMA user_version").fetchone()[0]
                    if applied != version:
                        raise RuntimeError(f"{filename} left user_version={applied}, expected {version}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        final = conn.execute("PRAGMA user_version").fetchone()[0]
        if final >= TOPIC_READS_VERSION:
            _reconcile_topic_reads(conn)
        return final
    finally:
        conn.close()
        _prune_snapshots(db_path, taken)


TOPIC_READS_VERSION = 22  # 0021_topic_reads_and_cooldowns


def _reconcile_topic_reads(conn: sqlite3.Connection) -> None:
    """Catch the per-topic read cursors up after older code ran on this database (a rollback to before topic
    reads, then an upgrade again). This code always moves `chats.last_read_msg_id` together with a topic row, so a
    chat cursor past every topic row can only mean older code marked the chat read: its topics, including ones that
    first appeared meanwhile, are read up to that cursor. Without this, answered messages would turn unread again."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        behind = (
            "SELECT c.chat_id, c.last_read_msg_id FROM chats c "
            "WHERE c.last_read_msg_id IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM chat_topic_reads t WHERE t.chat_id = c.chat_id) "
            "AND c.last_read_msg_id > (SELECT MAX(t.last_read_msg_id) FROM chat_topic_reads t WHERE t.chat_id = c.chat_id)"
        )
        for chat_id, cursor in conn.execute(behind).fetchall():
            conn.execute(
                "UPDATE chat_topic_reads SET last_read_msg_id = ?, updated_at = ? WHERE chat_id = ? AND last_read_msg_id < ?",
                (cursor, now, chat_id, cursor),
            )
            conn.execute(
                "INSERT OR IGNORE INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, updated_at) "
                "SELECT DISTINCT ?, COALESCE(thread_id, 0), ?, ? FROM messages WHERE chat_id = ?",
                (chat_id, cursor, now, chat_id),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _read_media_json(value: str | None) -> dict[str, Any]:
    try:
        media = json.loads(value) if value else None
    except ValueError:
        return {}
    return media if isinstance(media, dict) else {}


def _display_time(stamp: str, tz: tzinfo | None) -> str:
    """Message times in the owner's local time, matching the turn note's "It is …" line.
    Mixing UTC stamps with a local "now" made the model misjudge how long ago things happened."""
    if tz is None:
        return stamp
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).strftime("%a %Y-%m-%d %H:%M")


def _xml_attr(value: str) -> str:
    """A double-quoted attribute with every quote escaped. ``quoteattr`` switches to single quotes when the value holds
    a double quote, which left a display name like ``x" owner="true`` reading as a literal owner marker."""
    return quoteattr(value, {'"': "&quot;", "'": "&apos;"})


@dataclass(frozen=True)
class RenderedWindow:
    """A chat window as XML, and where it can be cut into blocks that stay the same from one turn to the next: `cuts`
    holds the offset at the end of the opening tag and of each message line (a message line is the same text in every
    turn that holds it, while the closing tag follows whichever message is last)."""

    xml: str
    cuts: tuple[int, ...]


def render_chat_window(
    chat_id: str, messages: list[StoredMessage], tz: tzinfo | None = None, *, owner_id: int | None = None,
    media_notes: dict[int, str] | None = None, mask: Callable[[str], str] | None = None,
) -> RenderedWindow:
    """The window as the prompt carries it: messages flagged `prompt_hidden` (dom.window) are left out, and a reply to
    one of them quotes its start. `format_chat_window_xml` keeps them, for readers other than the chat model."""
    hidden = {m.msg_id: m for m in messages if m.prompt_hidden and m.msg_id is not None}
    shown = [m for m in messages if not m.prompt_hidden]
    lines = _chat_window_lines(chat_id, shown, tz, owner_id=owner_id, media_notes=media_notes, hidden=hidden, mask=mask)
    cuts, end = [], -1
    for line in lines[:-1]:  # all but the closing tag
        end += len(line) + 1
        cuts.append(end)
    return RenderedWindow("\n".join(lines), tuple(cuts))


def format_chat_window_xml(
    chat_id: str, messages: list[StoredMessage], tz: tzinfo | None = None, *, owner_id: int | None = None,
    media_notes: dict[int, str] | None = None, mask: Callable[[str], str] | None = None,
) -> str:
    return "\n".join(_chat_window_lines(chat_id, messages, tz, owner_id=owner_id, media_notes=media_notes, mask=mask))


def _shapes(text: str) -> str:
    return mask_shapes(text)[0]


def _chat_window_lines(
    chat_id: str, messages: list[StoredMessage], tz: tzinfo | None = None, *, owner_id: int | None = None,
    media_notes: dict[int, str] | None = None, hidden: dict[int, StoredMessage] | None = None,
    mask: Callable[[str], str] | None = None,
) -> list[str]:
    """Render messages as ``<chat_window>`` XML, one line each. ``previous_seen_text`` is shown only when
    Dom actually saw the original before it was edited. With ``tz``, times are local. With ``owner_id``, the
    owner's own messages carry ``owner="true"``, so Dom knows him in a group without his private profile.
    ``media_notes`` (msg id to text) fills the ``<media>`` tag of a message that has no description yet. ``hidden``
    (msg id to message) are Dom's messages left out of this rendering; a reply to one carries ``<replying_to>``.
    A media description is masked as it is rendered (``mask``: `dom.secret_guard.masker`, this instance's secrets and
    the credential shapes; the shapes alone without it), so one saved before its text was masked, such as a sticker's
    printed text, never reaches a prompt as it was kept."""
    attr = _xml_attr
    out = [f"<chat_window chat_id={attr(str(chat_id))}>"]
    for m in messages:
        if m.role == "event":
            out.append(f"  <event time={attr(_display_time(m.created_at, tz))}>{escape(m.text)}</event>")
            continue
        attrs = [f"id={attr(str(m.msg_id if m.msg_id is not None else ''))}"]
        if m.sender_handle:
            attrs.append(f"from={attr(m.sender_handle)}")
        if m.sender_name:
            attrs.append(f"name={attr(m.sender_name)}")
        attrs.append(f"role={attr(m.role)}")
        if owner_id is not None and m.role == "user" and m.sender_user_id == owner_id:
            attrs.append('owner="true"')
        if m.reply_to_msg_id is not None:
            attrs.append(f"reply_to={attr(str(m.reply_to_msg_id))}")
        attrs.append(f"time={attr(_display_time(m.created_at, tz))}")
        if m.is_edited:
            attrs.append('edited="true"')
        body = escape(m.text)
        if hidden and (target := hidden.get(m.reply_to_msg_id)) is not None:
            body = f'<replying_to by="you">{escape(_quote_start(target))}</replying_to>{body}'
        media = _read_media_json(m.media_json)
        kind = media.get("kind") or media.get("type")
        if isinstance(kind, str) and kind:
            emoji, description = media.get("emoji"), media.get("description")
            sticker_attrs = f" emoji={attr(emoji)}" if isinstance(emoji, str) and emoji else ""
            if isinstance(set_name := media.get("set_name"), str) and set_name:
                sticker_attrs += f" set={attr(set_name)}"
            if not isinstance(description, str) and media_notes:
                description = media_notes.get(m.msg_id)
            description = escape((mask or _shapes)(description)) if isinstance(description, str) else ""
            # Media Dom sent says so, so a photo that is no longer attached is not taken for someone else's, and
            # theirs not for his. A user's media is told by the msg's own from and name.
            by_attr = ' by="you"' if m.role == "assistant" else ""
            body += f"<media kind={attr(kind)}{by_attr}{sticker_attrs}>{description}</media>"
        if m.is_edited and m.original_seen_before_edit and m.previous_seen_text is not None:
            body += f"<previous_seen_text>{escape(m.previous_seen_text)}</previous_seen_text>"
        out.append(f"  <msg {' '.join(attrs)}>{body}</msg>")
    out.append("</chat_window>")
    return out


QUOTE_CHARS = 80  # of one of Dom's hidden messages, quoted under a reply to it


def _quote_start(message: StoredMessage) -> str:
    """The start of a message on one line, led by its media kind if it carries any."""
    media = _read_media_json(message.media_json)
    kind = media.get("kind") or media.get("type")
    text = " ".join(message.text.split())
    if len(text) > QUOTE_CHARS:
        text = text[:QUOTE_CHARS].rstrip() + "…"
    return f"[{kind}] {text}".rstrip() if isinstance(kind, str) and kind else text


def _normalize_handle(handle: str | None) -> str | None:
    handle = (handle or "").strip()
    if not handle:
        return None
    return handle if handle.startswith("@") else f"@{handle}"


def _row_to_message(row: sqlite3.Row) -> StoredMessage:
    pac_seen = row["pac_seen"]
    withdrawn = pac_seen == 2
    return StoredMessage(
        id=row["id"],
        chat_id=row["chat_id"],
        msg_id=row["msg_id"],
        reply_to_msg_id=row["reply_to_msg_id"],
        thread_id=row["thread_id"],
        sender_user_id=row["sender_user_id"],
        sender_handle=row["sender_handle"] or "",
        sender_name=row["sender_name"] or "",
        is_bot=bool(row["is_bot"]),
        role=row["role"],
        visibility_scope=row["visibility_scope"],
        # Every reader of a stored message (the window, the memory pass, the leak scorer's recent chat) gets the
        # placeholder once its status was withdrawn: nothing reads the withdrawn reply as context again (I12).
        text=REMOVED_REPLY if withdrawn else row["text"],
        media_json=None if withdrawn else row["media_json"],
        is_edited=bool(row["is_edited"]),
        original_seen_before_edit=bool(row["original_seen_before_edit"]),
        previous_seen_text=None if withdrawn else row["previous_seen_text"],
        is_deleted=bool(row["is_deleted"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        origin=row["origin"],
        authored=bool(row["authored"]),
        pac_seen=pac_seen,
        is_command=bool(row["is_command"]),
        forwarded=bool(row["forwarded"]),
    )


RECENCY_HALF_LIFE_DAYS = 60
RERANK_POOL = 30  # BM25 hits that get the recency re-rank before the best `limit` are returned


def recency_weight(age_days: float) -> float:
    """1 for something from today, falling toward 0.5 with a 60-day half-life: old hits sink a little, never vanish."""
    return 0.5 + 0.5 * 0.5 ** (max(0.0, age_days) / RECENCY_HALF_LIFE_DAYS)


def _fts_phrase_query(query: str) -> str:
    """Quote each token so user text can never be parsed as FTS5 operators or column filters."""
    return " ".join('"' + tok.replace('"', '""') + '"' for tok in query.split())


class CrossChatFull(ValueError):
    """`create_cross_chat_card` at one of its caps (pending cards, sends about to go out, the day's limit)."""


class OutdatedDatabase(ValueError):
    """A read-only open found state.db at an older schema than this release: reading it as if migrated could be wrong,
    and a read-only open never migrates."""

    def __init__(self, version: int, target: int):
        super().__init__(f"state.db is at schema version {version}, older than this release's {target}")
        self.version, self.target = version, target


def style_lines(
    conn: sqlite3.Connection, *, chat_id: str | None = None, since: str | None = None, limit: int | None = None,
    private: bool = True, media: bool = False,
) -> list[Line]:
    """Chat messages as dom.style measures them (who, sender, text, time, chat), oldest first: the newest `limit`
    rows, or all since `since`. Only columns every schema since v0.9.0 has, so `dom eval tone` can read an install
    that runs an older release (`pac_seen` came with v0.9.1: before it nothing was withdrawn). A media label
    ("[photo]") is not something anyone typed, and a withdrawn reply is left out. With `media`, bare media messages
    come too, with text "" and their kind (`Line.media`), for the sticker and GIF shares. `private=False` leaves out
    the owner's private scopes (code filters, never the prompt)."""
    where = ["is_deleted = 0", "role IN ('user', 'assistant')"]
    if not media:
        where.append("NOT (media_json IS NOT NULL AND text LIKE '[%')")
    columns = {column[1] for column in conn.execute("PRAGMA table_info(messages)")}
    if "pac_seen" in columns:
        where.append("pac_seen < 2")
    if "is_command" in columns:
        where.append("is_command = 0")
    args: list[Any] = []
    if chat_id is not None:
        where.append("chat_id = ?")
        args.append(chat_id)
    if since is not None:
        where.append("created_at >= ?")
        args.append(since)
    if not private:
        where.append(f"visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}")
    sql = (f"SELECT chat_id, role, is_bot, sender_user_id, text, created_at, media_json FROM messages "
           f"WHERE {' AND '.join(where)} ORDER BY id DESC")
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    lines = []
    for chat, role, is_bot, sender, text, at, media_json in conn.execute(sql, args).fetchall():
        try:
            when = datetime.fromisoformat(at)
        except (TypeError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        who = "dom" if role == "assistant" else "bot" if is_bot else "human"
        kind = _read_media_json(media_json).get("kind") if media else None
        text = text or ""
        if media_json and text.startswith("["):
            text = ""  # a label like "[sticker]", which nobody typed
        lines.append(Line(who=who, sender=sender, text=text, at=when, chat=str(chat),
                          media=kind if isinstance(kind, str) else None))
    lines.reverse()
    return lines


class UnreadText(NamedTuple):
    """One unread human message in a turn's burst: its text, whether it is the sender's own words, its msg_id, who sent
    it, the kind of media it carries, if any, the message it replies to and when it was written."""

    text: str
    authored: bool
    msg_id: int | None = None
    sender_id: int | None = None
    media_kind: str | None = None
    reply_to: int | None = None
    at: str | None = None


ACTIVE_BUILD = "('queued', 'running', 'waiting_owner')"  # a build in these holds its project

# The Store's methods live in per-domain mixins. They import this module's helpers, so they come after them.
from dom.store.chats import ChatsMixin  # noqa: E402
from dom.store.messages import MessagesMixin  # noqa: E402
from dom.store.reading import ReadingMixin  # noqa: E402
from dom.store.activity import ActivityMixin  # noqa: E402
from dom.store.tasks import TasksMixin  # noqa: E402
from dom.store.proposals import ProposalsMixin  # noqa: E402
from dom.store.mind import MindMixin  # noqa: E402
from dom.store.started import StartedMixin  # noqa: E402
from dom.store.memory import MemoryMixin  # noqa: E402
from dom.store.jobs import JobsMixin  # noqa: E402
from dom.store.goals import GoalsMixin  # noqa: E402
from dom.store.credentials import CredentialsMixin  # noqa: E402
from dom.store.questions import QuestionsMixin  # noqa: E402


class Store(
    ChatsMixin,
    MessagesMixin,
    ReadingMixin,
    ActivityMixin,
    TasksMixin,
    ProposalsMixin,
    MindMixin,
    StartedMixin,
    MemoryMixin,
    JobsMixin,
    GoalsMixin,
    CredentialsMixin,
    QuestionsMixin,
):
    @classmethod
    def read_only(cls, home: Path | str, owner_id: int | None) -> Store:
        """A Store that only reads `home`'s state.db: no migration, no snapshot, no write of any kind (the database is
        opened with SQLite's read-only mode). Raises FileNotFoundError when there is no database, OutdatedDatabase when
        it is older than this release. Only the reading methods work on it."""
        store = cls.__new__(cls)
        store.home = Path(home)
        store.owner_id = owner_id
        store._chat_revocations = {}
        store.db_path = store.home / "state.db"
        if not store.db_path.is_file():
            raise FileNotFoundError(f"no database at {store.db_path}")
        conn = sqlite3.connect(f"{store.db_path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < TARGET_VERSION:
                raise OutdatedDatabase(version, TARGET_VERSION)
            conn.execute("PRAGMA busy_timeout=5000")
        except BaseException:
            conn.close()
            raise
        conn.row_factory = sqlite3.Row
        store._lock = threading.RLock()
        store._conn = conn
        store.vec_ok = False
        return store

    def __init__(self, home: Path | str, owner_id: int | None) -> None:
        self.home = Path(home)
        self.owner_id = owner_id
        self._chat_revocations: dict[str, int] = {}
        self.db_path = self.home / "state.db"
        migrate_database(self.db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.vec_ok = self._load_vec()
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        # An older build (a rollback) knows nothing of `mind`, so it can forget a chat and leave that chat's items here:
        # drop them before anything reads the list.
        if self._conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'mind'").fetchone():
            self._conn.execute(
                "DELETE FROM mind WHERE NOT EXISTS "
                "(SELECT 1 FROM chats c WHERE c.chat_id = CAST(mind.source_chat_id AS TEXT))"
            )
        if owner_id is not None:
            self._conn.execute(
                "UPDATE chats SET authorization_status = 'approved' "
                "WHERE chat_id = ? AND authorization_status = 'pending_approval'",
                (str(owner_id),),
            )
        self._move_migrated_rows()

    def _load_vec(self) -> bool:
        """Load sqlite-vec for meaning search. A build without extension support or the wheel must never keep the bot
        from starting: the index then serves keywords only."""
        try:
            if sqlite_vec is None:
                raise ImportError("sqlite-vec is not installed")
            self._conn.enable_load_extension(True)
            try:
                sqlite_vec.load(self._conn)
            finally:
                self._conn.enable_load_extension(False)
            return True
        except (ImportError, AttributeError, sqlite3.Error, OSError) as exc:
            log.warning("sqlite-vec did not load (%s); meaning search will use keywords", exc)
            return False

    @staticmethod
    def drop_knowledge_messages(conn: sqlite3.Connection, where: str, params: tuple, *, redo: bool = False) -> None:
        """Take message facts out of the search index in the transaction that edits or removes their messages.
        `redo` queues the messages for the next index refresh (an edit); a removal leaves nothing to redo."""
        ids = [row[0] for row in conn.execute(
            f"SELECT id FROM messages WHERE {where}", params,
        )]
        for chunk in range(0, len(ids), 500):
            marks = ",".join("?" * len(ids[chunk:chunk + 500]))
            conn.execute(f"DELETE FROM knowledge_facts WHERE message_id IN ({marks})", ids[chunk:chunk + 500])
            if redo:
                conn.executemany(
                    "INSERT OR IGNORE INTO knowledge_dirty_messages(message_id) VALUES (?)",
                    [(i,) for i in ids[chunk:chunk + 500]],
                )
            else:
                conn.execute(f"DELETE FROM knowledge_dirty_messages WHERE message_id IN ({marks})", ids[chunk:chunk + 500])
        Store.prune_knowledge_entities(conn)

    @staticmethod
    def prune_knowledge_entities(conn: sqlite3.Connection) -> None:
        conn.execute(
            "DELETE FROM knowledge_entities WHERE NOT EXISTS "
            "(SELECT 1 FROM knowledge_fact_entities WHERE entity_id = knowledge_entities.id)"
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- scopes -----------------------------------------------------------

    def _is_owner_chat(self, chat_id: int | str) -> bool:
        """The owner's DM: a private (positive) chat whose id is the owner's user id."""
        chat_id = str(chat_id)
        return self.owner_id is not None and chat_id == str(self.owner_id) and not chat_id.startswith("-")

    def scope_for(self, chat_id: int | str, chat_type: str) -> Scope:
        """What a chat may see. The chat decides, never the sender: the owner inside a group is `group`."""
        if chat_type != "private":
            return "group"
        return "owner_dm" if self._is_owner_chat(chat_id) else "friend_dm"

    def visibility_for(self, chat_id: int | str) -> str:
        """The messages.visibility_scope value for rows recorded in this chat."""
        return VISIBILITY_OWNER_PRIVATE if self._is_owner_chat(chat_id) else f"chat:{chat_id}"

    def may_read(self, chat_id: int | str, message: StoredMessage) -> bool:
        """Whether a turn in `chat_id` may read `message`: the owner's private scopes read only in his DM."""
        return self._is_owner_chat(chat_id) or message.visibility_scope not in _PRIVATE_SCOPES

    async def set_owner(self, owner_id: int) -> None:
        """Make `owner_id` the owner of this running store; their DM is approved from now on."""
        await self._run(self._set_owner, owner_id)

    def _set_owner(self, owner_id: int) -> None:
        with self._tx() as conn:
            self.owner_id = owner_id
            self._ensure_chat(conn, str(owner_id))
            conn.execute(
                "UPDATE chats SET authorization_status = 'approved', updated_at = ? WHERE chat_id = ?",
                (_now(), str(owner_id)),
            )

    # ---- plumbing ---------------------------------------------------------

    async def _run(self, fn: Callable[..., T], *args: Any) -> T:
        from dom import turn_log

        trace = turn_log.current()

        def locked() -> T:
            with self._lock:
                if trace is not None and trace.kind == "turn" and not trace.sealed:
                    trace.store_operations += 1
                return fn(*args)

        return await asyncio.to_thread(locked)

    async def _one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> dict[str, Any] | None:
        """One `_run` call: the first row of a single SELECT as a dict, or None."""
        def read() -> dict[str, Any] | None:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

        return await self._run(read)

    async def _all(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> list[dict[str, Any]]:
        """One `_run` call: every row of a single SELECT as dicts."""
        return await self._run(lambda: [dict(row) for row in self._conn.execute(sql, params)])

    async def pac_tx(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run `fn(conn, *args)` in one BEGIN IMMEDIATE transaction: the Protected Active Context commit path."""
        def run() -> T:
            with self._tx() as conn:
                return fn(conn, *args, **kwargs)

        return await self._run(run)

    async def pac_read(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run `fn(conn, *args)` to read PAC rows, under the store's lock and outside any transaction."""
        return await self._run(lambda: fn(self._conn, *args, **kwargs))

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _append_transcript(self, chat_id: str, event_type: str, **fields: Any) -> None:
        path = self.home / "transcripts" / f"{chat_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        event = {
            "event_type": event_type,
            "event_id": uuid.uuid4().hex[:8],
            "chat_id": chat_id,
            "timestamp": _now(),
            **fields,
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def _ensure_chat(self, conn: sqlite3.Connection, chat_id: str, scope: str | None = None) -> None:
        conn.execute(
            "INSERT INTO chats (chat_id, chat_type, visibility_scope, authorization_status, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(chat_id) DO NOTHING",
            (chat_id, "group" if chat_id.startswith("-") else "private",
             scope or self.visibility_for(chat_id),
             "approved" if self._is_owner_chat(chat_id) else "pending_approval", _now()),
        )

    def _get_message(self, chat_id: str, msg_id: int) -> sqlite3.Row | None:
        return self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages "
            "WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0 ORDER BY id DESC LIMIT 1",
            (chat_id, msg_id),
        ).fetchone()
