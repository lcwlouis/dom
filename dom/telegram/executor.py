"""Perform an Actions result in Telegram with humanlike timing."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from errno import ECONNREFUSED
from random import choice
from time import monotonic
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar

from aiohttp import ClientConnectorError
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramMigrateToChat, TelegramNetworkError, TelegramRetryAfter,
)
from aiogram.types import (
    BufferedInputFile, EphemeralMessageParameters, LinkPreviewOptions, MessageEntity, ReactionTypeEmoji,
    ReplyParameters,
)
from pydantic import ValidationError

from dom import provenance, turn_log
from dom.side_threads import telegram_thread
from dom.actions import TELEGRAM_TEXT_LIMIT, Actions, Bubble, SendFile, utf16_len
from dom.gifs import GifSearch
from dom.media_files import file_id_of
from dom.models import StoredMessage
from dom.store import Store
from dom.store.messages import RecordHook
from dom.studio import look
from dom.studio.cloud import keyed_kinds, png_still, providers as studio_providers
from dom.studio.policy import Kind, enabled, still_scene
from dom.traits import for_chat as chat_traits
from dom.stickers import resolve_sticker, sticker_fallback
from dom.telegram.format import TextChunk, format_delivery, format_text, with_entities

if TYPE_CHECKING:
    from dom.active_context.service import PacTurn
    from dom.telegram.handlers import App

T = TypeVar("T")

log = logging.getLogger("dom.executor")
# Typing scales with length up to this, so a short reply keeps a human pace (8 characters a second: 4 s is 32 characters)
# and a long one is not held back for it: at 20 s, an answer the model had written waited 20 s more (live LD9).
MAX_TYPING_SECONDS = 4
MAX_REPLY_TYPING_SECONDS = 12  # all of one reply's typing, the time already shown while thinking included
# A reply someone waits for starts sooner: its first bubble types for this share of the time it would take (after the time
# already shown while thinking is taken off), and for at most this long. The wait for the model is already in it.
FIRST_BUBBLE_TYPING_SCALE = 0.4
MAX_FIRST_BUBBLE_TYPING_SECONDS = 1.5
BUBBLE_GAP_SECONDS = 1.0  # the shortest pause before a later bubble
# Once the reply's typing budget is spent, a later bubble still takes time for its length, typed twice as fast
# (up to 3 s): a flat short pause made a long answer arrive several long bubbles a second apart.
TAIL_SPEEDUP = 2.0
MAX_TAIL_SECONDS = 3.0
TYPING_REFRESH_SECONDS = 4  # Telegram's typing indicator lapses after about 5 seconds
TYPING_EXPIRY_SECONDS = 5
GROUP_QUIP_CHARS = 32
GROUP_QUIP_SECONDS = 0.6
TYPING_CPS = 8.0
ASSISTANT_TYPING_CPS = 16.0
MAX_FLOOD_RETRIES = 3  # bounded retries on TelegramRetryAfter
MAX_FLOOD_WAIT_SECONDS = 10.0  # total flood-wait budget per reply so a chat lock is never held for long
_background: set[asyncio.Task] = set()  # keeps scheduled deletions alive until they run


@dataclass
class _CommandReplyScope:
    app: Any
    chat_id: int
    reply_to_msg_id: int | None = None
    defer: bool = False
    pending: list[tuple[str, dict | None, str]] = field(default_factory=list)
    replied: bool = False
    closed: bool = False


_command_reply_scope: ContextVar[_CommandReplyScope | None] = ContextVar("dom_command_reply_scope", default=None)


@asynccontextmanager
async def command_reply_recording(
    app: Any, chat_id: int, *, reply_to_msg_id: int | None = None, defer: bool = False,
):
    """Capture command replies sent to `chat_id` in this task and record them as command assistant rows."""
    scope = _CommandReplyScope(app=app, chat_id=chat_id, reply_to_msg_id=reply_to_msg_id, defer=defer)
    token = _command_reply_scope.set(scope)
    try:
        yield scope
    finally:
        scope.closed = True
        _command_reply_scope.reset(token)


@asynccontextmanager
async def pause_command_reply_recording():
    """Suspend command reply recording (used when `show_view` records `view.plain` instead of raw markdown)."""
    token = _command_reply_scope.set(None)
    try:
        yield
    finally:
        _command_reply_scope.reset(token)


async def insert_command_reply(
    app: Any, chat_id: int, reply_to_msg_id: int | None, text: str, media: dict | None, created_at: str,
) -> None:
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id),
        msg_id=None,
        reply_to_msg_id=reply_to_msg_id,
        is_bot=True,
        role="assistant",
        visibility_scope=app.store.visibility_for(chat_id),
        text=text,
        media_json=json.dumps({"description": None, **media}) if media else None,
        created_at=created_at,
        is_command=True,
    ))


async def record_command_reply_if_active(
    bot: Any, chat_id: int, text: str, *, media: dict | None = None,
) -> None:
    scope = _command_reply_scope.get()
    if scope is None or scope.closed or scope.chat_id != chat_id or bot is not scope.app.bot or not text:
        return
    scope.replied = True
    created_at = scope.app.dispatch.now().isoformat()
    if scope.defer:
        scope.pending.append((text, media, created_at))
        return
    await insert_command_reply(scope.app, chat_id, scope.reply_to_msg_id, text, media, created_at)


async def _note_failure(
    store: Store, chat_id: int, category: str, text: str, *, thread_id: int | None = None,
) -> None:
    try:
        await store.record_chat_event_limited(chat_id, category, text, thread_id=thread_id)
    except Exception:
        log.exception("could not record %s failure in chat %s", category, chat_id)


class FloodBudgetExhausted(Exception):
    """Raised when retrying a Telegram flood wait would exceed the reply's time budget."""


@dataclass
class FloodBudget:
    """Shared elapsed-time budget for Telegram flood retries across one reply."""

    remaining: float = MAX_FLOOD_WAIT_SECONDS
    exhausted: bool = False
    retry_after: float | None = None


class PerformResult(list[int]):
    """Message ids sent by `perform`, plus reaction, media-fallback, and flood-limit status."""

    def __init__(
        self,
        ids: Sequence[int] = (),
        *,
        reacted: bool = False,
        reaction_result: bool | None = None,
        media_fallback: bool = False,
        flood_limited: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(ids)
        self.reacted = reacted
        self.reaction_result = reaction_result
        self.media_fallback = media_fallback
        self.flood_limited = flood_limited
        self.retry_after = retry_after


async def retry_telegram(
    call: Callable[[], Awaitable[T]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    budget: FloodBudget | None = None,
    retry_refused: bool = False,
    delivery: bool = False,
) -> T:
    """Retry bounded flood waits and, when requested, a refused connection before any request was sent."""
    for attempt in range(MAX_FLOOD_RETRIES + 1):
        try:
            with turn_log.measure_phase("delivery") if delivery else nullcontext():
                return await call()
        except TelegramRetryAfter as exc:
            wait = max(0.0, float(exc.retry_after))
            if budget is not None:
                if attempt >= MAX_FLOOD_RETRIES or wait > budget.remaining:
                    budget.exhausted = True
                    budget.retry_after = wait
                    log.warning(
                        "Telegram flood control exceeded budget (need %.1fs, %.1fs left; attempt %d/%d)",
                        wait, budget.remaining, attempt + 1, MAX_FLOOD_RETRIES,
                    )
                    raise FloodBudgetExhausted(str(exc)) from exc
            elif attempt >= MAX_FLOOD_RETRIES:
                raise
            started = monotonic()
            log.warning("Telegram flood control: waiting %.1fs (attempt %d/%d)", wait, attempt + 1, MAX_FLOOD_RETRIES)
            with turn_log.measure_phase("repair_retry"):
                await sleep(wait)
            if budget is not None:
                budget.remaining = max(0.0, budget.remaining - max(wait, monotonic() - started))
        except TelegramNetworkError as exc:
            cause = exc.__cause__
            if (
                not retry_refused or attempt >= MAX_FLOOD_RETRIES
                or not isinstance(cause, ClientConnectorError) or cause.os_error.errno != ECONNREFUSED
            ):
                raise
            with turn_log.measure_phase("repair_retry"):
                await sleep(0.25 * (attempt + 1))
    raise AssertionError("unreachable")


async def _send_typing(bot, chat_id: int, thread_id: int | None) -> bool:
    """Send one typing indicator; cosmetic only, so failures (including flood waits) are skipped, never retried."""
    try:
        await bot.send_chat_action(chat_id, "typing", message_thread_id=telegram_thread(thread_id))
        return True
    except TelegramRetryAfter as exc:
        log.debug("skipping typing indicator in chat %s due to flood control (retry_after=%s)", chat_id, exc.retry_after)
        return False
    except Exception:
        log.debug("typing indicator failed in chat %s", chat_id, exc_info=True)
        return False


async def _type_for(bot, chat_id: int, seconds: float, thread_id: int | None, sleep) -> None:
    """Show "typing" for `seconds`, sending the indicator again before Telegram lets it lapse.
    A flooded or failed send_chat_action is skipped and never aborts the reply."""
    while True:
        if not await _send_typing(bot, chat_id, thread_id):
            await sleep(seconds)
            return
        if seconds <= TYPING_REFRESH_SECONDS:
            await sleep(seconds)
            return
        await sleep(TYPING_REFRESH_SECONDS)
        seconds -= TYPING_REFRESH_SECONDS


class TypingIndicator:
    """Refresh Telegram's cosmetic indicator and count the time it was actually visible. A flooded or failed send
    stops the refreshing; the indicator lapses by itself a few seconds later."""

    def __init__(self, bot, chat_id: int, thread_id: int | None, clock=monotonic):
        self.clock = clock
        self._shown_at: float | None = None
        self._previous = 0.0
        self._task = asyncio.create_task(self._keep(bot, chat_id, thread_id))

    async def _keep(self, bot, chat_id: int, thread_id: int | None) -> None:
        while True:
            if not await _send_typing(bot, chat_id, thread_id):
                return
            self._previous = self.seconds
            self._shown_at = self.clock()
            await asyncio.sleep(TYPING_REFRESH_SECONDS)

    @property
    def seconds(self) -> float:
        if self._shown_at is None:
            return self._previous
        return self._previous + min(self.clock() - self._shown_at, TYPING_EXPIRY_SECONDS)

    def stop(self) -> float:
        self._previous = self.seconds
        self._shown_at = None
        self._task.cancel()
        return self._previous


def _earlier_bot(message_id: int | None, what: str, chat_id: int) -> bool:
    """Messages from an earlier bot have negative ids (the store sets them aside when a bot changes); the new bot
    can't reply to, react to, edit or delete them, so those calls are skipped rather than sent."""
    if message_id is None or message_id > 0:
        return False
    log.info("not sending %s for message %s in chat %s: it is from an earlier bot", what, message_id, chat_id)
    return True


async def _delete_later(bot, store: Store, chat_id: int, message_id: int, delay: float, sleep) -> None:
    if _earlier_bot(message_id, "a delete", chat_id):
        return
    await sleep(delay)
    try:
        await retry_telegram(lambda: bot.delete_message(chat_id, message_id), sleep=sleep, budget=FloodBudget())
    except (TelegramAPIError, FloodBudgetExhausted):
        log.exception("could not delete message %s in chat %s", message_id, chat_id)
        return
    await store.record_message_delete(chat_id, [message_id])


async def cancel_pending_deletions() -> None:
    """Stop scheduled send-then-delete tasks (shutdown): they need the bot and store, which are closing."""
    tasks = list(_background)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _tell_owner_held_back(store: Store, chat_id: int, why: str) -> None:
    """Leave a note in the owner's DM so they are not left wondering why a private reply never arrived."""
    try:
        title = (await store.get_chat_auth_status(chat_id))["title"] or str(chat_id)
        await store.record_owner_event(f"Held back a private reply in {title}: {why}")
    except Exception:
        log.exception("could not record the held-back private reply for the owner")
    # No note in the source chat: in a group it would reveal that a private reply existed.


async def send_chunk(
    bot, chat_id: int, chunk: TextChunk, *, sleep=asyncio.sleep, budget: FloodBudget | None = None,
    retry_refused: bool = False, authorize_message: Callable[[], Awaitable[None]] | None = None, **options,
):
    async def send(text, **kwargs):
        async def attempt():
            if authorize_message is not None:
                await authorize_message()
            with turn_log.measure_phase("delivery"):
                sent = await bot.send_message(chat_id, text, **kwargs)
            turn_log.useful_response_sent()
            return sent

        return await retry_telegram(attempt, sleep=sleep, budget=budget, retry_refused=retry_refused)

    return await with_entities(send, *chunk, **options)


async def send_text(
    bot, chat_id: int, text: str, *, sleep=asyncio.sleep, budget: FloodBudget | None = None,
    literal: bool = False, pre: bool = False, code: tuple[int, str] | None = None, reply_markup=None, **options,
):
    """Send a notice or card. Its keyboard belongs to the final message."""
    chunks = format_text(text, literal=literal, pre=pre, code=code)
    sent = None
    for index, chunk in enumerate(chunks):
        if reply_markup is not None and index == len(chunks) - 1:
            options["reply_markup"] = reply_markup
        sent = await send_chunk(bot, chat_id, chunk, sleep=sleep, budget=budget, **options)
    if sent is not None:
        await record_command_reply_if_active(bot, chat_id, text)
    return sent


async def edit_text(bot, chat_id: int, message_id: int, text: str, *, sleep=asyncio.sleep, literal: bool = False, **options):
    """Replace a single status card in place, within Telegram's message length."""
    chunks = format_text(text, literal=literal)
    if not chunks or _earlier_bot(message_id, "an edit", chat_id):
        return None

    async def edit(text, **kwargs):
        return await retry_telegram(
            lambda: bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, **kwargs), sleep=sleep,
        )

    return await with_entities(edit, *chunks[0], **options)


def literal_bubbles(text: str) -> list[Bubble]:
    """Bubbles that send `text` exactly as written: no Markdown is read, so asterisks and backticks go out as typed."""
    bubbles = []
    for chunk in format_text(text, literal=True):
        bubble = Bubble(text=chunk[0])
        bubble._telegram_chunk = chunk
        bubbles.append(bubble)
    return bubbles


def delivery_bubbles(bubbles: Sequence[Bubble]) -> list[Bubble]:
    delivery = []
    for bubble in bubbles:
        if bubble._telegram_chunk is not None:
            delivery.append(bubble)
            continue
        for index, (chunk, history) in enumerate(format_delivery(bubble.text)):
            piece = bubble.model_copy(update={"text": history, "reply_to": None if index else bubble.reply_to})
            piece._telegram_chunk = chunk
            delivery.append(piece)
    return delivery


async def _private_reply_to_dm(
    bot, store: Store, chat_id: int, chunks: list[TextChunk], reason: str,
    *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, budget: FloodBudget | None = None,
    on_sent: Callable[[int], Awaitable[None]] | None = None,
) -> list[int]:
    """Telegram refused an owner-only bubble in the group (it allows them only from a group admin). Sending it there
    in public would leak what was meant for the owner alone, so it goes to the owner's DM instead, with why. It stays
    out of the DM's history, like a desktop report, and an event tells Dom it was moved."""
    owner = store.owner_id
    title = str(chat_id)
    with suppress(Exception):
        title = (await store.get_chat_auth_status(chat_id))["title"] or title
    why = "Telegram lets me send those only when I'm a group admin" if "ADMIN" in reason.upper() else "Telegram refused it"
    sent_ids = []
    try:
        header = format_text(f"My private reply in {title} (it couldn't go there: {why}):", literal=True)
        for chunk in _pack([*header, *chunks]):
            with turn_log.timed("send"):
                sent = await send_chunk(
                    bot, owner, chunk, sleep=sleep, budget=budget,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            turn_log.bubble_sent("private reply in the owner DM", chat_id=owner, msg_id=sent.message_id, text=chunk[0])
            sent_ids.append(sent.message_id)
            if on_sent is not None:
                await on_sent(sent.message_id)
    except FloodBudgetExhausted:
        log.warning("private reply fallback to owner's DM hit flood budget for chat %s", chat_id)
        return sent_ids
    except Exception as exc:
        log.exception("could not move a refused private reply to the owner's DM")
        if not sent_ids:
            await _tell_owner_held_back(store, chat_id, f"{why}, and the owner's DM refused it too ({type(exc).__name__})")
            return []
    await store.record_owner_event(f"Sent a private reply for {title} to the owner's DM: {why}")
    return sent_ids


def _pack(chunks: list[TextChunk]) -> list[TextChunk]:
    """Pack adjacent rendered chunks while keeping entity offsets relative to the new message."""
    messages: list[TextChunk] = []
    for text, entities in chunks:
        if messages and (offset := utf16_len(messages[-1][0]) + 2) + utf16_len(text) <= TELEGRAM_TEXT_LIMIT:
            prev, previous_entities = messages[-1]
            messages[-1] = (
                prev + "\n\n" + text,
                previous_entities + [entity.model_copy(update={"offset": entity.offset + offset}) for entity in entities],
            )
        else:
            messages.append((text, entities))
    return messages


def _strip_reply_to(bubbles: Sequence[Bubble]) -> list[Bubble]:
    return [b.model_copy(update={"reply_to": None}) for b in bubbles]


def never_reached(exc: BaseException) -> bool:
    """Whether a failed send certainly never reached Telegram: the connection itself failed (refused, no route, DNS,
    TLS), before any request went out. Any other network error leaves open whether Telegram took the message."""
    return isinstance(exc, TelegramNetworkError) and isinstance(exc.__cause__, ClientConnectorError)


def delivered(actions: Actions, sent: int) -> list[Bubble]:
    """The delivery bubbles confirmed recorded so far, matching `unsent`."""
    return delivery_bubbles(actions.bubbles)[:max(0, sent)]


def unsent(actions: Actions, sent: int, *, sticker_sent: bool, gif_sent: bool) -> Actions:
    """What `perform` had not confirmed of `actions`, for resending a reply whose send was cut off: the delivery chunks
    after the first `sent` (a long bubble goes as several messages), then a sticker and a GIF not yet sent. More text
    messages than chunks means the media fallback line went, so no media is left. The reaction went at the send
    boundary and is not repeated."""
    bubbles = delivery_bubbles(actions.bubbles)
    media_done = sent > len(bubbles)
    return actions.model_copy(update={
        "bubbles": bubbles[sent:], "react": None,
        "sticker": None if media_done or sticker_sent else actions.sticker,
        "gif": None if media_done or gif_sent else actions.gif,
    })


async def perform(
    bot,
    store: Store,
    chat_id: int,
    trigger_msg_id: int | None,
    actions: Actions,
    *,
    typing_cps: float = TYPING_CPS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    thread_id: int | None = None,
    now: Callable[[], datetime] | None = None,
    on_sent: Callable[[int], Awaitable[None]] | None = None,
    stickers: Mapping[str, Sequence[str]] | None = None,
    sticker_description: Callable[[str], str | None] | None = None,
    gifs: GifSearch | None = None,
    ephemeral_recipient: int | None = None,
    ephemeral_in_chat: bool = True,
    ephemeral_ineligible_reason: str | None = None,
    link_previews: bool = True,
    record: bool = True,
    commit_with: RecordHook | None = None,
    disable_notification: bool = False,
    retry_refused: bool = False,
    authorize_message: Callable[[], Awaitable[None]] | None = None,
    typed_already: float | None = None,
    reply_elapsed: float = 0.0,
    pac_heard: Sequence[int] = (),
    before_send: Callable[[], None] | None = None,
    on_migrate: Callable[[Actions], None] | None = None,
    flood_budget: float = MAX_FLOOD_WAIT_SECONDS,
    queue_studio: Callable[[], None] | None = None,
    stand_in: bool = True,
    report_send_failure: bool = True,
    reply_markup=None,
) -> PerformResult:
    """Send the bubbles, reaction, sticker and GIF; returns the sent message ids. no_response does nothing at all.
    `reply_markup` goes under the last bubble.
    `sticker_description` gives what Dom knows of a sticker by its file id, recorded with the sent sticker.
    `commit_with` makes more writes in the transaction that records each sent message (see `Store.record_new_message`).
    `stand_in=False` sends no emoji or query in place of a failed sticker or GIF: the rest of a cut-off reply, whose
    words already went out, has nothing for one to stand in for."""
    if actions.no_response:
        return PerformResult()
    flood = FloodBudget(remaining=flood_budget)
    bubbles = delivery_bubbles(actions.bubbles)
    if actions.private and chat_id < 0:
        if ephemeral_recipient is None or ephemeral_recipient != store.owner_id:
            why = ephemeral_ineligible_reason or (
                "ephemeral replies are off or it was a friend's turn"
                if ephemeral_recipient is None
                else "the receiver was not the owner"
            )
            log.warning("ignored a private action without an eligible receiver in chat %s: %s", chat_id, why)
            await _tell_owner_held_back(store, chat_id, why)
            return PerformResult()
        if not bubbles:  # nothing left to deliver privately (fake media bubbles are dropped): no header-only DM
            return PerformResult()
        if not ephemeral_in_chat:  # Dom is not an admin there, so Telegram would refuse: straight to the DM
            if bubbles and before_send is not None:
                before_send()
            moved = await _private_reply_to_dm(
                bot, store, chat_id, [b._telegram_chunk for b in bubbles], "BOT_NOT_ADMIN",
                sleep=sleep, budget=flood, on_sent=on_sent,
            )
            return PerformResult(moved, flood_limited=flood.exhausted)
        parameters = EphemeralMessageParameters(receiver_user_id=ephemeral_recipient)
        # Keep these bubbles out of the group's history and skip public side effects.
        sent_ids: list[int] = []
        for index, bubble in enumerate(bubbles):
            if before_send is not None:
                before_send()
            try:
                with turn_log.timed("send"):
                    sent = await send_chunk(
                        bot, chat_id, bubble._telegram_chunk, sleep=sleep, budget=flood,
                        message_thread_id=telegram_thread(thread_id), ephemeral_message_parameters=parameters,
                    )
            except TelegramMigrateToChat:
                if on_migrate is not None:
                    on_migrate(actions.model_copy(update={"bubbles": _strip_reply_to(bubbles[index:])}))
                raise
            except FloodBudgetExhausted:
                return PerformResult(sent_ids, flood_limited=True)
            except TelegramAPIError as error:
                log.warning("ephemeral send failed in chat %s: %s", chat_id, error.message)
                rest = bubbles[index:]
                moved = await _private_reply_to_dm(
                    bot, store, chat_id, [b._telegram_chunk for b in rest], error.message,
                    sleep=sleep, budget=flood, on_sent=on_sent,
                )
                return PerformResult(sent_ids + moved, flood_limited=flood.exhausted)
            turn_log.bubble_sent("ephemeral bubble", chat_id=chat_id, msg_id=sent.message_id, text=bubble.text)
            sent_ids.append(sent.message_id)
            if on_sent is not None:
                await on_sent(sent.message_id)
        return PerformResult(sent_ids)

    committed = False
    reaction_done = False
    reaction_result: bool | None = None

    async def enter_send_boundary() -> bool:
        """Cross the send boundary once, then send any chosen reaction so a restart before sending cannot react twice."""
        nonlocal committed, reaction_done, reaction_result
        if not committed:
            committed = True
            if before_send is not None:
                before_send()
        if not reaction_done:
            reaction_done = True
            if actions.react and trigger_msg_id is not None:
                if authorize_message is not None:
                    await authorize_message()
                reaction_result = await react(bot, chat_id, trigger_msg_id, actions.react, sleep=sleep, budget=flood)
                if flood.exhausted:
                    return False
                if not reaction_result:
                    log.warning("reaction %r not sent in chat %s (result=%s)", actions.react, chat_id, reaction_result)
        return True

    def flooded(retry_after: float | None = None) -> PerformResult:
        return PerformResult(sent_ids, reacted=reaction_result is True, reaction_result=reaction_result,
                             flood_limited=True, retry_after=retry_after)

    sent_ids = []
    # "typing" already showed while Dom thought, so that time counts against the reply's budget; a long reply in
    # many bubbles would otherwise keep the friend waiting minutes after it was written.
    budget = max(0.0, MAX_REPLY_TYPING_SECONDS - (typed_already or 0.0))
    for index, bubble in enumerate(bubbles):
        chunk = bubble._telegram_chunk
        human_time = len(chunk[0]) / typing_cps
        if index == 0 and typed_already is not None:
            if chat_id < 0 and len(chunk[0]) <= GROUP_QUIP_CHARS:
                human_time = min(human_time, GROUP_QUIP_SECONDS)
            # Reply time counts even when the indicator was late or failed. It overlaps visible typing.
            human_time = max(0.0, human_time - max(typed_already, reply_elapsed))
        seconds = min(human_time, MAX_TYPING_SECONDS, budget)
        budget -= seconds  # the later bubbles keep their pace: only the first one is hurried
        if index == 0 and typed_already is not None:
            seconds = min(seconds * FIRST_BUBBLE_TYPING_SCALE, MAX_FIRST_BUBBLE_TYPING_SECONDS)
        if index > 0:
            seconds = max(seconds, min(human_time / TAIL_SPEEDUP, MAX_TAIL_SECONDS), BUBBLE_GAP_SECONDS)
        if seconds > 0:
            with turn_log.timed("typing"):
                if index == 0 and typed_already is not None:
                    await sleep(seconds)  # the caller's indicator keeps refreshing in parallel until the send
                else:
                    await _type_for(bot, chat_id, seconds, thread_id, sleep)
        if _earlier_bot(bubble.reply_to, "a reply", chat_id):
            bubble = bubble.model_copy(update={"reply_to": None})
        if index == 0 and bubble.reply_to is None and thread_id is not None and thread_id < 0 and (trigger_msg_id or 0) > 0:
            # A reply-chain side thread lives in its replies: the answer's first bubble keeps the chain going.
            bubble = bubble.model_copy(update={"reply_to": trigger_msg_id})
        reply = (
            ReplyParameters(message_id=bubble.reply_to, allow_sending_without_reply=True)
            if bubble.reply_to is not None
            else None
        )
        options = {} if link_previews else {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
        if disable_notification:
            options["disable_notification"] = True
        if reply_markup is not None and index == len(bubbles) - 1:
            options["reply_markup"] = reply_markup
        try:
            if not await enter_send_boundary():
                return PerformResult(sent_ids, reacted=False, reaction_result=None, flood_limited=True)
            with turn_log.timed("send"):
                sent = await send_chunk(
                    bot, chat_id, chunk, reply_parameters=reply, message_thread_id=telegram_thread(thread_id),
                    sleep=sleep, budget=flood, retry_refused=retry_refused, authorize_message=authorize_message, **options,
                )
        except TelegramMigrateToChat:
            if on_migrate is not None:
                on_migrate(actions.model_copy(update={"bubbles": _strip_reply_to(bubbles[index:]), "react": None}))
            raise
        except FloodBudgetExhausted:
            return flooded(flood.retry_after)
        except TelegramAPIError as error:
            if report_send_failure:
                await _note_failure(
                    store, chat_id, "telegram-reply",
                    f"A reply was not sent because Telegram rejected it ({type(error).__name__}).",
                    thread_id=thread_id,
                )
            raise
        turn_log.bubble_sent("bubble", chat_id=chat_id, msg_id=sent.message_id, text=bubble.text)
        if record:
            await store.record_new_message(
                StoredMessage(
                    chat_id=str(chat_id),
                    msg_id=sent.message_id,
                    reply_to_msg_id=bubble.reply_to if bubble.reply_to is not None else trigger_msg_id,
                    thread_id=thread_id,
                    is_bot=True,
                    role="assistant",
                    visibility_scope=store.visibility_for(chat_id),
                    text=bubble.text,
                    created_at=(now() if now is not None else datetime.now(timezone.utc)).isoformat(),
                    pac_heard=tuple(pac_heard),  # every bubble of a reply composed under status lines links to them
                ),
                commit_with=commit_with,
            )
        sent_ids.append(sent.message_id)
        if on_sent is not None:
            await on_sent(sent.message_id)
        if bubble.delete_after is not None:
            task = asyncio.create_task(_delete_later(bot, store, chat_id, sent.message_id, bubble.delete_after, sleep))
            _background.add(task)
            task.add_done_callback(_background.discard)

    sticker_failed = False
    if actions.sticker:
        resolved = resolve_sticker(stickers, actions.sticker)
        choices, emoji = resolved if resolved else ((), actions.sticker)
        if not choices:
            log.warning("unknown sticker emoji %r in chat %s", actions.sticker, chat_id)
            sticker_failed = True
            await _note_failure(
                store, chat_id, "sticker-send", "The sticker was not sent because it was not available; text was used instead.",
                thread_id=thread_id,
            )
        else:
            picked = choice(choices)
            sent_media = {"kind": "sticker", "emoji": emoji}
            if sticker_description is not None and (known := sticker_description(picked)):
                sent_media["description"] = known  # the dashboard shows it, and Dom's window reads what he sent
            try:
                if not await enter_send_boundary():
                    return PerformResult(sent_ids, reacted=False, reaction_result=None, flood_limited=True)
                sticker_id = await _send_media(
                    lambda p=picked: bot.send_sticker(chat_id, p, message_thread_id=telegram_thread(thread_id)),
                    store, chat_id, "sticker", sent_media, now, on_sent,
                    thread_id=thread_id, sleep=sleep, record=record, budget=flood, trigger_msg_id=trigger_msg_id,
                    authorize_message=authorize_message, pac_heard=pac_heard, commit_with=commit_with,
                )
            except TelegramMigrateToChat:
                if on_migrate is not None:
                    on_migrate(Actions(sticker=actions.sticker, gif=actions.gif))
                raise
            except FloodBudgetExhausted:
                return flooded()
            if sticker_id is not None:
                sent_ids.append(sticker_id)
            else:
                sticker_failed = True

    gif_failed = False
    if actions.gif:
        url = None
        if gifs is not None:
            try:
                with turn_log.timed("gif_search"):
                    url = await gifs.find(actions.gif)
            except Exception:
                log.exception("gif search crashed in chat %s", chat_id)
        if url:
            try:
                if not await enter_send_boundary():
                    return PerformResult(sent_ids, reacted=False, reaction_result=None, flood_limited=True)
                gif_id = await _send_media(
                    lambda u=url: bot.send_animation(chat_id, u, message_thread_id=telegram_thread(thread_id)),
                    store, chat_id, "gif", {"kind": "gif", "query": actions.gif, "description": actions.gif}, now, on_sent,
                    thread_id=thread_id, sleep=sleep, record=record, budget=flood, trigger_msg_id=trigger_msg_id,
                    authorize_message=authorize_message, pac_heard=pac_heard, commit_with=commit_with,
                )
            except TelegramMigrateToChat:
                if on_migrate is not None:
                    on_migrate(Actions(gif=actions.gif))
                raise
            except FloodBudgetExhausted:
                return flooded()
        else:
            gif_id = None
        if gif_id is not None:
            sent_ids.append(gif_id)
        else:
            gif_failed = True
            await _note_failure(
                store, chat_id, "gif-send", "The GIF was not sent because it could not be found or delivered; text was used instead.",
                thread_id=thread_id,
            )

    media_fallback = False
    fallback_text = None
    if stand_in and not sent_ids and not actions.bubbles and (sticker_failed or gif_failed):
        # A failed sticker falls back to its bare emoji only (never "📚2" or words); a failed GIF to its query.
        fallback_text = sticker_fallback(actions.sticker) if sticker_failed and actions.sticker else f"*{actions.gif}*"
    if fallback_text:
        options = {} if link_previews else {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
        try:
            if not await enter_send_boundary():
                return PerformResult(sent_ids, reacted=False, reaction_result=None, flood_limited=True)
            with turn_log.timed("send"):
                if fallback_text == f"*{actions.gif}*":  # the GIF's query in italics, set directly, not via Markdown
                    italic = MessageEntity(type="italic", offset=0, length=utf16_len(actions.gif))
                    sent = await send_chunk(bot, chat_id, (actions.gif, [italic]), sleep=sleep, budget=flood,
                                            message_thread_id=telegram_thread(thread_id), authorize_message=authorize_message, **options)
                else:
                    sent = await send_text(bot, chat_id, fallback_text, sleep=sleep, budget=flood,
                                           message_thread_id=telegram_thread(thread_id), authorize_message=authorize_message, **options)
        except TelegramMigrateToChat:
            if on_migrate is not None:
                on_migrate(Actions(bubbles=[Bubble(text=fallback_text)]))
            raise
        except FloodBudgetExhausted:
            return flooded()
        except TelegramAPIError as error:
            await _note_failure(
                store, chat_id, "telegram-reply",
                f"A fallback reply was not sent because Telegram rejected it ({type(error).__name__}).",
                thread_id=thread_id,
            )
            raise
        turn_log.bubble_sent("media fallback line", chat_id=chat_id, msg_id=sent.message_id, text=fallback_text)
        if record:
            await store.record_new_message(StoredMessage(
                chat_id=str(chat_id), msg_id=sent.message_id, reply_to_msg_id=trigger_msg_id, thread_id=thread_id,
                is_bot=True, role="assistant", visibility_scope=store.visibility_for(chat_id), text=fallback_text,
                created_at=(now() if now is not None else datetime.now(timezone.utc)).isoformat(),
                pac_heard=tuple(pac_heard),
            ), commit_with=commit_with)
        sent_ids.append(sent.message_id)
        media_fallback = True
        if on_sent is not None:
            await on_sent(sent.message_id)

    if not reaction_done and actions.react and trigger_msg_id is not None:
        await enter_send_boundary()

    if queue_studio is not None and not actions.private and not flood.exhausted:
        if await enter_send_boundary():
            queue_studio()

    return PerformResult(
        sent_ids,
        reacted=reaction_result is True,
        reaction_result=reaction_result,
        media_fallback=media_fallback,
        flood_limited=flood.exhausted,
    )


async def _send_media(
    sending: Callable[[], Awaitable], store: Store, chat_id: int, kind: str, media: dict | None,
    now: Callable[[], datetime] | None, on_sent: Callable[[int], Awaitable[None]] | None,
    *, thread_id: int | None = None, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, record: bool = True,
    budget: FloodBudget | None = None, trigger_msg_id: int | None = None,
    history_text: str | None = None, authorize_message: Callable[[], Awaitable[None]] | None = None,
    keep: Callable[[Any], Awaitable[dict]] | None = None, pac_heard: Sequence[int] = (),
    commit_with: RecordHook | None = None,
) -> int | None:
    """Await one media send and record it; a Telegram refusal is logged and means nothing was sent. `keep` gets the
    sent message and returns more media_json fields (its Telegram file_id, where the file was saved); it never fails
    the send."""
    async def attempt():
        if authorize_message is not None:
            await authorize_message()
        with turn_log.measure_phase("delivery"):
            return await sending()

    try:
        with turn_log.timed("send"):
            sent = await retry_telegram(attempt, sleep=sleep, budget=budget)
    except TelegramMigrateToChat:
        raise
    except TelegramAPIError as error:
        log.warning("%s send failed in chat %s", kind, chat_id)
        await _note_failure(
            store, chat_id, f"{kind}-send",
            f"The {kind.replace('_', ' ')} was not sent because Telegram rejected it ({type(error).__name__}).",
            thread_id=thread_id,
        )
        return None
    turn_log.bubble_sent(kind, chat_id=chat_id, msg_id=sent.message_id, text=history_text)
    if media is not None and keep is not None:
        try:
            media = {**media, **await keep(sent)}
        except Exception:
            log.warning("could not keep the %s sent in chat %s", kind, chat_id, exc_info=True)
    if record:
        await store.record_new_message(StoredMessage(
            chat_id=str(chat_id), msg_id=sent.message_id, reply_to_msg_id=trigger_msg_id, thread_id=thread_id,
            is_bot=True, role="assistant", visibility_scope=store.visibility_for(chat_id),
            text=history_text if history_text is not None else f"[{kind}]",
            media_json=json.dumps(media) if media is not None else None,
            created_at=(now() if now is not None else datetime.now(timezone.utc)).isoformat(),
            pac_heard=tuple(pac_heard),  # media of a reply composed under status lines links to them like a bubble
        ), commit_with=commit_with)
    if on_sent is not None:
        await on_sent(sent.message_id)
    return sent.message_id


LOCAL_USAGE = {"voice": "studio_voice", "photo": "studio_image", "video_note": "studio_video", "special": "studio_video"}
LOCAL_WORKER = {"voice": "voice", "photo": "image", "video_note": "video", "special": "special"}


async def _studio_indicator(bot, chat_id: int, thread_id: int | None, action: str) -> None:
    while True:
        try:
            await bot.send_chat_action(chat_id, action, message_thread_id=telegram_thread(thread_id))
        except TelegramAPIError:
            return
        await asyncio.sleep(TYPING_REFRESH_SECONDS)


async def _look_before_send(
    app: App, scope: str, chat_id: int, kind: str, scene: str, data: bytes,
    produce: Callable[[str], Awaitable[bytes | None]], local_ready: bool,
) -> bytes | None:
    """Check a generated photo (or a video note's first frame) against its scene and, if it doesn't match,
    regenerate once with the adjusted scene and keep the better of the two. A cloud video note can't take a new scene
    and costs real money to repeat, so it is redone, with the same inputs, only when its frame is clearly wrong. The
    regeneration shares the item's media reservation, so it cannot pass the limits, and any cloud call it makes is
    recorded and capped like the first. Anything that goes wrong sends the original. None only for a video note that was
    found wanting and is clearly broken, with no better take: it is not sent."""
    if kind == "voice" or not await look.can_look(app, scope):
        return data
    try:
        shown = data if kind == "photo" else await look.first_frame(data)
        if shown is None:
            return data
        if kind != "photo" and not local_ready:
            fix = scene if await look.clearly_wrong(app, chat_id, scene, shown) else None
        else:
            fix = await look.fix_for(app, chat_id, scene, shown)
        if fix is None:
            turn_log.event("look", kind=kind, scene=scene, result="kept: it matches the scene")
            return data
        turn_log.step("looked: regenerating")
        turn_log.event("look", kind=kind, scene=scene, fix=fix, result="regenerating")
        with provenance.redoing():
            again = await produce(fix)
        if again is None:
            # The first try was already found wanting, so with no second one it is sent only if it isn't broken.
            if kind != "photo" and await look.broken(app, chat_id, data):
                turn_log.event("look", kind=kind, scene=scene, result="held back: broken, and no redo")
                return None
            return data
        second = again if kind == "photo" else await look.first_frame(again)
        better = second is not None and await look.second_is_better(app, chat_id, scene, shown, second)
        chosen = again if better else data
        # The first try was already found wanting: a clip that is then clearly broken is not sent.
        if kind != "photo" and await look.broken(app, chat_id, chosen):
            turn_log.event("look", kind=kind, scene=scene, result="held back: broken after the redo")
            return None
        if better:
            provenance.kept_redo()
        turn_log.event("look", kind=kind, scene=scene, result="kept the redo" if better else "kept the first")
        return chosen
    except Exception as exc:
        log.warning("look before send failed in chat %s (%s)", chat_id, type(exc).__name__)
        return data


async def _look_at_clip(
    app: App, scope: str, chat_id: int, kind: str, clip: bytes, still: bytes,
    remake: Callable[[], Awaitable[bytes | None]],
) -> bytes | None:
    """Check a finished video note that was filmed from a still. A clearly broken one is made once more without the
    still, which may be the cause; None when that fails or is broken too, so nothing broken is sent. A look that fails
    or can't tell sends the clip."""
    try:
        if not await look.can_look(app, scope) or not await look.broken(app, chat_id, clip, still):
            return clip
    except Exception as exc:
        log.warning("look before send failed in chat %s (%s)", chat_id, type(exc).__name__)
        return clip
    turn_log.step("looked: regenerating")
    turn_log.event("look", kind=kind, result="the clip is broken: making it again from the portrait")
    try:
        with provenance.redoing():
            again = await remake()
        if again is not None and not await look.broken(app, chat_id, again, still):
            provenance.kept_redo()
            turn_log.event("look", kind=kind, result="kept the redo")
            return again
    except Exception as exc:
        log.warning("could not make a broken video note again (%s)", type(exc).__name__)
    turn_log.event("look", kind=kind, result="held back: no clip that isn't broken")
    return None


async def deliver_studio(
    app: App, chat_id: int, scope: str, thread_id: int | None, trigger_msg_id: int | None,
    actions: Actions, on_sent: Callable[[int], Awaitable[None]],
    still_wanted: Callable[[], Awaitable[bool]] | None = None, pac_turn: PacTurn | None = None,
    commit_with: RecordHook | None = None,
) -> None:
    """Generate and send screened media after the text, without occupying a turn. Traced as work after the turn.
    `still_wanted`, when given, is asked with every policy check, right up to the send: an opener's media is dropped
    if the chat moved on, Dom went away or openers were turned off while it was made. `pac_turn` is the activity
    sharing view a recipient reply was composed with: the media is dropped when that view no longer holds or a
    withdrawal landed meanwhile (PAC §6.6), and what is sent links to the heard rows at send like a bubble (§6.5).
    `commit_with` as in `perform`: more writes in the transaction that records each message sent."""
    with turn_log.follow_up("studio", chat_id, scope):
        turn_log.event(
            "studio", requested={key: value for key, value in (
                ("image", actions.image), ("voice", actions.voice), ("video_note", actions.video_note),
            ) if value},
        )
        await _deliver_studio(
            app, chat_id, scope, thread_id, trigger_msg_id, actions, on_sent, still_wanted, pac_turn, commit_with,
        )


async def _deliver_studio(
    app: App, chat_id: int, scope: str, thread_id: int | None, trigger_msg_id: int | None,
    actions: Actions, on_sent: Callable[[int], Awaitable[None]],
    still_wanted: Callable[[], Awaitable[bool]] | None = None, pac_turn: PacTurn | None = None,
    commit_with: RecordHook | None = None,
) -> None:
    if actions.private or actions.no_response:
        return
    client = app.studio
    now = app.dispatch.now
    budget = FloodBudget()
    video_voice: bytes | None = None
    video_voice_attempted = False
    video_voice_steps: list[dict] = []

    async def allowed(kind: Kind) -> bool:
        return (
            (scope != "owner_dm" or chat_id == app.owner_id)
            and enabled(app.config.studio, scope, kind)
            and await app.dispatch._approved(chat_id)
            and (still_wanted is None or await still_wanted())
            and (pac_turn is None or await app.active_context.still_valid(pac_turn))
        )

    async def heard() -> tuple[int, ...]:
        return await app.active_context.heard_at_send(chat_id) if pac_turn is not None else ()

    async def generate(
        kind: Kind, text: str, *, reuse_video_voice: bool = False, scene: str = "", place: str = "",
    ) -> bool | None:
        # None is a refused job. A failed video job may still fall back to an allowed voice note. `scene` is where a
        # video note is filmed, and `place` the key of the known place Dom named for the picture, if any.
        async def failed(code: str, sentence: str) -> None:
            await _note_failure(app.store, chat_id, f"studio-{kind}-{code}", sentence, thread_id=thread_id)

        if not await allowed(kind):
            await failed(
                "policy",
                f"The requested {kind.replace('_', ' ')} was not sent because media is not allowed in this chat right now.",
            )
            return None
        if client is not None:
            await client.probe_early()  # an away studio may be back: look now, rather than keep this request waiting out the backoff
        local_ready = client is not None and client.can(kind)
        cloud = app.cloud_studio
        cloud_ready = cloud is not None and studio_providers(app.config.studio, kind)
        voice_backup = (client is not None and client.can("voice")) or (
            cloud is not None and studio_providers(app.config.studio, "voice")
        )
        if not reuse_video_voice and not local_ready and not cloud_ready and not (
            kind in {"video_note", "special"} and voice_backup
        ):
            await failed(
                "unavailable",
                f"The requested {kind.replace('_', ' ')} was not made because no studio provider was available.",
            )
            return None
        async with app.studio_quota.reserve(app.config.studio, scope, chat_id, kind, now()) as reserved:
            if not reserved or not await allowed(kind):
                reason = "its media limit or minimum gap was reached" if not reserved else "media stopped being allowed"
                await failed("limit", f"The requested {kind.replace('_', ' ')} was not sent because {reason}.")
                return None
            if kind == "voice":
                action, filename, send = "record_voice", "voice.ogg", app.bot.send_voice
            elif kind == "photo":
                action, filename, send = "upload_photo", "photo.png", app.bot.send_photo
            else:
                action, filename, send = "record_video_note", "video.mp4", app.bot.send_video_note

            def note_local() -> None:
                provenance.note(LOCAL_USAGE[kind], client.model_for(LOCAL_WORKER[kind]), provenance.LOCAL_HOST, None)

            def start(prompt: str):
                """The local studio's request for `prompt`, or None when it can't make this kind."""
                if kind == "voice":
                    return client.voice(prompt) if local_ready and not reuse_video_voice else None
                if kind == "photo":
                    return client.image(prompt, actions.outfit) if local_ready else None
                return client.video(prompt, kind == "special", actions.outfit, still) if local_ready else None

            cloud_refused = False
            still: bytes | None = None

            async def cloud_allowed() -> bool:
                nonlocal cloud_refused
                if not await allowed(kind):
                    cloud_refused = True
                    return False
                if app.config.studio.local_exempt_from_budget:
                    if not await app.studio_quota.cloud_daily_allowed(app.config.studio, scope, chat_id, now()):
                        cloud_refused = True
                        return False
                permitted = not await app.dispatch.usage.over_cap(app.config, app.bot, sleep=app.sleep)
                cloud_refused = not permitted
                return permitted

            async def make_video_voice() -> bytes | None:
                nonlocal video_voice, video_voice_attempted
                video_voice_attempted = True
                if client is not None and client.can("voice"):
                    with provenance.part(provenance.VOICE):
                        video_voice = await client.voice(text)
                        if video_voice is not None:
                            await asyncio.shield(app.dispatch.usage.record(
                                "studio_voice", client.model_for("voice"), provenance.LOCAL_HOST, {}, chat_id,
                            ))
                if video_voice is None and cloud is not None:
                    with provenance.part(provenance.VOICE):
                        video_voice = await cloud.generate(app.config, "voice", text, None, chat_id, cloud_allowed)
                if (trace := provenance.current()) is not None:  # a voice note sent after a failed video reuses these
                    video_voice_steps[:] = [step for step in trace.steps if step["part"] == provenance.VOICE]
                return video_voice

            local_serves = local_ready and not (kind == "voice" and reuse_video_voice)
            if not local_serves and not cloud_ready and not reuse_video_voice:
                return False

            async def place_reference() -> bytes | None:
                """The owner's photo of the known place Dom named for this picture, if this chat may see it."""
                try:
                    return await app.place_photos.reference_for(place, scope, chat_id)
                except Exception:
                    log.exception("could not look up a place photo")
                    return None

            async def make_still(prompt: str) -> bytes | None:
                """A fresh picture of Dom in the scene, made from the outfit's portrait as the identity reference: by
                the local studio's image worker, else a cloud image backup. It stays inside this note's reservation."""
                async with app.studio_quota.reserve_still(app.config.studio, scope, chat_id, now()) as slot:
                    return await render_still(prompt) if slot else None

            async def render_still(prompt: str) -> bytes | None:
                prompt = still_scene(prompt)  # every take, a retake after the look included, keeps a face to animate
                made = None
                if client is not None and client.can("photo") and client.takes_still:
                    made = await client.image(prompt, actions.outfit)
                    if made is not None:
                        await asyncio.shield(app.dispatch.usage.record(
                            "studio_image", client.model_for("image"), provenance.LOCAL_HOST, {}, chat_id,
                        ))
                if made is None and cloud is not None and studio_providers(app.config.studio, "photo"):
                    if not (client and client.can(kind)):
                        if not cloud_ready:
                            return None
                        # A configured video route can still lack a key or a voice track. Avoid buying an
                        # optional still if nothing could animate it.
                        keyed = await asyncio.to_thread(
                            keyed_kinds, app.config, (kind, "voice"), app.running_chat_keys(),
                        )
                        if kind not in keyed or not ("voice" in keyed or (client and client.can("voice"))):
                            return None
                    made = await cloud.generate(
                        app.config, "photo", prompt, actions.outfit, chat_id, cloud_allowed, await place_reference(),
                    )
                if made is not None:  # counted at once: the note may still fail, and the still was made
                    record = asyncio.create_task(app.store.record_still(chat_id, now()))
                    try:
                        await asyncio.shield(record)
                    except asyncio.CancelledError:
                        await record  # keep the slot reserved until the still is in the persisted tally
                        raise
                return made

            began = monotonic()
            held_broken = False
            # The reused voice of a video that failed is the voice that video had (the studio steps behind it).
            with provenance.tracing(
                [{**step, "part": provenance.ITEM} for step in video_voice_steps] if reuse_video_voice else None,
            ) as trace:
                indicator = asyncio.create_task(_studio_indicator(app.bot, chat_id, thread_id, action))
                try:
                    if (
                        kind in {"video_note", "special"} and not reuse_video_voice and app.config.studio.video_scenes
                        and not (local_ready and not client.takes_still)  # an older local studio animates the portrait
                    ):
                        # A fresh still of Dom in a scene that fits the moment, looked at before it is animated, so a wrong
                        # scene costs only a picture. If it can't be made, the note animates the outfit's portrait.
                        scene_text = scene or f"Dom filmed in a selfie video, somewhere that suits what he says: {text}"
                        try:
                            with provenance.part(provenance.STILL):
                                picture = await make_still(scene_text)
                                if picture is not None:
                                    picture = await _look_before_send(
                                        app, scope, chat_id, "photo", scene_text, picture, make_still, local_ready,
                                    )
                            if picture is not None:
                                still = await asyncio.to_thread(png_still, picture)
                        except Exception as error:
                            log.warning("could not make a still for a video note (%s)", type(error).__name__)
                        if still is None:
                            log.info("video note: no fresh still, using the outfit's portrait")
                    request = start(text)
                    data = video_voice if reuse_video_voice else (await request if request is not None else None)
                    if data is not None and request is not None and not reuse_video_voice:
                        note_local()
                    if data is None and cloud_ready and not reuse_video_voice:
                        if kind in {"video_note", "special"}:
                            data = await cloud.generate_video(
                                app.config, kind, actions.outfit, chat_id, cloud_allowed, make_video_voice, still,
                            )
                        else:
                            data = await cloud.generate(
                                app.config, kind, text, actions.outfit, chat_id, cloud_allowed,
                                await place_reference() if kind == "photo" else None,
                            )
                    if data is not None and not reuse_video_voice and kind != "voice":
                        async def produce(prompt: str) -> bytes | None:
                            again = start(prompt)
                            made = await again if again is not None else None
                            if made is not None and again is not None:
                                note_local()
                            if made is None and cloud_ready and kind == "photo":
                                made = await cloud.generate(
                                    app.config, kind, prompt, actions.outfit, chat_id, cloud_allowed, await place_reference(),
                                )
                            elif made is None and cloud_ready and not local_ready and kind in {"video_note", "special"}:
                                made = await cloud.generate_video(
                                    app.config, kind, actions.outfit, chat_id, cloud_allowed, make_video_voice, still,
                                )
                            return made

                        async def remake() -> bytes | None:
                            """The same note from the outfit's portrait: the local studio, then a cloud backup."""
                            nonlocal still
                            still = None
                            again = start(text)
                            made = await again if again is not None else None
                            if made is not None:
                                note_local()
                            elif cloud_ready:
                                async def same_voice() -> bytes | None:
                                    return video_voice if video_voice is not None else await make_video_voice()

                                made = await cloud.generate_video(
                                    app.config, kind, actions.outfit, chat_id, cloud_allowed, same_voice,
                                )
                            return made

                        # A note filmed from a still had that still checked; the clip itself can still come out broken.
                        if still is None:
                            data = await _look_before_send(app, scope, chat_id, kind, text, data, produce, local_ready)
                        else:
                            data = await _look_at_clip(app, scope, chat_id, kind, data, still, remake)
                        held_broken = data is None
                finally:
                    indicator.cancel()
                    await asyncio.gather(indicator, return_exceptions=True)
                took = monotonic() - began
                if data is None:
                    reason = "the spend cap stopped the provider call" if cloud_refused else "generation failed"
                    if held_broken:
                        reason = "it came out broken (garbled, or not showing Dom) and no good take could be made"
                    await failed("generation", f"The requested {kind.replace('_', ' ')} was not made because {reason}.")
                    return False
                if not await allowed(kind):
                    await failed(
                        "policy",
                        f"The generated {kind.replace('_', ' ')} was held because media stopped being allowed before send.",
                    )
                    return None
                if kind == "photo" and data.startswith(b"\xff\xd8\xff"):
                    filename = "photo.jpg"
                message_kind = "video_note" if kind == "special" else kind
                key = "scene" if kind == "photo" else "text"
                media = {"kind": message_kind, key: text}
                if kind == "special":
                    media["special"] = True
                if kind in {"video_note", "special"} and scene and still is not None:
                    media["filmed_in"] = scene  # (a photo's own `scene` is what the library shows as its text)
                if still is not None:
                    media["still"] = True  # the picture it was filmed from also counts toward the studio-wide total
                async def keep(sent) -> dict:
                    at = now()
                    fields: dict = {"sent_at": at.isoformat()}
                    if file_id := file_id_of(sent, message_kind):
                        fields["file_id"] = file_id
                    kept = await app.media_files.keep(chat_id, sent.message_id, message_kind, data, at, still)
                    try:
                        _, preset = await chat_traits(app.home, app.store, chat_id, at)
                    except Exception:
                        log.warning("could not read the preset for media provenance", exc_info=True)
                        preset = None
                    made = trace.made(
                        outfit=actions.outfit, preset=preset.name if preset is not None else None, seconds=took,
                        duration=provenance.seconds_of(message_kind, data),
                    )
                    return {**fields, **kept, "made": made}

                with app.dispatch.protect_send() as commit:
                    commit()
                    delivered = await _send_media(
                        lambda: send(chat_id, BufferedInputFile(data, filename=filename), message_thread_id=telegram_thread(thread_id)),
                        app.store, chat_id, message_kind, media, now, on_sent, thread_id=thread_id,
                        sleep=app.sleep, budget=budget, trigger_msg_id=trigger_msg_id, history_text=f"[{message_kind}] {text}",
                        keep=keep, pac_heard=await heard(), commit_with=commit_with,
                    )
                if delivered is not None:
                    try:
                        await app.media_files.evict()
                    except Exception:
                        log.warning("could not trim the kept media", exc_info=True)
                return delivered is not None

    async def fallback(kind: Kind, text: str) -> None:
        # Media Dom wrote out as text and that couldn't be made is not re-sent as text: it was never meant as a message.
        if actions.inferred_media in ("voice", "video_note") or not await allowed(kind):
            return
        with app.dispatch.protect_send() as commit:
            commit()
            await _send_media(
                lambda: send_text(app.bot, chat_id, text, literal=True, sleep=app.sleep, budget=budget,
                                  message_thread_id=telegram_thread(thread_id),
                                  link_preview_options=LinkPreviewOptions(is_disabled=True)),
                app.store, chat_id, "text", None, now, on_sent, thread_id=thread_id,
                sleep=app.sleep, budget=budget, trigger_msg_id=trigger_msg_id, history_text=text, pac_heard=await heard(),
                commit_with=commit_with,
            )

    try:
        if actions.voice and not await generate("voice", actions.voice):
            await fallback("voice", actions.voice)
        if actions.video_note:
            video = actions.video_note
            kind = "special" if video.special else "video_note"
            result = await generate(kind, video.text, scene=video.scene, place=video.place)
            if result is False and await allowed(kind) and (not video_voice_attempted or video_voice is not None):
                result = await generate("voice", video.text, reuse_video_voice=video_voice_attempted)
            if not result:
                await fallback(kind, video.text)
        if actions.image:
            await generate("photo", actions.image, place=actions.image_place or "")
    except (TelegramMigrateToChat, FloodBudgetExhausted):
        log.warning("studio delivery stopped in chat %s", chat_id)
        await _note_failure(
            app.store, chat_id, "studio-delivery", "Studio media was not sent because Telegram stopped the delivery.",
            thread_id=thread_id,
        )
    except Exception as error:
        log.warning("studio delivery failed (%s)", type(error).__name__)
        await _note_failure(
            app.store, chat_id, "studio-delivery",
            f"Studio media was not sent because background delivery failed ({type(error).__name__}).",
            thread_id=thread_id,
        )


async def react(
    bot,
    chat_id: int,
    msg_id: int,
    emoji: str,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    budget: FloodBudget | None = None,
) -> bool | None:
    """React to a message: True when sent, False when Telegram refuses it (e.g. the chat has reactions
    turned off), None when it failed for another reason, such as the network or flood budget, or when the message
    is from an earlier bot."""
    if _earlier_bot(msg_id, "a reaction", chat_id):
        return None
    try:
        with turn_log.timed("send"):
            await retry_telegram(
                lambda: bot.set_message_reaction(chat_id, msg_id, reaction=[ReactionTypeEmoji(emoji=emoji)]),
                sleep=sleep, budget=budget, delivery=True,
            )
    except TelegramMigrateToChat:
        raise
    except (TelegramBadRequest, ValidationError) as error:
        # The reason is Telegram's own words (e.g. REACTION_INVALID), kept short: the Turn log counts these.
        reason = (getattr(error, "message", "") or type(error).__name__).removeprefix("Bad Request: ")[:100]
        log.warning("reaction %r on message %s rejected in chat %s: %s", emoji, msg_id, chat_id, reason)
        turn_log.step(f"{turn_log.REACTION_REJECTED}: {reason.replace('@', '')}")  # an "@" hides a step in the Turn log
        turn_log.event("reaction", chat_id=chat_id, msg_id=msg_id, emoji=emoji, result="refused", reason=reason)
        return False
    except (TelegramAPIError, FloodBudgetExhausted) as error:
        log.warning("reaction %r failed in chat %s (%s)", emoji, chat_id, type(error).__name__)
        turn_log.event("reaction", chat_id=chat_id, msg_id=msg_id, emoji=emoji, result=f"failed: {type(error).__name__}")
        return None
    turn_log.useful_response_sent()
    turn_log.event("reaction", chat_id=chat_id, msg_id=msg_id, emoji=emoji, result="sent")
    return True


PHOTO_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
PHOTO_MAX_BYTES = 10_000_000  # Telegram's limit for a photo; it also refuses one whose width + height passes 10000


async def send_files(
    bot,
    store: Store,
    chat_id: int,
    files: Sequence[SendFile],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    if chat_id != store.owner_id:
        return
    flood = FloodBudget()
    for file in files:
        try:
            if file.filename.lower().endswith(PHOTO_SUFFIXES) and len(file.data) <= PHOTO_MAX_BYTES:
                try:  # a photo opens inline, with no download tap
                    await retry_telegram(
                        lambda f=file: bot.send_photo(chat_id, BufferedInputFile(f.data, filename=f.filename)),
                        sleep=sleep, budget=flood, delivery=True,
                    )
                    turn_log.useful_response_sent()
                    continue
                except TelegramBadRequest:  # too large in pixels or too long a page for a photo: send it as a file
                    pass
            await retry_telegram(
                lambda f=file: bot.send_document(chat_id, BufferedInputFile(f.data, filename=f.filename)),
                sleep=sleep, budget=flood, delivery=True,
            )
            turn_log.useful_response_sent()
        except FloodBudgetExhausted:
            log.warning("sending desktop result documents hit Telegram flood budget")
            return
        except TelegramAPIError:
            log.warning("could not send a desktop result document")
            try:
                await send_text(bot, chat_id, f"Couldn't send {file.filename}.", sleep=sleep, budget=flood, literal=True)
            except FloodBudgetExhausted:
                return
