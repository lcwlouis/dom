"""What a turn did, typed: the dispatch decides what happens next (read cursor, catch-up, follow-ups) from these."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class TurnResult:
    """One composed turn's send, as `Dispatcher._run_turn` reports it."""

    answered: bool  # something reached the chat: a message, a reaction, or studio media queued once the turn committed
    flood_limited: bool = False  # Telegram's flood limit stopped the send; `answered` says whether anything went first
    read: bool = False  # the read cursor already moved, in the transaction that recorded the first message sent


@dataclass(frozen=True)
class TopicResult:
    """One topic's dispatch, as `Dispatcher._dispatch` reports it to the loop over a chat's unread topics."""

    online: bool  # Dom is online in the chat after it (he may have just woken for it)
    until: datetime | None  # when that online session ends
    flood_limited: bool = False  # the chat hit Telegram's flood limit: its other topics wait for a later dispatch
