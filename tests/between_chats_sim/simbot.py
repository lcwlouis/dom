"""The simulator's fake Telegram: `FakeBot` that knows the cast and logs every send, edit and delete by chat."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Callable

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetChatMember

from tghelpers import FakeBot


@dataclass(frozen=True)
class BotAction:
    """One thing Dom did through Telegram: a send, an edit or a delete."""

    at: datetime
    kind: str  # send | edit | delete | document | rich
    chat_id: int
    message_id: int | None
    text: str
    buttons: tuple[str, ...] = ()  # callback data of the inline keyboard, when there is one

    def to_dict(self) -> dict:
        return {
            "at": self.at.isoformat(), "kind": self.kind, "chat_id": self.chat_id, "message_id": self.message_id,
            "text": self.text, "buttons": list(self.buttons),
        }


def _buttons(markup: object) -> tuple[str, ...]:
    rows = getattr(markup, "inline_keyboard", None) or ()
    return tuple(button.callback_data for row in rows for button in row if getattr(button, "callback_data", None))


class SimBot(FakeBot):
    """`FakeBot` plus the cast's membership (`getChatMember`) and a log with times. Membership errors are told in
    advance (`fail_members`), for the scenarios about a "was there" check that fails."""

    def __init__(
        self, now: Callable[[], datetime], members: dict[int, frozenset[int]],
        fail_members: frozenset[tuple[int, int]] = frozenset(),
    ):
        super().__init__()
        self.now = now
        self.members = {chat: set(users) for chat, users in members.items()}
        self.fail_members = set(fail_members)
        self.actions: list[BotAction] = []

    def _log(self, kind: str, chat_id: int, message_id: int | None, text: str, markup: object = None) -> None:
        self.actions.append(BotAction(self.now(), kind, int(chat_id), message_id, text, _buttons(markup)))

    async def send_message(self, chat_id, text, **kw):
        sent = await super().send_message(chat_id, text, **kw)
        self._log("send", chat_id, sent.message_id, text, kw.get("reply_markup"))
        return sent

    async def send_rich_message(self, chat_id, rich_message, **kw):
        sent = await super().send_rich_message(chat_id, rich_message, **kw)
        self._log("rich", chat_id, sent.message_id, rich_message.markdown, kw.get("reply_markup"))
        return sent

    async def send_document(self, chat_id, document, **kw):
        sent = await super().send_document(chat_id, document, **kw)
        self._log("document", chat_id, sent.message_id, document.data.decode(errors="replace"))
        return sent

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        await super().edit_message_text(text, chat_id=chat_id, message_id=message_id, **kw)
        self._log("edit", chat_id, message_id, text, kw.get("reply_markup"))

    async def delete_message(self, chat_id, message_id, **kw):
        await super().delete_message(chat_id, message_id, **kw)
        self._log("delete", chat_id, message_id, "")

    async def get_chat_member(self, chat_id, user_id, **kw):
        if (int(chat_id), int(user_id)) in self.fail_members:
            raise TelegramBadRequest(method=GetChatMember(chat_id=chat_id, user_id=user_id), message="Bad Request: simulated failure")
        if int(user_id) not in self.members.get(int(chat_id), set()):
            return SimpleNamespace(status="left", user=SimpleNamespace(id=user_id))
        return SimpleNamespace(status="member", user=SimpleNamespace(id=user_id))

    async def get_chat(self, chat_id, **kw):
        """A group anyone in it may write in (Dom checks this before he starts something there)."""
        return SimpleNamespace(id=int(chat_id), type="supergroup" if int(chat_id) < 0 else "private", permissions=None)

    def sends_to(self, chat_id: int) -> list[BotAction]:
        return [a for a in self.actions if a.chat_id == chat_id and a.kind in ("send", "rich", "document", "edit")]
