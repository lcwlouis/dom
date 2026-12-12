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


@dataclass(frozen=True)
class AfterTurn:
    """What the dispatch does with a topic's unread messages once its turn has run (see `after_turn`)."""

    mark_read: bool  # move the topic's cursor through the newest message the turn covered
    mark_seen: bool  # nothing went out: 👀 stands in for a read receipt (the owner's DM logs "No answer")
    keep_catch_up: bool  # nothing went out of a catch-up: the backlog stays unread and is answered as a catch-up later


def after_turn(result: TurnResult, *, catch_up: bool) -> AfterTurn:
    """Decide mark-read, mark-seen and keep-pending from what a composed turn did.

    The cursor already moved if the first message sent recorded it (`result.read`), so it is not moved again. A flood
    stop marks read only when something went out first. Otherwise the messages stay unread for a later turn, and a
    catch-up stays one, so a backlog is never judged as a fresh online message. A turn that sent nothing without a flood
    stop (a quiet model, a reply held back) has still read the messages."""
    if result.flood_limited:
        return AfterTurn(
            mark_read=result.answered and not result.read, mark_seen=False,
            keep_catch_up=not result.answered and catch_up,
        )
    return AfterTurn(mark_read=not result.read, mark_seen=not result.answered, keep_catch_up=False)


def rest_wait_as_catch_up(*, catch_up: bool, started_online: bool) -> bool:
    """After a flood stop, whether the chat's topics not reached yet are kept as catch-up pending: yes when this batch
    was a catch-up or Dom was not online when it started, so a later dispatch still answers them as a backlog."""
    return catch_up or not started_online


def pending_followups(
    pending: list[int], later: list[int], *, newest: int, completed: bool, bubble_out: bool,
) -> list[int]:
    """A topic's follow-ups once a turn that was not superseded has finished. A completed turn covered every pending one
    up to `newest`. The messages that arrived while it ran (`later`) become follow-ups only if a bubble actually went
    out, since a follow-up adds to or corrects an answer the chat saw; otherwise they stay plain unread messages."""
    kept = [msg_id for msg_id in pending if msg_id > newest] if completed else list(pending)
    return [*kept, *later] if bubble_out else kept
