"""Answer now, think more, follow up (adaptive effort phase 2, docs/superpowers/specs/2026-12-08-adaptive-effort.md §3.6).

With `[dispatch] think_more` on, Jev's effort question offers a fourth choice, now_then_more. Such a turn answers at
light as usual (dom.effort), with NOW_NOTE in its note. Once its bubbles are out, dispatch starts `ThinkMore.start`,
beside the staying-online check: a second, text-only look at deep over the same chat, now holding what Dom just sent,
which follows up only if it corrects, completes or adds to that answer. It goes through the reply checks a turn does
(the style and leak checks), and in a group Jev must also judge that it adds something, the room's over-share rule
holds it back like any reply, and the owner's "keep quiet here" drops it.

It is dropped when anyone writes in the chat before it is sent (`cancel`, from Dispatcher.notify), when Dom is no
longer online, when the quick answer sent no message (a reaction, a private reply in a group), at the spend cap or
when the chat can't take a turn, and after RUNS_PER_HOUR runs in a chat. It is never shown as typing while it thinks.
A model that gives no usable answer, or a follow-up that only repeats the quick answer (`repeats`), sends nothing; a
follow-up whose leak check can't run is held. Any other failure is noted in the chat for Dom (Dispatcher._note_failure).
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta
from difflib import SequenceMatcher
from functools import partial
from typing import TYPE_CHECKING

from dom import room_style, turn_log
from dom import window as chat_window
from dom.acp import AcpNotAllowed
from dom.actions import Actions
from dom.agent import NoFinalAnswer
from dom.effort import TurnEffort
from dom.jev import JevUnavailable
from dom.llm import ChatBudgetExhausted, turn_effort
from dom.model_lists import attach as attach_listed
from dom.models import Scope, StoredMessage
from dom.telegram import executor
from dom.triage import persona_card, triage_follow_up
from dom.usage import ModelCallSkipped, check_model_allowed, model_request

if TYPE_CHECKING:
    from dom.dispatch import Dispatcher

log = logging.getLogger(__name__)

NOW_NOTE = (
    "Answer as well as you can now. Don't say you'll think about it more or come back to it."
)
MORE_NOTE = (
    "You answered quickly above. Now think it through carefully. Send a follow-up only if it corrects, completes or "
    "substantially adds to your answer: say what is new in a bubble or two, own a mistake plainly if you made one, and "
    "don't repeat what you already said. If your answer stands, answer no_response."
)
RUNS_PER_HOUR = 4  # per chat
RUN_WINDOW = timedelta(hours=1)
# A follow-up is a repeat when at least this share of its words appear, in order, in the quick answer: a reworded
# repeat with a word or two added still counts. Overlap alone can't tell a repeat from a correction that flips one
# word, so a change in what the answer claims (`_changes_the_claim`) is never a repeat, whatever the overlap.
REPEAT_SHARE = 0.8
_NEGATIONS = frozenset({"not", "no", "never", "none", "nothing", "nobody", "nowhere", "neither", "nor", "cannot", "without"})
_TIME_WORDS = frozenset(
    "today tonight tomorrow yesterday monday tuesday wednesday thursday friday saturday sunday january february march april "
    "may june july august september october november december noon midnight one two three four five six seven eight nine ten "
    "eleven twelve thirteen fourteen fifteen twenty thirty forty fifty sixty hundred thousand first second third".split()
)


def _words(texts: list[str]) -> list[str]:
    return re.findall(r"\w+", " ".join(texts).casefold())


def _negations(texts: list[str]) -> set[str]:
    tokens = re.findall(r"[\w']+", " ".join(texts).casefold().replace("\u2019", "'"))
    return {t for t in tokens if t in _NEGATIONS or t.endswith("n't")}


def _details(texts: list[str]) -> set[str]:
    """The words that carry a fact: numbers and times (anything with a digit), days, dates and number words, and names
    (a capitalised word that doesn't start its sentence)."""
    found = {w for w in _words(texts) if w in _TIME_WORDS or any(ch.isdigit() for ch in w)}
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            found.update(w.casefold() for w in re.findall(r"\w+", sentence)[1:] if w[0].isupper() and w != "I")
    return found


def _changes_the_claim(quick: list[str], follow_up: list[str]) -> bool:
    """Whether the follow-up says "not" where the quick answer didn't (or the reverse), or names a number, time, date or
    name the quick answer never had."""
    return _negations(follow_up) != _negations(quick) or not _details(follow_up) <= set(_words(quick))


def repeats(quick: list[str], follow_up: list[str]) -> bool:
    """Whether the follow-up's bubbles say what the quick answer's already said: the same text once case, spacing and
    punctuation are set aside, or REPEAT_SHARE of its words matched in order (difflib's matching blocks over words),
    as long as it doesn't change the claim."""
    new, said = _words(follow_up), _words(quick)
    if not new:
        return True
    if _changes_the_claim(quick, follow_up):
        return False
    matched = sum(block.size for block in SequenceMatcher(None, new, said, autojunk=False).get_matching_blocks())
    return matched / len(new) >= REPEAT_SHARE


class ThinkMore:
    def __init__(self, dispatch: Dispatcher):
        self.dispatch = dispatch
        self._running: dict[int, asyncio.Task] = {}
        self._sending: set[int] = set()  # chats whose follow-up is going out: a new message stops it between bubbles
        self._runs: dict[int, list] = {}  # chat -> when its recent runs started

    def start(self, chat_id: int, scope: Scope, newest: StoredMessage | None, row_id: int | None) -> None:
        """The second look after a quick answer to `newest` went out (traced on that turn's row, `row_id`)."""
        dispatch = self.dispatch
        if dispatch._closing or chat_id in self._running:
            return
        now = dispatch.now()
        runs = [at for at in self._runs.get(chat_id, ()) if now - at < RUN_WINDOW]
        if len(runs) >= RUNS_PER_HOUR:
            self._runs[chat_id] = runs
            log.info("think-more skipped in chat %s: %d runs in the last hour", chat_id, len(runs))
            return
        self._runs[chat_id] = [*runs, now]
        task = self._running[chat_id] = dispatch._spawn(self._run(chat_id, scope, newest, row_id))
        task.add_done_callback(partial(self._done, chat_id))

    def _done(self, chat_id: int, task: asyncio.Task) -> None:
        if self._running.get(chat_id) is task:
            del self._running[chat_id]
            self._sending.discard(chat_id)

    def cancel(self, chat_id: int) -> None:
        """Someone wrote in the chat: a second look still thinking is dropped (the new message gets its own turn). One
        already sending stops before its next bubble instead (`_quiet`)."""
        task = self._running.get(chat_id)
        if task is not None and chat_id not in self._sending:
            task.cancel()

    def _quiet(self, chat_id: int, newest: StoredMessage) -> bool:
        """Nobody has written in the chat (any topic) since the message the quick answer answered."""
        latest = self.dispatch._latest.get(chat_id)
        return latest is None or latest.msg_id <= newest.msg_id

    async def _allowed(self, chat_id: int, scope: Scope) -> bool:
        """Optional extra spend: the chat must be able to take a turn, and no spend cap may be reached, not even in the
        owner's DM, which otherwise answers past the daily cap."""
        dispatch = self.dispatch
        app = dispatch.app
        return await dispatch.turn_allowed(chat_id, scope) and not await dispatch.usage.over_cap(
            app.config, app.bot, sleep=app.sleep, notify_owner=False,
        )

    async def _run(self, chat_id: int, scope: Scope, newest: StoredMessage, row_id: int | None) -> None:
        dispatch = self.dispatch
        try:
            with turn_log.follow_up("think more", chat_id, scope, turn_id=row_id):
                try:
                    await self._think(chat_id, scope, newest)
                except asyncio.CancelledError:
                    turn_log.outcome("Stopped: shutting down" if dispatch._closing else "Dropped: someone wrote")
                    raise
                except (ModelCallSkipped, JevUnavailable):
                    turn_log.outcome("Dropped: no spend for a second look")
                except ChatBudgetExhausted as exc:  # the owner hears about it as from any turn
                    turn_log.outcome("Dropped: provider budget exhausted")
                    notice = dispatch._spawn(
                        dispatch._provider_budget_notice(dispatch._chat_route_id(), exc), committed=True,
                    )
                    await asyncio.shield(notice)
                except AcpNotAllowed:  # a subscription agent serves owner-prompted turns only: nothing went wrong
                    turn_log.outcome("Skipped: the chat route can't take a second look")
                except Exception as exc:
                    turn_log.outcome(f"Failed: {type(exc).__name__}")
                    log.exception("think-more follow-up failed in chat %s", chat_id)
                    await dispatch._note_failure(
                        chat_id, "think-more",
                        f"Your second look at your last answer failed ({type(exc).__name__}), so no follow-up was sent.",
                        thread_id=newest.thread_id,
                    )
        except asyncio.CancelledError:
            if not dispatch._closing:
                return  # dropped on purpose: the cancel was ours
            raise
        except Exception:
            log.exception("think-more follow-up failed in chat %s", chat_id)

    async def _think(self, chat_id: int, scope: Scope, newest: StoredMessage) -> None:
        dispatch = self.dispatch
        app = dispatch.app
        store = app.store
        habits = dispatch._habits()
        state, until = dispatch.presence.peek(await store.get_presence(chat_id), habits)
        if state != "online" or until is None:
            turn_log.outcome("Dropped: no longer online")
            return
        window = (await chat_window.load(store, chat_id, app.config, thread_id=newest.thread_id)).rows
        answered = [m for m in window if m.role == "assistant" and m.msg_id > newest.msg_id]
        if not answered or not self._quiet(chat_id, newest):
            turn_log.outcome("Dropped: the quick answer sent nothing" if not answered else "Dropped: someone wrote")
            return
        # One deep level for this call, mapped through each route's own model entry (§2.4); fixed routes keep theirs.
        with model_request("chat", chat_id, partial(self._allowed, chat_id, scope), unprompted=True), \
                turn_effort(TurnEffort("deep", "jev", phase=2)) as level:
            await check_model_allowed()
            known = await attach_listed(store, app.client)
            if known != "known":
                level.source = "fixed" if known == "fixed" else "unknown_model"
            # Text only, with no tool: the quick answer already ran what it needed, and a second look must never repeat
            # a reminder or a message it sent.
            try:
                actions = await dispatch._compose_turn(
                    chat_id, scope, newest, None, window, until, 0, False, habits, extra_note=MORE_NOTE,
                    tool_free=True, second_look=True,
                )
            except NoFinalAnswer:  # no stand-in line: the quick answer already went out
                actions = Actions(no_response=True)
        bubbles = [bubble for bubble in actions.bubbles if bubble.text.strip()]
        if actions.no_response or not bubbles or (scope == "group" and actions.private):
            turn_log.outcome("Nothing to add")
            return
        if repeats([row.text or "" for row in answered], [bubble.text for bubble in bubbles]):
            turn_log.outcome("Dropped: repeats the quick answer")
            return
        actions = Actions(bubbles=bubbles, private=actions.private and scope != "group")
        # Optional text: held, not sent, when the check can't run (a turn's own reply still goes out then).
        if await dispatch._hold_for_leak_check(
                chat_id, scope, actions, "", hold_if_unavailable=True, thread_id=newest.thread_id):
            turn_log.outcome("Held back: possible leak")
            return
        if scope == "group" and not await self._group_wants(chat_id, scope, newest, window, bubbles):
            return
        if not self._quiet(chat_id, newest):
            turn_log.outcome("Dropped: someone wrote")
            return
        await self._send(chat_id, scope, newest, answered[-1].msg_id, actions)

    async def _group_wants(
        self, chat_id: int, scope: Scope, newest: StoredMessage, window: list[StoredMessage], bubbles: list,
    ) -> bool:
        """The group gate (§3.6): the owner's "keep quiet here", Jev's judgement that it adds something, and the
        over-share rule. Jev down or unsure means no."""
        dispatch = self.dispatch
        app = dispatch.app
        if await app.active_context.directive(chat_id, "pace") == "quiet":
            turn_log.outcome("Dropped: the owner asked for quiet here")
            return False
        confidence = None
        if dispatch.jev is not None:
            with model_request("triage", chat_id, partial(dispatch.model_allowed, chat_id)):
                await check_model_allowed()
                confidence = await triage_follow_up(
                    dispatch.jev, persona_card(app.home), dispatch._triage_xml(chat_id, window),
                    [bubble.text for bubble in bubbles], await dispatch._room_state(chat_id, scope, window),
                )
        turn_log.event("triage", mode="think_more", adds=confidence)
        if confidence is None:
            turn_log.outcome("Dropped: Jev judged it adds nothing")
            return False
        share = room_style.hour_share(room_style.window_lines(window), dispatch.now())
        if room_style.hold_follow_up(confidence, addressed=dispatch._directly_addressed(newest, window), share=share):
            turn_log.event("room_style", held_back="skip", dom=share.dom, total=share.total, people=share.people)
            turn_log.outcome("Skipped: over his share of the talking here")
            return False
        return True

    async def _send(
        self, chat_id: int, scope: Scope, newest: StoredMessage, after: int, actions: Actions,
    ) -> None:
        """Send in the chat's delivery order, stopping before any bubble once someone has written. The first bubble
        follows on from his last one (`after`), so a reply-chain side thread keeps its chain."""
        dispatch = self.dispatch
        app = dispatch.app

        async def authorize_message() -> None:
            if not self._quiet(chat_id, newest):
                raise ModelCallSkipped

        async with dispatch._dispatch_slot(chat_id, wait_media=False):
            if not self._quiet(chat_id, newest):
                turn_log.outcome("Dropped: someone wrote")
                return
            self._sending.add(chat_id)
            try:
                sent = await executor.perform(
                    app.bot, app.store, chat_id, after, actions, sleep=app.sleep, now=dispatch.now,
                    thread_id=newest.thread_id, authorize_message=authorize_message,
                )
            except ModelCallSkipped:
                turn_log.outcome("Stopped: someone wrote")
                return
            finally:
                self._sending.discard(chat_id)
        if sent:
            await app.assistant.delivered(chat_id, scope, [bubble.text for bubble in actions.bubbles])
            turn_log.outcome(f"Followed up in {len(sent)} {'bubble' if len(sent) == 1 else 'bubbles'}")
