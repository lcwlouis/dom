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
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Iterator, NamedTuple, TypeVar
from xml.sax.saxutils import escape, quoteattr

from dom import allowances
from dom.active_context import control
from dom.deletion import hash_matches, stamp_matches
from dom.projects import OWN_CONTAINER
from dom import public_id as opaque
from dom.style import BASELINE, TURN_GAP, Line, RoomStyle, measure_room
from dom.models import (
    VISIBILITY_OWNER_PRIVATE,
    VISIBILITY_PUBLIC,
    PersonIdentity,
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
        conn.execute("DELETE FROM menu_cards WHERE chat_id = ?", (chat_id,))
        conn.execute("UPDATE cross_chat SET sent_msg_id = NULL WHERE target_chat_id = ?", (chat_id,))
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


def _reset_markers(conn: sqlite3.Connection, chat_id: str, now: str) -> None:
    replied = (
        "SELECT COALESCE(MAX(msg_id), 0) FROM messages WHERE chat_id = ? AND role = 'assistant' AND msg_id > 0"
    )
    conn.execute("UPDATE chats SET memory_cursor_msg_id = 0 WHERE chat_id = ?", (chat_id,))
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


def migrate_database(db_path: Path) -> int:
    """Bring ``db_path`` up to ``TARGET_VERSION``; returns the final ``user_version``.

    Before the first pending migration, a consistent snapshot is written to
    ``<db>.v{current_version}.bak`` (never overwriting an existing snapshot).
    Each migration runs in one transaction, so a failure leaves the DB at the previous version.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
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
            bak_path = db_path.with_name(f"{db_path.name}.v{current}.bak")
            if not bak_path.exists():
                tmp_path = bak_path.with_name(f"{bak_path.name}.{uuid.uuid4().hex}.tmp")
                try:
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
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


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
    media_notes: dict[int, str] | None = None,
) -> RenderedWindow:
    """The window as the prompt carries it: messages flagged `prompt_hidden` (dom.window) are left out, and a reply to
    one of them quotes its start. `format_chat_window_xml` keeps them, for readers other than the chat model."""
    hidden = {m.msg_id: m for m in messages if m.prompt_hidden and m.msg_id is not None}
    shown = [m for m in messages if not m.prompt_hidden]
    lines = _chat_window_lines(chat_id, shown, tz, owner_id=owner_id, media_notes=media_notes, hidden=hidden)
    cuts, end = [], -1
    for line in lines[:-1]:  # all but the closing tag
        end += len(line) + 1
        cuts.append(end)
    return RenderedWindow("\n".join(lines), tuple(cuts))


def format_chat_window_xml(
    chat_id: str, messages: list[StoredMessage], tz: tzinfo | None = None, *, owner_id: int | None = None,
    media_notes: dict[int, str] | None = None,
) -> str:
    return "\n".join(_chat_window_lines(chat_id, messages, tz, owner_id=owner_id, media_notes=media_notes))


def _chat_window_lines(
    chat_id: str, messages: list[StoredMessage], tz: tzinfo | None = None, *, owner_id: int | None = None,
    media_notes: dict[int, str] | None = None, hidden: dict[int, StoredMessage] | None = None,
) -> list[str]:
    """Render messages as ``<chat_window>`` XML, one line each. ``previous_seen_text`` is shown only when
    Dom actually saw the original before it was edited. With ``tz``, times are local. With ``owner_id``, the
    owner's own messages carry ``owner="true"``, so Dom knows him in a group without his private profile.
    ``media_notes`` (msg id to text) fills the ``<media>`` tag of a message that has no description yet. ``hidden``
    (msg id to message) are Dom's messages left out of this rendering; a reply to one carries ``<replying_to>``."""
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
            emoji_attr = f" emoji={attr(emoji)}" if isinstance(emoji, str) and emoji else ""
            if not isinstance(description, str) and media_notes:
                description = media_notes.get(m.msg_id)
            description = escape(description) if isinstance(description, str) else ""
            # Media Dom sent says so, so a photo that is no longer attached is not taken for someone else's, and
            # theirs not for his. A user's media is told by the msg's own from and name.
            by_attr = ' by="you"' if m.role == "assistant" else ""
            body += f"<media kind={attr(kind)}{by_attr}{emoji_attr}>{description}</media>"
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
    keys = row.keys()
    pac_seen = row["pac_seen"] if "pac_seen" in keys else 0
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
        origin=row["origin"] if "origin" in keys else None,
        authored=bool(row["authored"]) if "authored" in keys else False,
        pac_seen=pac_seen,
        is_command=bool(row["is_command"]) if "is_command" in keys else False,
        forwarded=bool(row["forwarded"]) if "forwarded" in keys else False,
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


def _media_kind(media_json: str | None) -> str | None:
    if not media_json:
        return None
    try:
        kind = json.loads(media_json).get("kind")
    except (ValueError, AttributeError):
        return None
    return kind if isinstance(kind, str) else None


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
        kind = _media_kind(media_json) if media else None
        text = text or ""
        if media_json and text.startswith("["):
            text = ""  # a label like "[sticker]", which nobody typed
        lines.append(Line(who=who, sender=sender, text=text, at=when, chat=str(chat), media=kind))
    lines.reverse()
    return lines


class UnreadText(NamedTuple):
    """One unread human message in a turn's burst: its text, whether it is the sender's own words, its msg_id, who sent
    it and the kind of media it carries, if any."""

    text: str
    authored: bool
    msg_id: int | None = None
    sender_id: int | None = None
    media_kind: str | None = None


ACTIVE_BUILD = "('queued', 'running', 'waiting_owner')"  # a build in these holds its project

class Store:
    @classmethod
    def read_only(cls, home: Path | str, owner_id: int | None) -> Store:
        """A Store that only reads `home`'s state.db: no migration, no snapshot, no write of any kind (the database is
        opened with SQLite's read-only mode). Raises FileNotFoundError when there is no database, OutdatedDatabase when
        it is older than this release. Only the reading methods work on it."""
        store = cls.__new__(cls)
        store.home = Path(home)
        store.owner_id = owner_id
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
        def locked() -> T:
            with self._lock:
                return fn(*args)

        return await asyncio.to_thread(locked)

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

    # ---- chat migrations --------------------------------------------------

    def _resolve_chat_id(self, chat_id: str) -> str:
        """Follow any supergroup migration mapping from `chat_id` to the current chat id."""
        current = str(chat_id)
        seen = {current}
        while True:
            row = self._conn.execute(
                "SELECT new_chat_id FROM chat_migrations WHERE old_chat_id = ?", (current,),
            ).fetchone()
            if row is None:
                return current
            nxt = row[0]
            if nxt in seen:
                return current
            seen.add(nxt)
            current = nxt

    async def chat_id_aliases(self, chat_id: int | str) -> set[str]:
        """A chat's id and every older id that migrated to it (a group that became a supergroup)."""
        return await self._run(self._chat_id_aliases, str(chat_id))

    def _chat_id_aliases(self, chat_id: str) -> set[str]:
        """Return `chat_id` plus any old chat ids that migrated to it (for read-only history search)."""
        canonical = self._resolve_chat_id(chat_id)
        rows = self._conn.execute(
            "SELECT old_chat_id FROM chat_migrations WHERE new_chat_id = ?", (canonical,),
        ).fetchall()
        return {str(chat_id), canonical, *(row[0] for row in rows)}

    async def resolve_chat_id(self, chat_id: int | str) -> str:
        """Return the current chat id for `chat_id`, following any recorded supergroup migration."""
        return await self._run(self._resolve_chat_id, str(chat_id))

    async def migrate_chat(
        self, old_chat_id: int | str, new_chat_id: int | str, *, title: str = "",
    ) -> tuple[str, str]:
        """Record a group -> supergroup alias and carry approval/settings/presence to `new_chat_id` ONLY when
        the destination is new/empty. Never rewrites message history or cursors.

        Returns `(outcome, title)` where outcome is `'migrated'`, `'conflict'`, `'already'`, or `'unknown'`."""
        return await self._run(self._migrate_chat, str(old_chat_id), str(new_chat_id), title)

    def _migrate_chat(self, old_id: str, new_id: str, title: str) -> tuple[str, str]:
        if old_id == new_id:
            return "already", ""
        now = _now()
        with self._tx() as conn:
            existing_map = conn.execute(
                "SELECT new_chat_id FROM chat_migrations WHERE old_chat_id = ?", (old_id,),
            ).fetchone()
            if existing_map is not None:
                return "already", ""

            old_row = conn.execute("SELECT * FROM chats WHERE chat_id = ?", (old_id,)).fetchone()
            if old_row is None:
                return "unknown", ""

            effective_title = title or old_row["title"] or new_id
            new_row = conn.execute("SELECT * FROM chats WHERE chat_id = ?", (new_id,)).fetchone()
            new_has_messages = (
                conn.execute("SELECT 1 FROM messages WHERE chat_id = ? LIMIT 1", (new_id,)).fetchone() is not None
            )
            if new_row is not None or new_has_messages:
                # Destination already exists (approved, pending, or has messages): refuse to merge and leave both intact.
                return "conflict", effective_title

            # Record the alias old -> new (and flatten any chain X -> old to X -> new).
            conn.execute(
                "INSERT INTO chat_migrations (old_chat_id, new_chat_id, migrated_at) VALUES (?, ?, ?)",
                (old_id, new_id, now),
            )
            conn.execute(
                "UPDATE chat_migrations SET new_chat_id = ?, migrated_at = ? WHERE new_chat_id = ? AND old_chat_id != ?",
                (new_id, now, old_id, new_id),
            )

            # Create the new supergroup row carrying approval, settings, and presence, with a fresh window and cursors.
            new_scope = self.visibility_for(new_id)
            conn.execute(
                """
                INSERT INTO chats (
                    chat_id, chat_type, visibility_scope, is_sleeping, sleep_until,
                    is_offline, offline_until, online_until, last_read_msg_id, updated_at,
                    authorization_status, title, invited_by_handle, approval_prompt_sent,
                    traits_json, bot_depth, memory_cursor_msg_id, preset, group_no_answer_at,
                    pac_on, pac_on_at, pac_members
                ) VALUES (?, 'supergroup', ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                """,
                (
                    new_id, new_scope, old_row["is_sleeping"], old_row["sleep_until"],
                    old_row["is_offline"], old_row["offline_until"], old_row["online_until"], now,
                    old_row["authorization_status"], effective_title, old_row["invited_by_handle"],
                    old_row["approval_prompt_sent"], old_row["traits_json"], old_row["preset"],
                    old_row["group_no_answer_at"], old_row["pac_on"], old_row["pac_on_at"], old_row["pac_members"],
                ),
            )
            self._migrate_pac(conn, old_id, new_id, now)
            # Mark the old group row left so background polling and approved chat lists follow the supergroup,
            # while leaving old messages, cursors, and in-flight work on the old id completely untouched.
            conn.execute(
                "UPDATE chats SET authorization_status = 'left', updated_at = ? WHERE chat_id = ?",
                (now, old_id),
            )
            self._rekey_cross_chat(conn, int(old_id), int(new_id), effective_title)
            conn.execute("UPDATE mind SET source_chat_id = ? WHERE source_chat_id = ?", (int(new_id), int(old_id)))
            conn.execute("UPDATE mind SET target_chat_id = ? WHERE target_chat_id = ?", (int(new_id), int(old_id)))
            for table in ("video_fetches", "video_watched"):  # today's limit and what was watched follow the group
                conn.execute(f"UPDATE OR REPLACE {table} SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))
            # Seed the new supergroup history with one event line noting the upgrade.
            self._insert_message(
                conn,
                StoredMessage(
                    chat_id=new_id,
                    role="event",
                    visibility_scope=new_scope,
                    text=f"This group was upgraded to a supergroup (previous chat ID {old_id}).",
                    created_at=now,
                ),
            )

        self._append_transcript(new_id, "chat_migrated", old_chat_id=old_id, new_chat_id=new_id)
        return "migrated", effective_title

    @staticmethod
    def _migrate_pac(conn: sqlite3.Connection, old_id: str, new_id: str, now: str) -> None:
        """Retarget activity sharing's rows from the old chat id to the supergroup's, in the migration's transaction
        (PAC §8). Reply links key on messages.id, which a migration doesn't change; the old id's open learning cards
        are dismissed."""
        old_key, new_key = f"chat:{old_id}", f"chat:{new_id}"
        conn.execute("UPDATE chats SET pac_on = 0 WHERE chat_id = ?", (old_id,))
        conn.execute("UPDATE OR REPLACE pac_slots SET target = ? WHERE target = ?", (new_key, old_key))
        conn.execute("UPDATE OR REPLACE pac_levels SET audience = ? WHERE audience = ?", (new_key, old_key))
        for row in conn.execute(
            "SELECT proposal_id FROM pac_evidence WHERE chat_id = ? AND proposal_id IS NOT NULL", (int(old_id),),
        ).fetchall():
            conn.execute("UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ? AND status = 'pending'",
                         (now, row[0]))
        conn.execute("UPDATE OR REPLACE pac_evidence SET chat_id = ?, proposal_id = NULL WHERE chat_id = ?",
                     (int(new_id), int(old_id)))
        conn.execute("UPDATE OR REPLACE pac_card_state SET chat_id = ? WHERE chat_id = ?", (int(new_id), int(old_id)))
        conn.execute("UPDATE OR REPLACE pac_views SET chat_id = ? WHERE chat_id = ?", (int(new_id), int(old_id)))
        conn.execute("UPDATE pac_heard SET chat_id = ? WHERE chat_id = ?", (int(new_id), int(old_id)))

    # ---- chat authorization and pending turns ----------------------------

    async def is_chat_approved(self, chat_id: int | str) -> bool:
        """Read-only: unlike get_chat_auth_status, never creates a row for an unknown chat."""
        return await self._run(self._is_chat_approved, str(chat_id))

    def _is_chat_approved(self, chat_id: str) -> bool:
        row = self._conn.execute("SELECT authorization_status FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return self._is_owner_chat(chat_id) if row is None else row["authorization_status"] == "approved"

    async def get_chat_auth_status(self, chat_id: str) -> dict[str, Any]:
        return await self._run(self._get_chat_auth_status, str(chat_id))

    def _get_chat_auth_status(self, chat_id: str) -> dict[str, Any]:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            return self._read_chat_auth(conn, chat_id)

    def _read_chat_auth(self, conn: sqlite3.Connection, chat_id: str) -> dict[str, Any]:
        row = dict(conn.execute(
            f"SELECT {_CHAT_AUTH_COLUMNS} FROM chats WHERE chat_id = ?", (chat_id,)
        ).fetchone())
        row["approval_prompt_sent"] = bool(row["approval_prompt_sent"])
        return row

    async def set_chat_auth_status(
        self,
        chat_id: str,
        status: str,
        *,
        title: str | None = None,
        invited_by_handle: str | None = None,
        approval_prompt_sent: bool | None = None,
    ) -> dict[str, Any]:
        if status not in _CHAT_AUTH_STATUSES:
            raise ValueError(f"Unknown chat authorization status: {status!r}")
        return await self._run(
            self._set_chat_auth_status, str(chat_id), status, title, invited_by_handle, approval_prompt_sent
        )

    def _set_chat_auth_status(
        self, chat_id: str, status: str, title: str | None, invited_by_handle: str | None,
        approval_prompt_sent: bool | None,
    ) -> dict[str, Any]:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            conn.execute(
                """
                UPDATE chats SET authorization_status = ?, title = COALESCE(?, title),
                    invited_by_handle = COALESCE(?, invited_by_handle),
                    approval_prompt_sent = COALESCE(?, approval_prompt_sent), updated_at = ?
                WHERE chat_id = ?
                """,
                (status, title, invited_by_handle, approval_prompt_sent, now := _now(), chat_id),
            )
            if status != "approved":
                # Unapproving, leaving, blocking or returning a chat to pending turns its activity sharing off in the
                # same transaction, as a withdrawal like the owner's own turning off (PAC §2; owner decision Q1).
                control.chat_off(conn, int(chat_id), "unapproved", datetime.fromisoformat(now), None)
            return self._read_chat_auth(conn, chat_id)

    async def set_chat_title(self, chat_id: int | str, title: str) -> None:
        """Keep a known chat's title current (titles change, and imported chats arrive without one).
        Never creates a row."""
        if title:
            await self._run(self._set_chat_title, str(chat_id), title)

    def _set_chat_title(self, chat_id: str, title: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE chats SET title = ? WHERE chat_id = ? AND title IS NOT ?", (title, chat_id, title)
            )

    async def adopt_chat_title(self, chat_id: str, title: str, key: str, entry: str) -> None:
        """Keep a title looked up from Telegram, but never over one that is already there: a live message may have
        written the chat's real title while the lookup was out. A chat with a row gets it only while its title is empty;
        one with no row gets `entry` under the kv `key`, unless that already holds a title."""
        await self._run(self._adopt_chat_title, str(chat_id), title, key, entry)

    def _adopt_chat_title(self, chat_id: str, title: str, key: str, entry: str) -> None:
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM chats WHERE chat_id = ?", (chat_id,)).fetchone() is not None:
                conn.execute(
                    "UPDATE chats SET title = ? WHERE chat_id = ? AND (title IS NULL OR TRIM(title) = '')", (title, chat_id),
                )
                return
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            try:
                held = json.loads(row[0]) if row is not None else {}
            except ValueError:
                held = {}
            if not (isinstance(held, dict) and held.get("title")):
                self._write_kv(conn, {key: entry})

    async def note_pending_chat(self, chat_id: str, title: str, invited_by: str) -> None:
        """Remember who asked and what the chat is called. Never touches the authorization status."""
        await self._run(self._note_pending_chat, str(chat_id), title, invited_by)

    def _note_pending_chat(self, chat_id: str, title: str, invited_by: str) -> None:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            conn.execute(
                "UPDATE chats SET title = ?, invited_by_handle = ?, updated_at = ? "
                "WHERE chat_id = ? AND authorization_status = 'pending_approval'",
                (title, invited_by, _now(), chat_id),
            )

    async def list_pending_chats(self) -> list[dict[str, Any]]:
        return await self._run(self._list_pending_chats)

    def _list_pending_chats(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT c.chat_id, c.title, c.invited_by_handle, (SELECT m.text FROM messages m WHERE m.chat_id = c.chat_id "
            "AND m.role = 'user' AND m.text IS NOT NULL AND m.text != '' ORDER BY m.id LIMIT 1) AS first_text FROM chats c "
            "WHERE c.authorization_status = 'pending_approval' AND c.reachable = 1 AND c.hidden = 0 ORDER BY c.chat_id"
        )]

    async def release_approval_prompt(self, chat_id: int | str) -> None:
        """Allow the owner prompt to be sent again after a definite delivery failure."""
        await self._run(self._release_approval_prompt, str(chat_id))

    def _release_approval_prompt(self, chat_id: str) -> None:
        self._conn.execute(
            "UPDATE chats SET approval_prompt_sent = 0 WHERE chat_id = ? AND authorization_status = 'pending_approval'",
            (chat_id,),
        )

    async def resolve_pending_chat(self, chat_id: str, status: str) -> dict[str, Any] | None:
        """Decide a chat only if it is still pending_approval. None means it was already decided."""
        if status not in _CHAT_AUTH_STATUSES:
            raise ValueError(f"Unknown chat authorization status: {status!r}")
        return await self._run(self._resolve_pending_chat, str(chat_id), status)

    def _resolve_pending_chat(self, chat_id: str, status: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE chats SET authorization_status = ?, updated_at = ? "
                "WHERE chat_id = ? AND authorization_status = 'pending_approval'",
                (status, _now(), chat_id),
            )
            return self._read_chat_auth(conn, chat_id) if cur.rowcount == 1 else None

    async def claim_approval_prompt(self, chat_id: int | str) -> bool:
        """Atomically mark the owner prompt as sent. True for exactly one caller per pending chat."""
        return await self._run(self._claim_approval_prompt, str(chat_id))

    def _claim_approval_prompt(self, chat_id: str) -> bool:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            cur = conn.execute(
                "UPDATE chats SET approval_prompt_sent = 1, updated_at = ? WHERE chat_id = ? "
                "AND approval_prompt_sent = 0 AND authorization_status = 'pending_approval'",
                (_now(), chat_id),
            )
            return cur.rowcount == 1

    async def list_chats(self, status: str | None = None) -> list[dict[str, Any]]:
        return await self._run(self._list_chats, status)

    def _list_chats(self, status: str | None) -> list[dict[str, Any]]:
        sql = (
            "SELECT chat_id, chat_type, authorization_status, title, preset, is_sleeping, is_offline, last_read_msg_id, "
            "reachable, unreachable_reason, unreachable_at, hidden, updated_at "
            "FROM chats"
        )
        params = ()
        if status is not None:
            sql += " WHERE authorization_status = ?"
            params = (status,)
        chats = [dict(row) for row in self._conn.execute(sql + " ORDER BY chat_id", params)]
        for chat in chats:
            chat["is_sleeping"] = bool(chat["is_sleeping"])
            chat["is_offline"] = bool(chat["is_offline"])
            chat["reachable"] = bool(chat["reachable"])
            chat["hidden"] = bool(chat["hidden"])
        return chats

    async def list_reachability_targets(self) -> list[dict[str, Any]]:
        """Every chat Dom lists as current (approved, pending_approval, ignored) that has not been hidden."""
        return await self._run(self._list_reachability_targets)

    def _list_reachability_targets(self) -> list[dict[str, Any]]:
        rows = [dict(row) for row in self._conn.execute(
            "SELECT chat_id, chat_type, authorization_status, title, reachable FROM chats "
            "WHERE authorization_status IN ('approved', 'pending_approval', 'ignored') AND hidden = 0 "
            "ORDER BY chat_id"
        )]
        for row in rows:
            row["reachable"] = bool(row["reachable"])
        return rows

    async def set_chat_reachable(self, chat_id: int | str, reachable: bool, reason: str = "") -> bool:
        """Mark a known chat reachable or not, keeping its prior authorization_status for restore."""
        return await self._run(self._set_chat_reachable, str(chat_id), reachable, reason)

    def _set_chat_reachable(self, chat_id: str, reachable: bool, reason: str) -> bool:
        now = _now()
        with self._tx() as conn:
            if reachable:
                cur = conn.execute(
                    "UPDATE chats SET reachable = 1, unreachable_reason = '', unreachable_at = NULL, "
                    "hidden = 0, updated_at = ? WHERE chat_id = ? AND (reachable = 0 OR hidden = 1)",
                    (now, chat_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE chats SET reachable = 0, unreachable_reason = ?, "
                    "unreachable_at = COALESCE(unreachable_at, ?), updated_at = ? WHERE chat_id = ?",
                    (reason[:160], now, now, chat_id),
                )
            return cur.rowcount == 1

    async def list_unreachable_chats(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        """Chats the current bot can no longer reach, with their prior status and last activity."""
        return await self._run(self._list_unreachable_chats, include_hidden)

    def _list_unreachable_chats(self, include_hidden: bool) -> list[dict[str, Any]]:
        where = "c.reachable = 0" + ("" if include_hidden else " AND c.hidden = 0")
        rows = [dict(row) for row in self._conn.execute(
            "SELECT c.chat_id, c.chat_type, c.authorization_status, c.title, c.unreachable_reason, "
            "c.unreachable_at, c.hidden, "
            "COALESCE((SELECT MAX(created_at) FROM messages m WHERE m.chat_id = c.chat_id), c.updated_at) "
            "AS last_activity, "
            "(SELECT sender_name FROM messages m WHERE m.chat_id = c.chat_id AND m.is_bot = 0 "
            "AND m.sender_name != '' ORDER BY m.id DESC LIMIT 1) AS peer_name "
            f"FROM chats c WHERE {where}"
        )]
        for row in rows:
            row["hidden"] = bool(row["hidden"])
        rows.sort(key=lambda chat: chat["last_activity"] or "", reverse=True)
        return rows

    async def hide_chat(self, chat_id: int | str, hidden: bool = True) -> bool:
        """Hide (or unhide) a non-owner chat from dashboard and Telegram lists while keeping its history."""
        return await self._run(self._hide_chat, str(chat_id), hidden)

    def _hide_chat(self, chat_id: str, hidden: bool) -> bool:
        if self._is_owner_chat(chat_id):
            return False
        with self._tx() as conn:
            # Only chats the bot can no longer reach (or has left) may be hidden; restoring is always allowed.
            cur = conn.execute(
                "UPDATE chats SET hidden = ?, updated_at = ? WHERE chat_id = ?"
                + (" AND (reachable = 0 OR authorization_status = 'left')" if hidden else ""),
                (int(hidden), _now(), chat_id),
            )
            return cur.rowcount == 1

    async def forget_chat(self, chat_id: int | str, *, delete_history: bool = False) -> bool:
        """Remove a non-owner chat from Dom's chat lists. Keeps message history searchable by the owner
        unless `delete_history` is True."""
        return await self._run(self._forget_chat, str(chat_id), delete_history)

    def _forget_chat(self, chat_id: str, delete_history: bool) -> bool:
        if self._is_owner_chat(chat_id):
            return False
        with self._tx() as conn:
            aliases = sorted(self._chat_id_aliases(chat_id))
            cur = conn.execute(
                "DELETE FROM chats WHERE chat_id = ? AND (reachable = 0 OR authorization_status = 'left')", (chat_id,),
            )
            if cur.rowcount == 0:
                return False
            conn.execute("DELETE FROM pending_turns WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM chat_topic_reads WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM booking_offers WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM video_watched WHERE chat_id = ?", (chat_id,))
            # Plugin pages: the chat's storage partitions and shares go with it, under every id it had.
            chats = ",".join("?" * len(aliases))
            conn.execute(f"DELETE FROM plugin_chat_storage WHERE chat_id IN ({chats})", aliases)
            conn.execute(f"DELETE FROM plugin_shares WHERE chat_id IN ({chats})", aliases)
            conn.execute(f"DELETE FROM plugin_uploads WHERE chat_id IN ({chats})", aliases)  # files: uploads.sweep
            # Activity sharing: the chat's heard rows and their reply links go; masked replies stay masked (PAC §8).
            ids = [int(a) for a in aliases if re.fullmatch(r"-?\d+", a)]
            if ids:
                marks = ",".join("?" * len(ids))
                conn.execute(
                    f"DELETE FROM pac_reply_heard WHERE heard_id IN (SELECT id FROM pac_heard WHERE chat_id IN ({marks}))",
                    ids,
                )
                conn.execute(f"DELETE FROM pac_heard WHERE chat_id IN ({marks})", ids)
                conn.execute(  # what Dom noted about the chat, or meant to carry into it, goes with it
                    f"DELETE FROM mind WHERE source_chat_id IN ({marks}) OR target_chat_id IN ({marks})", (*ids, *ids),
                )
                conn.execute(f"DELETE FROM pac_views WHERE chat_id IN ({marks})", ids)
                conn.execute(f"DELETE FROM pac_evidence WHERE chat_id IN ({marks})", ids)
                conn.execute(f"DELETE FROM pac_card_state WHERE chat_id IN ({marks})", ids)
                conn.execute(
                    f"DELETE FROM pac_levels WHERE audience IN ({','.join('?' * len(ids))})", [f"chat:{i}" for i in ids],
                )
                conn.execute(
                    "DELETE FROM pac_history WHERE ended_at IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM pac_heard h WHERE h.history_id = pac_history.id)",
                )
            if delete_history:
                marks = ",".join("?" * len(aliases))
                self.drop_knowledge_messages(conn, f"chat_id IN ({marks})", tuple(aliases))
                conn.execute(f"DELETE FROM messages WHERE chat_id IN ({marks})", aliases)
                conn.execute(f"DELETE FROM side_threads WHERE chat_id IN ({marks})", aliases)
                conn.execute(
                    f"DELETE FROM chat_migrations WHERE old_chat_id IN ({marks}) OR new_chat_id IN ({marks})",
                    (*aliases, *aliases),
                )
        if delete_history:
            for alias in aliases:
                if re.fullmatch(r"-?\d+", alias):
                    (self.home / "transcripts" / f"{alias}.jsonl").unlink(missing_ok=True)
        return True

    async def get_chat_personality(self, chat_id: int | str) -> tuple[str, str]:
        return await self._run(self._get_chat_personality, str(chat_id))

    def _get_chat_personality(self, chat_id: str) -> tuple[str, str]:
        row = self._conn.execute("SELECT preset, traits_json FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return (row["preset"], row["traits_json"]) if row is not None else ("", "{}")

    async def set_chat_preset(self, chat_id: int | str, preset: str) -> bool:
        return await self._run(self._set_chat_preset, str(chat_id), preset)

    def _set_chat_preset(self, chat_id: str, preset: str) -> bool:
        return self._conn.execute(
            "UPDATE chats SET preset = ?, updated_at = ? WHERE chat_id = ? AND authorization_status = 'approved'",
            (preset, _now(), chat_id),
        ).rowcount == 1

    async def set_chat_traits(self, chat_id: int | str, traits: dict[str, float]) -> bool:
        return await self._run(self._set_chat_traits, str(chat_id), traits)

    def _set_chat_traits(self, chat_id: str, traits: dict[str, float]) -> bool:
        return self._conn.execute(
            "UPDATE chats SET traits_json = ?, updated_at = ? WHERE chat_id = ? AND authorization_status = 'approved'",
            (json.dumps(traits), _now(), chat_id),
        ).rowcount == 1

    async def opener_candidates(
        self, owner_id: int, after: str, limit: int, *, groups: bool, friends: bool,
    ) -> list[dict[str, Any]]:
        """A page of approved non-owner chats in stable chat-id order."""
        return await self._run(self._opener_candidates, str(owner_id), after, limit, groups, friends)

    def _opener_candidates(self, owner: str, after: str, limit: int, groups: bool, friends: bool) -> list[dict[str, Any]]:
        return [dict(row) for row in self._conn.execute(
            "SELECT chat_id, chat_type FROM chats WHERE chat_id > ? AND chat_id != ? "
            "AND authorization_status = 'approved' AND reachable = 1 AND hidden = 0 "
            "AND ((? AND chat_type IN ('group', 'supergroup')) OR (? AND chat_type = 'private')) "
            "ORDER BY chat_id LIMIT ?",
            (after, owner, groups, friends, limit),
        )]

    async def list_approved_chats(self) -> list[dict[str, Any]]:
        """Read-only (never creates a row): every approved, reachable chat with its presence columns, when it last
        saw a message and, for private chats, the other person's name. The owner's DM always comes first."""
        return await self._run(self._list_approved_chats)

    def _list_approved_chats(self) -> list[dict[str, Any]]:
        columns = ", ".join(f"c.{name}" for name in _PRESENCE_COLUMNS)
        chats = [dict(row) for row in self._conn.execute(
            f"SELECT c.chat_id, c.title, {columns}, "
            "COALESCE((SELECT MAX(created_at) FROM messages m WHERE m.chat_id = c.chat_id), c.updated_at) "
            "AS last_activity, "
            "(SELECT sender_name FROM messages m WHERE m.chat_id = c.chat_id AND m.is_bot = 0 "
            "AND m.sender_name != '' ORDER BY m.id DESC LIMIT 1) AS peer_name "
            "FROM chats c WHERE c.authorization_status = 'approved' AND c.reachable = 1 AND c.hidden = 0"
        )]
        chats.sort(key=lambda chat: chat["last_activity"] or "", reverse=True)
        chats.sort(key=lambda chat: not self._is_owner_chat(chat["chat_id"]))
        if self.owner_id is not None and not any(self._is_owner_chat(c["chat_id"]) for c in chats):
            owner_row = self._conn.execute("SELECT 1 FROM chats WHERE chat_id = ?", (str(self.owner_id),)).fetchone()
            if owner_row is None:
                chats.insert(0, {  # approved by definition, but they have not written yet
                    "chat_id": str(self.owner_id), "title": "", "is_sleeping": 0, "sleep_until": None,
                    "is_offline": 0, "offline_until": None, "online_until": None, "last_activity": None, "peer_name": None,
                })
        return chats

    async def get_presence(self, chat_id: int | str) -> dict[str, Any]:
        return await self._run(self._get_presence, str(chat_id))

    def _get_presence(self, chat_id: str) -> dict[str, Any]:
        self._ensure_chat(self._conn, chat_id)
        columns = ", ".join(_PRESENCE_COLUMNS)
        return dict(self._conn.execute(f"SELECT {columns} FROM chats WHERE chat_id = ?", (chat_id,)).fetchone())

    async def set_presence(
        self, chat_id: int | str, *, observed_at: datetime | None = None, start_session: bool = False, **cols: Any,
    ) -> None:
        if cols.keys() - set(_PRESENCE_COLUMNS):
            raise ValueError("unknown presence column")
        if cols:
            await self._run(self._set_presence, str(chat_id), cols, observed_at, start_session)

    def _set_presence(
        self, chat_id: str, cols: dict[str, Any], observed_at: datetime | None, start_session: bool,
    ) -> None:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            if observed_at is not None and "online_until" in cols:
                self._record_online_session(conn, chat_id, observed_at, cols["online_until"], start_session)
            assignments = ", ".join(f"{col} = ?" for col in cols)
            conn.execute(
                f"UPDATE chats SET {assignments}, updated_at = ? WHERE chat_id = ?",
                (*cols.values(), _now(), chat_id),
            )

    @staticmethod
    def _record_online_session(
        conn: sqlite3.Connection, chat_id: str, observed_at: datetime, deadline: str | None, start_session: bool,
    ) -> None:
        at = observed_at.astimezone(timezone.utc).isoformat()
        ends = datetime.fromisoformat(deadline).astimezone(timezone.utc).isoformat() if deadline else None
        previous = conn.execute("SELECT online_until FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()[0]
        try:
            previous = datetime.fromisoformat(previous) if previous else None
        except ValueError:
            previous = None  # some older stores have no usable presence deadline
        if previous is not None:
            if previous.tzinfo is None:
                previous = previous.replace(tzinfo=timezone.utc)
            previous = previous.astimezone(timezone.utc).isoformat()
            if ends is not None and not start_session:
                new_end = ends
            else:
                new_end = min(previous, at)
            conn.execute(
                "UPDATE online_sessions SET ends_at = MAX(started_at, ?) WHERE id = "
                "(SELECT id FROM online_sessions WHERE chat_id = ? AND ends_at = ? ORDER BY id DESC LIMIT 1)",
                (new_end, chat_id, previous),
            )
        if start_session and ends is not None and ends > at:
            conn.execute(
                "INSERT INTO online_sessions (chat_id, started_at, ends_at) VALUES (?, ?, ?)",
                (chat_id, at, ends),
            )

    async def online_sessions(
        self, start: datetime, end: datetime, *, chat_id: int | None = None,
    ) -> list[tuple[datetime, datetime]]:
        bounds = (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())
        scope = " AND chat_id = ?" if chat_id is not None else ""
        rows = await self._run(lambda: self._conn.execute(
            "SELECT started_at, ends_at FROM online_sessions WHERE ends_at > ? AND started_at < ?"
            f"{scope} ORDER BY started_at",
            (*bounds, str(chat_id)) if chat_id is not None else bounds,
        ).fetchall())
        return [(datetime.fromisoformat(row[0]), datetime.fromisoformat(row[1])) for row in rows]

    async def enqueue_pending_turn(self, chat_id: str, msg_id: int | None) -> None:
        await self._run(self._enqueue_pending_turn, str(chat_id), msg_id)

    def _enqueue_pending_turn(self, chat_id: str, msg_id: int | None) -> None:
        self._conn.execute(
            """
            INSERT INTO pending_turns (chat_id, first_queued_msg_id, last_queued_msg_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                first_queued_msg_id = COALESCE(
                    MIN(pending_turns.first_queued_msg_id, excluded.first_queued_msg_id),
                    pending_turns.first_queued_msg_id, excluded.first_queued_msg_id
                ),
                last_queued_msg_id = COALESCE(
                    MAX(pending_turns.last_queued_msg_id, excluded.last_queued_msg_id),
                    pending_turns.last_queued_msg_id, excluded.last_queued_msg_id
                ),
                updated_at = excluded.updated_at
            """,
            (chat_id, msg_id, msg_id, _now()),
        )

    async def complete_pending_turn(self, chat_id: str) -> None:
        await self._run(self._complete_pending_turn, str(chat_id))

    def _complete_pending_turn(self, chat_id: str) -> None:
        self._conn.execute("DELETE FROM pending_turns WHERE chat_id = ?", (chat_id,))

    async def record_turn_failure(self, chat_id: str, error: str) -> int:
        """Record a failed attempt. A missing or already completed turn returns zero."""
        return await self._run(self._record_turn_failure, str(chat_id), error)

    def _record_turn_failure(self, chat_id: str, error: str) -> int:
        row = self._conn.execute(
            "UPDATE pending_turns SET attempt_count = attempt_count + 1, last_error = ?, updated_at = ? "
            "WHERE chat_id = ? RETURNING attempt_count",
            (error, _now(), chat_id),
        ).fetchone()
        return row[0] if row is not None else 0

    async def list_pending_turns(self, max_attempts: int = 5) -> list[dict[str, Any]]:
        return await self._run(self._list_pending_turns, max_attempts)

    def _list_pending_turns(self, max_attempts: int) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM pending_turns WHERE attempt_count < ? ORDER BY updated_at, chat_id",
                (max_attempts,),
            )
        ]

    async def get_bot_depth(self, chat_id: int | str) -> int:
        return await self._run(self._get_bot_depth, str(chat_id))

    def _get_bot_depth(self, chat_id: str) -> int:
        row = self._conn.execute("SELECT bot_depth FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row["bot_depth"] if row is not None else 0

    async def advance_bot_depth(self, chat_id: int | str, row_id: int, previous_depth: int) -> bool:
        return await self._run(self._advance_bot_depth, str(chat_id), row_id, previous_depth)

    def _advance_bot_depth(self, chat_id: str, row_id: int, previous_depth: int) -> bool:
        # A human may have reset the depth during triage, even if the numeric value was zero.
        cur = self._conn.execute(
            "UPDATE chats SET bot_depth = bot_depth + 1 WHERE chat_id = ? "
            "AND authorization_status = 'approved' AND bot_depth = ? "
            "AND NOT EXISTS (SELECT 1 FROM messages WHERE chat_id = ? AND id > ? AND role = 'user' AND is_bot = 0)",
            (chat_id, previous_depth, chat_id, row_id),
        )
        return cur.rowcount == 1

    async def has_recent_bot_duplicate(self, msg: StoredMessage, since: datetime) -> bool:
        return await self._run(self._has_recent_bot_duplicate, msg, since.isoformat())

    def _has_recent_bot_duplicate(self, msg: StoredMessage, since: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM messages JOIN chats USING (chat_id) "
            "WHERE messages.chat_id = ? AND messages.id < ? AND sender_user_id = ? AND text = ? AND role = 'user' "
            "AND is_bot = 1 AND is_deleted = 0 AND authorization_status = 'approved' "
            "AND julianday(messages.created_at) > julianday(?) AND julianday(messages.created_at) <= julianday(?) LIMIT 1",
            (msg.chat_id, msg.id, msg.sender_user_id, msg.text, since, msg.created_at),
        ).fetchone() is not None

    # ---- messages ---------------------------------------------------------

    async def record_new_message(self, msg: StoredMessage) -> int:
        return await self._run(self._record_new_message, msg)

    def _record_new_message(self, msg: StoredMessage) -> int:
        with self._tx() as conn:
            if msg.msg_id is not None:
                key = PENDING_ERA + msg.chat_id
                if conn.execute("SELECT 1 FROM kv WHERE key = ?", (key,)).fetchone() is not None:
                    # The first message from the bot this chat changed to: the rows saved so far are the old bot's.
                    begin_eras(conn, {msg.chat_id: (_ALL_ROWS, _now())}, _now())
                    conn.execute("DELETE FROM kv WHERE key = ?", (key,))
                existing = conn.execute(
                    "SELECT id FROM messages WHERE chat_id = ? AND msg_id = ?", (msg.chat_id, msg.msg_id)
                ).fetchone()
                if existing is not None:
                    return existing["id"]
            if not msg.is_command:
                self._ensure_chat(conn, msg.chat_id, msg.visibility_scope)
            row_id = self._insert_message(conn, msg)
            if msg.role == "user" and not msg.is_bot and not msg.is_command:
                conn.execute("UPDATE chats SET bot_depth = 0 WHERE chat_id = ?", (msg.chat_id,))
        self._append_transcript(
            msg.chat_id,
            "message_created",
            visibility_scope=msg.visibility_scope,
            sender_name=msg.sender_name,
            sender_handle=msg.sender_handle,
            sender_user_id=msg.sender_user_id,
            msg_id=msg.msg_id,
            reply_to_msg_id=msg.reply_to_msg_id,
            thread_id=msg.thread_id,
            role=msg.role,
            is_bot=msg.is_bot,
            text=msg.text,
            media_json=msg.media_json,
            message_created_at=msg.created_at,
            **({"origin": msg.origin} if msg.origin else {}),
        )
        return row_id

    async def promote_command_to_message(self, row_id: int, *, media_json: str | None = None) -> None:
        """Turn a pre-recorded command row into a normal authored message when its command no longer applies."""
        def update() -> None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT chat_id, visibility_scope FROM messages WHERE id = ?", (row_id,),
                ).fetchone()
                if row is None:
                    return
                self._ensure_chat(conn, row["chat_id"], row["visibility_scope"])
                if media_json is not None:
                    conn.execute(
                        "UPDATE messages SET is_command = 0, authored = 1, media_json = ? WHERE id = ?",
                        (media_json, row_id),
                    )
                else:
                    conn.execute("UPDATE messages SET is_command = 0, authored = 1 WHERE id = ?", (row_id,))

        await self._run(update)

    def _insert_message(self, conn: sqlite3.Connection, msg: StoredMessage) -> int:
        cur = conn.execute(
            """
            INSERT INTO messages (
                chat_id, msg_id, reply_to_msg_id, thread_id, sender_user_id, sender_handle, sender_name,
                is_bot, role, visibility_scope, text, media_json, is_edited,
                original_seen_before_edit, previous_seen_text, is_deleted, created_at, updated_at, origin,
                authored, pac_seen, is_command, forwarded
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg.chat_id, msg.msg_id, msg.reply_to_msg_id, msg.thread_id, msg.sender_user_id,
                msg.sender_handle, msg.sender_name, int(msg.is_bot), msg.role,
                msg.visibility_scope, msg.text, msg.media_json, int(msg.is_edited),
                int(msg.original_seen_before_edit), msg.previous_seen_text,
                msg.created_at, msg.updated_at, msg.origin, int(msg.authored), self._pac_seen_at_insert(conn, msg),
                int(msg.is_command), int(msg.forwarded),
            ),
        )
        row_id = int(cur.lastrowid)
        if msg.pac_heard and msg.role == "assistant":
            conn.executemany(
                "INSERT OR IGNORE INTO pac_reply_heard (message_id, heard_id) VALUES (?, ?)",
                [(row_id, heard) for heard in dict.fromkeys(msg.pac_heard)],
            )
        return row_id

    @staticmethod
    def _pac_seen_at_insert(conn: sqlite3.Connection, msg: StoredMessage) -> int:
        """A recipient reply composed under status lines is stored at 1 with links to those heard rows, in the same
        transaction; if one of them was withdrawn by then it goes in at 2 (PAC §6.5)."""
        if not msg.pac_heard or msg.role != "assistant":
            return 0
        marks = ",".join("?" * len(msg.pac_heard))
        withdrawn = conn.execute(
            f"SELECT 1 FROM pac_heard WHERE id IN ({marks}) AND ended = 'withdrawn' LIMIT 1", tuple(msg.pac_heard),
        ).fetchone()
        return 2 if withdrawn is not None else 1

    async def record_t3(
        self, chat_id: int, tool: str, machine: str, target: str, summary: str, outcome: str, error: str,
    ) -> int:
        def insert() -> int:
            cursor = self._conn.execute(
                """INSERT INTO t3_audit (at, chat_id, tool, machine, target, summary, outcome, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (_now(), str(chat_id), tool, machine[:200], target[:200], summary, outcome, error[:200]),
            )
            return int(cursor.lastrowid)

        return await self._run(insert)

    async def finish_t3(self, audit_id: int, outcome: str, error: str) -> None:
        await self._run(self._conn.execute, "UPDATE t3_audit SET outcome = ?, error = ? WHERE id = ?",
                        (outcome, error[:200], audit_id))

    async def t3_history(self, chat_id: int) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            rows = self._conn.execute(
                "SELECT * FROM t3_audit WHERE chat_id = ? ORDER BY id DESC LIMIT 15", (str(chat_id),),
            )
            return [dict(row) for row in rows]

        return await self._run(select)

    async def prune_t3(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
        await self._run(self._conn.execute, "DELETE FROM t3_audit WHERE at < ?", (cutoff,))

    async def record_owner_event(self, text: str) -> None:
        """A one-line note in the owner's DM history (a command they ran, a button they tapped). It is owner-private,
        never unread and has no msg_id."""
        if self.owner_id is None:
            raise ValueError("there is no owner to record an event for")
        await self.record_new_message(StoredMessage(
            chat_id=str(self.owner_id), role="event", visibility_scope=VISIBILITY_OWNER_PRIVATE,
            text=text, created_at=_now(),
        ))

    def _insert_owner_event(self, conn: sqlite3.Connection, text: str, created_at: str, *, origin: str | None = None) -> None:
        if self.owner_id is None:
            raise ValueError("there is no owner to record an event for")
        chat_id = str(self.owner_id)
        self._ensure_chat(conn, chat_id, VISIBILITY_OWNER_PRIVATE)
        self._insert_message(conn, StoredMessage(
            chat_id=chat_id, role="event", visibility_scope=VISIBILITY_OWNER_PRIVATE,
            text=text, created_at=created_at, origin=origin,
        ))

    def _append_owner_event_transcript(self, text: str, created_at: str) -> None:
        if self.owner_id is None:
            return
        self._append_transcript(
            str(self.owner_id),
            "message_created",
            visibility_scope=VISIBILITY_OWNER_PRIVATE,
            sender_name="",
            sender_handle="",
            sender_user_id=None,
            msg_id=None,
            reply_to_msg_id=None,
            role="event",
            is_bot=False,
            text=text,
            media_json=None,
            message_created_at=created_at,
        )

    async def has_owner_event(self, text: str, created_at: str) -> bool:
        """Whether an exact owner event row was committed (used by deletion startup recovery)."""
        def exists() -> bool:
            if self.owner_id is None:
                return False
            return self._conn.execute(
                "SELECT 1 FROM messages WHERE chat_id = ? AND role = 'event' AND text = ? AND created_at = ? LIMIT 1",
                (str(self.owner_id), text, created_at),
            ).fetchone() is not None

        return await self._run(exists)

    async def commit_skill_delete(
        self, event_text: str, event_at: str, prepare: Callable[[], None], rollback: Callable[[], None],
    ) -> None:
        """Run `prepare` (re-check hash + move files under SKILL_LOCK) and record the owner event in one DB tx.
        Rolls back both DB and moved files if either step fails."""
        def commit() -> None:
            moved = False
            try:
                with self._tx() as conn:
                    prepare()
                    moved = True
                    self._insert_owner_event(conn, event_text, event_at)
            except BaseException:
                if moved:
                    rollback()
                raise
            self._append_owner_event_transcript(event_text, event_at)

        await self._run(commit)

    async def record_chat_event(self, chat_id: int | str, text: str, *, thread_id: int | None = None) -> int:
        """A one-line note for Dom in one chat's history (no msg_id, never unread). Only the main model sees it.
        Returns its row id."""
        return await self.record_new_message(StoredMessage(
            chat_id=str(chat_id), role="event", visibility_scope=self.visibility_for(chat_id), text=text,
            thread_id=thread_id, created_at=_now(),
        ))

    async def record_chat_event_limited(
        self, chat_id: int | str, category: str, text: str, *, thread_id: int | None = None,
        interval: timedelta = timedelta(minutes=30), now: datetime | None = None,
    ) -> bool:
        """Record the existing chat-event note at most once per category and interval, including across restarts."""
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return await self._run(
            self._record_chat_event_limited, str(chat_id), category, text, thread_id, interval, stamp,
        )

    def _record_chat_event_limited(
        self, chat_id: str, category: str, text: str, thread_id: int | None,
        interval: timedelta, now: datetime,
    ) -> bool:
        key = f"chat-event:{chat_id}:{thread_id or 0}:{category[:100]}"
        created_at = now.isoformat()
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            if row is not None:
                try:
                    if now - datetime.fromisoformat(row["value"]) < interval:
                        return False
                except (TypeError, ValueError):
                    pass
            self._ensure_chat(conn, chat_id, self.visibility_for(chat_id))
            self._insert_message(conn, StoredMessage(
                chat_id=chat_id, role="event", visibility_scope=self.visibility_for(chat_id), text=text,
                thread_id=thread_id, created_at=created_at,
            ))
            self._write_kv(conn, {key: created_at})
        self._append_transcript(
            chat_id, "message_created", visibility_scope=self.visibility_for(chat_id), sender_name="",
            sender_handle="", sender_user_id=None, msg_id=None, reply_to_msg_id=None, thread_id=thread_id,
            role="event", is_bot=False, text=text, media_json=None, message_created_at=created_at,
        )
        return True

    async def record_owner_event_once(self, key: str, text: str, *, origin: str | None = None) -> bool:
        """Atomically record one owner event for an external outcome that may be reported again after restart."""
        if self.owner_id is None:
            raise ValueError("there is no owner to record an event for")
        return await self._run(self._record_owner_event_once, key, text, _now(), origin)

    def _record_owner_event_once(self, key: str, text: str, created_at: str, origin: str | None) -> bool:
        marker = f"owner-event-once:{key[:160]}"
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM kv WHERE key = ?", (marker,)).fetchone() is not None:
                return False
            self._insert_owner_event(conn, text, created_at, origin=origin)
            self._write_kv(conn, {marker: created_at})
        self._append_owner_event_transcript(text, created_at)
        return True

    async def has_message(self, chat_id: int | str, msg_id: int) -> bool:
        return await self._run(self._has_message, str(chat_id), msg_id)

    async def get_message(self, chat_id: int | str, msg_id: int) -> StoredMessage | None:
        row = await self._run(self._get_message, str(chat_id), msg_id)
        return _row_to_message(row) if row is not None else None

    def _has_message(self, chat_id: str, msg_id: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ? AND is_command = 0",
            (chat_id, msg_id),
        ).fetchone() is not None

    async def set_media_description(self, chat_id: int | str, msg_id: int, description: str | None) -> None:
        await self._run(self._set_media_description, str(chat_id), msg_id, description)

    def _set_media_description(self, chat_id: str, msg_id: int, description: str | None) -> None:
        with self._tx() as conn:
            row = self._get_message(chat_id, msg_id)
            media = _read_media_json(row["media_json"]) if row is not None else {}
            if not media or ("description" in media and media["description"] == description):
                return
            media["description"] = description
            conn.execute(
                "UPDATE messages SET media_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(media, ensure_ascii=False), _now(), row["id"]),
            )
        self._append_transcript(
            chat_id, "media_described", msg_id=msg_id,
            description=description, visibility_scope=row["visibility_scope"],
        )

    async def update_media(
        self, chat_id: int | str, msg_id: int, updates: dict[str, Any], *, remove: tuple[str, ...] = (),
    ) -> bool:
        """Merge `updates` into a message's media_json and drop the keys in `remove`. False when it has no media."""
        return await self._run(self._update_media, str(chat_id), msg_id, updates, remove)

    def _update_media(self, chat_id: str, msg_id: int, updates: dict[str, Any], remove: tuple[str, ...]) -> bool:
        with self._tx() as conn:
            row = self._get_message(chat_id, msg_id)
            media = _read_media_json(row["media_json"]) if row is not None else {}
            if not media:
                return False
            for key in remove:
                media.pop(key, None)
            media.update(updates)
            conn.execute(
                "UPDATE messages SET media_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(media, ensure_ascii=False), _now(), row["id"]),
            )
        return True

    async def media_library(
        self, *, chat_id: int | str | None = None, limit: int = 50, before: tuple[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Dom's own sent photos, voice notes and video notes that Dom has a file or a Telegram file_id for, newest
        first, as {id, chat_id, msg_id, created_at, media}."""
        return await self._run(self._media_library, None if chat_id is None else str(chat_id), limit, before)

    def _media_library(self, chat_id: str | None, limit: int, before: tuple[str, int] | None) -> list[dict[str, Any]]:
        where = [  # media whose status was withdrawn is hidden here too, as its file is (PAC §6.5)
            "role = 'assistant'", "is_deleted = 0", "pac_seen < 2", "json_valid(media_json)",
            "(json_extract(media_json, '$.file') IS NOT NULL OR json_extract(media_json, '$.file_id') IS NOT NULL)",
        ]
        args: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            args.append(chat_id)
        if before is not None:
            where.append("(created_at, id) < (?, ?)")
            args += list(before)
        rows = self._conn.execute(
            f"SELECT id, chat_id, msg_id, created_at, media_json FROM messages WHERE {' AND '.join(where)} "
            "ORDER BY created_at DESC, id DESC LIMIT ?", (*args, limit),
        ).fetchall()
        return [
            {"id": row["id"], "chat_id": row["chat_id"], "msg_id": row["msg_id"], "created_at": row["created_at"],
             "media": _read_media_json(row["media_json"])}
            for row in rows
        ]

    async def kept_media(
        self, *, chat_id: int | str | None = None, oldest_first: bool = False, limit: int | None = None,
        before: tuple[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Messages whose file (a generated one, or the frame strips of a clip someone sent) is still on disk, as
        {chat_id, msg_id, created_at, media}. `before` is the
        (created_at, row id) a previous page ended at."""
        return await self._run(self._kept_media, None if chat_id is None else str(chat_id), oldest_first, limit, before)

    def _kept_media(
        self, chat_id: str | None, oldest_first: bool, limit: int | None, before: tuple[str, int] | None,
    ) -> list[dict[str, Any]]:
        where = [
            "json_valid(media_json)",
            "(json_extract(media_json, '$.file') IS NOT NULL OR json_extract(media_json, '$.strips') IS NOT NULL)",
        ]
        args: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            args.append(chat_id)
        if before is not None:
            where.append("(created_at, id) < (?, ?)")
            args += list(before)
        order = "ASC" if oldest_first else "DESC"
        rows = self._conn.execute(
            f"SELECT id, chat_id, msg_id, created_at, media_json FROM messages WHERE {' AND '.join(where)} "
            f"ORDER BY created_at {order}, id {order}" + (" LIMIT ?" if limit is not None else ""),
            (*args, *([limit] if limit is not None else [])),
        ).fetchall()
        return [
            {"id": row["id"], "chat_id": row["chat_id"], "msg_id": row["msg_id"], "created_at": row["created_at"],
             "media": _read_media_json(row["media_json"])}
            for row in rows
        ]

    async def record_message_edit(
        self,
        chat_id: str,
        msg_id: int,
        new_text: str,
        dom_was_online_and_read: bool | None = None,
    ) -> StoredMessage | None:
        return await self._run(self._record_message_edit, str(chat_id), msg_id, new_text, dom_was_online_and_read)

    def _record_message_edit(
        self, chat_id: str, msg_id: int, new_text: str, dom_was_online_and_read: bool | None
    ) -> StoredMessage | None:
        with self._tx() as conn:
            row = self._get_message(chat_id, msg_id)
            if row is None:
                return None
            if row["text"] == new_text:  # e.g. reaction/entity-only edit events: nothing changed
                return _row_to_message(row)

            chat = conn.execute(
                "SELECT is_offline, is_sleeping, last_read_msg_id FROM chats WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            dom_saw_original = dom_was_online_and_read is True
            if chat is not None:
                topic_last_read = self._topic_last_read(conn, chat_id, row["thread_id"])
                dom_saw_original = (
                    dom_saw_original
                    or (
                        dom_was_online_and_read is None and not chat["is_offline"] and not chat["is_sleeping"]
                    )
                    or (topic_last_read is not None and msg_id <= topic_last_read)
                )

            seen_before = bool(row["original_seen_before_edit"])
            previous = row["previous_seen_text"]
            if dom_saw_original:
                seen_before, previous = True, row["text"]
            # else: Dom hasn't read it. Keep any earlier "seen" record (he did read an older
            # version); a first-time offline edit stays seen=0 / previous=None.

            conn.execute(
                """
                UPDATE messages
                SET text = ?, is_edited = 1, original_seen_before_edit = ?, previous_seen_text = ?, updated_at = ?
                WHERE id = ? AND is_deleted = 0
                """,
                (new_text, int(seen_before), previous, _now(), row["id"]),
            )
            self.drop_knowledge_messages(conn, "id = ?", (row["id"],), redo=True)
            updated = conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE id = ?", (row["id"],)
            ).fetchone()
        self._append_transcript(
            chat_id,
            "message_edited",
            msg_id=msg_id,
            old_text=row["text"],
            new_text=new_text,
            original_seen_before_edit=seen_before,
        )
        return _row_to_message(updated)

    async def record_message_delete(self, chat_id: str, msg_ids: list[int]) -> int:
        return await self._run(self._record_message_delete, str(chat_id), list(msg_ids))

    def _record_message_delete(self, chat_id: str, msg_ids: list[int]) -> int:
        if not msg_ids:
            return 0
        marks = ",".join("?" * len(msg_ids))
        with self._tx() as conn:
            hit = [
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT msg_id FROM messages WHERE chat_id = ? AND is_deleted = 0 AND msg_id IN ({marks})",
                    (chat_id, *msg_ids),
                )
            ]
            if not hit:
                return 0
            now = _now()
            hit_marks = ",".join("?" * len(hit))
            self.drop_knowledge_messages(
                conn, f"chat_id = ? AND is_deleted = 0 AND msg_id IN ({hit_marks})", (chat_id, *hit),
            )
            cur = conn.execute(
                f"UPDATE messages SET is_deleted = 1, deleted_at = ?, updated_at = ? "
                f"WHERE chat_id = ? AND is_deleted = 0 AND msg_id IN ({hit_marks})",
                (now, now, chat_id, *hit),
            )
            count = cur.rowcount
        self._append_transcript(chat_id, "message_deleted", msg_ids=sorted(hit), deleted_at=now)
        return count

    def _seed_topic_reads(self, conn: sqlite3.Connection, chat_id: str, now: str) -> None:
        if conn.execute("SELECT 1 FROM chat_topic_reads WHERE chat_id = ? LIMIT 1", (chat_id,)).fetchone() is not None:
            return
        row = conn.execute("SELECT last_read_msg_id FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is None or row["last_read_msg_id"] is None:
            return
        last_read = row["last_read_msg_id"]
        conn.execute(
            "INSERT OR IGNORE INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, updated_at) "
            "VALUES (?, 0, ?, ?)",
            (chat_id, last_read, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, updated_at) "
            "SELECT DISTINCT chat_id, thread_id, ?, ? FROM messages WHERE chat_id = ? AND thread_id IS NOT NULL",
            (last_read, now, chat_id),
        )

    def _topic_last_read(self, conn: sqlite3.Connection, chat_id: str, thread_id: int | None) -> int | None:
        if conn.execute("SELECT 1 FROM chat_topic_reads WHERE chat_id = ? LIMIT 1", (chat_id,)).fetchone() is not None:
            row = conn.execute(
                "SELECT last_read_msg_id FROM chat_topic_reads WHERE chat_id = ? AND thread_id = ?",
                (chat_id, _topic_key(thread_id)),
            ).fetchone()
            return row[0] if row is not None else 0
        row = conn.execute("SELECT last_read_msg_id FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row[0] if row is not None else None

    async def mark_chat_read(
        self, chat_id: int | str, up_to_msg_id: int, *, thread_id: int | None = None,
    ) -> None:
        await self._run(self._mark_chat_read, str(chat_id), up_to_msg_id, thread_id)

    def _mark_chat_read(self, chat_id: str, up_to_msg_id: int, thread_id: int | None = None) -> None:
        now = _now()
        topic = _topic_key(thread_id)
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            self._seed_topic_reads(conn, chat_id, now)
            conn.execute(
                "INSERT INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, catch_up_pending, updated_at) "
                "VALUES (?, ?, ?, 0, ?) "
                "ON CONFLICT(chat_id, thread_id) DO UPDATE SET "
                "last_read_msg_id = MAX(chat_topic_reads.last_read_msg_id, excluded.last_read_msg_id), "
                "catch_up_pending = 0, updated_at = excluded.updated_at",
                (chat_id, topic, up_to_msg_id, now),
            )
            conn.execute(
                "UPDATE chats SET last_read_msg_id = MAX(COALESCE(last_read_msg_id, 0), ?), updated_at = ? "
                "WHERE chat_id = ?",
                (up_to_msg_id, now, chat_id),
            )

    async def adopt_bot(self, bot_id: int) -> int:
        """Remember which bot this database talks to and handle a bot change; returns how many chats were set aside now.

        A new bot token restarts Telegram's message ids in every private chat and basic group (a supergroup keeps one
        numbering for every bot, so it is never moved). The old rows would meet the new ones in the
        (chat_id, msg_id) index, which would drop a new message numbered like an old one, and read markers and the
        memory cursor, which only move up, would sit above every new id. So the old bot's rows move to negative ids
        (see `begin_eras`), but only for a real change:

        - the stored bot id differs: every chat the bot numbers with rows is marked, and each moves when its first message from the new
          bot arrives (nothing has yet; the old rows stay readable until then). The old bot's cards and requests
          expire now, since their ids may already name a new message;
        - none is stored yet (an instance that switched before this existed): chats whose history clearly shows a
          switch (see `judge_eras`) move now, and the id is stored. A chat that only looks switched, with too little
          to prove it, is kept as a suspect and looked at again at every start until it is proven or ends. Once one
          chat proves the change, a suspect whose run fits the new bot's counter is taken as switched too, and every
          other chat holding an id above that counter is marked like a recorded change (see `_old_bot_only`);
        - the same id: only those suspects are looked at again. A late edit or an odd message with a lower id never
          moves anything.

        The change is noted in the owner's DM history."""
        return await self._run(self._adopt_bot, bot_id, _now())

    @staticmethod
    def _new_bot_ceiling(conn: sqlite3.Connection, found: dict[str, tuple[int, str]], suspects: Iterable[str]) -> int:
        """The highest message id the new bot has reached: private chats and basic groups share the bot's one counter,
        and every row made since the first proven new-bot row (`found`) is the new bot's, since the old one no longer
        receives anything. A chat begun with the new bot earlier and quiet since holds only lower ids. The suspects are
        left out: their own late rows are what the ceiling is there to judge."""
        began = min((when for _, at in found.values() if (when := _when(at)) is not None), default=None)
        if began is None:
            return 0
        rows = conn.execute(
            "SELECT chat_id, msg_id, created_at FROM messages WHERE msg_id > 0 AND created_at >= ?",
            (began.date().isoformat(),),
        )
        left_out = set(suspects)
        return max((msg_id for chat_id, msg_id, at in rows
                    if chat_id not in left_out and bot_numbered(chat_id) and (when := _when(at)) is not None
                    and when >= began), default=0)

    @staticmethod
    def _old_bot_only(conn: sqlite3.Connection, ceiling: int, skip: Iterable[str]) -> list[str]:
        """Once history proves the bot changed, the other chats it numbers that hold an id above anything the new bot
        has reached (`ceiling`), so they hold the old bot's rows, and nothing set aside yet: like a recorded change,
        each moves when the new bot first writes there. A chat whose ids are all under the ceiling may have begun with
        the new bot, and its old ids, if any, sit below every id the new bot will use from now on, so nothing collides."""
        skipped = set(skip)
        return [
            chat_id for chat_id, top, moved in conn.execute(
                "SELECT chat_id, MAX(msg_id), SUM(msg_id < 0) FROM messages GROUP BY chat_id"
            )
            if chat_id not in skipped and bot_numbered(chat_id) and not moved and top is not None and top > ceiling
        ]

    def _adopt_bot(self, bot_id: int, now: str) -> int:
        event, repaired, still_open = None, [], []
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = 'bot_id'").fetchone()
            owner = str(self.owner_id) if self.owner_id is not None else None
            suspects = self._era_suspects(conn)
            if row is not None and row[0] != str(bot_id):
                self._clear_era_suspects(conn, suspects)  # every chat is marked below, whatever was suspected
                chats = [r[0] for r in conn.execute("SELECT DISTINCT chat_id FROM messages WHERE msg_id > 0") if bot_numbered(r[0])]
                self._write_kv(conn, {PENDING_ERA + chat_id: now for chat_id in chats})
                forget_old_bot_cards(conn, [*chats, *([owner] if owner and owner not in chats else [])], now, owner)
                repaired = chats
                if chats:
                    event = (
                        f"Dom's Telegram bot changed; the old bot's messages in {len(chats)} chat{'s' if len(chats) != 1 else ''} "
                        "are set aside, and each chat's read markers and memory cursor reset, when the new bot first writes there."
                    )
            elif row is None or suspects:
                found, still_open = judge_eras(conn, None if row is None else set(suspects))
                ceiling = self._new_bot_ceiling(conn, found, still_open) if found else 0
                if found and still_open:  # the change is proven: a chat that only looked switched did switch
                    found.update(judge_eras(conn, set(still_open), proven=True, ceiling=ceiling)[0])
                    still_open = [chat_id for chat_id in still_open if chat_id not in found]
                waiting = self._old_bot_only(conn, ceiling, [*found, *still_open]) if found else []
                repaired = begin_eras(conn, found, now)
                forget_old_bot_cards(conn, [*repaired, *waiting], now, owner)
                self._write_kv(conn, {PENDING_ERA + chat_id: now for chat_id in waiting})
                self._clear_era_suspects(conn, suspects)
                self._write_kv(conn, {ERA_SUSPECT + chat_id: now for chat_id in still_open})
                if repaired:
                    event = "Dom's Telegram bot had changed without his noticing; set aside the old bot's messages in " + (
                        ", ".join(self._chat_label(conn, chat_id) for chat_id in repaired)
                    ) + " and reset their read markers and memory cursors for the new bot." + (
                        f" {len(waiting)} other chat{'s' if len(waiting) != 1 else ''} the new bot has not written in yet "
                        "will be set aside the same way when it first does." if waiting else ""
                    )
            else:
                return 0
            self._write_kv(conn, {"bot_id": str(bot_id)})
            if event is not None and self.owner_id is not None:
                self._insert_owner_event(conn, event, now)
            else:
                event = None
        for chat_id in still_open:
            log.warning(
                "chat %s may have switched bots, but there are not yet enough new messages to be sure; "
                "its old message numbers stay as they are and are checked again at the next start", chat_id,
            )
        if event is not None:
            self._append_owner_event_transcript(event, now)
        return len(repaired)

    @staticmethod
    def _era_suspects(conn: sqlite3.Connection) -> list[str]:
        return [key[len(ERA_SUSPECT):] for (key,) in conn.execute(
            "SELECT key FROM kv WHERE key GLOB ? ORDER BY key", (ERA_SUSPECT + "*",),
        )]

    @staticmethod
    def _clear_era_suspects(conn: sqlite3.Connection, chats: Iterable[str]) -> None:
        conn.executemany("DELETE FROM kv WHERE key = ?", [(ERA_SUSPECT + chat_id,) for chat_id in chats])

    async def open_era_suspects(self) -> list[str]:
        """Chats that look as if the bot changed under them but have too little new history to prove it yet."""
        return await self._run(lambda: self._era_suspects(self._conn))

    @staticmethod
    def _chat_label(conn: sqlite3.Connection, chat_id: str) -> str:
        row = conn.execute("SELECT title FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return (row[0] if row is not None and row[0] else "") or f"chat {chat_id}"

    async def set_catch_up_pending(
        self, chat_id: int | str, thread_id: int | None, pending: bool,
    ) -> None:
        await self._run(self._set_catch_up_pending, str(chat_id), thread_id, pending)

    def _set_catch_up_pending(self, chat_id: str, thread_id: int | None, pending: bool) -> None:
        now = _now()
        topic = _topic_key(thread_id)
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            if pending:
                self._seed_topic_reads(conn, chat_id, now)
                conn.execute(
                    "INSERT INTO chat_topic_reads (chat_id, thread_id, last_read_msg_id, catch_up_pending, updated_at) "
                    "VALUES (?, ?, 0, 1, ?) "
                    "ON CONFLICT(chat_id, thread_id) DO UPDATE SET catch_up_pending = 1, updated_at = excluded.updated_at",
                    (chat_id, topic, now),
                )
            else:
                conn.execute(
                    "UPDATE chat_topic_reads SET catch_up_pending = 0, updated_at = ? "
                    "WHERE chat_id = ? AND thread_id = ?",
                    (now, chat_id, topic),
                )

    async def clear_chat_catch_up_pending(self, chat_id: int | str) -> None:
        await self._run(self._clear_chat_catch_up_pending, str(chat_id))

    def _clear_chat_catch_up_pending(self, chat_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE chat_topic_reads SET catch_up_pending = 0, updated_at = ? WHERE chat_id = ?",
                (_now(), chat_id),
            )

    async def is_catch_up_pending(self, chat_id: int | str, thread_id: int | None = None) -> bool:
        return await self._run(self._is_catch_up_pending, str(chat_id), thread_id)

    def _is_catch_up_pending(self, chat_id: str, thread_id: int | None) -> bool:
        row = self._conn.execute(
            "SELECT catch_up_pending FROM chat_topic_reads WHERE chat_id = ? AND thread_id = ?",
            (chat_id, _topic_key(thread_id)),
        ).fetchone()
        return bool(row[0]) if row is not None else False

    async def get_group_no_answer_at(self, chat_id: int | str) -> datetime | None:
        return await self._run(self._get_group_no_answer_at, str(chat_id))

    def _get_group_no_answer_at(self, chat_id: str) -> datetime | None:
        row = self._conn.execute("SELECT group_no_answer_at FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is None or not row[0]:
            return None
        try:
            instant = datetime.fromisoformat(row[0])
        except ValueError:
            return None
        return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)

    async def set_group_no_answer_at(self, chat_id: int | str, at: datetime) -> None:
        await self._run(self._set_group_no_answer_at, str(chat_id), at.astimezone(timezone.utc).isoformat())

    def _set_group_no_answer_at(self, chat_id: str, at: str) -> None:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            conn.execute(
                "UPDATE chats SET group_no_answer_at = ?, updated_at = ? WHERE chat_id = ?",
                (at, _now(), chat_id),
            )

    # ---- reading ----------------------------------------------------------

    @staticmethod
    def _thread_filter(thread_id: int | None, filter_thread: bool, alias: str = "m") -> tuple[str, tuple[Any, ...]]:
        if not filter_thread:
            return "", ()
        if thread_id is None:
            return f" AND {alias}.thread_id IS NULL", ()
        return f" AND {alias}.thread_id = ?", (thread_id,)

    async def get_unread(
        self, chat_id: int | str, *, thread_id: int | None = None, filter_thread: bool = False,
    ) -> tuple[int, StoredMessage | None]:
        return await self._run(self._get_unread, str(chat_id), thread_id, filter_thread)

    def _get_unread(
        self, chat_id: str, thread_id: int | None = None, filter_thread: bool = False,
    ) -> tuple[int, StoredMessage | None]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        t_sql, t_args = self._thread_filter(thread_id, filter_thread)
        row = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS_M}, COUNT(*) OVER () AS unread_count FROM messages m "
            f"WHERE m.chat_id = ? AND m.is_deleted = 0 AND m.is_command = 0 AND m.role = 'user' AND {_UNREAD_SQL}{hide}{t_sql} "
            "ORDER BY m.msg_id DESC LIMIT 1",
            (chat_id, *t_args),
        ).fetchone()
        return (row["unread_count"], _row_to_message(row)) if row is not None else (0, None)

    async def unread_human_texts(self, chat_id: int | str, through_msg_id: int, thread_id: int | None) -> list[str]:
        return [item.text for item in await self.unread_human_turn(chat_id, through_msg_id, thread_id)]

    async def unread_human_turn(self, chat_id: int | str, through_msg_id: int, thread_id: int | None) -> list[UnreadText]:
        """What a turn answers, oldest first: the newest unread human message in one topic (None for General or a chat
        without topics) up to `through_msg_id`, with the unread ones its sender sent just before it (no one else's in
        between, none more than TURN_GAP apart, at most ANSWERED_MOST). A catch-up turn after Dom was away answers the
        latest burst, never the whole backlog. Each item carries whether it is the owner's own words and its msg_id. A
        chat other than the owner's DM never sees his private scopes here."""
        return await self._run(self._unread_human_turn, str(chat_id), through_msg_id, thread_id)

    def _unread_human_turn(self, chat_id: str, through_msg_id: int, thread_id: int | None) -> list[UnreadText]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        t_sql, t_args = self._thread_filter(thread_id, True)
        rows = self._conn.execute(
            f"SELECT m.text, m.sender_user_id, m.created_at, m.authored, m.msg_id, "
            # The media's kind; 'unknown' for media whose kind can't be read, so it counts as outside (dom.desktop.tools).
            "CASE WHEN m.media_json IS NULL THEN NULL WHEN NOT json_valid(m.media_json) THEN 'unknown' "
            "ELSE COALESCE(NULLIF(json_extract(m.media_json, '$.kind'), ''), "
            "NULLIF(json_extract(m.media_json, '$.type'), ''), 'unknown') END "
            f"FROM messages m WHERE m.chat_id = ? AND m.is_deleted = 0 "
            f"AND m.is_command = 0 AND m.role = 'user' AND m.is_bot = 0 AND m.msg_id <= ? AND {_UNREAD_SQL}{hide}{t_sql} "
            f"ORDER BY m.msg_id DESC LIMIT ?",
            (chat_id, through_msg_id, *t_args, ANSWERED_MOST),
        ).fetchall()
        run: list[UnreadText] = []
        sender, later = None, None
        for text, who, at, authored, msg_id, media_kind in rows:
            try:
                when = datetime.fromisoformat(at)
            except (TypeError, ValueError):
                break
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if run and (who != sender or later is None or later - when > TURN_GAP):
                break
            sender, later = who, when
            if text:
                run.append(UnreadText(text, bool(authored), msg_id, who, media_kind))
        run.reverse()
        return run

    async def get_unread_topics(self, chat_id: int | str) -> list[tuple[int | None, int, StoredMessage]]:
        """Unread messages grouped by forum topic (`None` for General/non-forum), ordered by earliest unread msg_id."""
        return await self._run(self._get_unread_topics, str(chat_id))

    def _get_unread_topics(self, chat_id: str) -> list[tuple[int | None, int, StoredMessage]]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        # One row per topic: its newest unread message joined back by the unique (chat_id, msg_id).
        rows = self._conn.execute(
            "WITH topics AS ("
            "SELECT m.thread_id, MIN(m.msg_id) AS first_id, MAX(m.msg_id) AS last_id, COUNT(*) AS unread_count "
            f"FROM messages m WHERE m.chat_id = ? AND m.is_deleted = 0 AND m.is_command = 0 AND m.role = 'user' AND {_UNREAD_SQL}{hide} "
            "GROUP BY m.thread_id) "
            f"SELECT {_MESSAGE_COLUMNS_M}, t.unread_count FROM topics t "
            "JOIN messages m ON m.chat_id = ? AND m.msg_id = t.last_id ORDER BY t.first_id ASC",
            (chat_id, chat_id),
        ).fetchall()
        return [(row["thread_id"], row["unread_count"], _row_to_message(row)) for row in rows]

    async def has_unread_human(
        self, chat_id: int | str, *, thread_id: int | None = None, filter_thread: bool = False,
    ) -> bool:
        return await self._run(self._has_unread_human, str(chat_id), thread_id, filter_thread)

    def _has_unread_human(self, chat_id: str, thread_id: int | None = None, filter_thread: bool = False) -> bool:
        t_sql, t_args = self._thread_filter(thread_id, filter_thread)
        return self._conn.execute(
            f"SELECT 1 FROM messages m WHERE m.chat_id = ? AND m.is_deleted = 0 AND m.is_command = 0 AND m.role = 'user' "
            f"AND m.is_bot = 0 AND {_UNREAD_SQL}{t_sql} LIMIT 1",
            (chat_id, *t_args),
        ).fetchone() is not None

    async def get_unread_media_to_describe(
        self, chat_id: int | str, limit: int, *, thread_id: int | None = None, filter_thread: bool = False,
        include_bots: bool = False,
    ) -> list[tuple[int, dict]]:
        """(msg_id, media) of undescribed attachments among the last `limit` unread messages."""
        return await self._run(
            self._get_unread_media_to_describe, str(chat_id), limit, thread_id, filter_thread, include_bots,
        )

    def _get_unread_media_to_describe(
        self, chat_id: str, limit: int, thread_id: int | None = None, filter_thread: bool = False,
        include_bots: bool = False,
    ) -> list[tuple[int, dict]]:
        hide = "" if self._is_owner_chat(chat_id) else f" AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        t_sql, t_args = self._thread_filter(thread_id, filter_thread)
        rows = self._conn.execute(
            "SELECT m.msg_id, m.media_json, m.is_bot FROM messages m "
            f"WHERE m.chat_id = ? AND m.is_deleted = 0 AND m.is_command = 0 AND m.role = 'user' AND {_UNREAD_SQL}{hide}{t_sql} "
            "ORDER BY m.msg_id DESC LIMIT ?",
            (chat_id, *t_args, limit),
        ).fetchall()
        found = []
        for row in reversed(rows):
            media = _read_media_json(row["media_json"])
            if not media or media.get("description") is not None:
                continue
            if row["is_bot"] and (not include_bots or media.get("kind") == "document"):
                continue
            found.append((row["msg_id"], media))
        return found

    async def latest_chat_message(self, chat_id: int | str) -> tuple[int, str] | None:
        """Latest visible Telegram message id and timestamp, excluding owner events."""
        return await self._run(self._latest_chat_message, str(chat_id))

    def _latest_chat_message(self, chat_id: str) -> tuple[int, str] | None:
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        row = self._conn.execute(
            "SELECT msg_id, created_at FROM messages WHERE chat_id = ? AND msg_id IS NOT NULL "
            f"AND is_deleted = 0 AND is_command = 0 AND role IN ('user', 'assistant'){hide} ORDER BY msg_id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        return (row["msg_id"], row["created_at"]) if row is not None else None

    async def recent_replies(self, limit: int = 3) -> list[dict[str, Any]]:
        """Dom's latest sent reply in each approved chat, newest first, for the dashboard's Home. A reply whose status
        was withdrawn shows as the window shows it (PAC §6.5)."""
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                f"SELECT m.chat_id, CASE WHEN m.pac_seen = 2 THEN '{REMOVED_REPLY}' ELSE m.text END AS text, "
                "m.created_at, m.role, CASE WHEN m.pac_seen = 2 THEN NULL ELSE m.media_json END AS media_json "
                "FROM messages m "
                "JOIN chats c ON c.chat_id = m.chat_id AND c.authorization_status = 'approved' "
                "WHERE m.id IN (SELECT MAX(id) FROM messages WHERE role = 'assistant' AND is_deleted = 0 "
                "AND is_command = 0 AND msg_id IS NOT NULL GROUP BY chat_id) ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
                (max(1, min(limit, 20)),),
            )
        ])

    async def today_timeline(self, owner_id: int, start: datetime, now: datetime) -> list[dict[str, Any]]:
        """Home's local day in one read. Only the owner's own DM can contribute message text or playable media."""
        bounds = {"owner": str(owner_id), "start": start.astimezone(timezone.utc).isoformat(),
                  "now": now.astimezone(timezone.utc).isoformat()}
        return await self._run(lambda: [dict(row) for row in self._conn.execute("""
            WITH sent AS (
                SELECT m.id, m.created_at AS at, m.chat_id, m.msg_id,
                       CASE WHEN m.chat_id = :owner THEN m.text ELSE '' END AS text,
                       CASE WHEN json_valid(m.media_json) THEN m.media_json END AS media
                FROM chats c JOIN messages m ON m.chat_id = c.chat_id
                WHERE c.authorization_status = 'approved' AND c.reachable = 1 AND c.hidden = 0 AND m.role = 'assistant'
                  AND m.is_deleted = 0 AND m.pac_seen < 2 AND m.msg_id IS NOT NULL
                  AND m.created_at BETWEEN :start AND :now
            ), messages_today AS (
                SELECT id, at, chat_id, msg_id, text,
                       CASE json_extract(media, '$.kind')
                           WHEN 'photo' THEN 'photo' WHEN 'special' THEN 'photo'
                           WHEN 'voice' THEN 'voice' WHEN 'video_note' THEN 'video_note'
                           ELSE 'reply' END AS kind,
                       CASE WHEN chat_id = :owner THEN json_extract(media, '$.file') IS NOT NULL ELSE 0 END AS kept,
                       CASE WHEN chat_id = :owner THEN json_extract(media, '$.still_file') IS NOT NULL ELSE 0 END AS still,
                       0 AS quiet_count
                FROM sent
            ), events AS (
                SELECT * FROM messages_today
                UNION ALL
                SELECT id, fired_at, chat_id, NULL, text, 'reminder', 0, 0, 0 FROM reminders
                WHERE chat_id = :owner AND fired_at BETWEEN :start AND :now
                UNION ALL
                SELECT id, created_at, chat_id, NULL, text, 'import', 0, 0, 0 FROM messages
                WHERE chat_id = :owner AND role = 'event' AND is_deleted = 0
                  AND created_at BETWEEN :start AND :now AND text GLOB 'Filed [0-9]* imported fact*'
                UNION ALL
                SELECT h.id, h.created_at, :owner, NULL, g.text, 'checkin', 0, 0, 0
                FROM goal_history h JOIN goals g ON h.goal_id = g.id
                WHERE h.kind = 'checkin' AND h.created_at BETWEEN :start AND :now
                UNION ALL
                SELECT MAX(t.id), MAX(t.at), t.chat_id, NULL, '', 'quiet', 0, 0, COUNT(*)
                FROM turns t JOIN chats c ON t.chat_id = c.chat_id
                WHERE c.authorization_status = 'approved' AND c.reachable = 1 AND c.hidden = 0 AND t.at BETWEEN :start AND :now
                  AND t.outcome = 'Stayed quiet'
                GROUP BY t.chat_id
            ), ranked AS (
                SELECT *, COUNT(*) FILTER (WHERE kind <> 'quiet') OVER () AS day_count,
                       kind IN ('photo', 'voice', 'video_note') AS is_media,
                       COUNT(*) OVER (PARTITION BY kind IN ('photo', 'voice', 'video_note')) AS kind_count,
                       ROW_NUMBER() OVER (PARTITION BY kind IN ('photo', 'voice', 'video_note')
                                          ORDER BY at DESC, id DESC) AS kind_rank,
                       ROW_NUMBER() OVER (ORDER BY at DESC, id DESC, kind) AS day_rank
                FROM events
            )
            SELECT * FROM ranked WHERE day_rank <= 96 OR (is_media AND kind_rank <= 3) ORDER BY day_rank
            """, bounds)])

    async def room_lines(self, chat_id: int | str | None, *, private: bool, limit: int = 400) -> list[Line]:
        """The newest messages in one chat (or, with None, in every chat) for its RoomStyle, oldest first. `private`
        False leaves the owner's private scopes out, for a turn anywhere but the owner's DM."""
        chat = None if chat_id is None else str(chat_id)
        return await self._run(lambda: style_lines(self._conn, chat_id=chat, limit=limit, private=private))

    async def group_style_lines(self, chat_id: int | str | None, since: str) -> list[Line]:
        """A group's messages since `since` (with None, every group's), oldest first, bare media included, for its
        room-style profile (dom.room_style). The owner's private scopes are never read."""
        chat = None if chat_id is None else str(chat_id)
        lines = await self._run(lambda: style_lines(self._conn, chat_id=chat, since=since, private=False, media=True))
        return lines if chat is not None else [line for line in lines if line.chat.startswith("-")]

    async def room_style(self, chat_id: int | str, *, private: bool) -> RoomStyle:
        """How this chat texts (dom.style.measure_room), else all chats, else the measured baseline. All chats are read
        only when this one has too few messages to measure."""
        return (
            measure_room(await self.room_lines(chat_id, private=private))
            or measure_room(await self.room_lines(None, private=private))
            or BASELINE
        )

    async def recent_dom_bubbles(self, limit: int = 100, *, private: bool) -> tuple[str, ...]:
        """Dom's newest `limit` bubbles across chats, newest first, for the repeat gate. Their text never reaches a
        prompt; `private` False leaves out the owner's private scopes all the same, and a reply composed under an
        activity status (PAC §6.5: it stays in the chat that heard it) is never read here."""
        hide = "" if private else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        return await self._run(lambda: tuple(row[0] for row in self._conn.execute(
            "SELECT text FROM messages WHERE role = 'assistant' AND is_deleted = 0 AND is_command = 0 AND pac_seen = 0 AND text != '' "
            f"AND NOT (media_json IS NOT NULL AND text LIKE '[%'){hide} ORDER BY id DESC LIMIT ?", (limit,),
        )))

    async def get_recent_chat_window(
        self, chat_id: int | str, limit: int = 35, *, through_id: int | None = None,
        thread_id: int | None = None, filter_thread: bool = False,
    ) -> list[StoredMessage]:
        return await self._run(self._get_recent_chat_window, str(chat_id), limit, through_id, thread_id, filter_thread)

    @staticmethod
    def _thread_view(thread: int | str) -> tuple[str, tuple[Any, ...]]:
        """`thread` for a dashboard read: "all" (every message), "main" (none from a side thread) or one side thread's id."""
        if thread == "all":
            return "", ()
        if thread == "main":
            return " AND (thread_id IS NULL OR thread_id NOT IN (SELECT thread_id FROM side_threads s WHERE s.chat_id = messages.chat_id))", ()
        return " AND thread_id = ?", (int(thread),)

    async def get_recent_chat_messages(
        self, chat_id: int | str, limit: int = 20, *, before_id: int | None = None, include_events: bool = False,
        include_reports: bool = False, thread: int | str = "all",
    ) -> tuple[list[StoredMessage], int | None]:
        """Visible user/assistant messages in a chat, newest first, with a cursor (the oldest returned row id)
        when more older messages exist. `include_events` adds the chat's event notes (what Dom reads beside them);
        `thread` narrows them to the main chat or one side thread (`_thread_view`)."""
        return await self._run(
            self._get_recent_chat_messages, str(chat_id), limit, before_id, include_events, include_reports, thread,
        )

    def _get_recent_chat_messages(
        self, chat_id: str, limit: int, before_id: int | None, include_events: bool = False, include_reports: bool = False,
        thread: int | str = "all",
    ) -> tuple[list[StoredMessage], int | None]:
        limit = max(1, min(limit, 100))
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        reports = " OR (role = 'event' AND origin = 'task-report')" if include_reports else ""
        narrow, narrow_args = self._thread_view(thread)
        where = f"chat_id = ? AND is_deleted = 0 AND (role IN {_roles(include_events)}{reports}){hide}{narrow}"
        args: list[Any] = [chat_id, *narrow_args]
        if before_id is not None:
            where += " AND id < ?"
            args.append(before_id)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*args, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        page = [_row_to_message(r) for r in rows[:limit]]
        next_before = page[-1].id if has_more and page else None
        return page, next_before

    async def get_chat_messages_after(
        self, chat_id: int | str, after_id: int, limit: int = 100, *, include_events: bool = False,
        include_reports: bool = False, thread: int | str = "all",
    ) -> list[StoredMessage]:
        """Visible user/assistant messages newer than a row id, oldest first: the dashboard Talk page's poll.
        `include_events` adds the chat's event notes; `thread` as in `get_recent_chat_messages`."""
        return await self._run(
            self._get_chat_messages_after, str(chat_id), after_id, limit, include_events, include_reports, thread,
        )

    def _get_chat_messages_after(
        self, chat_id: str, after_id: int, limit: int, include_events: bool = False, include_reports: bool = False,
        thread: int | str = "all",
    ) -> list[StoredMessage]:
        limit = max(1, min(limit, 200))
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        reports = " OR (role = 'event' AND origin = 'task-report')" if include_reports else ""
        narrow, narrow_args = self._thread_view(thread)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND id > ? AND is_deleted = 0 "
            f"AND (role IN {_roles(include_events)}{reports}){hide}{narrow} ORDER BY id LIMIT ?",
            (chat_id, after_id, *narrow_args, limit),
        ).fetchall()
        return [_row_to_message(r) for r in rows]

    async def chat_participant_names(self, chat_id: int | str, *, but: int | None = None) -> list[list[str]]:
        """For each person who has written in this chat (`but` one of them), the names and Telegram handles they go by
        there: what they wrote under, plus their current Telegram name and handle, which the chat sees too."""
        return await self._run(self._chat_participant_names, str(chat_id), but)

    def _chat_participant_names(self, chat_id: str, but: int | None = None) -> list[list[str]]:
        aliases = sorted(self._chat_id_aliases(chat_id))
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        # One row per distinct sender label before the join, so a large chat probes people_identities once a person.
        rows = self._conn.execute(
            "SELECT m.sender_user_id, m.sender_name, m.sender_handle, p.display_name, p.current_handle FROM ("
            "SELECT DISTINCT sender_user_id, sender_name, sender_handle FROM messages "
            f"WHERE chat_id IN ({', '.join('?' * len(aliases))}) AND role = 'user' AND is_bot = 0 AND is_deleted = 0"
            f"{hide}) m LEFT JOIN people_identities p ON p.telegram_user_id = m.sender_user_id",
            aliases,
        ).fetchall()
        people: dict[object, dict[str, None]] = {}
        for user_id, *names in rows:
            if but is not None and user_id == but:
                continue
            # A legacy row without a user ID is one person per name and handle, so two nameless senders never merge.
            person = people.setdefault(user_id if user_id is not None else (names[0], names[1]), {})
            person.update((name, None) for name in names if name)
        return [list(names) for names in people.values() if names]

    def _window_where(
        self, chat_id: str, through_id: int | None,
        *, thread_id: int | None = None, filter_thread: bool = False,
    ) -> tuple[str, tuple]:
        # Rows labelled private (e.g. from a legacy import) never enter another chat's window.
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        where = f"chat_id = ? AND is_deleted = 0 AND is_command = 0{hide} AND (? IS NULL OR role != 'user' OR id <= ?)"
        args: tuple[Any, ...] = (chat_id, through_id, through_id)
        if filter_thread:
            if thread_id is None:
                where += " AND thread_id IS NULL"
            else:
                where += " AND (thread_id = ? OR (role = 'event' AND thread_id IS NULL))"
                args += (thread_id,)
        return where, args

    def _get_recent_chat_window(
        self, chat_id: str, limit: int, through_id: int | None,
        thread_id: int | None = None, filter_thread: bool = False,
    ) -> list[StoredMessage]:
        where, args = self._window_where(chat_id, through_id, thread_id=thread_id, filter_thread=filter_thread)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*args, max(0, limit)),
        ).fetchall()
        return [_row_to_message(r) for r in reversed(rows)]

    async def get_window_from(
        self, chat_id: int | str, start: tuple[int, str] | None, limit: int, *, through_id: int | None = None,
        thread_id: int | None = None, filter_thread: bool = False,
    ) -> list[StoredMessage]:
        """The model's chat window in arrival order, anchored by row ID even if that row was edited or deleted."""
        return await self._run(self._get_window_from, str(chat_id), start, limit, through_id, thread_id, filter_thread)

    def _get_window_from(
        self, chat_id: str, start: tuple[int, str] | None, limit: int, through_id: int | None,
        thread_id: int | None = None, filter_thread: bool = False,
    ) -> list[StoredMessage]:
        where, args = self._window_where(chat_id, through_id, thread_id=thread_id, filter_thread=filter_thread)
        if start is not None:
            where += " AND id >= ?"
            args += (start[0],)
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*args, max(0, limit)),
        ).fetchall()
        return [_row_to_message(r) for r in reversed(rows)]

    def format_chat_window_xml(
        self, chat_id: int | str, messages: list[StoredMessage], tz: tzinfo | None = None,
        media_notes: dict[int, str] | None = None,
    ) -> str:
        """Every message given, the ones the prompt hides included."""
        return format_chat_window_xml(str(chat_id), messages, tz, owner_id=self._window_owner(chat_id), media_notes=media_notes)

    def render_chat_window(
        self, chat_id: int | str, messages: list[StoredMessage], tz: tzinfo | None = None,
        media_notes: dict[int, str] | None = None,
    ) -> RenderedWindow:
        return render_chat_window(str(chat_id), messages, tz, owner_id=self._window_owner(chat_id), media_notes=media_notes)

    def _window_owner(self, chat_id: int | str) -> int | None:
        return None if self._is_owner_chat(chat_id) else self.owner_id  # in his DM every message is his

    async def reflection_messages(self, start: datetime, end: datetime, *, private: bool, events: bool = True) -> str:
        """The chat messages of the window, newest first and escaped, each in a `<message>` tag. `private` reads the
        owner's DM, with its event notes unless `events` is False; otherwise the approved groups."""
        return await self._run(self._reflection_messages, start.isoformat(), end.isoformat(), private, events)

    async def reflection_activity(self, start: datetime, end: datetime) -> tuple[int, int, bool]:
        """Counts for the public journal: how many approved groups had messages Dom read in the window, how many of those
        messages there were, and whether the owner wrote in one. The same chats and scopes as the public reflection, nothing else."""
        return await self._run(self._reflection_activity, start.isoformat(), end.isoformat())

    def _reflection_activity(self, start: str, end: str) -> tuple[int, int, bool]:
        chats, read, spoke = self._conn.execute(
            "SELECT COUNT(DISTINCT m.chat_id), COUNT(*), COALESCE(MAX(m.sender_user_id = ?), 0) "
            "FROM messages m JOIN chats c ON c.chat_id = m.chat_id "
            "WHERE m.is_deleted = 0 AND m.is_command = 0 AND julianday(m.created_at) > julianday(?) AND julianday(m.created_at) <= julianday(?) "
            "AND CAST(m.chat_id AS INTEGER) < 0 AND c.authorization_status = 'approved' AND m.role = 'user' "
            f"AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL} AND NOT ({_UNREAD_SQL})",
            (self.owner_id, start, end),
        ).fetchone()
        return chats, read, bool(spoke)

    def _reflection_messages(self, start: str, end: str, private: bool, events: bool = True) -> str:
        owner = str(self.owner_id)
        bounds = (  # a reply composed under a status never reaches reflection, in either scope (PAC §6.5)
            "m.is_deleted = 0 AND m.is_command = 0 AND m.pac_seen = 0 "
            "AND julianday(m.created_at) > julianday(?) AND julianday(m.created_at) <= julianday(?)"
        )
        if private:
            if self.owner_id is None or self._conn.execute(
                f"SELECT 1 FROM messages m WHERE {bounds} AND m.chat_id = ? "
                "AND m.role IN ('user', 'assistant') LIMIT 1",
                (start, end, owner),
            ).fetchone() is None:
                return ""
            scope = f"m.chat_id = ? AND m.role IN {_roles(events)}"
        else:
            scope = (
                "CAST(m.chat_id AS INTEGER) < 0 AND c.authorization_status = 'approved' "
                "AND m.role IN ('user', 'assistant') "
                f"AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
            )
        rows = self._conn.execute(
            "SELECT m.role, m.text, COALESCE(NULLIF(c.title, ''), m.chat_id) "
            f"FROM messages m JOIN chats c ON c.chat_id = m.chat_id WHERE {bounds} AND {scope} "
            "ORDER BY julianday(m.created_at) DESC, m.id DESC",
            (start, end, owner) if private else (start, end),
        )
        parts = []
        remaining = 12000
        for role, text, title in rows:
            header = f"<message chat={quoteattr(title[:256])} role={quoteattr(role)}>"
            footer = "</message>"
            room = remaining - len(header) - len(footer)
            if room <= 0:
                break
            body = escape(text[:room])[:room]
            body = re.sub(r"&[^;]*$", "", body)  # keep any final XML entity whole
            parts.append(header + body + footer)
            remaining -= len(parts[-1]) + 1  # newline between messages
        return "\n".join(parts)

    async def hourly_message_counts(
        self, days: int = 14, tz: tzinfo = timezone.utc, *, now: datetime | None = None,
    ) -> list[int]:
        """Count approved chats' active (sender, local date, local hour) buckets by local hour, reading timestamps only.

        A burst of messages is one bucket, and with fewer than two distinct senders every count is zero."""
        end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        start = end - timedelta(days=days)
        return await self._run(self._hourly_message_counts, start.isoformat(), end.isoformat(), tz)

    def _hourly_message_counts(self, start: str, end: str, tz: tzinfo) -> list[int]:
        rows = self._conn.execute(
            "SELECT m.created_at, COALESCE(m.sender_user_id, m.chat_id) FROM messages m "
            "JOIN chats c ON c.chat_id = m.chat_id "
            "WHERE c.authorization_status = 'approved' AND m.role = 'user' "
            "AND m.is_bot = 0 AND m.is_deleted = 0 AND m.is_command = 0 "
            "AND julianday(m.created_at) >= julianday(?) AND julianday(m.created_at) <= julianday(?)",
            (start, end),
        )
        buckets, senders = set(), set()
        for at, sender in rows:
            time = datetime.fromisoformat(at)
            if time.tzinfo is None:
                time = time.replace(tzinfo=timezone.utc)
            local = time.astimezone(tz)
            buckets.add((sender, local.date(), local.hour))
            senders.add(sender)
        counts = [0] * 24
        if len(senders) >= 2:  # one person alone cannot say when everyone sleeps
            for _, _, hour in buckets:
                counts[hour] += 1
        return counts

    async def studio_usage(self, chat_id: int, now: datetime) -> tuple[int, list[tuple[str, datetime]]]:
        """Return the global daily tally and a chat's rolling week of delivered media."""
        day = (now - timedelta(days=1)).isoformat()
        week = (now - timedelta(days=7)).isoformat()

        def read() -> tuple[int, list[tuple[str, datetime]]]:
            kinds = """role = 'assistant' AND json_valid(media_json)
                       AND json_extract(media_json, '$.kind') IN ('voice', 'video_note', 'photo')"""
            # A video note's fresh still also cost the studio an image, delivered note or not: stills count on their own.
            total = self._conn.execute(
                f"SELECT (SELECT count(*) FROM messages WHERE created_at > ? AND {kinds}) "
                "+ (SELECT count(*) FROM studio_stills WHERE created_at > ?)", (day, day),
            ).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT media_json, created_at FROM messages WHERE chat_id = ? AND created_at > ? AND {kinds}",
                (str(chat_id), week),
            )
            result = []
            for row in rows:
                media = json.loads(row["media_json"])
                kind = "special" if media["kind"] == "video_note" and media.get("special") is True else media["kind"]
                result.append((kind, datetime.fromisoformat(row["created_at"])))
            return total, result

        return await self._run(read)

    async def record_still(self, chat_id: int, now: datetime) -> None:
        """A fresh still was made for a video note; it counts toward the daily total whether or not the note is sent."""
        def write() -> None:
            with self._tx() as conn:
                conn.execute("INSERT INTO studio_stills (chat_id, created_at) VALUES (?, ?)", (str(chat_id), now.isoformat()))

        await self._run(write)

    async def declare_event_day(
        self, day: str, title: str, multiplier: float, now: datetime, per_week: int,
    ) -> tuple[int | None, str]:
        """Record an event day unless the weekly allowance is used up or the day is already one; returns (id, reason).
        `day` is an ISO date in the owner's time zone. A cancelled day doesn't count toward the allowance."""
        def write() -> tuple[int | None, str]:
            with self._tx() as conn:
                first = date.fromisoformat(day)
                near = conn.execute(
                    "SELECT day FROM event_days WHERE cancelled_at IS NULL AND day > ? AND day < ?",
                    ((first - timedelta(days=7)).isoformat(), (first + timedelta(days=7)).isoformat()),
                ).fetchall()
                if any(row["day"] == day for row in near):
                    return None, "that day is already an event day"
                if len(near) >= per_week:
                    return None, "the weekly allowance of event days is used up"
                cursor = conn.execute(
                    "INSERT INTO event_days (day, title, multiplier, declared_at) VALUES (?, ?, ?, ?)",
                    (day, title, multiplier, now.isoformat()),
                )
                return cursor.lastrowid, ""

        return await self._run(write)

    async def event_days(self, since: str, *, cancelled: bool = True) -> list[dict[str, Any]]:
        """Event days from the ISO date `since` on, soonest first."""
        def read() -> list[dict[str, Any]]:
            rows = self._conn.execute(
                "SELECT id, day, title, multiplier, declared_at, cancelled_at FROM event_days WHERE day >= ? "
                + ("" if cancelled else "AND cancelled_at IS NULL ") + "ORDER BY day, id", (since,),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(read)

    async def cancel_event_day(self, event_id: int, now: datetime) -> bool:
        def write() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE event_days SET cancelled_at = ? WHERE id = ? AND cancelled_at IS NULL",
                    (now.isoformat(), event_id),
                ).rowcount == 1

        return await self._run(write)

    async def authored_from(self) -> int:
        """The first messages.id whose `authored` says whether it is the owner's own words (migration 0072): an older
        row's 0 is the column's default, not a forward."""
        value = await self.kv_get("authored_from")
        try:
            return int(value) if value else 0
        except ValueError:
            return 0  # strict: every row's `authored` counts

    async def kv_get(self, key: str) -> str | None:
        return await self._run(self._kv_get, key)

    def _kv_get(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row is not None else None

    async def kv_set(self, key: str, value: str) -> None:
        await self.kv_set_many({key: value})

    async def kv_claim(self, key: str, value: str) -> bool:
        """Create `key` only if it does not exist yet; True when this call created it. The check and the write are one
        statement, so of two callers at once exactly one wins."""
        def claim() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "INSERT OR IGNORE INTO kv (key, value, updated_at) VALUES (?, ?, ?)", (key, value, _now()),
                ).rowcount == 1

        return await self._run(claim)

    async def kv_swap(self, key: str, expected: str, value: str) -> bool:
        """Set `key` to `value` only while it still holds `expected`; True when it did."""
        def swap() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE kv SET value = ?, updated_at = ? WHERE key = ? AND value = ?", (value, _now(), key, expected),
                ).rowcount == 1

        return await self._run(swap)

    async def kv_delete(self, key: str) -> None:
        await self._run(self._conn.execute, "DELETE FROM kv WHERE key = ?", (key,))

    async def kv_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """Every (key, value) pair whose key starts with `prefix`."""
        return await self._run(self._kv_prefix, prefix)

    def _kv_prefix(self, prefix: str) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT key, value FROM kv WHERE key >= ? AND key < ? ORDER BY key",
            (prefix, prefix + "\uffff"),
        ).fetchall()
        return [(row[0], row[1]) for row in rows]

    async def kv_set_many(self, values: dict[str, str]) -> None:
        await self._run(self._kv_set_many, values)

    def _kv_set_many(self, values: dict[str, str]) -> None:
        with self._tx() as conn:
            self._write_kv(conn, values)

    async def kv_update(
        self, keys: Iterable[str], change: Callable[[dict[str, str | None]], dict[str, str]],
        *, under: AbstractContextManager[Any] | None = None,
    ) -> None:
        """Rewrite kv rows in one transaction: `change` gets the current value of each of `keys` (None when missing) and
        returns the values to write. `under` (a lock, say) is held from before the read until after the commit, so what
        `change` checks under it stays true until the rows it decides are written."""
        def update() -> None:
            with under or nullcontext(), self._tx() as conn:
                self._write_kv(conn, change({key: self._kv_get(key) for key in keys}))

        await self._run(update)

    def _write_kv(self, conn: sqlite3.Connection, values: dict[str, str]) -> None:
        now = _now()
        conn.executemany(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            [(key, value, now) for key, value in values.items()],
        )

    # ---- turn log ---------------------------------------------------------

    async def record_turn(
        self, at: datetime, chat_id: int, scope: Scope, calls: int, trace: list[str], model: str, fallback: bool,
        duration_ms: int, outcome: str, *, model_calls: list[dict] | None = None,
        first_bubble_ms: int | None = None, last_bubble_ms: int | None = None,
    ) -> int | None:
        """Save one turn; returns its row id."""
        cursor = await self._run(
            self._conn.execute,
            "INSERT INTO turns (at, chat_id, scope, calls, trace, model, fallback, duration_ms, outcome, "
            "model_calls, first_bubble_ms, last_bubble_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (at.astimezone(timezone.utc).isoformat(), str(chat_id), scope, calls, json.dumps(trace), model,
             int(fallback), duration_ms, outcome, json.dumps(model_calls or []), first_bubble_ms, last_bubble_ms),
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
                "started_at = CASE WHEN ? = 'running' THEN coalesce(started_at, ?) ELSE started_at END, "
                "finished_at = CASE WHEN ? IN ('done', 'failed', 'cancelled') THEN ? ELSE finished_at END "
                f"WHERE id = ? AND chat_id = ? AND status IN ({placeholders}) "
                "AND (? IS NULL OR steps = ?) AND (? IS NULL OR public_id = ?) RETURNING *",
                (status, steps, result, error, outcome, status, now, status, now, task_id, chat_id, *expected,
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
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM self_tasks WHERE (? IS NULL OR status = ?) ORDER BY id DESC LIMIT ?", (status, status, limit),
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

    async def stage_plugins(self, manifests: list[tuple[str, str, str]]) -> None:
        def stage() -> None:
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

        await self._run(stage)

    async def list_plugins(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute("SELECT * FROM plugins ORDER BY name")])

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

    # ---- proposals and reminders -----------------------------------------

    # ---- cross-chat delivery -----------------------------------------------

    @staticmethod
    def _rekey_cross_chat(conn: sqlite3.Connection, old: int, new: int, title: str) -> None:
        conn.execute("UPDATE cross_chat SET source_chat_id = ? WHERE source_chat_id = ?", (new, old))
        moved = conn.execute(
            "UPDATE cross_chat SET target_chat_id = ? WHERE target_chat_id = ? RETURNING proposal_id", (new, old),
        ).fetchall()
        for row in moved:
            if row["proposal_id"] is not None:
                conn.execute(
                    "UPDATE proposals SET body_json = json_set(body_json, '$.target_chat_id', ?, '$.target_title', ?), "
                    "title = ? WHERE id = ?",
                    (new, title[:128], f'Send a message to "{title[:128]}"', row["proposal_id"]),
                )

    async def rekey_outstanding_cross_chat(self) -> None:
        """Pick up group upgrades made by a previous release that did not know about these rows."""
        def rekey() -> None:
            with self._tx() as conn:
                candidates = conn.execute(
                    "SELECT m.old_chat_id, m.new_chat_id, c.title FROM chat_migrations m JOIN chats c "
                    "ON c.chat_id = m.new_chat_id WHERE EXISTS (SELECT 1 FROM cross_chat x "
                    "WHERE x.status IN ('awaiting_approval', 'queued', 'sending') "
                    "AND (x.target_chat_id = CAST(m.old_chat_id AS INTEGER) "
                    "OR x.source_chat_id = CAST(m.old_chat_id AS INTEGER)))",
                ).fetchall()
                for old, new, title in candidates:
                    self._rekey_cross_chat(conn, int(old), int(new), title or new)

        await self._run(rekey)

    async def people_names(self) -> dict[str, str]:
        """Each known person's name by Telegram user ID, as the dashboard labels their notes file: the name they
        go by, else their display name, else their handle."""
        def select() -> dict[str, str]:
            rows = self._conn.execute(
                "SELECT telegram_user_id, preferred_name, display_name, current_handle FROM people_identities "
                "WHERE telegram_user_id IS NOT NULL",
            ).fetchall()
            names = {}
            for user_id, preferred, display, handle in rows:
                if name := (preferred or display or (f"@{handle}" if handle else "")).strip():
                    names[str(user_id)] = name
            return names

        return await self._run(select)

    async def known_people(self) -> list[tuple[list[str], list[str]]]:
        """Everyone Dom knows, each as the names they go by (preferred and display) and every handle they have used."""
        def select() -> list[tuple[list[str], list[str]]]:
            people = []
            for preferred, display, current, known in self._conn.execute(
                "SELECT preferred_name, display_name, current_handle, known_handles_json FROM people_identities",
            ):
                names, handles = (
                    list(dict.fromkeys(label.strip() for label in labels if label and label.strip()))
                    for labels in ((preferred, display), (current, *json.loads(known or "[]")))
                )
                people.append((names, handles))
            return people

        return await self._run(select)

    async def people_called(self, who: str) -> list[tuple[int, str]]:
        """The known people `who` names, as (Telegram user ID, label): a name they go by, their display name, one word
        of either ("Robin" for "Robin Lee"), or a handle they have used, with or without the @, case ignored."""
        want = " ".join(who.casefold().lstrip("@").split())

        def select() -> list[tuple[int, str]]:
            found = []
            for user_id, preferred, display, handle, handles in self._conn.execute(
                "SELECT telegram_user_id, preferred_name, display_name, current_handle, known_handles_json "
                "FROM people_identities WHERE telegram_user_id IS NOT NULL",
            ).fetchall():
                try:
                    known = json.loads(handles or "[]")
                except ValueError:
                    known = []
                names = {" ".join(str(n).casefold().split()) for n in (preferred, display) if n}
                words = {word for name in names for word in name.split()}
                tags = {str(h).casefold().lstrip("@") for h in (handle, *known) if h}
                if want and (want in names or want in words or want in tags):
                    found.append((int(user_id), (preferred or display or (f"@{handle}" if handle else "")).strip()))
            return found

        return await self._run(select)

    async def set_preferred_name(self, user_id: int, name: str) -> str | None:
        """Save the name this person goes by (what the People list and entity chips show) and return it as saved, or
        None when no one has that Telegram user ID. The profile path and display name stay as they are."""
        def update() -> str | None:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE people_identities SET preferred_name = ?, updated_at = ? WHERE telegram_user_id = ?",
                    (name, _now(), user_id),
                )
                if not cur.rowcount:
                    return None
                return conn.execute(
                    "SELECT preferred_name FROM people_identities WHERE telegram_user_id = ?", (user_id,),
                ).fetchone()[0]

        return await self._run(update)

    async def person_handle(self, user_id: int) -> str:
        def select() -> str:
            row = self._conn.execute(
                "SELECT current_handle FROM people_identities WHERE telegram_user_id = ?", (user_id,),
            ).fetchone()
            return (row[0] or "") if row else ""

        return await self._run(select)

    async def person_labels(self, user_id: int, *, preferred: bool = True) -> list[str]:
        """What one person goes by now: the name they go by, their display name and their handle (with the @), those they
        have. `preferred=False` leaves out the name the owner set for them, which only his DM knows them by."""
        def select() -> list[str]:
            row = self._conn.execute(
                "SELECT preferred_name, display_name, current_handle FROM people_identities WHERE telegram_user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                return []
            name_set, display, handle = row
            return [name for name in (name_set if preferred else "", display, f"@{handle.lstrip('@')}" if handle else "")
                    if name]

        return await self._run(select)

    async def add_owner_delivery(
        self, kind: str, source: int, text: str, reason: str, now: datetime,
        *, sender: int | None = None, msg_id: int | None = None, ask: dict[str, Any] | None = None,
    ) -> bool:
        """File an alert or a note for the owner's DM, within its limits. With `ask` (the fields of an `ask` item, as
        `dom.mind` gives them), the same transaction notes the item and links the delivery to it; a delivery the limits
        refuse still notes it, dropped, for the log."""
        def insert() -> bool:
            with self._tx() as conn:
                # One item per message: an ask already noted for it (a repeated update, or an alert before Dom's own
                # note) is not noted again, but the delivery goes or not by its own limits, as without items.
                noted = ask is not None and ask.get("source_msg_id") is not None and conn.execute(
                    "SELECT 1 FROM mind WHERE kind = 'ask' AND source_chat_id = ? AND source_msg_id = ?",
                    (source, ask["source_msg_id"]),
                ).fetchone() is not None
                filed = self._owner_delivery(conn, kind, source, text, reason, now, sender, msg_id)
                if ask is not None and not noted:
                    item = self._insert_mind_item(conn, "ask", source, now, **ask)
                    if filed is None:
                        conn.execute(
                            "UPDATE mind SET state = 'dropped', drop_reason = 'limit' WHERE id = ?", (item,),
                        )
                    else:
                        conn.execute("UPDATE cross_chat SET mind_id = ? WHERE id = ?", (item, filed))
                return filed is not None

        return await self._run(insert)

    def _owner_delivery(
        self, conn: sqlite3.Connection, kind: str, source: int, text: str, reason: str, now: datetime,
        sender: int | None, msg_id: int | None,
    ) -> int | None:
        """The new delivery's id, or None when its limits refuse it."""
        hour = (now - timedelta(hours=1)).isoformat()
        interval = (now - timedelta(minutes=15 if kind == "alert" else 10)).isoformat()
        at = now.isoformat()
        if self.owner_id is None or not self._is_chat_approved(str(source)) or source == self.owner_id:
            return None
        if kind == "alert" and source < 0 and (conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND sender_user_id = ? AND role = 'user' "
            "AND is_bot = 0 AND julianday(created_at) > julianday(?) LIMIT 1",
            (str(source), self.owner_id, interval),
        ).fetchone()):
            return None
        recent = conn.execute(
            "SELECT kind, source_chat_id, sender_user_id, created_at FROM cross_chat "
            "WHERE kind IN ('alert', 'owner_note') AND created_at > ?", (hour,),
        ).fetchall()
        if len(recent) >= 6 or any(
            row["source_chat_id"] == source and row["kind"] == kind
            and (row["created_at"] > interval or (kind == "alert" and row["sender_user_id"] == sender))
            for row in recent
        ):
            return None
        row = conn.execute(
            "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, sender_user_id, "
            "source_message, status, created_at, queued_at, updated_at, status_history) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, json_array(json_object('status', 'queued', 'at', ?))) "
            "ON CONFLICT DO NOTHING RETURNING id",
            (kind, source, self.owner_id, text, reason, sender,
             f"{source}:{msg_id}" if msg_id is not None else None, at, at, at, at),
        ).fetchone()
        return row[0] if row is not None else None

    def _cross_chat_send_count(self, day_start: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM cross_chat WHERE kind = 'message' AND "
            "((status = 'sent' AND updated_at >= ?) OR "
            "(status = 'dropped' AND drop_reason = 'may not have been sent' AND sending_at >= ?))",
            (day_start, day_start),
        ).fetchone()[0]

    def _card_limit(self, at: str, day_start: str) -> str | None:
        pending = self._conn.execute(
            "SELECT COUNT(*) FROM proposals WHERE kind = 'cross_chat' AND status = 'pending' "
            "AND julianday(created_at) > julianday(?) - 2.0 / 24", (at,),
        ).fetchone()[0]
        if pending >= 3:
            return "There are already three messages waiting for the owner's OK."
        if self._cross_chat_send_count(day_start) >= 10:
            return "The daily limit for messages to other chats has been reached."
        return None

    async def card_limit(self, at: str, day_start: str) -> str | None:
        """Why no card for another chat may be filed now (three waiting, the day's limit), or None."""
        return await self._run(self._card_limit, at, day_start)

    async def create_cross_chat_card(
        self, body: dict, at: str, day_start: str, *, auto_approved: bool = False, undo_seconds: int | None = None,
        mind_id: int | None = None,
    ) -> None:
        """File a message for another chat with the owner. `auto_approved` files it already approved and queued, with
        its own source so the Waiting page shows it went out without a card (the owner asked, and the checks were clean).
        `undo_seconds` holds that queued send back for the owner's window to cancel it. The history says "Queued":
        only the delivery worker's `sent` transition says it reached the chat. `mind_id` links it to the `ask` it
        answers (dom.mind), at most once per chat while an earlier answer is pending or sent; or to the `follow_up` it
        carries from a group to that person's own DM (dom.follow_ups), the one thing Dom files from a chat that is not
        the owner's. That item waits on this delivery (`_follow_delivery`)."""
        def create() -> None:
            source, target = body["source_chat_id"], body["target_chat_id"]
            with self._tx() as conn:
                follow_up = conn.execute(
                    "SELECT * FROM mind WHERE id = ? AND kind = 'follow_up'", (mind_id,),
                ).fetchone() if mind_id is not None else None
                if follow_up is not None:
                    if (follow_up["source_chat_id"], follow_up["target_chat_id"]) != (source, target) or source == target:
                        raise ValueError("A follow-up goes only from where it was said to the chat it was decided for.")
                    if follow_up["state"] != "acting":
                        raise ValueError("That follow-up is no longer waiting to be sent.")
                elif not self._is_owner_chat(source):
                    raise ValueError("Only the owner can publish messages to other chats.")
                if self._is_owner_chat(target):
                    raise ValueError("Choose a group or a friend's chat.")
                if self._resolve_chat_id(str(target)) != str(target) or not self._is_chat_approved(str(target)):
                    raise ValueError("That chat is no longer available. Choose it again.")
                if (full := self._card_limit(at, day_start)) is not None:
                    raise CrossChatFull(full)
                if undo_seconds is not None and conn.execute(
                    "SELECT COUNT(*) FROM cross_chat WHERE status = 'queued' AND send_after IS NOT NULL",
                ).fetchone()[0] >= MAX_PENDING_SENDS:
                    raise CrossChatFull("There are already three messages about to go out. Wait for them or let the owner cancel one.")
                if mind_id is not None and conn.execute(
                    "SELECT 1 FROM cross_chat WHERE mind_id = ? AND target_chat_id = ? AND status != 'dropped'",
                    (mind_id, target),
                ).fetchone():
                    raise ValueError("You already passed the owner's answer on to that chat.")
                status = "queued" if auto_approved else "awaiting_approval"
                # Until the owner is shown the preview `send_after` only carries the window's length (filing time plus
                # window); `set_cross_chat_preview` makes it the real time the send may go out.
                send_after = (datetime.fromisoformat(at) + timedelta(seconds=undo_seconds)).isoformat() if undo_seconds is not None else None
                body["item_id"] = conn.execute(
                    "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, status, "
                    "created_at, updated_at, send_after, mind_id, status_history) VALUES ('message', ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, json_array(json_object('status', ?, 'at', ?))) RETURNING id",
                    (source, target, body["text"], body["reason"], status, at, at, send_after, mind_id, status, at),
                ).fetchone()[0]
                kind_label = "video note" if body.get("video_note") else "voice note" if body.get("voice") else "message"
                title = f'Send a {kind_label} to "{body["target_title"]}"'
                proposal_source = UNDO_SENT_SOURCE if undo_seconds is not None else AUTO_SENT_SOURCE if auto_approved else "message_chat"
                proposal_row = conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at, status, decided_at) "
                    "VALUES ('cross_chat', ?, ?, ?, ?, ?, ?) RETURNING id",
                    (title, json.dumps(body), proposal_source, at,
                     "approved" if auto_approved else "pending", at if auto_approved else None),
                ).fetchone()
                proposal_id = proposal_row[0]
                # read after the insert: RETURNING shows the row before the AFTER INSERT trigger gave it its public id
                proposal_ref = conn.execute("SELECT public_id FROM proposals WHERE id = ?", (proposal_id,)).fetchone()[0]
                conn.execute("UPDATE cross_chat SET proposal_id = ? WHERE id = ?", (proposal_id, body["item_id"]))
                if follow_up is not None:
                    shown = "shown to the owner first, in his DM"
                    conn.execute(
                        "UPDATE mind SET state = 'waiting', updated_at = ?, "
                        "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) WHERE id = ?",
                        (at, shown, shown, mind_id),
                    )
                # Auto-approved only means queued: the worker's own `sent` transition says when it was delivered.
                if undo_seconds is not None:
                    asked = ", with no card because you asked for it" if body.get("asked_by_owner") else ""
                    event = f"Queued #{proposal_ref} to send in {undo_seconds} s unless you cancel it{asked}: {title}"
                elif auto_approved:
                    event = f"Queued #{proposal_ref} without a card: {title}"
                else:
                    event = f"Proposed #{proposal_ref}: {title}"
                self._insert_owner_event(conn, event, at)
            self._append_owner_event_transcript(event, at)

        await self._run(create)

    async def pending_cross_chat_sends(self) -> list[dict[str, Any]]:
        """Messages waiting out their undo window, soonest first."""
        def select() -> list[dict[str, Any]]:
            return [dict(row) for row in self._conn.execute(
                "SELECT c.*, p.body_json AS proposal_body_json FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id "
                "WHERE c.status = 'queued' AND c.send_after IS NOT NULL ORDER BY c.send_after, c.id",
            )]

        return await self._run(select)

    async def cancel_cross_chat_send(self, item_id: int, at: str) -> str:
        """Cancel a send still inside its undo window. Answers what became of it: `cancelled`, or why it was not
        (`cancelled before`, `sent`, `sending`, `card`, `unknown`). The status change is the one atomic step, so a
        cancel and the worker's delivery claim cannot both win."""
        def cancel() -> str:
            event = None
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, (SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c WHERE c.id = ?", (item_id,),
                ).fetchone()
                if row is None or row["kind"] != "message":
                    return "unknown"
                if row["status"] != "queued" or row["send_after"] is None:
                    if row["status"] == "dropped":
                        return "cancelled before" if row["drop_reason"] == "cancelled" else "unknown"
                    return {"sent": "sent", "sending": "sending", "awaiting_approval": "card"}.get(
                        row["status"], "sending" if row["status"] == "queued" else "unknown",
                    )
                conn.execute(
                    "UPDATE cross_chat SET status = 'dropped', drop_reason = 'cancelled', updated_at = ?, "
                    "status_history = json_insert(status_history, '$[#]', json_object('status', 'dropped', 'at', ?)) WHERE id = ?",
                    (at, at, item_id),
                )
                conn.execute(
                    "UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ? AND status = 'approved'",
                    (at, row["proposal_id"]),
                )
                if row["mind_id"] is not None:  # an ask waits for another try; a follow-up is over
                    self._follow_delivery(conn, row["mind_id"], "message", "dropped", "cancelled", at)
                title = row["target_title"] or str(row["target_chat_id"])
                event = f'Cancelled the send to "{title}": {" ".join(row["text"].split())[:80]}'
                self._insert_owner_event(conn, event, at)
            self._append_owner_event_transcript(event, at)
            return "cancelled"

        return await self._run(cancel)

    async def demote_cross_chat_send(self, item_id: int, at: str, why: str) -> bool:
        """Turn a pending send that must not go out by itself into the usual approval card."""
        def demote() -> bool:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, p.body_json AS proposal_body_json FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id "
                    "WHERE c.id = ? AND c.status = 'queued' AND c.send_after IS NOT NULL", (item_id,),
                ).fetchone()
                if row is None:
                    return False
                conn.execute(
                    "UPDATE cross_chat SET status = 'awaiting_approval', send_after = NULL, card_claimed_at = NULL, "
                    "updated_at = ?, status_history = json_insert(status_history, '$[#]', json_object('status', "
                    "'awaiting_approval', 'at', ?)) WHERE id = ?", (at, at, item_id),
                )
                conn.execute(
                    "UPDATE proposals SET status = 'pending', decided_at = NULL, source = ?, created_at = ? WHERE id = ?",
                    (CARD_AFTER_UNDO_SOURCE, at, row["proposal_id"]),
                )
                title = json.loads(row["proposal_body_json"]).get("target_title") or str(row["target_chat_id"])
                event = f'The send to "{title}" was not sent by itself ({why}), so it waits for your OK as #{self._public_id_in(conn, "p", row["proposal_id"])}'
                self._insert_owner_event(conn, event, at)
            self._append_owner_event_transcript(event, at)
            return True

        return await self._run(demote)

    async def claim_cross_chat_preview(self, item_id: int, at: str) -> dict[str, Any] | None:
        """Take the one chance to show the owner a pending send's preview; None when it was taken or the send is over."""
        def claim() -> dict[str, Any] | None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, p.body_json AS proposal_body_json FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id "
                    "WHERE c.id = ? AND c.status = 'queued' AND c.send_after IS NOT NULL AND c.card_claimed_at IS NULL",
                    (item_id,),
                ).fetchone()
                if row is None:
                    return None
                conn.execute("UPDATE cross_chat SET card_claimed_at = ? WHERE id = ?", (at, item_id))
                return dict(row)

        return await self._run(claim)

    async def set_cross_chat_preview(self, item_id: int, message_id: int | None, shown_at: str | None = None) -> None:
        """Record the owner's preview message (None clears it once it is settled). Showing it starts the undo window:
        `send_after` becomes `shown_at` plus the window the draft was filed with, so a send is never due before its
        preview reached the owner and the whole window has passed."""
        def record() -> None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT created_at, send_after FROM cross_chat WHERE id = ? AND status = 'queued' AND send_after IS NOT NULL",
                    (item_id,),
                ).fetchone()
                send_after = None
                if message_id is not None and shown_at is not None and row is not None:
                    window = datetime.fromisoformat(row["send_after"]) - datetime.fromisoformat(row["created_at"])
                    send_after = (datetime.fromisoformat(shown_at) + window).isoformat()
                conn.execute(
                    "UPDATE cross_chat SET preview_msg_id = ?, send_after = COALESCE(?, send_after) WHERE id = ?",
                    (message_id, send_after, item_id),
                )

        await self._run(record)

    async def finished_cross_chat_previews(self) -> list[dict[str, Any]]:
        """Previews whose send is no longer pending, so their Cancel button must become the outcome."""
        def select() -> list[dict[str, Any]]:
            return [dict(row) for row in self._conn.execute(
                "SELECT id, preview_msg_id, status, drop_reason, sent_msg_id FROM cross_chat WHERE preview_msg_id IS NOT NULL "
                "AND status IN ('sent', 'dropped', 'awaiting_approval')",
            )]

        return await self._run(select)

    async def cross_chat_item(self, item_id: int) -> dict[str, Any] | None:
        """One row of the queue, as `cross_chat_items` gives it, however old."""
        rows = await self.cross_chat_items(item_id=item_id)
        return rows[0] if rows else None

    async def cross_chat_items(self, *, work: bool = False, item_id: int | None = None) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            predicate = "WHERE c.status IN ('awaiting_approval', 'queued', 'sending')" if work else ""
            order = "ORDER BY c.created_at, c.id" if work else "ORDER BY c.created_at DESC, c.id DESC LIMIT 20"
            params: tuple = ()
            if item_id is not None:
                predicate, order, params = "WHERE c.id = ?", "", (item_id,)
            return [dict(row) for row in self._conn.execute(
                "SELECT c.*, p.status AS approval_status, p.created_at AS card_created_at, p.body_json AS proposal_body_json, "
                "(SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title, "
                "(SELECT shadow FROM mind WHERE id = c.mind_id) AS mind_shadow, "
                "(SELECT state FROM mind WHERE id = c.mind_id) AS mind_state, "
                "(SELECT expires_at FROM mind WHERE id = c.mind_id) AS mind_expires_at "
                f"FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id {predicate} {order}", params,
            )]

        return await self._run(select)

    async def claim_cross_chat_card(self, item_id: int, at: str) -> dict[str, Any] | None:
        def claim() -> dict[str, Any] | None:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT p.* FROM cross_chat c JOIN proposals p ON c.proposal_id = p.id "
                    "WHERE c.id = ? AND c.status = 'awaiting_approval' AND p.status = 'pending' "
                    "AND c.card_claimed_at IS NULL AND julianday(p.created_at) > julianday(?) - 2.0 / 24",
                    (item_id, at),
                ).fetchone()
                if row is None:
                    return None
                conn.execute("UPDATE cross_chat SET card_claimed_at = ? WHERE id = ?", (at, item_id))
                return dict(row)

        return await self._run(claim)

    async def change_cross_chat(
        self, item_id: int, before: str, after: str, at: str, *, target: int | None = None,
        day_start: str | None = None, reason: str | None = None, sent_msg_id: int | None = None,
        text: str | None = None, quiet: bool = False, note: str | None = None,
    ) -> bool:
        """Move one delivery from `before` to `after`. `text` replaces what it says (a ping sent in Dom's own words);
        `quiet` adds no note to the owner's DM (it is there already, as Dom's own message); `note` is the note to add
        instead of the row's own (the fixed lines of several pings sent as one message)."""
        def change() -> bool:
            event = None
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, p.status AS approval_status, "
                    "(SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c LEFT JOIN proposals p ON c.proposal_id = p.id WHERE c.id = ? AND c.status = ?",
                    (item_id, before),
                ).fetchone()
                if row is None or (target is not None and target != row["target_chat_id"]):
                    return False
                if after == "sending" and row["send_after"] is not None and (
                    row["preview_msg_id"] is None or datetime.fromisoformat(at) < datetime.fromisoformat(row["send_after"])
                ):
                    return False  # the owner was not shown it yet, or it is still inside his undo window
                status, why = after, reason
                if status == "sending":
                    if not self._is_chat_approved(str(row["target_chat_id"])):
                        status, why = "dropped", "chat gone"
                    elif row["kind"] == "message":
                        if row["approval_status"] != "approved":
                            status, why = "dropped", "refused"
                        elif datetime.fromisoformat(at) - datetime.fromisoformat(row["created_at"]) >= timedelta(hours=2):
                            status, why = "dropped", "expired"
                        elif day_start is not None and self._cross_chat_send_count(day_start) >= 10:
                            status, why = "dropped", "daily limit"
                if status == "dropped":
                    title = row["target_title"] or str(row["target_chat_id"])
                    words = " ".join(row["text"].split())[:80]
                    event = f'Delivery to "{title}" dropped ({why}): {words}'
                    if why == "expired":
                        conn.execute(
                            "UPDATE proposals SET status = 'expired', decided_at = ? "
                            "WHERE id = ? AND status IN ('pending', 'approved')", (at, row["proposal_id"]),
                        )
                elif status == "sent":
                    if row["kind"] == "alert":
                        event = row["text"]
                    elif row["kind"] == "message":
                        title = row["target_title"] or str(row["target_chat_id"])
                        event = f'Sent to "{title}": {row["text"][:80]}'
                conn.execute(
                    "UPDATE cross_chat SET status = ?, updated_at = ?, drop_reason = ?, sent_msg_id = ?, "
                    "queued_at = CASE WHEN ? = 'queued' THEN COALESCE(queued_at, ?) ELSE queued_at END, "
                    "sending_at = CASE WHEN ? = 'sending' THEN ? ELSE sending_at END, "
                    "send_after = CASE WHEN ? = 'queued' THEN NULL ELSE send_after END, "
                    "status_history = json_insert(status_history, '$[#]', json_object('status', ?, 'at', ?)) WHERE id = ?",
                    (status, at, why, sent_msg_id, status, at, status, at, status, status, at, item_id),
                )
                if text is not None:
                    conn.execute("UPDATE cross_chat SET text = ? WHERE id = ?", (text, item_id))
                if quiet:
                    event = None
                elif note is not None and event is not None:
                    event = note
                if event and self.owner_id is not None:
                    self._insert_owner_event(conn, event, at)
                if row["mind_id"] is not None and status in ("sent", "dropped"):
                    self._follow_delivery(conn, row["mind_id"], row["kind"], status, why, at)
            if event:
                self._append_owner_event_transcript(event, at)
            return status == after

        return await self._run(change)

    @staticmethod
    def _follow_delivery(conn: sqlite3.Connection, item_id: int, kind: str, status: str, why: str | None, at: str) -> None:
        """An item follows the delivery that carries it: a ping that reached the owner waits for his answer; one that
        did not is dropped with the delivery's reason. The owner's answer, once it reached the asking chat, closes the
        ask; one that did not go (cancelled, refused) leaves it waiting for another try."""
        mind = conn.execute("SELECT kind FROM mind WHERE id = ?", (item_id,)).fetchone() if kind == "message" else None
        if mind is not None and mind[0] == "news":
            # news on a card: done once it reached the chat, dropped when the owner said no or it could not go
            done = status == "sent"
            conn.execute(
                "UPDATE mind SET state = ?, drop_reason = CASE WHEN ? THEN drop_reason ELSE ? END, updated_at = ?, "
                "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                "WHERE id = ? AND state IN ('acting', 'waiting')",
                ("done" if done else "dropped", done, why or "not sent", at, *(["passed on"] * 2 if done else
                 [f"not sent: {why or 'not sent'}"] * 2), item_id),
            )
            return
        if mind is not None and mind[0] == "follow_up":
            # A follow-up carried to someone's own DM ends with its delivery: done once it went out (when, for the
            # once-in-three-days rule), else dropped with why (cancelled, refused on its card, a check at the send).
            if status == "sent":
                conn.execute(
                    "UPDATE mind SET state = 'done', updated_at = ?, due_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND state IN ('open', 'acting', 'waiting')",
                    (at, at, FOLLOWED_UP_IN_DM, FOLLOWED_UP_IN_DM, item_id),
                )
            else:
                why = f"not sent: {why or 'not sent'}"
                conn.execute(
                    "UPDATE mind SET state = 'dropped', drop_reason = ?, updated_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND state IN ('open', 'acting', 'waiting')",
                    (why, at, why, why, item_id),
                )
            return
        if kind == "message":
            if status == "sent":
                conn.execute(
                    "UPDATE mind SET state = 'done', updated_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND state IN ('open', 'acting', 'waiting')",
                    (at, ANSWER_PASSED, ANSWER_PASSED, item_id),
                )
            return
        if status == "sent":
            state = "waiting" if kind in ("alert", "owner_note") else "done"
            conn.execute(
                "UPDATE mind SET state = ?, updated_at = ? WHERE id = ? AND state IN ('open', 'acting')", (state, at, item_id),
            )
        else:
            conn.execute(
                "UPDATE mind SET state = 'dropped', drop_reason = ?, updated_at = ? WHERE id = ? "
                "AND state IN ('open', 'acting')", (why or "not sent", at, item_id),
            )

    async def claim_unsend(self, item_id: int, at: datetime) -> tuple[str, dict[str, Any] | None]:
        """Take a sent message back: mark it unsent, once, if Telegram still lets a bot delete it. Answers `claimed`
        with the row, or why not (`unsent before`, `too old`, `not sent`, `unknown`)."""
        def claim() -> tuple[str, dict[str, Any] | None]:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, (SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c WHERE c.id = ? AND c.kind = 'message'", (item_id,),
                ).fetchone()
                if row is None:
                    return "unknown", None
                if row["unsent_at"] is not None:
                    return "unsent before", None
                if row["status"] != "sent" or row["sent_msg_id"] is None:
                    return "not sent", None
                if at - datetime.fromisoformat(row["updated_at"]) >= UNSEND_WINDOW:
                    return "too old", None
                conn.execute("UPDATE cross_chat SET unsent_at = ? WHERE id = ?", (_iso(at), item_id))
                return "claimed", dict(row)

        return await self._run(claim)

    async def finish_unsend(self, item_id: int, at: datetime, *, deleted: bool) -> None:
        """After the delete: tell the owner's DM it was taken back, or give the claim back when Telegram refused."""
        def finish() -> None:
            event = None
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT c.*, (SELECT title FROM chats WHERE chat_id = CAST(c.target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat c WHERE c.id = ?", (item_id,),
                ).fetchone()
                if row is None:
                    return
                if not deleted:
                    conn.execute("UPDATE cross_chat SET unsent_at = NULL WHERE id = ?", (item_id,))
                    return
                conn.execute(
                    "UPDATE cross_chat SET status_history = json_insert(status_history, '$[#]', "
                    "json_object('status', 'unsent', 'at', ?)) WHERE id = ?", (_iso(at), item_id),
                )
                if row["mind_id"] is not None:
                    conn.execute(
                        "UPDATE mind SET updated_at = ?, why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, "
                        "1, 600) WHERE id = ?", (_iso(at), "the owner unsent it", "the owner unsent it",
                                                 row["mind_id"]),
                    )
                title = row["target_title"] or str(row["target_chat_id"])
                event = f'Unsent the message to "{title}": {" ".join(row["text"].split())[:80]}'
                if self.owner_id is not None:
                    self._insert_owner_event(conn, event, _iso(at))
            if event and self.owner_id is not None:
                self._append_owner_event_transcript(event, _iso(at))

        await self._run(finish)

    async def prune_cross_chat(self, before: datetime) -> None:
        """Drop old finished messages to other chats. An undo send's proposal has no other record of how it ended, so
        its outcome (sent, or dropped and why) is copied into the proposal's body first, in the same transaction."""
        cutoff = before.astimezone(timezone.utc).isoformat()

        def prune() -> None:
            with self._tx() as conn:
                for row in conn.execute(
                    "SELECT p.id, p.body_json, c.status, c.drop_reason FROM cross_chat c JOIN proposals p "
                    "ON p.id = c.proposal_id WHERE c.created_at < ? AND c.status IN ('sent', 'dropped') AND p.source = ?",
                    (cutoff, UNDO_SENT_SOURCE),
                ).fetchall():
                    body = json.loads(row["body_json"] or "{}")
                    body["send_outcome"] = {"status": row["status"], "drop_reason": row["drop_reason"]}
                    conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(body), row["id"]))
                conn.execute("DELETE FROM cross_chat WHERE created_at < ? AND status IN ('sent', 'dropped')", (cutoff,))

        await self._run(prune)

    # ---- what Dom has going on across his chats (dom.mind) -------------------

    async def add_mind_item(
        self, kind: str, source_chat_id: int, source_scope: str, gist: str, at: datetime, expires_at: datetime,
        *, source_title: str = "", source_msg_id: int | None = None,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                return self._insert_mind_item(
                    conn, kind, source_chat_id, at, source_scope=source_scope, gist=gist, expires_at=expires_at,
                    source_title=source_title, source_msg_id=source_msg_id,
                )

        return await self._run(insert)

    @staticmethod
    def _insert_mind_item(
        conn: sqlite3.Connection, kind: str, source_chat_id: int, at: datetime, *, source_scope: str, gist: str,
        expires_at: datetime, source_title: str = "", source_msg_id: int | None = None, said_by: int | None = None,
        why: str = "", shadow: bool = False,
    ) -> int:
        return conn.execute(
            "INSERT INTO mind (kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, why, "
            "shadow, created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, why, int(shadow),
             _iso(at), _iso(at), _iso(expires_at)),
        ).fetchone()[0]

    async def newest_person_message(self, chat_id: int) -> dict[str, Any] | None:
        """The newest stored message a person (not a bot, not the owner) wrote in this chat: its id and sender."""
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT msg_id, sender_user_id FROM messages WHERE chat_id = ? AND role = 'user' AND is_bot = 0 "
                "AND is_deleted = 0 AND msg_id > 0 AND (? IS NULL OR sender_user_id != ?) ORDER BY id DESC LIMIT 1",
                (str(chat_id), self.owner_id, self.owner_id),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def mind_item(self, item_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM mind WHERE id = ?", (item_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def asking_messages(
        self, chat_id: int, msg_id: int, *, owner_id: int | None, within: timedelta, limit: int = 3,
    ) -> list[dict[str, Any]]:
        """What people wrote in this chat up to and including one message, oldest first, for the ping's writer: only what
        was said within `within` before it, and never the owner's own words, which are no part of anyone's ask."""
        def select() -> list[dict[str, Any]]:
            rows = [dict(row) for row in self._conn.execute(
                "SELECT msg_id, sender_user_id, sender_name, text, created_at FROM messages WHERE chat_id = ? "
                "AND role = 'user' AND is_bot = 0 AND is_deleted = 0 AND msg_id > 0 AND msg_id <= ? "
                "AND sender_user_id IS NOT ? ORDER BY msg_id DESC LIMIT ?",
                (str(chat_id), msg_id, owner_id, limit),
            )]
            if not rows:
                return []
            since = datetime.fromisoformat(rows[0]["created_at"]) - within
            return [
                {key: row[key] for key in ("msg_id", "sender_user_id", "sender_name", "text")}
                for row in reversed(rows) if datetime.fromisoformat(row["created_at"]) >= since
            ]

        return await self._run(select)

    async def open_ask(self, source_chat_id: int, said_by: int | None, now: datetime, *, shadow: bool) -> dict[str, Any] | None:
        """The newest unfinished, unexpired ask from this chat and person (any person when None), real or shadow."""
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM mind WHERE kind = 'ask' AND source_chat_id = ? AND (? IS NULL OR said_by = ?) "
                "AND shadow = ? AND state IN ('open', 'acting', 'waiting') AND expires_at > ? ORDER BY id DESC LIMIT 1",
                (source_chat_id, said_by, said_by, int(shadow), _iso(now)),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def waiting_asks(self, now: datetime, *, shadow: bool) -> list[dict[str, Any]]:
        """Asks the owner was told about and has not answered, newest first, each with its ping's text and the ids of
        the owner-DM messages that carried it (a reply to one answers that ask)."""
        def select() -> list[dict[str, Any]]:
            rows = [dict(row) for row in self._conn.execute(
                "SELECT m.*, (SELECT title FROM chats WHERE chat_id = CAST(m.source_chat_id AS TEXT)) AS chat_title "
                "FROM mind m WHERE kind = 'ask' AND state = 'waiting' AND shadow = ? AND expires_at > ? "
                "ORDER BY id DESC LIMIT 8", (int(shadow), _iso(now)),
            )]
            for row in rows:
                pings = self._conn.execute(
                    "SELECT text, sent_msg_id FROM cross_chat WHERE mind_id = ? AND kind IN ('alert', 'owner_note') "
                    "AND status = 'sent' ORDER BY id", (row["id"],),
                ).fetchall()
                row["ping_msg_ids"] = [ping["sent_msg_id"] for ping in pings if ping["sent_msg_id"] is not None]
                # A ping that told him of other asks too is no one ask's words: each keeps its own gist instead.
                row["shared_ping"] = self._ping_shared(row["id"])
                row["ping_text"] = pings[-1]["text"] if pings and not row["shared_ping"] else ""
            return rows

        return await self._run(select)

    def _ping_shared(self, mind_id: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM cross_chat c JOIN cross_chat o ON o.sent_msg_id = c.sent_msg_id AND o.target_chat_id = c.target_chat_id "
            "WHERE c.mind_id = ? AND c.kind IN ('alert', 'owner_note') AND c.status = 'sent' AND c.sent_msg_id IS NOT NULL "
            "AND o.kind IN ('alert', 'owner_note') AND o.status = 'sent' AND o.mind_id IS NOT ? LIMIT 1",
            (mind_id, mind_id),
        ).fetchone() is not None

    async def ping_shared(self, mind_id: int) -> bool:
        """Whether the message that told the owner of this ask told him of another ask too (pings sent together)."""
        return await self._run(self._ping_shared, mind_id)

    async def replied_to(self, chat_id: int | None, msg_ids: Iterable[int | None]) -> set[int]:
        """The messages these messages of a chat reply to."""
        ids = [msg_id for msg_id in msg_ids if msg_id is not None]
        if chat_id is None or not ids:
            return set()

        def select() -> set[int]:
            marks = ",".join("?" * len(ids))
            return {row[0] for row in self._conn.execute(
                f"SELECT reply_to_msg_id FROM messages WHERE chat_id = ? AND msg_id IN ({marks}) "
                "AND reply_to_msg_id IS NOT NULL", (str(chat_id), *ids),
            )}

        return await self._run(select)

    async def add_mind_ask(self, source_chat_id: int, at: datetime, ask: dict[str, Any]) -> int | None:
        """Note an ask with no delivery (one only shadow knows of). None when this message already has one."""
        def insert() -> int | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM mind WHERE kind = 'ask' AND source_chat_id = ? AND source_msg_id = ?",
                    (source_chat_id, ask["source_msg_id"]),
                ).fetchone():
                    return None
                return self._insert_mind_item(conn, "ask", source_chat_id, at, **ask)

        return await self._run(insert)

    async def note_ask_for_message(
        self, source_chat_id: int, msg_id: int, at: datetime, why: str, *, level: str = "",
    ) -> bool:
        """Add one step to the `why` of the ask that rests on this message, if there is one. `level` (Jev's `asking` or
        `urgent`) is given to its ping while that still waits to go."""
        def note() -> bool:
            with self._tx() as conn:
                row = conn.execute(
                    "UPDATE mind SET why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600), "
                    "updated_at = ? WHERE kind = 'ask' AND source_chat_id = ? AND source_msg_id = ? RETURNING id",
                    (why, why, _iso(at), source_chat_id, msg_id),
                ).fetchone()
                if row is not None and level:
                    conn.execute(
                        "UPDATE cross_chat SET reason = ? WHERE mind_id = ? AND kind = 'alert' AND status = 'queued'",
                        (level, row[0]),
                    )
                return row is not None

        return await self._run(note)

    async def drop_mind(self, item_id: int, at: datetime, reason: str) -> None:
        await self._run(
            self._conn.execute,
            "UPDATE mind SET state = 'dropped', drop_reason = ?, updated_at = ? WHERE id = ? AND state IN ('open', 'acting')",
            (reason, _iso(at), item_id),
        )

    async def note_mind(self, item_id: int, at: datetime, why: str) -> None:
        """Add one step to an item's `why`, for the log."""
        await self._run(
            self._conn.execute,
            "UPDATE mind SET why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600), updated_at = ? "
            "WHERE id = ?", (why, why, _iso(at), item_id),
        )

    async def close_asks(self, source_chat_id: int, at: datetime, why: str) -> list[int]:
        """Close every unfinished ask from this chat (the owner answered there himself). Returns their ids."""
        def close() -> list[int]:
            with self._tx() as conn:
                return [row[0] for row in conn.execute(
                    "UPDATE mind SET state = 'done', updated_at = ?, "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE kind = 'ask' AND source_chat_id = ? AND state IN ('open', 'acting', 'waiting') "
                    "AND expires_at > ? RETURNING id",
                    (_iso(at), why, why, source_chat_id, _iso(at)),
                ).fetchall()]

        return await self._run(close)

    async def mind_log(self, limit: int = 100) -> list[dict[str, Any]]:
        """The newest items other than `happening` lines, for the Between chats log, each with its deliveries."""
        def select() -> list[dict[str, Any]]:
            rows = [dict(row) for row in self._conn.execute(
                "SELECT m.*, (SELECT title FROM chats WHERE chat_id = CAST(m.source_chat_id AS TEXT)) AS chat_title "
                "FROM mind m WHERE kind != 'happening' ORDER BY id DESC LIMIT ?", (limit,),
            )]
            for row in rows:
                row["deliveries"] = [dict(delivery) for delivery in self._conn.execute(
                    "SELECT id, kind, target_chat_id, status, drop_reason, created_at, updated_at, text, unsent_at, "
                    "(SELECT title FROM chats WHERE chat_id = CAST(target_chat_id AS TEXT)) AS target_title "
                    "FROM cross_chat WHERE mind_id = ? ORDER BY id", (row["id"],),
                )]
            return rows

        return await self._run(select)

    async def live_mind_items(self, now: datetime) -> list[dict[str, Any]]:
        """Unfinished, unexpired items, newest first, with only the newest `happening` line of each chat. An ask whose
        answer Dom passed on (and the owner did not take back) stays until it expires, marked `answered`, so the asking
        chat knows. An ask carries `told_at`, when the owner was last told of it (None until then)."""
        def select() -> list[dict[str, Any]]:
            rows = self._conn.execute(
                "SELECT m.*, EXISTS (SELECT 1 FROM cross_chat c WHERE c.mind_id = m.id AND c.kind = 'message' "
                "AND c.status = 'sent' AND c.unsent_at IS NULL) AS answered, "
                "(SELECT MAX(c.updated_at) FROM cross_chat c WHERE c.mind_id = m.id AND c.status = 'sent' "
                "AND c.kind IN ('alert', 'owner_note')) AS told_at FROM mind m "
                "WHERE (state NOT IN ('done', 'dropped') OR (kind = 'ask' AND state = 'done' AND EXISTS (SELECT 1 FROM "
                "cross_chat c WHERE c.mind_id = m.id AND c.kind = 'message' AND c.status = 'sent' AND c.unsent_at IS NULL))) "
                "AND expires_at > :now AND "
                "(kind != 'happening' OR id = (SELECT MAX(id) FROM mind n WHERE n.kind = 'happening' "
                "AND n.source_chat_id = m.source_chat_id AND n.state NOT IN ('done', 'dropped') "
                "AND n.expires_at > :now)) ORDER BY id DESC",
                {"now": _iso(now)},
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(select)

    async def add_mind_rule(
        self, at: datetime, *, scope: str, effect: str, kind: str | None = None, chat_id: int | None = None,
        person_id: int | None = None, target_chat_id: int | None = None, description: str = "", source: str = "words",
    ) -> int:
        """Save what the owner told Dom about carrying things between chats (dom.mind). Returns the rule's id; the same
        rule already in force (a second tap, the owner saying it twice) is not saved again and its id is returned."""
        description = " ".join(description.split())[:300]

        def insert() -> int:
            with self._tx() as conn:
                same = conn.execute(
                    "SELECT id FROM mind_rules WHERE revoked_at IS NULL AND kind IS ? AND scope = ? AND chat_id IS ? "
                    "AND person_id IS ? AND target_chat_id IS ? AND effect = ? AND description = ?",
                    (kind, scope, chat_id, person_id, target_chat_id, effect, description),
                ).fetchone()
                if same is not None:
                    return same[0]
                return conn.execute(
                    "INSERT INTO mind_rules (kind, scope, chat_id, person_id, target_chat_id, effect, description, source, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (kind, scope, chat_id, person_id, target_chat_id, effect, description, source, _iso(at)),
                ).fetchone()[0]

        return await self._run(insert)

    async def mind_rules(self, *, revoked: bool = False) -> list[dict[str, Any]]:
        """The rules in force, newest first, with their chats' titles; with `revoked`, the revoked ones too."""
        def select() -> list[dict[str, Any]]:
            where = "" if revoked else "WHERE r.revoked_at IS NULL"
            return [dict(row) for row in self._conn.execute(
                "SELECT r.*, (SELECT title FROM chats WHERE chat_id = CAST(r.chat_id AS TEXT)) AS chat_title, "
                "(SELECT title FROM chats WHERE chat_id = CAST(r.target_chat_id AS TEXT)) AS target_title "
                f"FROM mind_rules r {where} ORDER BY r.id DESC",
            )]

        return await self._run(select)

    async def revoke_mind_rule(self, rule_id: int, at: datetime) -> bool:
        def revoke() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE mind_rules SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (_iso(at), rule_id),
                ).rowcount == 1

        return await self._run(revoke)

    async def revoke_chat_switches(self, chat_id: int, kind: str, at: datetime) -> int:
        """Revoke the switches (rules without a description) that say never about this kind in this one chat: the
        chat's own switch turned back on. Rules about every kind, and lessons, stay. Returns how many."""
        def revoke() -> int:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE mind_rules SET revoked_at = ? WHERE revoked_at IS NULL AND scope = 'chat' AND chat_id = ? "
                    "AND kind = ? AND effect = 'never' AND description = ''", (_iso(at), chat_id, kind),
                ).rowcount

        return await self._run(revoke)

    async def may_pass_on(self, chat_id: int) -> bool:
        """The chat's own switch: may what is said there be carried elsewhere in Dom's words."""
        def select() -> bool:
            row = self._conn.execute("SELECT may_pass_on FROM chats WHERE chat_id = ?", (str(chat_id),)).fetchone()
            return row is None or bool(row[0])

        return await self._run(select)

    async def set_may_pass_on(self, chat_id: int, on: bool) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE chats SET may_pass_on = ? WHERE chat_id = ?", (int(on), str(chat_id)),
                ).rowcount == 1

        return await self._run(update)

    async def find_people(self, query: str) -> list[tuple[int, str]]:
        """People whose name, display name or handle is exactly `query` (case aside): (user ID, name)."""
        wanted = " ".join(query.split()).casefold().removeprefix("@")

        def select() -> list[tuple[int, str]]:
            found = []
            for user_id, preferred, display, handle in self._conn.execute(
                "SELECT telegram_user_id, preferred_name, display_name, current_handle FROM people_identities "
                "WHERE telegram_user_id IS NOT NULL",
            ):
                names = [preferred or "", display or "", (handle or "").lstrip("@")]
                if wanted and any(" ".join(name.split()).casefold() == wanted for name in names if name):
                    found.append((int(user_id), preferred or display or f"@{(handle or '').lstrip('@')}"))
            return found

        return await self._run(select)

    async def add_follow_up(
        self, source_chat_id: int, at: datetime, item: dict[str, Any], *, drop_reason: str | None = None,
        kind: str = "follow_up",
    ) -> int | None:
        """Note a follow-up (dom.follow_ups) or, `kind` news, something to pass on (dom.pass_on): open, or dropped with
        `drop_reason` when it may not go anywhere, so the log says why. None when an item of this kind already rests
        on this message: one message, one follow-up, one piece of news."""
        not_kept = "not followed up" if kind == "follow_up" else "not passed on"

        def insert() -> int | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM mind WHERE kind = ? AND source_chat_id = ? AND source_msg_id = ?",
                    (kind, source_chat_id, item["source_msg_id"]),
                ).fetchone():
                    return None
                return conn.execute(
                    "INSERT INTO mind (kind, source_chat_id, source_scope, source_title, source_msg_id, said_by, gist, "
                    "care, target_chat_id, due_at, state, why, drop_reason, shadow, created_at, updated_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (kind, source_chat_id, item["source_scope"], item["source_title"], item["source_msg_id"],
                     item["said_by"], item["gist"], item["care"], item["target_chat_id"], _iso(item["due_at"]),
                     "dropped" if drop_reason else "open",
                     item["why"] + (f"; {not_kept}: {drop_reason}" if drop_reason else ""), drop_reason,
                     int(item["shadow"]), _iso(at), _iso(at), _iso(item["expires_at"])),
                ).fetchone()[0]

        return await self._run(insert)

    async def due_follow_ups(self, now: datetime, *, kind: str = "follow_up") -> list[dict[str, Any]]:
        """Follow-ups (or, `kind`, news) whose time has come (open and due, or decided and waiting for a moment),
        soonest first. One past its expiry is dropped here, so the log says it expired."""
        def select() -> list[dict[str, Any]]:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE mind SET state = 'dropped', drop_reason = 'expired', updated_at = :now, "
                    "why = substr(CASE WHEN why = '' THEN 'expired' ELSE why || '; expired' END, 1, 600) "
                    "WHERE kind = :kind AND state IN ('open', 'acting') AND expires_at <= :now",
                    {"now": _iso(now), "kind": kind},
                )
                return [dict(row) for row in conn.execute(
                    "SELECT * FROM mind WHERE kind = ? AND (state = 'acting' OR state = 'open' AND due_at <= ?) "
                    "ORDER BY due_at, id", (kind, _iso(now)),
                )]

        return await self._run(select)

    async def settle_follow_up(
        self, item_id: int, at: datetime, *, state: str, why: str, due_at: datetime | None = None,
        care: str | None = None, drop_reason: str | None = None, expires_at: datetime | None = None,
        target_chat_id: int | None = None, kind: str = "follow_up",
    ) -> bool:
        """Move an unfinished follow-up (or, `kind`, news) on: its state, one more step of its `why`, and, when given,
        its due time (once acted on, when Dom did it), its care level, its expiry and where it goes."""
        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE mind SET state = ?, updated_at = ?, due_at = COALESCE(?, due_at), care = COALESCE(?, care), "
                    "drop_reason = COALESCE(?, drop_reason), expires_at = COALESCE(?, expires_at), "
                    "target_chat_id = COALESCE(?, target_chat_id), "
                    "why = substr(CASE WHEN why = '' THEN ? ELSE why || '; ' || ? END, 1, 600) "
                    "WHERE id = ? AND kind = ? AND state IN ('open', 'acting')",
                    (state, _iso(at), _iso(due_at) if due_at else None, care, drop_reason,
                     _iso(expires_at) if expires_at else None, target_chat_id, why, why, item_id, kind),
                ).rowcount == 1

        return await self._run(update)

    async def follow_up_waited(self, item_id: int, at: datetime) -> None:
        """A decided follow-up waits for its moment: note when, so lateness counts from here (dom.follow_ups)."""
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE mind SET waited_at = ? WHERE id = ? AND kind = 'follow_up' AND state = 'acting'",
                    (_iso(at), item_id),
                )

        await self._run(update)

    async def drop_live_follow_ups(self, at: datetime, why: str) -> list[int]:
        """Settle every unfinished follow-up noted to be sent (not in shadow) as not sent, with why: follow-ups are no
        longer on. Not done, so it shows as not checked back and spends no one's cooldown. Returns their ids."""
        def update() -> list[int]:
            with self._tx() as conn:
                return [row[0] for row in conn.execute(
                    "UPDATE mind SET state = 'dropped', drop_reason = :why, updated_at = :at, "
                    "why = substr(CASE WHEN why = '' THEN :why ELSE why || '; ' || :why END, 1, 600) "
                    "WHERE kind = 'follow_up' AND shadow = 0 AND state IN ('open', 'acting') RETURNING id",
                    {"why": why, "at": _iso(at)},
                )]

        return await self._run(update)

    async def follow_ups_done(
        self, since: datetime, *, shadow: bool, chat_id: int | None = None, person: int | None = None,
        outside: int | None = None, kind: str = "follow_up",
    ) -> int:
        """How many follow-ups Dom made (or, `shadow`, would have made) since a time: in one chat, with one person, or
        anywhere but one chat (`outside`, the owner's DM). With `kind` news: how many cards he made (or would have),
        whatever the owner did with them."""
        def count() -> int:
            return self._conn.execute(
                "SELECT COUNT(*) FROM mind WHERE kind = ? AND (state = 'done' OR kind = 'news' AND (state = 'waiting' "
                "OR EXISTS (SELECT 1 FROM cross_chat c WHERE c.mind_id = mind.id))) "
                "AND shadow = ? AND due_at >= ? AND target_chat_id IS NOT NULL "
                "AND (? IS NULL OR target_chat_id = ?) AND (? IS NULL OR said_by = ?) AND (? IS NULL OR target_chat_id != ?)",
                (kind, int(shadow), _iso(since), chat_id, chat_id, person, person, outside, outside),
            ).fetchone()[0]

        return await self._run(count)

    async def person_message_times(self, chat_id: int | str, since: datetime, limit: int = 2000) -> list[str]:
        """When people (not Dom, not bots) wrote in a chat since a time, newest first, at most `limit`."""
        def select() -> list[str]:
            rows = self._conn.execute(
                "SELECT created_at FROM messages WHERE chat_id = ? AND role = 'user' AND is_bot = 0 AND is_deleted = 0 "
                "ORDER BY id DESC LIMIT ?", (str(chat_id), limit),
            )
            return [row[0] for row in rows if datetime.fromisoformat(row[0]) >= since]

        return await self._run(select)

    async def messages_since(self, chat_id: int | str, since: datetime, limit: int) -> list[StoredMessage]:
        """What people and Dom wrote in a chat after a time, oldest first: at most the newest `limit`."""
        def select() -> list[StoredMessage]:
            rows = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND is_deleted = 0 "
                "AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?", (str(chat_id), max(0, limit)),
            ).fetchall()
            kept = [_row_to_message(row) for row in reversed(rows)]
            return [message for message in kept if datetime.fromisoformat(message.created_at) > since]

        return await self._run(select)

    async def messages_after(
        self, chat_id: int | str, msg_id: int, limit: int | None, *, nearest: bool = False,
    ) -> list[StoredMessage]:
        """What people and Dom wrote in a chat after one message, oldest first: at most `limit` (None: all of them),
        the newest ones, or with `nearest` the ones said right after it."""
        def select() -> list[StoredMessage]:
            rows = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND msg_id > ? AND is_deleted = 0 "
                f"AND role IN ('user', 'assistant') ORDER BY id {'ASC' if nearest else 'DESC'} LIMIT ?",
                (str(chat_id), msg_id, -1 if limit is None else max(0, limit)),
            ).fetchall()
            return [_row_to_message(row) for row in (rows if nearest else reversed(rows))]

        return await self._run(select)

    async def message_before(self, chat_id: int | str, msg_id: int) -> StoredMessage | None:
        """What a person wrote in a chat just before one message (a lead-in such as "between us:"), or None."""
        def select() -> StoredMessage | None:
            row = self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND msg_id < ? AND is_deleted = 0 "
                "AND role = 'user' ORDER BY msg_id DESC LIMIT 1", (str(chat_id), msg_id),
            ).fetchone()
            return _row_to_message(row) if row is not None else None

        return await self._run(select)

    async def clear_switched_off_news(self, placeholder: str) -> None:
        """Keep no gist of news dropped from a chat whose things are not passed on (its switch is off)."""
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE mind SET gist = ? WHERE kind = 'news' AND state = 'dropped' AND gist != ? AND "
                    "CAST(source_chat_id AS TEXT) IN (SELECT chat_id FROM chats WHERE may_pass_on = 0)",
                    (placeholder, placeholder),
                )

        await self._run(update)

    async def speakers_around(self, chat_id: int, msg_id: int) -> dict[int, tuple[bool, bool]]:
        """Who wrote in a chat, for the "was there" check (dom.pass_on): each person (not a bot) with whether they wrote at
        or before one message and whether they wrote at or after it (and so saw it)."""
        def select() -> dict[int, tuple[bool, bool]]:
            return {int(row[0]): (bool(row[1]), bool(row[2])) for row in self._conn.execute(
                "SELECT sender_user_id, MIN(msg_id) <= :msg, MAX(msg_id) >= :msg FROM messages WHERE chat_id = :chat "
                "AND role = 'user' AND is_bot = 0 AND is_deleted = 0 AND msg_id > 0 AND sender_user_id IS NOT NULL "
                "GROUP BY sender_user_id", {"chat": str(chat_id), "msg": msg_id},
            )}

        return await self._run(select)

    async def delivered_here(self, chat_id: int, msg_id: int) -> bool:
        """Whether a message of Dom's in this chat carried something from another chat (a cross-chat delivery)."""
        def select() -> bool:
            return self._conn.execute(
                "SELECT 1 FROM cross_chat WHERE target_chat_id = ? AND sent_msg_id = ? AND status = 'sent'",
                (chat_id, msg_id),
            ).fetchone() is not None

        return await self._run(select)

    async def prune_mind(self, before: datetime) -> None:
        await self._run(self._conn.execute, "DELETE FROM mind WHERE created_at < ?", (_iso(before),))

    async def create_proposal(
        self, kind: str, title: str, body: dict, source: str, at: str, *, since: str | None = None,
    ) -> int | None:
        def insert() -> int | None:
            row = self._conn.execute(
                "INSERT INTO proposals (kind, title, body_json, source, created_at) "
                "SELECT ?, ?, ?, ?, ? WHERE ? IS NULL OR NOT EXISTS "
                "(SELECT 1 FROM proposals WHERE kind = ? AND source = ? AND created_at > ?) RETURNING id",
                (kind, title, json.dumps(body), source, at, since, kind, source, since),
            ).fetchone()
            return row["id"] if row else None

        return await self._run(insert)

    async def update_proposal_cards(self, key: str, changes: dict[str, list[int]], *, remove: bool = False) -> None:
        def update() -> None:
            with self._tx() as conn:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                try:
                    cards = json.loads(row[0] or "{}") if row else {}
                except ValueError:
                    cards = {}
                if not isinstance(cards, dict):
                    cards = {}
                for proposal, ids in changes.items():
                    old = cards.get(proposal, [])
                    current = [mid for mid in old if mid not in ids] if remove else list(dict.fromkeys([*old, *ids]))
                    if current:
                        cards[proposal] = current
                    else:
                        cards.pop(proposal, None)
                self._write_kv(conn, {key: json.dumps(cards)})

        await self._run(update)

    async def pending_proposals(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute("SELECT * FROM proposals WHERE status = 'pending' ORDER BY id")
        ])

    async def rejected_import_facts(self) -> list[str]:
        """The text of every imported fact the owner rejected (`import:<service>` sources), for the import's skip check."""
        return [fact["text"] for fact in await self.import_facts("rejected")]

    async def import_facts(self, status: str) -> list[dict[str, str]]:
        """Every imported fact (`import:<service>` sources) with this status, oldest first: its text and source."""
        def select() -> list[dict[str, str]]:
            facts = []
            for row in self._conn.execute(
                "SELECT body_json, source FROM proposals WHERE kind = 'memory_fact' AND status = ? "
                "AND source LIKE 'import:%' ORDER BY id",
                (status,),
            ):
                text = json.loads(row["body_json"]).get("text")
                if isinstance(text, str):
                    facts.append({"text": text, "source": row["source"]})
            return facts

        return await self._run(select)

    async def message_media(self, ids: list[int]) -> dict[int, tuple[str, str | None]]:
        """Each message's role and media, by row id: what a dashboard line needs to show media Dom made as its kind."""
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return await self._run(lambda: {
            row["id"]: (row["role"], row["media_json"])
            for row in self._conn.execute(f"SELECT id, role, media_json FROM messages WHERE id IN ({marks})", ids)
        })

    async def proposal_statuses(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return await self._run(lambda: {
            row["id"]: row["status"]
            for row in self._conn.execute(
                # A note edit closed without a decision answers why (`close_proposal`) rather than "expired".
                "SELECT id, CASE WHEN status = 'expired' AND kind = 'memory_edit' AND json_valid(body_json) "
                "THEN COALESCE(json_extract(body_json, '$.closed'), status) "
                # A reminder card turned into a job card was not turned down.
                "WHEN status = 'rejected' AND kind = 'reminder' AND json_valid(body_json) "
                "AND json_extract(body_json, '$.became_job') IS NOT NULL THEN 'became_job' ELSE status END AS status "
                f"FROM proposals WHERE id IN ({marks})", ids,
            )
        })

    async def close_proposal(self, proposal_id: int, closed: str, at: str) -> bool:
        """Settle a pending proposal nobody decided, because it was replaced or can no longer apply: status
        `expired`, with `closed` in its body saying why. False when it isn't pending."""
        return await self._run(lambda: self._conn.execute(
            "UPDATE proposals SET status = 'expired', decided_at = ?, body_json = json_set(body_json, '$.closed', ?) "
            "WHERE id = ? AND status = 'pending' AND json_valid(body_json)", (at, closed, proposal_id),
        ).rowcount == 1)

    async def has_recent_proposal(self, kind: str, source: str, since: str) -> bool:
        return await self._run(lambda: self._conn.execute(
            "SELECT 1 FROM proposals WHERE kind = ? AND source = ? AND created_at > ? LIMIT 1",
            (kind, source, since),
        ).fetchone() is not None)

    # ---- memory doctor (dom/memory_doctor.py) ------------------------------
    async def doctor_known(self, keys: list[str]) -> set[str]:
        """Which of these finding keys the doctor has recorded before, whatever became of them."""
        if not keys:
            return set()

        def select() -> set[str]:
            found: set[str] = set()
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                marks = ",".join("?" * len(chunk))
                found.update(row[0] for row in self._conn.execute(
                    f"SELECT key FROM doctor_findings WHERE key IN ({marks})", chunk,
                ))
            return found

        return await self._run(select)

    async def add_doctor_finding(self, finding: dict[str, Any]) -> int | None:
        """Record a finding; None when its key is already there (another run recorded it first)."""
        columns = ("key", "kind", "file", "line", "other_file", "other_line", "reason", "status", "proposal_id", "created_at",
                   "settled_at")

        def insert() -> int | None:
            with self._tx() as conn:
                row = conn.execute(
                    f"INSERT OR IGNORE INTO doctor_findings ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
                    "RETURNING id",
                    [finding.get(column) for column in columns],
                ).fetchone()
                return row[0] if row else None

        return await self._run(insert)

    async def update_doctor_finding(self, finding_id: int, *, expect: tuple[str, ...] = (), **fields: Any) -> bool:
        """Change one finding's status, proposal, message or times; with `expect`, only while its status is one of
        those (the claim and the change are one statement, so of two taps on one question one wins)."""
        allowed = {"status", "proposal_id", "message_id", "asked_at", "settled_at"}
        if not fields or set(fields) - allowed:
            raise ValueError("unknown doctor finding fields")
        sets = ", ".join(f"{name} = ?" for name in fields)
        where = " AND status IN (" + ",".join("?" * len(expect)) + ")" if expect else ""

        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    f"UPDATE doctor_findings SET {sets} WHERE id = ?{where}", [*fields.values(), finding_id, *expect],
                ).rowcount == 1

        return await self._run(update)

    async def doctor_findings(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        """Findings with one of these statuses, oldest first."""
        marks = ",".join("?" * len(statuses))
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                f"SELECT * FROM doctor_findings WHERE status IN ({marks}) ORDER BY id", statuses,
            )
        ])

    async def doctor_finding(self, finding_id: int) -> dict[str, Any] | None:
        row = await self._run(lambda: self._conn.execute(
            "SELECT * FROM doctor_findings WHERE id = ?", (finding_id,),
        ).fetchone())
        return dict(row) if row else None

    async def doctor_asked_since(self, since: str) -> int:
        """How many owner questions the doctor has sent since this time."""
        return await self._run(lambda: self._conn.execute(
            "SELECT COUNT(*) FROM doctor_findings WHERE asked_at IS NOT NULL AND asked_at >= ?", (since,),
        ).fetchone()[0])

    async def doctor_filed_since(self, since: str) -> int:
        """How many note edits the doctor has proposed since this time."""
        return await self._run(lambda: self._conn.execute(
            "SELECT COUNT(*) FROM doctor_findings WHERE proposal_id IS NOT NULL AND created_at >= ?", (since,),
        ).fetchone()[0])

    async def settle_doctor_findings(self, at: str) -> None:
        """Filed fixes whose proposal the owner decided (or that is gone) take its status and decision time, so their
        text is forgotten on schedule."""
        await self._run(self._conn.execute, """
            UPDATE doctor_findings SET
                status = COALESCE((SELECT p.status FROM proposals p WHERE p.id = doctor_findings.proposal_id), 'gone'),
                settled_at = COALESCE((SELECT p.decided_at FROM proposals p WHERE p.id = doctor_findings.proposal_id), ?)
            WHERE status = 'proposed' AND proposal_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM proposals p WHERE p.id = doctor_findings.proposal_id AND p.status = 'pending')
        """, (at,))

    async def forget_doctor_text(self, before: str) -> None:
        """Blank the note text of findings settled before this time: the key alone keeps a fix from coming back."""
        await self._run(self._conn.execute,
                        "UPDATE doctor_findings SET line = '', other_line = NULL, reason = '' "
                        "WHERE settled_at IS NOT NULL AND settled_at < ? AND line != ''", (before,))

    async def doctor_verdicts(self, keys: list[str]) -> dict[str, str]:
        if not keys:
            return {}

        def select() -> dict[str, str]:
            found: dict[str, str] = {}
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                marks = ",".join("?" * len(chunk))
                found.update((row[0], row[1]) for row in self._conn.execute(
                    f"SELECT key, verdict FROM doctor_verdicts WHERE key IN ({marks})", chunk,
                ))
            return found

        return await self._run(select)

    async def save_doctor_verdicts(self, verdicts: dict[str, str]) -> None:
        if not verdicts:
            return
        now = _now()

        def write() -> None:
            with self._tx() as conn:
                conn.executemany(
                    "INSERT INTO doctor_verdicts (key, verdict, at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET verdict = excluded.verdict, at = excluded.at",
                    [(key, verdict, now) for key, verdict in verdicts.items()],
                )

        await self._run(write)

    async def decide_proposal(
        self, proposal_id: int, status: str, at: str, apply: Callable[[str, dict], None],
        *, kv: tuple[str, Callable[[str | None], str]] | None = None,
    ) -> bool:
        """Decide a pending proposal. With `kv` (a key and how to change its value), an approval also rewrites that kv
        row in the same transaction, so the two happen together or not at all."""
        def decide() -> bool:
            # The claim and the decision share a transaction. A refused file edit rolls back the claim.
            with self._tx() as conn:
                row = conn.execute(
                    "UPDATE proposals SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending' "
                    "RETURNING kind, body_json",
                    (status, at, proposal_id),
                ).fetchone()
                if row and status == "approved":
                    apply(row["kind"], json.loads(row["body_json"]))
                    if kv is not None:
                        key, update = kv
                        self._write_kv(conn, {key: update(self._kv_get(key))})
                event = f"{status.capitalize()} proposal #{self._public_id_in(conn, 'p', proposal_id)}" if row and row["kind"] == "cross_chat" else None
                if event and self.owner_id is not None:
                    self._insert_owner_event(conn, event, at)
            if event:
                self._append_owner_event_transcript(event, at)
            return row is not None

        return await self._run(decide)

    async def expire_proposals(self, before: str, at: str) -> None:
        await self._run(self._conn.execute,
            "UPDATE proposals SET status = 'expired', decided_at = ? WHERE status = 'pending' AND created_at < ? AND kind != 'cross_chat'",
            (at, before),
        )

    async def get_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    # A settled proposal is one decided and no longer waiting for anything: an undo send still inside its window is
    # approved from the moment it is filed, but it is on the Waiting list until it has gone out or been cancelled.
    # `send_status` and `send_drop_reason` carry how a message to another chat ended.
    _SETTLED = (
        "SELECT p.*, c.status AS send_status, c.drop_reason AS send_drop_reason FROM proposals p "
        "LEFT JOIN cross_chat c ON c.proposal_id = p.id WHERE p.status != 'pending' "
        "AND NOT (p.source = ? AND COALESCE(c.status, '') IN ('queued', 'sending'))"
    )

    async def settled_proposals(self, limit: int = 50) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                self._SETTLED + " ORDER BY COALESCE(p.decided_at, p.created_at) DESC, p.id DESC LIMIT ?",
                (UNDO_SENT_SOURCE, limit),
            )
        ])

    async def get_settled_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(self._SETTLED + " AND p.id = ?", (UNDO_SENT_SOURCE, proposal_id)).fetchone()
            return dict(row) if row else None

        return await self._run(select)

    async def delete_settled_proposal(
        self, proposal_id: int, expected_created_at: str, event_text: str, event_at: str, *, cards_key: str = "proposal-cards",
    ) -> str:
        """Verify identity and delete a settled proposal + card reference + record owner event in one tx."""
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if row is None:
                    return "not_found"
                if row["status"] == "pending":
                    return "pending"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                if row["kind"] == "cross_chat" and conn.execute(
                    "SELECT 1 FROM cross_chat WHERE proposal_id = ? AND status IN ('awaiting_approval', 'queued', 'sending')",
                    (proposal_id,),
                ).fetchone():
                    return "in_flight"
                conn.execute("DELETE FROM proposals WHERE id = ?", (proposal_id,))
                raw_cards = conn.execute("SELECT value FROM kv WHERE key = ?", (cards_key,)).fetchone()
                if raw_cards is not None:
                    try:
                        cards = json.loads(raw_cards[0] or "{}")
                    except ValueError:
                        cards = {}
                    if isinstance(cards, dict) and str(proposal_id) in cards:
                        cards.pop(str(proposal_id), None)
                        self._write_kv(conn, {cards_key: json.dumps(cards)})
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

    async def create_reminder(
        self, chat_id: int, text: str, due_at: str, importance: str, repeat: str, at: str, limit: int,
        source: str = "",
    ) -> tuple[int | None, bool]:
        """The new reminder's id and True; with a `source`, the id of an active reminder with the same text, time and
        source and False (it is not created twice); or (None, False) when `limit` reminders are already active."""
        def insert() -> tuple[int | None, bool]:
            with self._tx() as conn:
                same = conn.execute(
                    "SELECT id FROM reminders WHERE chat_id = ? AND status = 'active' AND text = ? AND due_at = ? "
                    "AND source = ? ORDER BY id LIMIT 1",
                    (str(chat_id), text, due_at, source),
                ).fetchone() if source else None
                if same is not None:
                    return same["id"], False
                reminder_id = self._insert_reminder(conn, chat_id, text, due_at, importance, repeat, at, limit, source)
                return reminder_id, reminder_id is not None

        return await self._run(insert)

    @staticmethod
    def _insert_reminder(conn: sqlite3.Connection, chat_id: int, text: str, due_at: str, importance: str, repeat: str, at: str,
                         limit: int, source: str) -> int | None:
        row = conn.execute(
            "INSERT INTO reminders (chat_id, text, due_at, importance, repeat, created_at, source) "
            "SELECT ?, ?, ?, ?, ?, ?, ? WHERE "
            "(SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND status = 'active') < ? RETURNING id",
            (str(chat_id), text, due_at, importance, repeat, at, source, str(chat_id), limit),
        ).fetchone()
        return row["id"] if row else None

    @staticmethod
    def _matching_reminder(conn: sqlite3.Connection, chat_id: int, repeat: str, matches: Callable[[sqlite3.Row], bool]) -> str:
        rows = conn.execute(
            "SELECT text, due_at, status FROM reminders WHERE chat_id = ? AND repeat = ? AND "
            "(status = 'active' OR (status = 'cancelled' AND cancelled_by_owner IS NOT 0)) "
            "ORDER BY status DESC",  # cancellation takes precedence over an active duplicate
            (str(chat_id), repeat),
        )
        return next((row["status"] for row in rows if matches(row)), "")

    async def propose_import_reminder(self, chat_id: int, body: dict, source: str, at: str,
                                      matches: Callable[[sqlite3.Row], bool]) -> str:
        """File one card, respecting cancellations and surviving a retry after the card was filed."""
        def insert() -> str:
            with self._tx() as conn:
                status = self._matching_reminder(conn, chat_id, body["repeat"], matches)
                if status == "cancelled":
                    return status
                if status == "active" or conn.execute(
                    "SELECT 1 FROM proposals WHERE kind = 'reminder' AND status = 'pending' "
                    "AND json_extract(body_json, '$.key') = ?",
                    (body["key"],),
                ).fetchone():
                    return "existing"
                conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('reminder', ?, ?, ?, ?)",
                    (body["text"], json.dumps(body), source, at),
                )
                return "proposed"

        return await self._run(insert)

    async def hold_reminder(self, chat_id: int, reminder: dict[str, Any], body: dict, source: str, at: str) -> int | None:
        """Swap an active reminder for a pending review card. None if it changed or ended meanwhile."""
        def hold() -> int | None:
            with self._tx() as conn:
                if conn.execute(
                    "UPDATE reminders SET status = 'cancelled', cancelled_by_owner = 0 "
                    "WHERE chat_id = ? AND id = ? AND status = 'active' AND text = ? AND due_at = ?",
                    (str(chat_id), reminder["id"], reminder["text"], reminder["due_at"]),
                ).rowcount != 1:
                    return None
                return conn.execute(
                    "INSERT INTO proposals (kind, title, body_json, source, created_at) VALUES ('reminder', ?, ?, ?, ?)",
                    (reminder["text"], json.dumps(body), source, at),
                ).lastrowid

        return await self._run(hold)

    async def release_held_reminder(
        self, proposal_id: int, chat_id: int, reminder_id: int, due_at: str, at: str, limit: int,
        *, kv: tuple[str, Callable[[str | None], str]] | None,
    ) -> bool:
        """Approve a held reminder's card: the same reminder (id and goal link) is active again."""
        def release(kind: str, body: dict) -> None:
            if kind != "reminder" or body["unavailable"]:
                raise ValueError("This reminder proposal can't be approved.")
            count = self._conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND status = 'active'", (str(chat_id),),
            ).fetchone()[0]
            if count >= limit:
                raise ValueError(f"There are already {limit} active reminders.")
            if self._conn.execute(
                "UPDATE reminders SET status = 'active', due_at = ?, undeliverable = 0 "
                "WHERE chat_id = ? AND id = ? AND status = 'cancelled' AND text = ?",
                (due_at, str(chat_id), reminder_id, body["text"]),
            ).rowcount != 1:
                raise ValueError("That reminder is gone. Dismiss this card.")

        return await self.decide_proposal(proposal_id, "approved", at, release, kv=kv)

    async def approve_import_reminder(
        self, proposal_id: int, chat_id: int, due_at: str, at: str, limit: int, matches: Callable[[sqlite3.Row], bool],
        *, kv: tuple[str, Callable[[str | None], str]] | None = None,
    ) -> bool:
        """Schedule and settle in the same transaction, even when two approvals arrive together."""
        def schedule(kind: str, body: dict) -> None:
            if kind != "reminder" or body["unavailable"]:
                raise ValueError("This reminder proposal can't be approved.")
            status = self._matching_reminder(self._conn, chat_id, body["repeat"], matches)
            if status == "cancelled":
                raise ValueError("A matching reminder was cancelled. You can reject this proposal.")
            if status == "active":
                return
            if self._insert_reminder(self._conn, chat_id, body["text"], due_at, body["importance"], body["repeat"],
                                     at, limit, body["source"]) is None:
                raise ValueError(f"There are already {limit} active reminders.")

        return await self.decide_proposal(proposal_id, "approved", at, schedule, kv=kv)

    async def active_reminders(self, chat_id: int) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND status = 'active' ORDER BY due_at, id", (str(chat_id),),
            )
        ])

    async def reminder_is_active(self, reminder_id: int) -> bool:
        return await self._run(lambda: self._conn.execute(
            "SELECT 1 FROM reminders WHERE id = ? AND status = 'active'", (reminder_id,),
        ).fetchone() is not None)

    async def cancel_reminder(
        self, chat_id: int | None, reminder_id: int, expected_created_at: str | None = None, *, by_owner: bool = True,
    ) -> bool:
        """Cancel an active reminder. With `expected_created_at`, only the reminder created then: the check and the
        update share one transaction, so a stale selection never cancels a new reminder that reused the id."""
        def cancel() -> bool:
            with self._tx() as conn:
                if expected_created_at is not None:
                    row = conn.execute(
                        "SELECT created_at FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id),
                    ).fetchone()
                    if row is None or not stamp_matches(row["created_at"], expected_created_at):
                        return False
                return conn.execute(
                    "UPDATE reminders SET status = 'cancelled', cancelled_by_owner = ? "
                    "WHERE chat_id = ? AND id = ? AND status = 'active'",
                    (int(by_owner), str(chat_id), reminder_id),
                ).rowcount == 1

        return await self._run(cancel)

    async def reinstate_reminder(
        self, chat_id: int, reminder_id: int, expected_created_at: str, due_at: str, limit: int,
    ) -> str:
        """Make a done or cancelled reminder active again at `due_at`, if it is still the one created at
        `expected_created_at`: "reinstated", or why not ("not_found", "stale", "active", "held" while a review card
        for it is pending, "duplicate" of an active reminder, "full" at `limit` active reminders). One transaction, so the checks cannot go stale."""
        def reinstate() -> str:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT created_at, status, text, repeat FROM reminders WHERE chat_id = ? AND id = ?",
                    (str(chat_id), reminder_id),
                ).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                if row["status"] == "active":
                    return "active"
                text, repeat = row["text"], row["repeat"]
                if conn.execute(
                    "SELECT 1 FROM proposals WHERE kind = 'reminder' AND status = 'pending' "
                    "AND json_extract(body_json, '$.held_reminder') = ?", (reminder_id,),
                ).fetchone():
                    return "held"
                if conn.execute(
                    "SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND status = 'active'", (str(chat_id),),
                ).fetchone()[0] >= limit:
                    return "full"
                if conn.execute(
                    "SELECT 1 FROM reminders WHERE chat_id = ? AND status = 'active' AND text = ? AND due_at = ? AND repeat = ?",
                    (str(chat_id), text, due_at, repeat),
                ).fetchone():
                    return "duplicate"
                conn.execute(
                    "UPDATE reminders SET status = 'active', due_at = ?, undeliverable = 0 WHERE chat_id = ? AND id = ?",
                    (due_at, str(chat_id), reminder_id),
                )
                return "reinstated"

        return await self._run(reinstate)

    async def update_reminder(
        self, chat_id: int, reminder_id: int, previous: dict[str, Any], *,
        text: str, due_at: str, importance: str, repeat: str,
    ) -> dict[str, Any] | None:
        """Update the same active occurrence, preserving its id, links and delivery history."""
        def update() -> dict[str, Any] | None:
            row = self._conn.execute(
                "UPDATE reminders SET text = ?, due_at = ?, importance = ?, repeat = ?, undeliverable = 0 "
                "WHERE chat_id = ? AND id = ? AND status = 'active' AND created_at = ? "
                "AND due_at = ? AND text = ? AND importance = ? AND repeat = ? "
                "AND NOT EXISTS (SELECT 1 FROM reminders other WHERE other.chat_id = reminders.chat_id "
                "AND other.id != reminders.id AND other.status = 'active' "
                "AND other.due_at = ? AND other.text = ? AND other.repeat = ?) RETURNING *",
                (text, due_at, importance, repeat, str(chat_id), reminder_id, previous["created_at"],
                 previous["due_at"], previous["text"], previous["importance"], previous["repeat"], due_at, text, repeat),
            ).fetchone()
            return dict(row) if row else None

        return await self._run(update)

    async def finish_reminder(self, reminder_id: int, fired_at: str, next_due: str | None) -> None:
        await self._run(self._conn.execute,
            "UPDATE reminders SET fired_at = ?, status = ?, due_at = COALESCE(?, due_at), undeliverable = 0, "
            "delivery_confirmed = 1 "
            "WHERE id = ? AND status = 'active'",
            (fired_at, "active" if next_due else "done", next_due, reminder_id),
        )

    async def skip_reminder(self, reminder_id: int, due_at: str, next_due: str | None) -> bool:
        """Pass over one occurrence without sending it: a one-off ends unconfirmed, a repeat moves to `next_due`."""
        def run() -> bool:
            with self._conn:
                return self._conn.execute(
                    "UPDATE reminders SET status = ?, due_at = COALESCE(?, due_at) "
                    "WHERE id = ? AND status = 'active' AND importance = 'casual' AND due_at = ?",
                    ("active" if next_due else "done", next_due, reminder_id, due_at),
                ).rowcount == 1

        return await self._run(run)

    async def set_reminder_undeliverable(self, reminder_id: int, undeliverable: bool = True) -> None:
        await self._run(
            self._conn.execute,
            "UPDATE reminders SET undeliverable = ? WHERE id = ? AND status = 'active'",
            (int(undeliverable), reminder_id),
        )

    async def get_reminder(self, chat_id: int | None, reminder_id: int) -> dict[str, Any] | None:
        if chat_id is None:
            return None

        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def list_reminders(self, chat_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? "
                "ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, "
                "CASE WHEN status = 'active' THEN due_at END ASC, id DESC LIMIT ?",
                (str(chat_id), limit),
            )
        ])

    async def delete_reminder(
        self,
        chat_id: int | None,
        reminder_id: int,
        expected_created_at: str,
        event_text: str,
        event_at: str,
        *,
        retry_key: str | None = None,
    ) -> str:
        """Verify identity and delete one reminder, its retry KV row, and record owner event in a single transaction."""
        if chat_id is None:
            return "not_found"
        kv_key = retry_key or f"reminder_retry:{reminder_id}"

        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id),
                ).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                conn.execute("DELETE FROM reminders WHERE chat_id = ? AND id = ?", (str(chat_id), reminder_id))
                conn.execute("DELETE FROM goal_reminders WHERE reminder_id = ?", (reminder_id,))
                conn.execute("DELETE FROM kv WHERE key = ?", (kv_key,))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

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
        return Store._job_row(conn.execute("SELECT * FROM jobs WHERE id = ?", (row_id,)).fetchone())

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
    ) -> dict[str, Any] | None:
        """Atomically approve a pending job proposal from its committed body, create the job, and log the event."""
        def approve() -> tuple[dict[str, Any] | None, str]:
            with self._tx() as conn:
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

    async def finish_job_run(
        self, run: dict, state: str, at: str, *, detail: str = "", output: str | None = None,
        turn_id: int | None = None, retry_at: str | None = None, job_stamp: str | None = None, event: str = "",
        waiting: bool = False, draft: list[str] | None = None,
    ) -> tuple[dict[str, Any] | None, bool, bool]:
        """Settle only the claimed attempt. Return the saved run and whether to notify or announce an auto-pause."""
        def finish() -> tuple[dict[str, Any] | None, bool, bool]:
            notify = paused = False
            draft_json = (
                json.dumps({"stamp": job_stamp, "bubbles": draft})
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
                events = [event] if event else []
                if paused:
                    events.append(f"Paused job #{job['public_id']} after 3 failed runs.")
                for text in events:
                    self._insert_owner_event(conn, text, at)
            for text in events:
                self._append_owner_event_transcript(text, at)
            return dict(row), notify, paused

        return await self._run(finish)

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
        await self._run(
            self._conn.execute,
            "DELETE FROM job_runs WHERE started_at < ? AND state NOT IN ('generating', 'delivering')",
            (before.astimezone(timezone.utc).isoformat(),),
        )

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

    # ---- memory pass --------------------------------------------------------

    def _memory_filter(self, chat_id: str) -> str:
        """Rows the memory pass may read: messages past its cursor, never a private row in another chat."""
        hide = "" if self._is_owner_chat(chat_id) else f" AND visibility_scope NOT IN {_PRIVATE_SCOPES_SQL}"
        return (
            "chat_id = ? AND is_deleted = 0 AND is_command = 0 AND role != 'event' AND "
            f"msg_id > (SELECT memory_cursor_msg_id FROM chats WHERE chat_id = ?){hide}"
        )

    async def get_memory_cursor(self, chat_id: int | str) -> int:
        return await self._run(self._get_memory_cursor, str(chat_id))

    def _get_memory_cursor(self, chat_id: str) -> int:
        row = self._conn.execute("SELECT memory_cursor_msg_id FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row[0] if row is not None else 0

    async def advance_memory_cursor(self, chat_id: int | str, msg_id: int) -> None:
        """Mark messages up to `msg_id` as read by the memory pass. Never moves backwards."""
        await self._run(self._advance_memory_cursor, str(chat_id), msg_id)

    def _advance_memory_cursor(self, chat_id: str, msg_id: int) -> None:
        with self._tx() as conn:
            self._ensure_chat(conn, chat_id)
            conn.execute(
                "UPDATE chats SET memory_cursor_msg_id = MAX(memory_cursor_msg_id, ?) WHERE chat_id = ?",
                (msg_id, chat_id),
            )

    async def count_new_for_memory(self, chat_id: int | str) -> int:
        """Messages (not events) the memory pass has not read yet."""
        return await self._run(self._count_new_for_memory, str(chat_id))

    def _count_new_for_memory(self, chat_id: str) -> int:
        return self._conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE {self._memory_filter(chat_id)}", (chat_id, chat_id)
        ).fetchone()[0]

    async def get_memory_batch(self, chat_id: int | str, limit: int) -> list[StoredMessage]:
        """The newest `limit` messages past the memory cursor, oldest first. In the owner's DM the events
        between them come along, so the pass sees what the owner did as well as what they said."""
        return await self._run(self._get_memory_batch, str(chat_id), limit)

    def _get_memory_batch(self, chat_id: str, limit: int) -> list[StoredMessage]:
        rows = self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {self._memory_filter(chat_id)} "
            "ORDER BY msg_id DESC LIMIT ?",
            (chat_id, chat_id, max(0, limit)),
        ).fetchall()[::-1]
        if rows and self._is_owner_chat(chat_id):
            rows += self._conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND role = 'event' AND id > ? AND id < ? "
                "ORDER BY id DESC LIMIT ?",
                (chat_id, rows[0]["id"], max(r["id"] for r in rows), max(0, limit)),
            ).fetchall()
            rows.sort(key=lambda r: r["id"])
        return [_row_to_message(r) for r in rows]

    async def search_chat_history(
        self, query: str, requester_chat_id: str, limit: int = 10,
        keep_days: frozenset[str] = frozenset(), now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """BM25 hits, re-ranked with a soft recency weight. Messages from a day in `keep_days` (when a core memory
        was pinned) do not fade."""
        return await self._run(self._search_chat_history, query, str(requester_chat_id), limit, keep_days, now)

    def _search_chat_history(
        self, query: str, requester_chat_id: str, limit: int, keep_days: frozenset[str], now: datetime | None,
    ) -> list[dict[str, Any]]:
        match = _fts_phrase_query(query)
        if not match:
            return []
        sql = (
            "SELECT m.id, m.chat_id, m.msg_id, m.sender_handle, m.sender_name, m.role, "
            "m.visibility_scope, m.text, m.created_at, m.media_json, m.pac_seen "
            "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            "WHERE messages_fts MATCH ? AND m.is_deleted = 0 AND m.is_command = 0"
        )
        params: list[Any] = [match]
        # PAC §6.5: the filter keys on who asks. A reply composed under a status stays in its own chat's search
        # until that status is withdrawn; the owner's DM (which searches every chat) and global search never see
        # one, and find what those chats heard in the Carried history instead.
        if self._is_owner_chat(requester_chat_id):
            sql += " AND m.pac_seen = 0"
        else:
            aliases = sorted(self._chat_id_aliases(requester_chat_id))
            marks = ",".join("?" * len(aliases))
            sql += f" AND m.chat_id IN ({marks}) AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL} AND m.pac_seen < 2"
            params.extend(aliases)
        limit = max(1, min(limit, 100))
        sql += " ORDER BY messages_fts.rank LIMIT ?"
        params.append(max(limit, RERANK_POOL))
        hits = [dict(r) for r in self._conn.execute(sql, params)]
        current = now or datetime.now(timezone.utc)

        def score(item: tuple[int, dict[str, Any]]) -> float:
            position, hit = item
            if hit["created_at"][:10] in keep_days:
                return 1 / (10 + position)
            try:
                made = datetime.fromisoformat(hit["created_at"])
            except ValueError:
                return 1 / (10 + position)
            age = (current - (made if made.tzinfo else made.replace(tzinfo=timezone.utc))).total_seconds() / 86400
            return recency_weight(age) / (10 + position)

        ranked = sorted(enumerate(hits), key=score, reverse=True)  # stable: equal scores keep BM25 order
        out = []
        for _, hit in ranked[:limit]:
            if hit.pop("pac_seen", 0) == 1:
                hit["under_status"] = "earlier"  # said under an earlier status, not what is true now
            out.append(hit)
        return out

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

    # ---- goals (R6, owner-only) -------------------------------------------

    def _hydrate_goal(self, conn: sqlite3.Connection, row: sqlite3.Row, *, history_limit: int = 20) -> dict[str, Any]:
        goal = dict(row)
        gid = goal["id"]
        goal["history"] = [
            dict(h) for h in conn.execute(
                "SELECT * FROM goal_history WHERE goal_id = ? ORDER BY id DESC LIMIT ?",
                (gid, history_limit),
            )
        ]
        owner = str(self.owner_id) if self.owner_id is not None else ""
        goal["reminders"] = [
            dict(r) for r in conn.execute(
                "SELECT r.id, r.public_id, r.text, r.due_at, r.importance, r.repeat, r.status, gr.created_at AS linked_at "
                "FROM goal_reminders gr JOIN reminders r ON r.id = gr.reminder_id "
                "WHERE gr.goal_id = ? AND r.chat_id = ? ORDER BY r.due_at ASC, r.id ASC",
                (gid, owner),
            )
        ]
        return goal

    async def create_goal(
        self,
        text: str,
        category: str,
        target_date: str | None,
        check_in_rhythm: str,
        at: str,
        limit: int,
        *,
        source: str = "owner",
    ) -> dict[str, Any] | None:
        def insert() -> dict[str, Any] | None:
            with self._tx() as conn:
                active = conn.execute("SELECT COUNT(*) FROM goals WHERE status = 'active'").fetchone()[0]
                if active >= limit:
                    return None
                cur = conn.execute(
                    "INSERT INTO goals (text, category, target_date, check_in_rhythm, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                    (text, category, target_date, check_in_rhythm, at, at),
                )
                gid = cur.lastrowid
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, to_status, note, source, created_at) "
                    "VALUES (?, 'created', 'active', ?, ?, ?)",
                    (gid, text[:300], source, at),
                )
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (gid,)).fetchone()
                return self._hydrate_goal(conn, row)

        return await self._run(insert)

    async def get_goal(self, goal_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
            return self._hydrate_goal(self._conn, row, history_limit=50) if row is not None else None

        return await self._run(select)

    async def list_goals(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            if status is not None:
                rows = self._conn.execute(
                    "SELECT * FROM goals WHERE status = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM goals "
                    "ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, "
                    "updated_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._hydrate_goal(self._conn, row, history_limit=10) for row in rows]

        return await self._run(select)

    async def active_goals(self, limit: int = 50) -> list[dict[str, Any]]:
        return await self.list_goals(status="active", limit=limit)

    async def update_goal(
        self,
        goal_id: int,
        *,
        text: str,
        category: str,
        target_date: str | None,
        check_in_rhythm: str,
        at: str,
        source: str = "owner",
    ) -> dict[str, Any] | None:
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                old = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if old is None:
                    return None
                conn.execute(
                    "UPDATE goals SET text = ?, category = ?, target_date = ?, check_in_rhythm = ?, updated_at = ? "
                    "WHERE id = ?",
                    (text, category, target_date, check_in_rhythm, at, goal_id),
                )
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'edited', ?, ?, ?)",
                    (goal_id, text[:300], source, at),
                )
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                return self._hydrate_goal(conn, row)

        return await self._run(update)

    async def set_goal_status(
        self,
        goal_id: int,
        status: str,
        note: str,
        at: str,
        limit: int,
        *,
        source: str = "owner",
    ) -> dict[str, Any] | str:
        def update() -> dict[str, Any] | str:
            with self._tx() as conn:
                old = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if old is None:
                    return "not_found"
                if status == "active" and old["status"] != "active":
                    active = conn.execute("SELECT COUNT(*) FROM goals WHERE status = 'active'").fetchone()[0]
                    if active >= limit:
                        return "limit"
                closed_at = at if status in ("done", "dropped") else None
                conn.execute(
                    "UPDATE goals SET status = ?, updated_at = ?, closed_at = ? WHERE id = ?",
                    (status, at, closed_at, goal_id),
                )
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, from_status, to_status, note, source, created_at) "
                    "VALUES (?, 'status', ?, ?, ?, ?, ?)",
                    (goal_id, old["status"], status, note, source, at),
                )
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                return self._hydrate_goal(conn, row)

        return await self._run(update)

    async def add_goal_progress(
        self, goal_id: int, note: str, at: str, *, source: str = "owner",
    ) -> dict[str, Any] | None:
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                old = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if old is None:
                    return None
                conn.execute(
                    "UPDATE goals SET progress_note = ?, updated_at = ? WHERE id = ?",
                    (note, at, goal_id),
                )
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'progress', ?, ?, ?)",
                    (goal_id, note, source, at),
                )
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                return self._hydrate_goal(conn, row)

        return await self._run(update)

    async def mark_goal_checkin(self, goal_id: int, at: str, note: str = "") -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE goals SET last_checkin_at = ?, updated_at = ? WHERE id = ? AND status = 'active'",
                    (at, at, goal_id),
                )
                if cur.rowcount != 1:
                    return False
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'checkin', ?, 'opener', ?)",
                    (goal_id, note, at),
                )
                return True

        return await self._run(update)

    async def link_goal_reminder(
        self, owner_id: int, goal_id: int, reminder_id: int, at: str, *, source: str = "owner",
    ) -> str:
        def link() -> str:
            with self._tx() as conn:
                if conn.execute("SELECT 1 FROM goals WHERE id = ?", (goal_id,)).fetchone() is None:
                    return "goal_not_found"
                if conn.execute(
                    "SELECT 1 FROM reminders WHERE id = ? AND chat_id = ?", (reminder_id, str(owner_id)),
                ).fetchone() is None:
                    return "reminder_not_found"
                cur = conn.execute(
                    "INSERT OR IGNORE INTO goal_reminders (goal_id, reminder_id, created_at) VALUES (?, ?, ?)",
                    (goal_id, reminder_id, at),
                )
                if cur.rowcount == 1:
                    conn.execute("UPDATE goals SET updated_at = ? WHERE id = ?", (at, goal_id))
                    conn.execute(
                        "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                        "VALUES (?, 'reminder_linked', ?, ?, ?)",
                        (goal_id, f"reminder #{self._public_id_in(conn, 'r', reminder_id)}", source, at),
                    )
                return "linked"

        return await self._run(link)

    async def unlink_goal_reminder(
        self, goal_id: int, reminder_id: int, at: str, *, source: str = "owner",
    ) -> bool:
        def unlink() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM goal_reminders WHERE goal_id = ? AND reminder_id = ?", (goal_id, reminder_id),
                )
                if cur.rowcount != 1:
                    return False
                conn.execute("UPDATE goals SET updated_at = ? WHERE id = ?", (at, goal_id))
                conn.execute(
                    "INSERT INTO goal_history (goal_id, kind, note, source, created_at) "
                    "VALUES (?, 'reminder_unlinked', ?, ?, ?)",
                    (goal_id, f"reminder #{self._public_id_in(conn, 'r', reminder_id)}", source, at),
                )
                return True

        return await self._run(unlink)

    async def delete_goal(
        self, goal_id: int, expected_created_at: str, event_text: str, event_at: str,
    ) -> str:
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                conn.execute("DELETE FROM goal_reminders WHERE goal_id = ?", (goal_id,))
                conn.execute("DELETE FROM goal_history WHERE goal_id = ?", (goal_id,))
                conn.execute("DELETE FROM goals WHERE id = ?", (goal_id,))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

    # ---- noticings (R7, owner-only) ---------------------------------------

    async def noticing_messages_since(
        self, start: datetime, end: datetime,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return (owner_dm_messages, approved_group_messages) in (start, end]. Friends' DMs are never read."""
        def select() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            if self.owner_id is None:
                return [], []
            owner = str(self.owner_id)
            start_s, end_s = start.isoformat(), end.isoformat()
            bounds = (  # like reflection, never a reply composed under a status (PAC §6.5)
                "m.is_deleted = 0 AND m.is_command = 0 AND m.pac_seen = 0 AND julianday(m.created_at) > julianday(?) "
                "AND julianday(m.created_at) <= julianday(?)"
            )
            owner_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT m.id, m.chat_id, m.msg_id, m.role, m.text, m.created_at "
                    f"FROM messages m WHERE {bounds} AND m.chat_id = ? "
                    "AND m.role IN ('user', 'assistant') "
                    "ORDER BY julianday(m.created_at) DESC, m.id DESC LIMIT 40",
                    (start_s, end_s, owner),
                )
            ]
            group_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT m.id, m.chat_id, m.msg_id, m.role, m.sender_user_id, m.text, m.created_at, "
                    "COALESCE(NULLIF(c.title, ''), m.chat_id) AS title "
                    f"FROM messages m JOIN chats c ON c.chat_id = m.chat_id WHERE {bounds} "
                    "AND CAST(m.chat_id AS INTEGER) < 0 AND c.authorization_status = 'approved' "
                    "AND m.role IN ('user', 'assistant') "
                    f"AND m.visibility_scope NOT IN {_PRIVATE_SCOPES_SQL} "
                    "ORDER BY julianday(m.created_at) DESC, m.id DESC LIMIT 30",
                    (start_s, end_s),
                )
            ]
            return owner_rows, group_rows

        return await self._run(select)

    async def create_noticings(
        self, day: str, items: list[dict[str, Any]], at: str, *, daily_cap: int | None = 3,
    ) -> list[dict[str, Any]]:
        """Insert up to `daily_cap` noticings for `day` atomically (`None`: outside the cap, for Dom's weekly interest
        card, which never costs the night one of its own)."""
        def insert() -> list[dict[str, Any]]:
            if not items or (daily_cap is not None and daily_cap <= 0):
                return []
            created: list[dict[str, Any]] = []
            with self._tx() as conn:
                room = len(items)
                if daily_cap is not None:
                    existing = conn.execute("SELECT COUNT(*) FROM noticings WHERE day = ?", (day,)).fetchone()[0]
                    room = max(0, daily_cap - existing)
                for item in items[:room]:
                    cur = conn.execute(
                        "INSERT INTO noticings ("
                        "day, kind, title, body, action_kind, action_payload_json, "
                        "source_kind, source_chat_id, source_msg_id, source_label, status, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                        (
                            day, item["kind"], item["title"], item["body"],
                            item["action_kind"], item["action_payload_json"],
                            item["source_kind"], item["source_chat_id"], item["source_msg_id"],
                            item["source_label"], at,
                        ),
                    )
                    row = conn.execute("SELECT * FROM noticings WHERE id = ?", (cur.lastrowid,)).fetchone()
                    created.append(dict(row))
            return created

        return await self._run(insert)

    async def get_noticing(self, noticing_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM noticings WHERE id = ?", (noticing_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def list_noticings(
        self, *, status: str | None = None, kind: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            clauses: list[str] = []
            params: list[Any] = []
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if kind is not None:
                clauses.append("kind = ?")
                params.append(kind)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(limit)
            return [
                dict(row) for row in self._conn.execute(
                    f"SELECT * FROM noticings {where} "
                    "ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC LIMIT ?",
                    params,
                )
            ]

        return await self._run(select)

    async def pending_noticings(self, limit: int = 20) -> list[dict[str, Any]]:
        return await self.list_noticings(status="pending", limit=limit)

    async def dismissed_noticings(self, limit: int = 15) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM noticings WHERE status = 'dismissed' ORDER BY decided_at DESC, id DESC LIMIT ?",
                (limit,),
            )
        ])

    async def labelled_noticings(self, label: str) -> list[dict[str, Any]]:
        """Every memory noticing with this source label, newest first (Dom's interest cards: one a week at most); a
        group noticing whose label is a chat title never counts."""
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT * FROM noticings WHERE source_label = ? AND source_kind = 'memory' ORDER BY id DESC", (label,),
            )
        ])

    async def next_unsent_noticing(self, since_day: str, *, plugin: bool = True) -> dict[str, Any] | None:
        """The newest pending noticing not yet sent, from `since_day` on; a plugin pitch only when `plugin`."""
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM noticings WHERE status = 'pending' AND sent_as_opener_at IS NULL "
                "AND day >= ? AND (? OR kind != 'plugin') ORDER BY id DESC LIMIT 1", (since_day, int(plugin)),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def noticing_opener_sent_on(self, start_iso: str, end_iso: str) -> bool:
        return await self._run(lambda: self._conn.execute(
            "SELECT 1 FROM noticings WHERE sent_as_opener_at IS NOT NULL "
            "AND julianday(sent_as_opener_at) >= julianday(?) AND julianday(sent_as_opener_at) < julianday(?) "
            "LIMIT 1",
            (start_iso, end_iso),
        ).fetchone() is not None)

    async def mark_noticing_opener_sent(self, noticing_id: int, sent_at: str, msg_id: int) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE noticings SET sent_as_opener_at = ?, opener_msg_id = ? "
                    "WHERE id = ? AND status = 'pending' AND sent_as_opener_at IS NULL",
                    (sent_at, msg_id, noticing_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def decide_noticing(
        self, noticing_id: int, status: str, outcome: str, decided_at: str,
    ) -> dict[str, Any] | None:
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE noticings SET status = ?, outcome = ?, decided_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, outcome, decided_at, noticing_id),
                )
                if cur.rowcount != 1:
                    return None
                row = conn.execute("SELECT * FROM noticings WHERE id = ?", (noticing_id,)).fetchone()
                return dict(row) if row is not None else None

        return await self._run(update)

    async def update_noticing_outcome(self, noticing_id: int, outcome: str) -> None:
        await self._run(
            self._conn.execute,
            "UPDATE noticings SET outcome = ? WHERE id = ?",
            (outcome, noticing_id),
        )

    # ---- plugin pitches (plugins-as-builds spec §6): noticings of kind 'plugin' -------------------------------------

    async def owner_dm_evidence(self, start: datetime, end: datetime, limit: int) -> list[dict[str, Any]]:
        """The owner DM's messages in (start, end], newest first, at most `limit`: what the owner wrote himself (never
        forwarded) and Dom's replies. Only the owner's DM is read; never a group or a friend's DM."""
        def select() -> list[dict[str, Any]]:
            if self.owner_id is None:
                return []
            return [dict(row) for row in self._conn.execute(
                "SELECT msg_id, role, authored, text, created_at FROM messages "
                "WHERE chat_id = ? AND is_deleted = 0 AND is_command = 0 AND pac_seen = 0 AND msg_id IS NOT NULL "
                "AND julianday(created_at) > julianday(?) AND julianday(created_at) <= julianday(?) "
                "AND ((role = 'user' AND authored = 1) OR role = 'assistant') AND COALESCE(text, '') != '' "
                "ORDER BY julianday(created_at) DESC, id DESC LIMIT ?",
                (str(self.owner_id), start.isoformat(), end.isoformat(), limit),
            )]

        return await self._run(select)

    async def refused_tool_counts(self, chat_id: int | str, since: datetime) -> dict[str, int]:
        """How many of a chat's turns since `since` had each tool refused (a `<tool> refused` step): names and counts
        only, never the arguments."""
        def count() -> dict[str, int]:
            counts: dict[str, int] = {}
            for (trace,) in self._conn.execute(
                "SELECT trace FROM turns WHERE chat_id = ? AND at >= ? AND trace LIKE '% refused\"%'",
                (str(chat_id), since.astimezone(timezone.utc).isoformat()),
            ):
                try:
                    steps = json.loads(trace)
                except ValueError:
                    continue
                names = {step[:-len(" refused")] for step in steps if isinstance(step, str) and step.endswith(" refused")}
                for name in names:
                    if name and " " not in name and name != "media":  # media: an image the model could not read
                        counts[name] = counts.get(name, 0) + 1
            return counts

        return await self._run(count)

    async def plugin_pitches_since(self, since: str) -> list[dict[str, Any]]:
        """Plugin pitches made or decided since `since` (an ISO time), newest first, any status."""
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM noticings WHERE kind = 'plugin' AND (julianday(created_at) >= julianday(?) "
            "OR julianday(COALESCE(decided_at, created_at)) >= julianday(?)) ORDER BY id DESC",
            (since, since),
        )])

    async def expire_plugin_pitches(self, before: str, at: str) -> int:
        """Plugin pitches still waiting that were made before `before` are put off, as a "Not now" would."""
        return await self._run(lambda: self._conn.execute(
            "UPDATE noticings SET status = 'dismissed', outcome = 'Expired', decided_at = ? "
            "WHERE kind = 'plugin' AND status = 'pending' AND julianday(created_at) < julianday(?)",
            (at, before),
        ).rowcount)

    async def reopen_noticing(self, noticing_id: int, outcome: str) -> None:
        """Give back a claimed noticing whose action did not start: pending again, to tap later."""
        await self._run(lambda: self._conn.execute(
            "UPDATE noticings SET status = 'pending', outcome = ?, decided_at = NULL WHERE id = ? AND status = 'accepted'",
            (outcome, noticing_id),
        ))

    async def plugin_pitches_open(self) -> list[dict[str, Any]]:
        """Plugin pitches waiting for the owner."""
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM noticings WHERE kind = 'plugin' AND status = 'pending' ORDER BY id DESC",
        )])

    async def create_plugin_share(
        self, share_id: str, plugin: str, chat_id: int | str, scope: str, posted_by: str, at: str, expires_at: str,
        *, live_limit: int,
    ) -> tuple[str, bool] | None:
        """The id of the plugin's live share in this chat, its expiry moved to `expires_at`, or else of a new one, and
        whether it is new; None when the chat already has `live_limit` live shares (unrevoked and unexpired)."""
        def create() -> tuple[str, bool] | None:
            with self._tx() as conn:
                live = "chat_id = ? AND revoked_at IS NULL AND julianday(expires_at) > julianday(?)"
                found = conn.execute(
                    f"SELECT id FROM plugin_shares WHERE {live} AND plugin = ? AND scope = ? "
                    "ORDER BY created_at DESC LIMIT 1", (str(chat_id), at, plugin, scope),
                ).fetchone()
                if found is not None:  # shared again: the same button, for another week
                    conn.execute("UPDATE plugin_shares SET expires_at = ? WHERE id = ?", (expires_at, found[0]))
                    return found[0], False
                if conn.execute(f"SELECT COUNT(*) FROM plugin_shares WHERE {live}", (str(chat_id), at)).fetchone()[0] \
                        >= live_limit:
                    return None
                conn.execute(
                    "INSERT INTO plugin_shares (id, plugin, chat_id, scope, posted_by, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", (share_id, plugin, str(chat_id), scope, posted_by, at, expires_at),
                )
                return share_id, True

        return await self._run(create)

    async def plugin_share(self, share_id: str) -> dict[str, Any] | None:
        row = await self._run(lambda: self._conn.execute(
            "SELECT * FROM plugin_shares WHERE id = ?", (share_id,)).fetchone())
        return dict(row) if row else None

    async def pin_share_chat_instance(self, share_id: str, chat_instance: str) -> bool:
        """Pin the share to the chat it was first opened from; True when `chat_instance` is (now) that chat."""
        def pin() -> bool:
            with self._tx() as conn:
                conn.execute("UPDATE plugin_shares SET chat_instance = ? WHERE id = ? AND chat_instance IS NULL",
                             (chat_instance, share_id))
                row = conn.execute("SELECT chat_instance FROM plugin_shares WHERE id = ?", (share_id,)).fetchone()
                return row is not None and row[0] == chat_instance

        return await self._run(pin)

    async def live_plugin_shares(self, at: str) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT s.*, c.title AS chat_title FROM plugin_shares s LEFT JOIN chats c ON c.chat_id = s.chat_id "
            "WHERE s.revoked_at IS NULL AND julianday(s.expires_at) > julianday(?) ORDER BY s.created_at DESC",
            (at,))])

    async def add_plugin_upload(self, row: dict[str, Any], quota: int) -> bool:
        """Record an upload unless its plugin's uploads in that chat would pass `quota` bytes; one transaction."""
        def add() -> bool:
            with self._tx() as conn:
                used = conn.execute(
                    "SELECT COALESCE(SUM(size), 0) FROM plugin_uploads WHERE plugin = ? AND chat_id = ?",
                    (row["plugin"], str(row["chat_id"])),
                ).fetchone()[0]
                if used + row["size"] > quota:
                    return False
                conn.execute(
                    "INSERT INTO plugin_uploads (id, plugin, chat_id, viewer, kind, size, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (row["id"], row["plugin"], str(row["chat_id"]), row["viewer"], row["kind"], row["size"],
                     row["created_at"]),
                )
                return True

        return await self._run(add)

    async def plugin_uploads(self, plugin: str, chat_id: int | str) -> list[dict[str, Any]]:
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            "SELECT * FROM plugin_uploads WHERE plugin = ? AND chat_id = ? ORDER BY created_at, id",
            (plugin, str(chat_id)))])

    async def plugin_upload(self, upload_id: str) -> dict[str, Any] | None:
        row = await self._run(lambda: self._conn.execute(
            "SELECT * FROM plugin_uploads WHERE id = ?", (upload_id,)).fetchone())
        return dict(row) if row else None

    async def delete_plugin_uploads(self, *, upload_id: str | None = None, plugin: str | None = None,
                                    before: str | None = None) -> list[dict[str, Any]]:
        """Delete one upload, every upload of a plugin, or every upload made before `before`; the rows deleted."""
        where, value = (("id = ?", upload_id) if upload_id is not None else ("plugin = ?", plugin)
                        if plugin is not None else ("julianday(created_at) < julianday(?)", before))
        assert value is not None
        return await self._run(lambda: [dict(row) for row in self._conn.execute(
            f"DELETE FROM plugin_uploads WHERE {where} RETURNING *", (value,))])

    async def plugin_upload_ids(self) -> set[str]:
        return await self._run(lambda: {row[0] for row in self._conn.execute("SELECT id FROM plugin_uploads")})

    async def plugin_upload_bytes(self) -> dict[str, int]:
        return await self._run(lambda: {row[0]: row[1] for row in self._conn.execute(
            "SELECT plugin, SUM(size) FROM plugin_uploads GROUP BY plugin")})

    async def stop_plugin_share(self, share_id: str) -> bool:
        """Stop one share; True when it was live (not already stopped)."""
        return await self._run(lambda: self._conn.execute(
            "UPDATE plugin_shares SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (_now(), share_id),
        ).rowcount == 1)

    @staticmethod
    def _stop_plugin_shares(conn: sqlite3.Connection, name: str) -> None:
        """Every share of a plugin that is retired, rejected or deleted stops for good (approving it again or a new
        version doesn't bring a share back)."""
        conn.execute("UPDATE plugin_shares SET revoked_at = ? WHERE plugin = ? AND revoked_at IS NULL", (_now(), name))

    async def create_plugin_pitch(self, day: str, item: dict[str, Any], at: str, status: str, week_start: str) -> dict[str, Any] | None:
        """Insert one plugin pitch, or None when the pace forbids it: one pitch at a time (none pending), and none made
        since `week_start`, shadow ones included. Checked and written in one transaction."""
        assert status in ("pending", "shadow")

        def insert() -> dict[str, Any] | None:
            with self._tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM noticings WHERE kind = 'plugin' AND (status = 'pending' "
                    "OR (status != 'pending' AND julianday(created_at) >= julianday(?))) LIMIT 1",
                    (week_start,),
                ).fetchone() is not None:
                    return None
                cur = conn.execute(
                    "INSERT INTO noticings (day, kind, title, body, action_kind, action_payload_json, source_kind, "
                    "source_chat_id, source_msg_id, source_label, status, created_at) "
                    "VALUES (?, 'plugin', ?, ?, 'plugin_build', ?, 'owner_dm', ?, ?, 'Your DM', ?, ?)",
                    (day, item["title"], item["body"], item["action_payload_json"], item["source_chat_id"],
                     item["source_msg_id"], status, at),
                )
                return dict(conn.execute("SELECT * FROM noticings WHERE id = ?", (cur.lastrowid,)).fetchone())

        return await self._run(insert)

    async def delete_noticing(
        self, noticing_id: int, expected_created_at: str, event_text: str, event_at: str,
    ) -> str:
        def delete() -> str:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM noticings WHERE id = ?", (noticing_id,)).fetchone()
                if row is None:
                    return "not_found"
                if not stamp_matches(row["created_at"], expected_created_at):
                    return "stale"
                conn.execute("DELETE FROM noticings WHERE id = ?", (noticing_id,))
                self._insert_owner_event(conn, event_text, event_at)
            self._append_owner_event_transcript(event_text, event_at)
            return "deleted"

        return await self._run(delete)

    # ---- encrypted secrets (v0.8.5 W3, shared with W4) -----------------------------------------------------------

    async def put_encrypted_secret(
        self, namespace: str, key: str, key_id: str, ciphertext: str, now: str,
    ) -> None:
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO encrypted_secrets (namespace, key, key_id, ciphertext, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(namespace, key) DO UPDATE SET key_id = excluded.key_id, "
                    "ciphertext = excluded.ciphertext, updated_at = excluded.updated_at",
                    (namespace, key, key_id, ciphertext, now, now),
                )

        await self._run(upsert)

    async def get_encrypted_secret(self, namespace: str, key: str) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT namespace, key, key_id, ciphertext, created_at, updated_at "
                "FROM encrypted_secrets WHERE namespace = ? AND key = ?",
                (namespace, key),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def delete_encrypted_secret(self, namespace: str, key: str) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM encrypted_secrets WHERE namespace = ? AND key = ?",
                    (namespace, key),
                )
                return cur.rowcount > 0

        return await self._run(delete)

    async def list_encrypted_secrets(self, namespace: str) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT namespace, key, key_id, created_at, updated_at "
                "FROM encrypted_secrets WHERE namespace = ? ORDER BY key",
                (namespace,),
            )
        ])

    async def all_encrypted_secrets(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT namespace, key, key_id, ciphertext, created_at, updated_at "
                "FROM encrypted_secrets ORDER BY namespace, key",
            )
        ])

    async def count_encrypted_secrets(self) -> int:
        return await self._run(lambda: int(
            self._conn.execute("SELECT COUNT(*) FROM encrypted_secrets").fetchone()[0]
        ))

    async def replace_encrypted_secrets(self, items: list[tuple[str, str, str, str, str]]) -> None:
        def update_all() -> None:
            with self._tx() as conn:
                for namespace, key, key_id, ciphertext, updated_at in items:
                    conn.execute(
                        "UPDATE encrypted_secrets SET key_id = ?, ciphertext = ?, updated_at = ? "
                        "WHERE namespace = ? AND key = ?",
                        (key_id, ciphertext, updated_at, namespace, key),
                    )

        await self._run(update_all)

    # ---- saved logins & owner secrets metadata (v0.8.5 W3) -------------------------------------------------------

    async def list_saved_logins(self, site: str | None = None) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            if site:
                rows = self._conn.execute(
                    "SELECT * FROM saved_logins WHERE site = ? ORDER BY updated_at DESC, id DESC",
                    (site,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM saved_logins ORDER BY site ASC, label ASC, id ASC",
                ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(select)

    async def get_saved_login(self, login_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM saved_logins WHERE id = ?", (login_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def create_saved_login(
        self,
        *,
        site: str,
        label: str,
        username_masked: str,
        has_username: bool,
        has_password: bool,
        match_subdomains: bool,
        now: str,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO saved_logins "
                    "(site, label, username_masked, has_username, has_password, match_subdomains, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (site, label, username_masked, int(has_username), int(has_password), int(match_subdomains), now, now),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def update_saved_login(
        self,
        login_id: int,
        *,
        site: str,
        label: str,
        username_masked: str,
        has_username: bool,
        has_password: bool,
        match_subdomains: bool,
        now: str,
    ) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE saved_logins SET site = ?, label = ?, username_masked = ?, "
                    "has_username = ?, has_password = ?, match_subdomains = ?, updated_at = ? "
                    "WHERE id = ?",
                    (site, label, username_masked, int(has_username), int(has_password), int(match_subdomains), now, login_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def delete_saved_login(self, login_id: int) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute("DELETE FROM saved_logins WHERE id = ?", (login_id,))
                return cur.rowcount == 1

        return await self._run(delete)

    async def list_owner_secrets(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT key, label, created_at, updated_at FROM owner_secrets ORDER BY updated_at DESC, key ASC",
            )
        ])

    async def upsert_owner_secret(self, key: str, label: str, now: str) -> None:
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO owner_secrets (key, label, created_at, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET label = excluded.label, updated_at = excluded.updated_at",
                    (key, label, now, now),
                )

        await self._run(upsert)

    async def delete_owner_secret(self, key: str) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute("DELETE FROM owner_secrets WHERE key = ?", (key,))
                return cur.rowcount > 0

        return await self._run(delete)

    # ---- desktop browser permissions & approvals history (v0.8.5 W3) ---------------------------------------------

    async def desktop_action_policies(self) -> dict[str, str]:
        return await self._run(lambda: {
            row["action"]: row["policy"]
            for row in self._conn.execute("SELECT action, policy FROM desktop_action_policies")
        })

    async def set_desktop_action_policy(self, action: str, policy: str, now: str) -> None:
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO desktop_action_policies (action, policy, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(action) DO UPDATE SET policy = excluded.policy, updated_at = excluded.updated_at",
                    (action, policy, now),
                )

        await self._run(upsert)

    async def list_desktop_site_permissions(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT site, action, policy, updated_at FROM desktop_site_permissions "
                "ORDER BY site ASC, action ASC",
            )
        ])

    async def get_desktop_site_permission(self, site: str, action: str) -> str | None:
        def select() -> str | None:
            row = self._conn.execute(
                "SELECT policy FROM desktop_site_permissions WHERE site = ? AND action = ?",
                (site, action),
            ).fetchone()
            return str(row["policy"]) if row is not None else None

        return await self._run(select)

    async def set_desktop_site_permission(self, site: str, action: str, policy: str, now: str) -> None:
        def upsert() -> None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO desktop_site_permissions (site, action, policy, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(site, action) DO UPDATE SET policy = excluded.policy, updated_at = excluded.updated_at",
                    (site, action, policy, now),
                )

        await self._run(upsert)

    async def delete_desktop_site_permission(self, site: str, action: str) -> bool:
        def delete() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM desktop_site_permissions WHERE site = ? AND action = ?",
                    (site, action),
                )
                return cur.rowcount > 0

        return await self._run(delete)

    async def clear_desktop_site_allows(self, action: str) -> int:
        def delete() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM desktop_site_permissions WHERE action = ? AND policy = 'allow'",
                    (action,),
                )
                return int(cur.rowcount)

        return await self._run(delete)

    async def create_desktop_permission_request(
        self,
        *,
        action: str,
        site: str,
        detail: str,
        token_hash: str,
        created_at: str,
        task_id: int | None = None,
        self_task_id: int | None = None,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO desktop_permission_history "
                    "(task_id, self_task_id, action, site, detail, status, decided_via, token_hash, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', '', ?, ?)",
                    (task_id, self_task_id, action, site, detail, token_hash, created_at),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def set_desktop_permission_card(self, request_id: int, message_id: int) -> None:
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE desktop_permission_history SET card_message_id = ? WHERE id = ?",
                    (message_id, request_id),
                )

        await self._run(update)

    async def get_desktop_permission_request(self, request_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute(
                "SELECT * FROM desktop_permission_history WHERE id = ?", (request_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def decide_desktop_permission_request(
        self, request_id: int, status: str, decided_via: str, decided_at: str,
    ) -> dict[str, Any] | None:
        def update() -> dict[str, Any] | None:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE desktop_permission_history SET status = ?, decided_via = ?, decided_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, decided_via, decided_at, request_id),
                )
                if cur.rowcount != 1:
                    return None
                row = conn.execute(
                    "SELECT * FROM desktop_permission_history WHERE id = ?", (request_id,),
                ).fetchone()
                return dict(row) if row is not None else None

        return await self._run(update)

    async def record_desktop_permission_event(
        self,
        *,
        action: str,
        site: str,
        detail: str,
        status: str,
        decided_via: str,
        at: str,
        task_id: int | None = None,
        self_task_id: int | None = None,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO desktop_permission_history "
                    "(task_id, self_task_id, action, site, detail, status, decided_via, token_hash, created_at, decided_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?)",
                    (task_id, self_task_id, action, site, detail, status, decided_via, at, at),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def pending_desktop_permission_requests(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT id, task_id, self_task_id, action, site, detail, status, card_message_id, created_at "
                "FROM desktop_permission_history WHERE status = 'pending' ORDER BY id ASC",
            )
        ])

    async def list_desktop_permission_history(
        self, *, action: str = "", status: str = "", limit: int = 100,
    ) -> list[dict[str, Any]]:
        def select() -> list[dict[str, Any]]:
            clauses, params = [], []
            if action:
                clauses.append("action = ?")
                params.append(action)
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(max(1, min(limit, 500)))
            rows = self._conn.execute(
                f"SELECT id, task_id, self_task_id, action, site, detail, status, decided_via, created_at, decided_at "
                f"FROM desktop_permission_history {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(select)

    async def expire_desktop_permission_requests(self, now: str) -> list[dict[str, Any]]:
        def update() -> list[dict[str, Any]]:
            with self._tx() as conn:
                rows = [
                    dict(row) for row in conn.execute(
                        "SELECT id, card_message_id FROM desktop_permission_history WHERE status = 'pending'",
                    ).fetchall()
                ]
                if rows:
                    conn.execute(
                        "UPDATE desktop_permission_history SET status = 'expired', decided_via = 'timeout', decided_at = ? "
                        "WHERE status = 'pending'",
                        (now,),
                    )
                return rows

        return await self._run(update)

    # ---- booking offers (v0.8.6 W2) ------------------------------------------------------------------------------

    async def create_booking_offer(
        self, *, chat_id: int, scope: str, sender_id: int | None, friend: str, minutes: int,
        choose: Callable[[list[tuple[datetime, int]]], list[datetime]], context: str, at: str, expires_at: str, limit: int,
    ) -> tuple[int | None, list[datetime]]:
        """Choose and keep an offer in one transaction. `choose` gets what is held at this moment and returns the slots to
        offer (it is pure and quick: it runs inside the transaction, so two offers made at once never share a slot).
        Returns (id, slots); (None, []) when nothing was free, and (None, slots) when this chat already has `limit` open
        offers, so nothing was kept."""
        def insert() -> tuple[int | None, list[datetime]]:
            with self._tx() as conn:
                conn.execute(  # offers past their time are closed here too, so old rows do not wait for a restart
                    "UPDATE booking_offers SET state = 'expired', settled_at = ? WHERE state = 'offered' AND expires_at <= ?", (at, at),
                )
                conn.execute(
                    "DELETE FROM booking_offers WHERE state IN ('booked', 'declined', 'expired') AND settled_at < ?",
                    ((datetime.fromisoformat(at) - timedelta(days=14)).isoformat(),),
                )
                slots = choose(self._held_booking_slots(conn, at))
                (open_offers,) = conn.execute(
                    "SELECT COUNT(*) FROM booking_offers WHERE chat_id = ? AND state IN ('offered', 'awaiting', 'booking') AND expires_at > ?",
                    (chat_id, at),
                ).fetchone()
                if not slots or open_offers >= limit:
                    return None, slots
                cur = conn.execute(
                    "INSERT INTO booking_offers (chat_id, scope, sender_id, friend, minutes, slots, context, state, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'offered', ?, ?)",
                    (chat_id, scope, sender_id, friend, minutes, json.dumps([slot.isoformat() for slot in slots]), context, at, expires_at),
                )
                return int(cur.lastrowid), slots

        return await self._run(insert)

    async def get_booking_offer(self, offer_id: int) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM booking_offers WHERE id = ?", (offer_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(read)

    @staticmethod
    def _held_booking_slots(conn: sqlite3.Connection, at: str, chat_id: int | None = None) -> list[tuple[datetime, int]]:
        """(start, minutes) of every slot not to be offered again: those in an open offer, and the one slot picked in an
        offer that is awaiting the owner, being booked or booked (a booked slot stays held until it is over, because
        Google's free/busy can lag behind the event just made). With `chat_id`, only that chat's."""
        now, held = datetime.fromisoformat(at), []
        for slots, minutes, picked, state, expires_at in conn.execute(
            "SELECT slots, minutes, picked, state, expires_at FROM booking_offers "
            "WHERE state IN ('offered', 'awaiting', 'booking', 'booked') AND (? IS NULL OR chat_id = ?)",
            (chat_id, chat_id),
        ).fetchall():
            if state == "offered":
                starts = json.loads(slots) if datetime.fromisoformat(expires_at) > now else []
            else:
                starts = [picked] if picked else []
            for raw in starts:
                start = datetime.fromisoformat(raw)
                if start + timedelta(minutes=minutes) > now:
                    held.append((start, minutes))
        return held

    async def chat_booking_slots(self, chat_id: int, at: str) -> list[tuple[datetime, int]]:
        """The meeting times Dom offered this chat that are still live: what a friend there may be told."""
        return await self._run(lambda: self._held_booking_slots(self._conn, at, chat_id))

    async def booking_offers_in(self, state: str) -> list[dict[str, Any]]:
        def read() -> list[dict[str, Any]]:
            return [dict(row) for row in self._conn.execute("SELECT * FROM booking_offers WHERE state = ? ORDER BY id", (state,)).fetchall()]

        return await self._run(read)

    async def move_booking_offer(
        self, offer_id: int, expect: str, state: str, at: str, *, unexpired_at: str | None = None, **fields: Any,
    ) -> bool:
        """Change an offer's state only while it is in `expect` (the check and the write are one statement, so of two
        picks at once exactly one wins), and with `unexpired_at` only while it is still open at that time. `fields` may
        set picked, email, event_id, friend and sender_id."""
        if not set(fields) <= {"picked", "email", "event_id", "friend", "sender_id"}:
            raise ValueError("unknown booking field")
        columns = "".join(f", {name} = ?" for name in fields)
        settled = state in ("booked", "declined", "expired")

        def update() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    f"UPDATE booking_offers SET state = ?{columns}{', settled_at = ?' if settled else ''} WHERE id = ? AND state = ?"
                    f"{' AND expires_at > ?' if unexpired_at else ''}",
                    (state, *fields.values(), *([at] if settled else []), offer_id, expect, *([unexpired_at] if unexpired_at else [])),
                ).rowcount == 1

        return await self._run(update)

    async def sweep_booking_offers(self, at: str, *, keep_days: int = 14) -> list[dict[str, Any]]:
        """Close what can no longer be answered and forget what is old. An offer past its time is expired; one still
        `awaiting` the owner's tap when Dom starts has lost its card (a restart ends every pending request), so it is
        expired too and returned, so the friend can be told. A `booking` row is left alone: the event may already be at
        Google, so only a look there settles it (see `booking_offers_in`). Settled rows older than `keep_days` are deleted."""
        def sweep() -> list[dict[str, Any]]:
            with self._tx() as conn:
                lost = [dict(row) for row in conn.execute("SELECT * FROM booking_offers WHERE state = 'awaiting'").fetchall()]
                conn.execute("UPDATE booking_offers SET state = 'expired', settled_at = ? WHERE state = 'awaiting'", (at,))
                conn.execute(
                    "UPDATE booking_offers SET state = 'expired', settled_at = ? WHERE state = 'offered' AND expires_at <= ?", (at, at),
                )
                conn.execute(
                    "DELETE FROM booking_offers WHERE state IN ('booked', 'declined', 'expired') AND settled_at < ?",
                    ((datetime.fromisoformat(at) - timedelta(days=keep_days)).isoformat(),),
                )
                return lost

        return await self._run(sweep)

    async def latest_sender_name(self, chat_id: int, user_id: int) -> str:
        def read() -> str:
            row = self._conn.execute(
                "SELECT sender_name FROM messages WHERE chat_id = ? AND sender_user_id = ? AND is_bot = 0 AND sender_name != '' "
                "ORDER BY id DESC LIMIT 1", (str(chat_id), user_id),
            ).fetchone()
            return str(row[0]) if row is not None else ""

        return await self._run(read)

    # ---- E101 secure secret requests -----------------------------------------------------------------------------

    async def create_secret_request(
        self,
        *,
        label: str,
        reason: str,
        target: str,
        target_key: str,
        token_hash: str,
        created_at: str,
        expires_at: str,
    ) -> int:
        def insert() -> int:
            with self._tx() as conn:
                cur = conn.execute(
                    "INSERT INTO secret_requests "
                    "(label, reason, target, target_key, token_hash, status, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                    (label, reason, target, target_key, token_hash, created_at, expires_at),
                )
                return int(cur.lastrowid)

        return await self._run(insert)

    async def set_secret_request_card(self, request_id: int, message_id: int) -> None:
        def update() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE secret_requests SET card_message_id = ? WHERE id = ?",
                    (message_id, request_id),
                )

        await self._run(update)

    async def get_secret_request(self, request_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM secret_requests WHERE id = ?", (request_id,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def get_secret_request_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM secret_requests WHERE token_hash = ?", (token_hash,)).fetchone()
            return dict(row) if row is not None else None

        return await self._run(select)

    async def pending_secret_requests(self, now: str) -> list[dict[str, Any]]:
        return await self._run(lambda: [
            dict(row) for row in self._conn.execute(
                "SELECT id, public_id, label, reason, target, target_key, status, card_message_id, created_at, expires_at "
                "FROM secret_requests WHERE status = 'pending' AND expires_at > ? ORDER BY id DESC",
                (now,),
            )
        ])

    async def resolve_secret_request(self, request_id: int, status: str, resolved_at: str) -> bool:
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = ?, resolved_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (status, resolved_at, request_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def claim_secret_request(self, request_id: int) -> bool:
        """Atomically transition a pending request to `submitting` while its value is being written."""
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = 'submitting' "
                    "WHERE id = ? AND status = 'pending'",
                    (request_id,),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def reopen_secret_request(self, request_id: int) -> bool:
        """Revert a `submitting` request back to `pending` if writing the secret failed."""
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = 'pending', resolved_at = NULL "
                    "WHERE id = ? AND status = 'submitting'",
                    (request_id,),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def complete_secret_request(self, request_id: int, status: str, resolved_at: str) -> bool:
        """Finalize a request once its secret has been durably written. A request that crossed its expiry mid-write
        (`expired`) is finalized too: the secret exists, so the row must not claim otherwise."""
        def update() -> bool:
            with self._tx() as conn:
                cur = conn.execute(
                    "UPDATE secret_requests SET status = ?, resolved_at = ? "
                    "WHERE id = ? AND status IN ('submitting', 'expired')",
                    (status, resolved_at, request_id),
                )
                return cur.rowcount == 1

        return await self._run(update)

    async def latest_cancelled_secret_request(self) -> str | None:
        """Return the most recent cancellation timestamp for dismissal cooldown enforcement."""
        def select() -> str | None:
            row = self._conn.execute(
                "SELECT MAX(resolved_at) FROM secret_requests WHERE status = 'cancelled' AND resolved_at IS NOT NULL",
            ).fetchone()
            return str(row[0]) if row is not None and row[0] else None

        return await self._run(select)

    async def expire_secret_requests(self, now: str) -> list[dict[str, Any]]:
        def update() -> list[dict[str, Any]]:
            with self._tx() as conn:
                rows = [
                    dict(row) for row in conn.execute(
                        "SELECT id, card_message_id FROM secret_requests "
                        "WHERE status IN ('pending', 'submitting') AND expires_at <= ?",
                        (now,),
                    ).fetchall()
                ]
                if rows:
                    conn.execute(
                        "UPDATE secret_requests SET status = 'expired', resolved_at = ? "
                        "WHERE status IN ('pending', 'submitting') AND expires_at <= ?",
                        (now, now),
                    )
                return rows

        return await self._run(update)
