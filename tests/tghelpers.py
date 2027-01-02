"""Shared helpers for the Telegram-facing tests: a fake bot, a scripted model, aiogram message builders."""

import asyncio
import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from aiogram.types import Chat, Message, User

from dom.presence import parse_habits

OWNER, FRIEND, GROUP = 111, 222, -1009
BOT_USER = User(id=999, is_bot=True, first_name="Dom", username="dombot")
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def png(width: int = 8, height: int = 6, shade: int = 0) -> bytes:
    """A small real PNG: what a screenshot looks like to the guest picture store."""
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), (shade % 256, 90, 160)).save(out, "PNG")
    return out.getvalue()


FINAL = json.dumps({"no_response": False, "react": None, "bubbles": [{"text": "hey"}]})


class FakeBot:
    def __init__(self):
        self.calls: list[tuple] = []
        self.edit_markups: list = []
        self._next_id = 5000
        self.leave_error: Exception | None = None
        self.rich_error: Exception | None = None  # raised by send_rich_message
        self.delete_error: Exception | None = None  # raised by delete_message
        self.topic_error: Exception | None = None  # raised by create_forum_topic
        self.member_counts: dict = {}  # chat_id -> int, or an Exception to raise

    async def send_chat_action(self, chat_id, action, **kw):
        self.calls.append(("action", chat_id, action, kw))

    async def send_message(self, chat_id, text, **kw):
        self._next_id += 1
        self.calls.append(("send", chat_id, text, kw))
        return SimpleNamespace(message_id=self._next_id)

    async def send_document(self, chat_id, document, **kw):
        self._next_id += 1
        self.calls.append(("document", chat_id, (document.filename, document.data.decode(errors="replace")), kw))
        return SimpleNamespace(message_id=self._next_id)

    async def set_message_reaction(self, chat_id, message_id, reaction=None, **kw):
        self.calls.append(("react", chat_id, message_id, reaction))

    async def send_rich_message(self, chat_id, rich_message, **kw):
        if self.rich_error is not None:
            raise self.rich_error
        self._next_id += 1
        self.calls.append(("rich", chat_id, rich_message.markdown, kw))
        return SimpleNamespace(message_id=self._next_id)

    async def create_forum_topic(self, chat_id, name, **kw):
        self._next_id += 1
        self.calls.append(("topic", chat_id, name, kw))
        if self.topic_error is not None:
            raise self.topic_error
        return SimpleNamespace(message_thread_id=self._next_id, name=name)

    async def delete_message(self, chat_id, message_id, **kw):
        self.calls.append(("delete", chat_id, message_id))
        if self.delete_error is not None:
            raise self.delete_error

    async def answer_callback_query(self, callback_query_id, text=None, **kw):
        self.calls.append(("answer", callback_query_id, text))

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        self.calls.append(("edit", chat_id, message_id, text))
        self.edit_markups.append(kw.get("reply_markup"))

    async def edit_message_reply_markup(self, chat_id=None, message_id=None, reply_markup=None, **kw):
        self.calls.append(("markup", chat_id, message_id, reply_markup))

    async def leave_chat(self, chat_id, **kw):
        self.calls.append(("leave", chat_id))
        if self.leave_error is not None:
            raise self.leave_error

    async def get_chat_member_count(self, chat_id, **kw):
        self.calls.append(("count", chat_id))
        result = self.member_counts.get(chat_id, 3)
        if isinstance(result, Exception):
            raise result
        return result

    async def set_my_commands(self, commands, scope=None, **kw):
        self.calls.append(("set_commands", commands, scope))

    async def delete_my_commands(self, scope=None, **kw):
        self.calls.append(("delete_commands", scope))

    def of(self, kind, chat_id=None):
        return [c for c in self.calls if c[0] == kind and (chat_id is None or c[1] == chat_id)]


class ModelScript:
    def __init__(self, *contents):
        self.contents = list(contents)
        self.requests: list[dict] = []

    def __call__(self, request):
        self.requests.append(json.loads(request.content))
        content = self.contents.pop(0) if self.contents else FINAL
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})


def turn_requests(app):
    """The model requests that were reply turns (they offer tools), not background memory passes."""
    return [request for request in app.script.requests if "tools" in request]


async def no_sleep(seconds):
    return None


async def timing_out(work, reached, *, seconds=3600):
    """Run `work` and, once `reached()` says it is waiting on the slow part, move the event loop's clock an hour on, so
    every `asyncio.timeout` and `asyncio.sleep` it holds expires. A timeout then fires when the test says the work is
    stuck, not when a slow machine happens to be late. Give `work` a timeout far longer than the test takes. Fewer
    `seconds` expire only the timeouts that short, and leave a longer one inside the slow part running."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(work)
    try:
        while not task.done() and not reached():
            await asyncio.wait({task}, timeout=0.005)
        if not task.done():
            real = loop.time
            loop.time = lambda: real() + seconds
    except BaseException:
        task.cancel()
        raise
    try:
        return await task
    finally:
        loop.__dict__.pop("time", None)


def tg(chat_id=GROUP, sender=FRIEND, text="hello", msg_id=1, chat_type=None, reply_to=None, **kw):
    chat_type = chat_type or ("private" if chat_id > 0 else "group")
    return Message(
        message_id=msg_id, date=NOW,
        chat=Chat(id=chat_id, type=chat_type, title=None if chat_id > 0 else "The Group"),
        from_user=User(id=sender, is_bot=False, first_name="Fran", username="fran"),
        text=text, reply_to_message=reply_to, **kw,
    )


class Clock:
    def __init__(self, at=datetime(2026, 1, 1, 12, tzinfo=timezone.utc)):
        self.at = at

    def __call__(self):
        return self.at

    def advance(self, **delta):
        self.at += timedelta(**delta)


class FixedRandom:
    def __init__(self):
        self.draws = []

    def triangular(self, lo, hi, mode):
        self.draws.append((lo, hi, mode))
        return (lo + hi) / 2

    def uniform(self, lo, hi):
        return (lo + hi) / 2

    def random(self):
        return 0.99  # a draw that misses every chance below 0.99 (the media nudge's, say), unless a test sets its own


async def drain_dispatch(dispatch):
    while dispatch._tasks:
        # A finished task stays in `_tasks` until its done-callback runs, and gathering only finished tasks never
        # yields to the loop, so the callback would never get its turn: give it one instead of spinning.
        pending = [task for task in dispatch._tasks if not task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        else:
            await asyncio.sleep(0)


async def reaches(event, dispatch):
    """Wait, however long a slow machine takes, until the dispatcher's own work sets `event`. Fails at once when that work
    ends without setting it."""
    reached = asyncio.ensure_future(event.wait())
    while not event.is_set() and (working := [task for task in dispatch._tasks if not task.done()]):
        await asyncio.wait({reached, *working}, return_when=asyncio.FIRST_COMPLETED)
    reached.cancel()
    assert event.is_set(), "the dispatcher finished without getting there"


def ref(app, kind: str, key: int) -> str:
    """The public id of a row (kind: p proposals, d desktop tasks, s self tasks, r reminders, g goals, n noticings, k
    secret requests): what a button, a link or an API answer names it by."""
    from dom import public_id

    return app.store._conn.execute(f"SELECT public_id FROM {public_id.KINDS[kind]} WHERE id = ?", (key,)).fetchone()[0]


def rev(app, key: int | str) -> str:
    """A proposal's current revision (by row key or public id): what its card's buttons and the dashboard send back
    with a decision."""
    from dom.review import proposal_revision

    column = "public_id" if isinstance(key, str) else "id"
    row = app.store._conn.execute(f"SELECT * FROM proposals WHERE {column} = ?", (key,)).fetchone()
    return proposal_revision(app.store._conn, row)


def revs(app, *keys: int) -> dict[str, str]:
    """Public id to current revision, for each proposal: what a page sends with Approve all or an import decision."""
    return {ref(app, "p", key): rev(app, key) for key in keys}


def update_happened(app) -> None:
    """The rows made so far stand for rows from before v0.9.2, so a plain number in an old button or link still names
    them (`id_cutover` holds each table's largest id at that moment). A new home has none: its tests use public ids."""
    from dom import public_id

    for table in public_id.KINDS.values():
        app.store._conn.execute(
            "UPDATE id_cutover SET max_id = (SELECT COALESCE(MAX(id), 0) FROM " + table + ") WHERE tbl = ?", (table,))


async def go_offline(dispatch, chat_id, habits=""):
    """Dom goes offline in `chat_id`, and the memory pass that the session's end asks for has run before this returns. Left
    running, it races the test's next message: on a slow machine it reads that message too, and takes the scripted reply
    meant for the turn. Returns the end of the offline window."""
    until = await dispatch.presence.go_offline(chat_id, parse_habits(habits))
    if (running := dispatch._memory_running.get(chat_id)) is not None:
        await running
    return until


async def away(app, chat_id=GROUP):
    """Dom is offline in `chat_id` with a window still running (10 hours), so a message there waits instead of being
    answered at once. With no window stored, a group is answered straight away."""
    await go_offline(app.dispatch, chat_id, "offline_minutes: 600-600")
