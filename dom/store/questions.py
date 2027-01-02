"""The owner's questions to a friend and what became of each (dom.questions). Part of `Store` (dom/store/store.py).

Every change of state is a single transaction that checks the state it starts from, so a tap, the deadline, the owner's
cancel and a restart can't both win. A report to the owner is queued in the same transaction, once per question."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from dom import questions
from dom.store.reading import _UNREAD_ROW
from dom.store.store import _iso, _now

if TYPE_CHECKING:
    from dom.contextual import RequestStamp

# The friend has, or may have, the question: nothing of what they say goes to the owner unless they choose it.
_PENDING = (
    "q.revoked = 0 AND ((q.closes_at > :settling AND (q.state IN ('open', 'withheld') OR (q.state = 'filed' AND EXISTS "
    "(SELECT 1 FROM cross_chat c WHERE c.id = q.delivery_id AND c.status = 'sending')))) "
    "OR (q.message_id IS NOT NULL AND q.state IN ('answered', 'expired', 'cancelled', 'failed') "
    "AND q.updated_at > :settling))"
)
# And for a moment after: the rest of the same burst ("yes" ... "but don't tell him why") is still being written.
SETTLING = timedelta(minutes=10)


def _question(row: sqlite3.Row) -> dict[str, Any]:
    return {**dict(row), "choices": json.loads(row["choices"])}


def _source(row: sqlite3.Row) -> RequestStamp:
    from dom.contextual import RequestStamp  # it imports the store

    source = json.loads(row["source"])
    return RequestStamp(row["owner_id"], source["thread"], tuple(map(tuple, source["versions"])))


class QuestionsMixin:
    @staticmethod
    def add_question(conn: sqlite3.Connection, delivery_id: int, chat_id: int, spec: dict, at: str) -> None:
        """File the question with its outbound message, in that message's transaction. The same question to the same
        person is filed once while it is still waiting."""
        if conn.execute(
            "SELECT 1 FROM questions WHERE chat_id = ? AND question = ? AND revoked = 0 "
            "AND state IN ('filed', 'open', 'withheld')",
            (chat_id, spec["question"]),
        ).fetchone():
            raise ValueError("You already asked them that and are still waiting. Don't ask twice.")
        conn.execute(
            "INSERT INTO questions (delivery_id, owner_id, source, chat_id, friend, question, choices, closes_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (delivery_id, spec["owner_id"], json.dumps(spec["source"]), chat_id, spec["friend"], spec["question"],
             json.dumps(spec["choices"]), spec["closes_at"], at),
        )

    @staticmethod
    def _set_question(
        conn: sqlite3.Connection, question_id: int, state: str, at: str, *,
        message_id: int | None = None, answer: str | None = None,
    ) -> None:
        """Move a question on. Anything but its opening leaves the buttons behind, for the worker to redraw."""
        conn.execute(
            "UPDATE questions SET state = ?, message_id = COALESCE(?, message_id), answer = COALESCE(?, answer), "
            "offered = NULL, buttons_due = buttons_due + ?, updated_at = ? WHERE id = ?",
            (state, message_id, answer, state != "open", at, question_id),
        )

    def _queue_report(self, conn: sqlite3.Connection, question: sqlite3.Row, text: str, at: str) -> None:
        """Queue the one report a question gets, to the owner who asked and no one else. It is what they asked for, so
        no note limit can drop it."""
        if question["owner_id"] != self.owner_id:
            return
        conn.execute(
            "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, source_message, status, "
            "created_at, queued_at, updated_at, status_history) VALUES ('owner_note', ?, ?, ?, 'question', ?, 'queued', "
            "?, ?, ?, json_array(json_object('status', 'queued', 'at', ?))) ON CONFLICT DO NOTHING",
            (question["chat_id"], question["owner_id"], text, f"{questions.REPORT_PREFIX}{question['id']}", at, at, at, at),
        )

    def _follow_question(
        self, conn: sqlite3.Connection, delivery_id: int, before: str, status: str, why: str | None,
        sent_msg_id: int | None, at: str,
    ) -> None:
        """A question follows the message that carries it: it opens only when Telegram confirmed the send. One that
        did not go for a reason the owner didn't choose is reported to him, once."""
        row = conn.execute("SELECT * FROM questions WHERE delivery_id = ?", (delivery_id,)).fetchone()
        if row is None:
            return
        if row["state"] != "filed":
            # Cancelled while Telegram was taking the message: it stays closed, and the worker closes its buttons too.
            if status == "sent" and row["state"] == "cancelled" and row["message_id"] is None:
                conn.execute(
                    "UPDATE questions SET message_id = ?, buttons_due = buttons_due + 1 WHERE id = ?",
                    (sent_msg_id, row["id"]),
                )
            return
        if status == "sent":  # one revoked while it went is closed at once
            self._set_question(conn, row["id"], "cancelled" if row["revoked"] else "open", at, message_id=sent_msg_id)
        elif status == "dropped":
            # His cancel, or a card he refused or let lapse: he knows.
            if why == "cancelled" or (before == "awaiting_approval" and why != "chat gone"):
                self._set_question(conn, row["id"], "cancelled", at)
                return
            self._set_question(conn, row["id"], "failed", at)
            self._queue_report(conn, row, questions.failed_report(row["friend"], row["question"], why), at)

    def _asker_stands(self, conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
        """Whether the question is still the one its owner asked of a friend they approve: the same owner, the chat never
        closed to Dom since, and the message they asked it in unchanged."""
        return (not row["revoked"] and row["owner_id"] == self.owner_id and self._is_chat_approved(str(row["chat_id"]))
                and _source(row).stands(conn))

    def _question_stands(self, conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
        """Whether an answer may still go back: the asker stands and the question is still in the friend's chat."""
        return self._asker_stands(conn, row) and conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0",
            (str(row["chat_id"]), row["message_id"]),
        ).fetchone() is not None

    def _drop_question(self, conn: sqlite3.Connection, row: sqlite3.Row, at: str) -> None:
        """A sent question that no longer stands. When only the owner's own message changed they are told, so they
        aren't left waiting; a revoked or forgotten chat was their doing or the friend's, and says nothing."""
        if not row["revoked"] and self._is_chat_approved(str(row["chat_id"])) and not _source(row).stands(conn):
            self._set_question(conn, row["id"], "failed", at)
            self._queue_report(conn, row, questions.changed_report(row["friend"], row["question"]), at)
        else:
            self._set_question(conn, row["id"], "cancelled", at)

    async def answer_question(
        self, question_id: int, chat_id: int, user_id: int, message_id: int, choice: int | None, at: datetime,
    ) -> tuple[str, dict[str, Any] | None]:
        """One tap (or exact typed reply) on a question: `choice` indexes its labels, None keeps it private. Answers
        `answered`, `withheld`, `early` (the send isn't confirmed yet), `closed` or `unknown` (not their question)."""
        def answer() -> tuple[str, dict[str, Any] | None]:
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
                if row is None or not user_id == chat_id == row["chat_id"]:
                    return "unknown", None
                if row["state"] == "filed":
                    return "early", None
                if row["state"] != "open" or _iso(at) >= row["closes_at"]:
                    return "closed", _question(row)
                if row["message_id"] != message_id:
                    return "unknown", None
                choices = json.loads(row["choices"])
                if choice is not None and not 0 <= choice < len(choices):
                    return "unknown", None
                if choice is None:  # nothing goes now: at the deadline he reads what he would with no reply at all,
                    # also when the question no longer stands, so that report doesn't come early. The row keeps its
                    # time: closing with their chat doesn't set one, and the tap's would stay in it.
                    self._set_question(conn, row["id"], "withheld", row["updated_at"])
                    return "withheld", _question(row)
                if not self._question_stands(conn, row):
                    self._drop_question(conn, row, _iso(at))
                    return "closed", _question(row)
                label = choices[choice]
                self._set_question(conn, row["id"], "answered", _iso(at), answer=label)
                self._queue_report(conn, row, questions.answer_report(row["friend"], row["question"], label), _iso(at))
                return "answered", {**_question(row), "answer": label}

        return await self._run(answer)

    async def expire_questions(self, at: datetime) -> tuple[bool, list[dict[str, Any]]]:
        """Close the questions past their deadline: (whether a sent one closed, those never sent). A sent one tells the
        owner once that no confirmed answer came, unless it no longer stands."""
        def expire() -> tuple[bool, list[dict[str, Any]]]:
            now = _iso(at)
            with self._tx() as conn:
                sent = conn.execute(
                    "SELECT * FROM questions WHERE state IN ('open', 'withheld') AND closes_at <= ?", (now,),
                ).fetchall()
                for row in sent:
                    if self._question_stands(conn, row):
                        self._set_question(conn, row["id"], "expired", now)
                        self._queue_report(conn, row, questions.no_answer_report(row["friend"], row["question"]), now)
                    else:
                        self._drop_question(conn, row, now)
                unsent = [_question(row) for row in conn.execute(
                    "SELECT * FROM questions WHERE state = 'filed' AND closes_at <= ?", (now,),
                ).fetchall()]
                return bool(sent), unsent

        return await self._run(expire)

    async def close_unsent_question(self, question_id: int, at: datetime) -> None:
        """A question past its deadline whose message is gone from the queue: nothing left to drop."""
        def close() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE questions SET state = 'cancelled', updated_at = ? WHERE id = ? AND state = 'filed'",
                    (_iso(at), question_id),
                )

        await self._run(close)

    async def cancel_questions(self, chat_id: int, at: datetime) -> list[dict[str, Any]]:
        """The owner stops waiting on this chat: their questions close, with no report. Returns them as they were."""
        def cancel() -> list[dict[str, Any]]:
            with self._tx() as conn:
                rows = [_question(row) for row in conn.execute(
                    "SELECT * FROM questions WHERE chat_id = ? AND owner_id = ? AND revoked = 0 "
                    "AND state IN ('filed', 'open', 'withheld')", (chat_id, self.owner_id),
                ).fetchall()]
                for row in rows:
                    self._set_question(conn, row["id"], "cancelled", _iso(at))
                return rows

        return await self._run(cancel)

    async def question_refusal(self, question_id: int, at: datetime) -> str | None:
        """Why a filed question may no longer go out, checked at the send itself; None when it may."""
        def refusal() -> str | None:
            row = self._conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
            if row is None or row["state"] != "filed" or row["owner_id"] != self.owner_id:
                return "the question was closed"
            if row["revoked"]:
                return "their chat was closed to me"
            if row["closes_at"] <= _iso(at):
                return "the deadline passed"
            if not _source(row).stands(self._conn):
                return "the message you asked it in was changed or removed"
            return None

        return await self._run(refusal)

    async def question_report_due(self, question_id: int, target: int) -> bool:
        """Checked again as a report goes out. It goes only to the owner who asked; one that carries an answer, or says
        there was none, also needs the question still to stand."""
        def due() -> bool:
            row = self._conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
            if row is None or not row["owner_id"] == target == self.owner_id:
                return False
            return row["state"] == "failed" or (
                row["state"] in ("answered", "expired") and self._asker_stands(self._conn, row)
            )

        return await self._run(due)

    async def offer_answer(self, question_id: int, message_id: int, choice: int | None) -> bool:
        """Put, move or take away (None) the button that sends only what a longer reply opened with. True: changed."""
        def offer() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE questions SET offered = ?, buttons_due = buttons_due + 1 "
                    "WHERE id = ? AND state = 'open' AND message_id = ? AND offered IS NOT ?",
                    (choice, question_id, message_id, choice),
                ).rowcount == 1

        return await self._run(offer)

    async def drop_offers(self, chat_id: int) -> bool:
        def drop() -> bool:
            with self._tx() as conn:
                return conn.execute(
                    "UPDATE questions SET offered = NULL, buttons_due = buttons_due + 1 "
                    "WHERE chat_id = ? AND state = 'open' AND offered IS NOT NULL", (chat_id,),
                ).rowcount > 0

        return await self._run(drop)

    async def stale_question_buttons(self) -> list[dict[str, Any]]:
        return await self._run(lambda: [_question(row) for row in self._conn.execute(
            "SELECT * FROM questions WHERE buttons_due > 0 AND message_id IS NOT NULL ORDER BY id",
        )])

    async def question_buttons_drawn(self, question_id: int, due: int) -> None:
        """Unless it moved on again while they were being drawn."""
        def done() -> None:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE questions SET buttons_due = 0 WHERE id = ? AND buttons_due = ?", (question_id, due),
                )

        await self._run(done)

    async def read_lone_answer(self, chat_id: int, msg_id: int, thread_id: int | None) -> bool:
        """Mark a typed answer read, so no turn answers it, when nothing else of theirs waits for one. False: something
        does, and the turn that answers it sees this too."""
        def read() -> bool:
            with self._tx() as conn:
                unread, args = self._unread_clause(thread_id, True)
                if conn.execute(
                    f"SELECT 1 FROM messages m WHERE {_UNREAD_ROW} AND m.is_bot = 0 AND m.msg_id != :msg{unread} LIMIT 1",
                    {"chat": str(chat_id), "msg": msg_id, **args},
                ).fetchone():
                    return False
                self._advance_read(conn, str(chat_id), msg_id, thread_id, _now())
                return True

        return await self._run(read)

    async def question_pending(self, chat_id: int, at: datetime) -> bool:
        """Hold back notes, pings and summaries while a question is being sent or awaits an answer. A friend may
        still be typing when it closes, including before the expiry sweep or after the owner cancels. Keep this
        protection for `SETTLING` after closure, except for questions we never sent or a revoked chat."""
        return await self._run(self._question_pending, self._conn, chat_id, at)

    @staticmethod
    def _question_pending(conn: sqlite3.Connection, chat_id: int, at: datetime) -> bool:
        return conn.execute(
            f"SELECT 1 FROM questions q WHERE q.chat_id = :chat AND {_PENDING} LIMIT 1",
            {"chat": chat_id, "settling": _iso(at - SETTLING)},
        ).fetchone() is not None

    async def closed_question_messages(self, chat_id: int, message_ids: list[int]) -> list[int]:
        """Only ids already in this chat's window. A settlement need not leave a visible reply."""
        if not message_ids:
            return []
        return [row["message_id"] for row in await self._all(
            "SELECT message_id FROM questions WHERE chat_id = ? AND owner_id = ? "
            "AND state IN ('answered', 'expired', 'cancelled', 'failed') "
            "AND message_id IN (SELECT value FROM json_each(?)) ORDER BY message_id",
            (chat_id, self.owner_id, json.dumps(message_ids)),
        )]

    async def live_questions(self, chat_id: int | None = None) -> list[dict[str, Any]]:
        """The current owner's questions not yet settled, soonest deadline first."""
        def select() -> list[dict[str, Any]]:
            where, params = ("AND chat_id = ?", (chat_id,)) if chat_id is not None else ("", ())
            return [_question(row) for row in self._conn.execute(
                "SELECT * FROM questions WHERE state IN ('filed', 'open', 'withheld') AND revoked = 0 AND owner_id = ? "
                f"{where} ORDER BY closes_at, id", (self.owner_id, *params),
            )]

        return await self._run(select)

    async def question_for_delivery(self, delivery_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM questions WHERE delivery_id = ?", (delivery_id,)).fetchone()
            return _question(row) if row is not None else None

        return await self._run(select)
