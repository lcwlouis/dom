"""Resolve scheduled instants and compose text for the owner's DM."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from dom import turn_log
from dom.actions import Actions, Bubble
from dom.presence import read_habits
from dom.telegram import executor
from dom.usage import Kind, check_model_allowed, model_request
from dom.webread import Allowed

if TYPE_CHECKING:
    from dom.store.messages import RecordHook
    from dom.telegram.handlers import App

WINDOW = timedelta(hours=3)


def scheduled(day: date, clock: str, tz: ZoneInfo) -> datetime:
    """The instant `clock` on `day` is in `tz`, as a UTC datetime. A time that does not exist (the hour skipped at a
    spring-forward) counts from the offset before the change, so it lands an hour later on the wall; a time that happens
    twice (fall-back) is the first one. Everything after this compares instants, never wall-clock times."""
    wall = datetime.combine(day, time.fromisoformat(clock)).replace(tzinfo=tz, fold=0)
    return wall.astimezone(timezone.utc)


def latest_slot(now: datetime, clock: str, tz: ZoneInfo, days: int = 127) -> tuple[date, datetime]:
    """Find the latest passed slot, including the prior week if today hasn't reached its time."""
    day = now.astimezone(tz).date()
    for offset in range(8):
        candidate = day - timedelta(days=offset)
        if days & (1 << candidate.weekday()):
            due = scheduled(candidate, clock, tz)
            if due <= now.astimezone(timezone.utc):
                return candidate, due
    raise ValueError("the schedule must select at least one weekday")


# What a vet returns, instead of a reason to hold, when the composed text says there is nothing to send.
NOTHING_TO_SEND = "nothing to send"
RECOMPOSE = "rewrite the message without the research process"
PROCESS_INSTRUCTION = "Never mention where or how you found it, links, indexes, or what you couldn't open."


class _SendDeferred(Exception):
    pass


async def compose_and_deliver(
    app: App, note: str, label: str, *, owner: int, kind: Kind, allowed: Allowed,
    still_wanted: Allowed, vet: Callable[[Actions], Awaitable[str | None]] | None = None,
    begin_delivery: Callable[[int], Awaitable[bool]] | None = None, preview: bool = False,
    delivered: Callable[[int, str, list[str]], Awaitable[None]] | None = None,
    saved_bubbles: Sequence[str] | None = None, reserve_rewrite: Allowed | None = None,
    commit_with: RecordHook | None = None,
) -> str:
    """Share the turn slot and delivery checks. A vet also enables the stricter scheduled-job path."""
    dispatch, store = app.dispatch, app.store
    habits = read_habits(app.home)
    is_job = kind == "job"

    async def interruption(latest) -> str | None:
        if app.owner_id != owner or not await still_wanted():
            turn_log.outcome(f"Dropped the {label}: it is no longer wanted")
            return "off"
        state, _ = dispatch.presence.peek(await store.get_presence(owner), habits)
        if state == "asleep":
            return "asleep"
        if await store.latest_chat_message(owner) != latest:
            turn_log.outcome(f"Held the {label}: the owner wrote while it was composed")
            return "busy"
        return None

    with dispatch.protect_send() as commit:
        async with dispatch._dispatch_slot(owner, wait_media=False):
            if not preview and (await store.get_unread(owner))[0] > 0:
                return "busy"
            if is_job and (app.owner_id != owner or not await still_wanted()):
                return "off"
            latest = await store.latest_chat_message(owner)
            async with app.locks[owner]:
                window = None if saved_bubbles is not None else await dispatch._window(owner)
                state, until = dispatch.presence.peek(await store.get_presence(owner), habits)
            if is_job and not preview and state == "asleep":
                return "asleep"
            minutes = None
            if state != "online" or until is None:
                minutes = dispatch.presence.session_minutes(habits)
                until = dispatch.now() + timedelta(minutes=minutes)
            if saved_bubbles is not None:
                actions = Actions(bubbles=[Bubble(text=text) for text in saved_bubbles])
            else:
                for attempt in range(2 if is_job and vet is not None else 1):
                    retry_note = ("\nWrite only the message for the owner. " + PROCESS_INSTRUCTION) if attempt else ""
                    with model_request(kind, owner, allowed):
                        await check_model_allowed()
                        actions = await dispatch._compose_turn(
                            owner, "owner_dm", None, None, window, until, 0, False, habits,
                            extra_note=note + retry_note, tool_free=True,
                        )
                    if is_job:
                        # The model may only supply text, with no reply target, deletion timer or other action.
                        actions = Actions(no_response=actions.no_response, bubbles=[Bubble(text=b.text) for b in actions.bubbles])
                    else:
                        actions = actions.model_copy(update={
                            "react": None, "sticker": None, "gif": None, "voice": None, "video_note": None, "image": None,
                            "image_place": None, "outfit": None, "elsewhere": None, "side_summary": None,
                            "private": False,
                        })
                    if is_job and not await still_wanted():
                        return "off"
                    if actions.no_response or not actions.bubbles:
                        turn_log.outcome(f"Nothing to say in the {label}")
                        return "nothing"
                    reason = await vet(actions) if vet is not None else None
                    if is_job and not await still_wanted():
                        return "off"
                    if reason == NOTHING_TO_SEND:
                        turn_log.outcome(f"Nothing to say in the {label}")
                        return "nothing"
                    if reason == RECOMPOSE and attempt == 0:
                        if not preview and (interrupted := await interruption(latest)):
                            return interrupted
                        if reserve_rewrite is not None and await reserve_rewrite():
                            continue
                    if reason:
                        turn_log.outcome(f"Held the {label}: {reason}")
                        return "held"
                    break
                if preview:
                    return "preview" if await still_wanted() else "off"
                if reason := await interruption(latest):
                    return reason
            if minutes is not None:
                # /sleep takes only the chat lock: check again and come online under it, so neither can undo the other.
                async with app.locks[owner]:
                    if reason := await interruption(latest):
                        return reason
                    await dispatch.presence.go_online(owner, habits, minutes)

            started = False
            if is_job:
                # Count the actual Telegram messages, including text formatting splits, for receipt recovery.
                actions = actions.model_copy(update={"bubbles": executor.delivery_bubbles(actions.bubbles)})

            async def authorize() -> None:
                nonlocal started
                if started:
                    # Our own receipt changes the latest chat message. Recheck the job, not that snapshot.
                    if is_job and (app.owner_id != owner or not await still_wanted()):
                        raise _SendDeferred("off")
                    return
                if reason := await interruption(latest):
                    raise _SendDeferred(reason)
                if begin_delivery is not None and not await begin_delivery(len(actions.bubbles)):
                    raise _SendDeferred("off")
                # The database claim is durable before Telegram can receive the first bubble.
                started = True

            send_options: dict = {"link_previews": False, "report_send_failure": False} if is_job else {}
            if is_job or begin_delivery is not None:
                send_options["authorize_message"] = authorize
            try:
                sent = await executor.perform(
                    app.bot, store, owner, None, actions, sleep=app.sleep, now=dispatch.now, before_send=commit,
                    commit_with=commit_with, **send_options,
                )
            except _SendDeferred as exc:
                return str(exc)
            complete = bool(sent) and (not is_job or len(sent) == len(actions.bubbles))
            if complete or not is_job or not started:
                turn_log.outcome(f"Sent the {label}" if complete else f"Could not send the {label}")
            if complete and delivered is not None:
                await delivered(owner, "owner_dm", [bubble.text for bubble in actions.bubbles])
            return "sent" if complete else "failed"
