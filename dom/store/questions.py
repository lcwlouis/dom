"""The owner's questions to a friend and what became of each (dom.questions). Part of `Store` (dom/store/store.py).

Every change of state is a single transaction that checks the state it starts from, so a tap, the deadline, the owner's
cancel and a restart can't both win. A report to the owner is queued in the same transaction, once per question."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from dom import questions
from dom.store.store import _iso

# The friend has, or may have, the question: nothing of what they say goes to the owner unless they choose it.
_PENDING = (
    "((q.closes_at > :now AND (q.state IN ('open', 'withheld') OR (q.state = 'filed' AND EXISTS "
    "(SELECT 1 FROM cross_chat c WHERE c.id = q.delivery_id AND c.status = 'sending')))) "
    "OR (q.state IN ('answered', 'expired') AND q.updated_at > :settling))"
)
# And for a moment after: the rest of the same burst ("yes" ... "but don't tell him why") is still being written.
SETTLING = timedelta(minutes=10)


def _question(row: sqlite3.Row) -> dict[str, Any]:
    return {**dict(row), "choices": json.loads(row["choices"])}


class QuestionsMixin:
    @staticmethod
    def add_question(conn: sqlite3.Connection, delivery_id: int, chat_id: int, spec: dict, at: str) -> None:
        """File the question with its outbound message, in that message's transaction. The same question to the same
        person is filed once while it is still waiting."""
        if conn.execute(
            "SELECT 1 FROM questions WHERE chat_id = ? AND question = ? AND state IN ('filed', 'open', 'withheld')",
            (chat_id, spec["question"]),
        ).fetchone():
            raise ValueError("You already asked them that and are still waiting. Don't ask twice.")
        conn.execute(
            "INSERT INTO questions (delivery_id, chat_id, friend, question, choices, closes_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (delivery_id, chat_id, spec["friend"], spec["question"], json.dumps(spec["choices"]), spec["closes_at"], at),
        )

    @staticmethod
    def _set_question(
        conn: sqlite3.Connection, question_id: int, state: str, at: str, *,
        message_id: int | None = None, answer: str | None = None,
    ) -> None:
        conn.execute(
            "UPDATE questions SET state = ?, message_id = COALESCE(?, message_id), answer = COALESCE(?, answer), "
            "updated_at = ? WHERE id = ?", (state, message_id, answer, at, question_id),
        )

    def _queue_report(self, conn: sqlite3.Connection, question: sqlite3.Row, text: str, at: str) -> None:
        """Queue the one report a question gets. It is what the owner asked for, so no note limit can drop it."""
        if self.owner_id is None:
            return
        conn.execute(
            "INSERT INTO cross_chat (kind, source_chat_id, target_chat_id, text, reason, source_message, status, "
            "created_at, queued_at, updated_at, status_history) VALUES ('owner_note', ?, ?, ?, 'question', ?, 'queued', "
            "?, ?, ?, json_array(json_object('status', 'queued', 'at', ?))) ON CONFLICT DO NOTHING",
            (question["chat_id"], self.owner_id, text, f"{questions.REPORT_PREFIX}{question['id']}", at, at, at, at),
        )

    def _follow_question(
        self, conn: sqlite3.Connection, delivery_id: int, before: str, status: str, why: str | None,
        sent_msg_id: int | None, at: str,
    ) -> None:
        """A question follows the message that carries it: it opens only when Telegram confirmed the send. One that
        did not go for a reason the owner didn't choose is reported to him, once."""
        row = conn.execute(
            "SELECT * FROM questions WHERE delivery_id = ? AND state = 'filed'", (delivery_id,),
        ).fetchone()
        if row is None:
            return
        if status == "sent":
            self._set_question(conn, row["id"], "open", at, message_id=sent_msg_id)
        elif status == "dropped":
            # His cancel, or a card he refused or let lapse: he knows.
            if why == "cancelled" or (before == "awaiting_approval" and why != "chat gone"):
                self._set_question(conn, row["id"], "cancelled", at)
                return
            self._set_question(conn, row["id"], "failed", at)
            self._queue_report(conn, row, questions.failed_report(row["friend"], row["question"], why), at)

    def _question_stands(self, conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
        """Whether an answer may still go back: the friend's chat is approved and the question is still in it."""
        return self._is_chat_approved(str(row["chat_id"])) and conn.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0",
            (str(row["chat_id"]), row["message_id"]),
        ).fetchone() is not None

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
                if not self._question_stands(conn, row):
                    self._set_question(conn, row["id"], "cancelled", _iso(at))
                    return "closed", _question(row)
                if choice is None:  # nothing goes now: at the deadline he reads what he would with no reply at all
                    self._set_question(conn, row["id"], "withheld", _iso(at))
                    return "withheld", _question(row)
                label = choices[choice]
                self._set_question(conn, row["id"], "answered", _iso(at), answer=label)
                self._queue_report(conn, row, questions.answer_report(row["friend"], row["question"], label), _iso(at))
                return "answered", {**_question(row), "answer": label}

        return await self._run(answer)

    async def expire_questions(self, at: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Close the questions past their deadline: (those that had been sent, those never sent). A sent one tells the
        owner once that no confirmed answer came, unless the chat or the question is gone."""
        def expire() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            now = _iso(at)
            with self._tx() as conn:
                sent = []
                for row in conn.execute(
                    "SELECT * FROM questions WHERE state IN ('open', 'withheld') AND closes_at <= ?", (now,),
                ).fetchall():
                    stands = self._question_stands(conn, row)
                    self._set_question(conn, row["id"], "expired" if stands else "cancelled", now)
                    if stands:
                        self._queue_report(conn, row, questions.no_answer_report(row["friend"], row["question"]), now)
                    sent.append(_question(row))
                unsent = [_question(row) for row in conn.execute(
                    "SELECT * FROM questions WHERE state = 'filed' AND closes_at <= ?", (now,),
                ).fetchall()]
                return sent, unsent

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
        """The owner stops waiting on this chat: its questions close, with no report. Returns them as they were."""
        def cancel() -> list[dict[str, Any]]:
            with self._tx() as conn:
                rows = [_question(row) for row in conn.execute(
                    "SELECT * FROM questions WHERE chat_id = ? AND state IN ('filed', 'open', 'withheld')", (chat_id,),
                ).fetchall()]
                for row in rows:
                    self._set_question(conn, row["id"], "cancelled", _iso(at))
                return rows

        return await self._run(cancel)

    async def question_report_due(self, question_id: int) -> bool:
        """Checked again as a report goes out: the question was not cancelled or forgotten since, and words from the
        friend's chat still come from an approved one."""
        def due() -> bool:
            row = self._conn.execute("SELECT state, chat_id FROM questions WHERE id = ?", (question_id,)).fetchone()
            if row is None or row["state"] not in ("answered", "expired", "failed"):
                return False
            return row["state"] == "failed" or self._is_chat_approved(str(row["chat_id"]))

        return await self._run(due)

    async def question_pending(self, chat_id: int, at: datetime) -> bool:
        """Whether a question of the owner's holds this chat's words back: one sent or being sent with its deadline
        ahead, or one that closed with an answer or none in the last `SETTLING`. While it does, nothing this chat says
        may reach the owner by itself (no note, composed ping or summary); their tapped choice is all that goes."""
        return await self._run(lambda: self._conn.execute(
            f"SELECT 1 FROM questions q WHERE q.chat_id = :chat AND {_PENDING} LIMIT 1",
            {"chat": chat_id, "now": _iso(at), "settling": _iso(at - SETTLING)},
        ).fetchone() is not None)

    async def live_questions(self, chat_id: int | None = None) -> list[dict[str, Any]]:
        """Questions not yet settled, soonest deadline first."""
        def select() -> list[dict[str, Any]]:
            where, params = ("AND chat_id = ?", (chat_id,)) if chat_id is not None else ("", ())
            return [_question(row) for row in self._conn.execute(
                f"SELECT * FROM questions WHERE state IN ('filed', 'open', 'withheld') {where} ORDER BY closes_at, id",
                params,
            )]

        return await self._run(select)

    async def question_for_delivery(self, delivery_id: int) -> dict[str, Any] | None:
        def select() -> dict[str, Any] | None:
            row = self._conn.execute("SELECT * FROM questions WHERE delivery_id = ?", (delivery_id,)).fetchone()
            return _question(row) if row is not None else None

        return await self._run(select)
