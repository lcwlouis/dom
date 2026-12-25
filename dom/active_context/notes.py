"""The owner's note and its buttons (spec §9.1, §7.2, §7.3, §6.7, §2): one silent message in the owner's DM after a
change, edited in place only when it says less, and the `pac:` callbacks behind its buttons.

The hold starts at delivery: only after Telegram confirms the note are its pending lines given `pending_visible_at`.
A note that fails three times drops its pending lines and reverts their changes, so nothing is heard without it.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from dom.active_context import control, db, render

if TYPE_CHECKING:
    from dom.active_context.plan import Applied
    from dom.active_context.service import ActiveContext

log = logging.getLogger(__name__)
EDIT_WINDOW = timedelta(minutes=3)
MAX_LINES = 4
SEND_TRIES = 3
NOTE_KEEP = 30
WITHDRAW_OFFER_KEEP = 30
LEGACY_WITHDRAW_LIMIT = 8


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data[:64])


class Notes:
    def __init__(self, service: ActiveContext):
        self.ac = service
        self._later: list[str] = []
        self._read_failures: list[int] = []

    @property
    def app(self):
        return self.ac.app

    def env(self) -> dict:
        return {"mode": self.ac.effective_mode(), "owner_id": self.ac.owner_id, "covers": self.ac.cfg.covers}

    # ---- what each set of chats hears --------------------------------------------------------------------------

    async def summary_lines(self, *, would: bool = False, pending: bool = True) -> list[str]:
        """Chats that hear exactly the same are grouped: groups first, then friend DMs, alphabetical (§9.1)."""
        chats = await self.app.store.pac_read(db.turned_on, self.ac.owner_id)
        now = self.ac.now()
        heard: OrderedDict[str, list[dict]] = OrderedDict()
        for chat in sorted(chats, key=lambda c: (db.chat_class(c["chat_id"]) != "groups", (c["title"] or "").casefold())):
            chat_id = int(chat["chat_id"])
            text = await self._chat_text(chat_id, now, would=would, pending=pending)
            if text:
                heard.setdefault(text, []).append(chat)
        if would and not chats:
            for cls, sentinel in (("groups", -1), ("friends", 1)):
                text = await self.app.store.pac_read(self._class_would, sentinel, now)
                if text:
                    heard.setdefault(text, []).append({"chat_id": sentinel, "title": cls, "class_only": True})
        lines = []
        for text, members in heard.items():
            lines.append(f"{_who(members)} {'would hear' if would else 'hear' if len(members) > 1 else 'hears'}: {text}")
        if len(lines) > MAX_LINES:
            lines = [*lines[:MAX_LINES], f"+{len(lines) - MAX_LINES} more: see the dashboard"]
        return lines

    def _class_would(self, conn: sqlite3.Connection, sentinel: int, now: datetime) -> str:
        view = db.target_view(conn, sentinel, now, covers_on=self.ac.cfg.covers)
        return " · ".join(render.short(line, now, self.ac.tz) for line in view.values() if line)

    async def _chat_text(self, chat_id: int, now: datetime, *, would: bool, pending: bool) -> str:
        if would:
            view = await self.ac.view_for(chat_id, now, would=True)
            return " · ".join(render.short(line, now, self.ac.tz) for line in view.lines)
        row = await self.app.store.pac_read(db.view_row, chat_id)
        shown = db.effective(row, now)
        parts = []
        for pos in db.POSITIONS:
            item = row["pending"].get(pos)
            visible = db.parse(item.get("visible_at")) if item else None
            if pending and item and (visible is None or visible > now):
                parts.append(f"in {self.ac.cfg.hold_seconds} s, {render.short(item['value'], now, self.ac.tz)}")
            elif shown.get(pos):
                parts.append(render.short(shown[pos], now, self.ac.tz))
        return " · ".join(parts)

    # ---- after a commit ----------------------------------------------------------------------------------------

    def later(self, line: str) -> None:
        """A line for the next delivered note (a cap reached, a change that never arrived)."""
        if line not in self._later:
            self._later.append(line)

    def read_failed(self, row_id: int) -> None:
        """§5.5: at most one 'couldn't read' line an hour; later failures in that hour are counted on it."""
        self._read_failures.append(row_id)
        self.ac._spawn(self._send_failure())

    async def _send_failure(self) -> None:
        now = self.ac.now()

        def claim(conn: sqlite3.Connection) -> bool:
            st = db.state(conn)
            last = db.parse(st["notices"].get("read_failed"))
            if last is not None and now - last < timedelta(hours=1):
                return False
            st["notices"]["read_failed"] = db.iso(now)
            db.set_notices(conn, st["notices"])
            return True

        if not await self.app.store.pac_tx(claim):
            return
        count = len(self._read_failures)
        row_id = self._read_failures[-1]
        self._read_failures.clear()
        what = "that" if count == 1 else f"{count} messages"
        await self._send(
            f"Couldn't read {what} for activity sharing; nothing changed.",
            [[_button("Retry", f"pac:retry:{row_id}")]], refs=[],
        )

    async def changed(self, applied: Applied, *, directives=()) -> None:
        ctx = applied.ctx
        if applied.withdraw_offer:
            await self._confirm_withdraw(applied.withdraw_offer, "That has ended. Withdraw what chats heard?")
        if ctx is None or (not ctx.changed and not applied.lines and not directives and not (
            applied.events and self.ac.mode == "shadow"  # shadow shows what chats would hear after each change
        )):
            return
        skipped = await self._skipped_directives(directives)
        # Shadow mode has no hold, but a new would-hear line still comes as a new message, so the owner sees it.
        await self.send_note(applied.events, applied.lines, skipped=skipped,
                             revealing=any(kind == "pending" for _, _, kind in ctx.changed) or (
                                 self.ac.mode == "shadow" and bool(applied.events) and ctx.withdraw is None))

    async def _skipped_directives(self, directives) -> list[tuple[int, str]]:
        """Owner decision 2: a directive applies only in turned-on chats; the note names those that ignored it."""
        out = []
        for kind, value, target in directives:
            if value == "normal":
                continue
            if target.startswith("chat:"):
                chat = int(target[5:])
                row = await self.app.store.get_chat_auth_status(str(chat))
                on = await self.app.store.pac_read(lambda c, cid=chat: c.execute(
                    "SELECT pac_on FROM chats WHERE chat_id = ?", (str(cid),)).fetchone())
                if not (on and on[0]):
                    out.append((chat, row.get("title") or str(chat)))
            elif target in ("groups", "friends"):
                rows = await self.app.store.pac_read(lambda c: c.execute(
                    "SELECT chat_id, title FROM chats WHERE authorization_status = 'approved' AND pac_on = 0").fetchall())
                for row in rows:
                    if db.chat_class(row["chat_id"]) == target and str(row["chat_id"]) != str(self.ac.owner_id):
                        out.append((int(row["chat_id"]), row["title"] or str(row["chat_id"])))
        return out

    async def send_note(self, events: list[int], lines: list[str], *, skipped=(), revealing: bool) -> None:
        mode = self.ac.mode
        would = mode == "shadow" or self.ac.effective_mode() != "on"
        summary = await self.summary_lines(would=would)
        st = await self.app.store.pac_read(db.state)
        body: list[str] = []
        if mode == "on" and not self.ac.leak_guard_on():
            body.append("Activity sharing is paused while the leak guard is off.")
        body.extend(summary or ["No chat hears anything about you now."])
        body.extend(f"{line[0].upper()}{line[1:]}." if not line.endswith(".") else line for line in lines)
        keyboard: list[list[InlineKeyboardButton]] = []
        if skipped:
            names = [title for _, title in skipped[:3]]
            more = f" +{len(skipped) - 3} more" if len(skipped) > 3 else ""
            body.append(f"Not turned on, so that doesn't apply: {', '.join(names)}{more}.")
            keyboard.append([_button(f"Turn on {title[:20]}", f"pac:on:{chat}") for chat, title in skipped[:2]])
        body.extend(self._later)
        self._later.clear()
        undo = [_button("Undo" if len(events) == 1 else f"Undo {index + 1}", f"pac:undo:{event}")
                for index, event in enumerate(events[-3:])]
        controls = [*undo]
        if not st["paused"]:
            if mode == "on":
                controls.append(_button("Too much", "pac:much"))
            controls.append(_button("Pause sharing", "pac:pause"))
        else:
            controls.append(_button("Resume", "pac:resume"))
        if controls:
            keyboard.append(controls[:4])
        refs = await self.app.store.pac_read(db.unsent_pending) if mode == "on" else []
        await self._send("\n".join(body), keyboard, refs=[(chat, pos, item["token"]) for chat, pos, item in refs],
                         revealing=revealing or bool(refs), events=events, note=True)

    async def _send(self, text: str, keyboard, *, refs, revealing: bool = True, events=(), note: bool = False) -> None:
        """Send (or, to say less within 3 minutes, edit) the note; only after delivery do its holds start. A one-off
        line (`note` False: a prompt, a membership line, a failure) is always its own message and never edited."""
        from dom.telegram.executor import edit_text, send_text

        owner = self.ac.owner_id
        if owner is None:
            return
        markup = InlineKeyboardMarkup(inline_keyboard=keyboard) if keyboard else None
        quiet = self.ac.cfg.notify != "sound"
        async with self.ac._lock:
            last = await self.app.store.pac_read(lambda c: db.state(c)["notices"].get("last_note"))
            now = self.ac.now()
            message_id = None
            if note and not revealing and last and now - (db.parse(last.get("at")) or now) < EDIT_WINDOW:
                for attempt in range(SEND_TRIES):
                    try:
                        await edit_text(self.app.bot, owner, int(last["id"]), text, sleep=self.app.sleep, literal=True,
                                        reply_markup=markup)
                        message_id = int(last["id"])
                        break
                    except TelegramAPIError as error:
                        reason = str(error).lower()
                        if "not modified" in reason:
                            message_id = int(last["id"])
                            break
                        if "message to edit not found" in reason:
                            break
                        log.warning("activity note not edited (%s), try %d", type(error).__name__, attempt + 1)
                    except Exception:
                        log.exception("activity note edit failed")
                    if attempt + 1 < SEND_TRIES:
                        await self.app.sleep(2 ** attempt)
            if message_id is None:
                for attempt in range(SEND_TRIES):
                    try:
                        sent = await send_text(self.app.bot, owner, text, sleep=self.app.sleep, literal=True,
                                               reply_markup=markup, disable_notification=quiet)
                        message_id = getattr(sent, "message_id", None)
                        break
                    except TelegramAPIError as error:
                        log.warning("activity note not sent (%s), try %d", type(error).__name__, attempt + 1)
                        await self.app.sleep(2 ** attempt)
                    except Exception:
                        log.exception("activity note failed")
                        await self.app.sleep(2 ** attempt)
            if message_id is None:
                await self._dropped(refs)
                return
            delivered = self.ac.now()
            chats = sorted({chat for chat, _, _ in refs} | set(await self._note_chats()))

            def record(conn: sqlite3.Connection) -> None:
                if refs:
                    db.deliver(conn, refs, delivered, self.ac.cfg.hold_seconds)
                if not note:
                    return
                st = db.state(conn)
                notes = st["notices"].get("notes", {})
                notes[str(message_id)] = {"chats": chats, "events": list(events), "at": db.iso(delivered)}
                st["notices"]["notes"] = dict(list(notes.items())[-NOTE_KEEP:])
                st["notices"]["last_note"] = {"id": message_id, "at": db.iso(delivered)}
                db.set_notices(conn, st["notices"])

            await self.app.store.pac_tx(record)
            if refs:
                self.ac._has_history = True  # the delivery wrote heard rows: the history now holds a row

    async def _note_chats(self) -> list[int]:
        return [int(row["chat_id"]) for row in await self.app.store.pac_read(db.turned_on, self.ac.owner_id)]

    async def _dropped(self, refs) -> None:
        """N-3: the change stays unshown. Its rows are reverted like an Undo of its events, an Allowed card reopens,
        and the owner is told by the next delivered note and on the dashboard."""
        if not refs:
            return
        now = self.ac.now()
        env = self.env()

        def drop(conn: sqlite3.Connection) -> list[int]:
            events = db.drop_pending_refs(conn, refs)
            redo: list[dict] = []
            for event_id in sorted(events, reverse=True):
                row = conn.execute("SELECT action, target FROM pac_events WHERE id = ?", (event_id,)).fetchone()
                spec = control.redo_of(conn, event_id)  # what Try again re-applies (§7.2)
                if control.undo(conn, event_id, "note", now, env, revert=True).ok and spec is not None:
                    spec["expect"] = control.target_event(conn, spec["target"])  # what the revert left there
                    redo.append(spec)
                if row and row["action"] == "card_allow":
                    _reopen_card(conn, row["target"], now)
            st = db.state(conn)
            st["notices"]["dropped"] = {"at": db.iso(now), "events": events, "redo": redo[::-1]}
            db.set_notices(conn, st["notices"])
            db.event(conn, "note_dropped", now, stage="N3")
            return events

        await self.app.store.pac_tx(drop)
        self.later("A change couldn't reach you, so no chat heard it. Try again from the dashboard.")

    async def resend(self) -> None:
        """After a restart, or going live: send the note again for every pending line not yet delivered."""
        await asyncio.sleep(0)
        refs = await self.app.store.pac_read(db.unsent_pending)
        if refs:
            await self.send_note([], ["Going live" if self.ac.mode == "on" else ""], revealing=True)

    async def replied_note(self, reply_to: int | None) -> dict | None:
        """The note the owner replied to ({chats, events}), or None when the message replies to no PAC note."""
        if reply_to is None:
            return None
        notes = await self.app.store.pac_read(lambda c: db.state(c)["notices"].get("notes", {}))
        return notes.get(str(reply_to))

    async def guard_off(self) -> None:
        """Told once when the leak guard goes off while sharing is on: every recipient view is empty (§6.4)."""
        def claim(conn: sqlite3.Connection) -> bool:
            st = db.state(conn)
            if st["notices"].get("guard_off"):
                return False
            st["notices"]["guard_off"] = db.iso(self.ac.now())
            db.set_notices(conn, st["notices"])
            return True

        if await self.app.store.pac_tx(claim):
            await self._send("Activity sharing is paused while the leak guard is off.", [], refs=[])

    async def guard_on(self) -> None:
        def clear(conn: sqlite3.Connection) -> None:
            st = db.state(conn)
            if st["notices"].pop("guard_off", None):
                db.set_notices(conn, st["notices"])

        await self.app.store.pac_tx(clear)

    # ---- membership (§2) ---------------------------------------------------------------------------------------

    async def new_members(self, chat_id: int, title: str) -> None:
        on = await self.app.store.pac_read(lambda c: c.execute(
            "SELECT pac_on FROM chats WHERE chat_id = ? AND authorization_status = 'approved'", (str(chat_id),)).fetchone())
        if not on or not on[0] or self.ac.mode == "off":
            return
        await self._send(f"Someone new joined {title or 'a group'}, which hears your activity.",
                         [[_button("Turn off", f"pac:off:{chat_id}")]], refs=[])

    async def member_counts(self) -> None:
        """The daily backstop: a member count above the stored one sends the same line (§2)."""
        for chat in await self.app.store.pac_read(db.turned_on, self.ac.owner_id):
            chat_id = int(chat["chat_id"])
            if db.chat_class(chat_id) != "groups":
                continue
            try:
                count = await self.app.bot.get_chat_member_count(chat_id)
            except Exception:
                log.info("member count unavailable for chat %s", chat_id)
                continue
            stored = chat["pac_members"]
            await self.app.store.pac_tx(lambda c, cid=chat_id, n=count: c.execute(
                "UPDATE chats SET pac_members = ? WHERE chat_id = ?", (n, str(cid))))
            if stored is not None and count > stored:
                await self._send(f"{chat['title'] or 'A group'} has more members than yesterday, and hears your activity.",
                                 [[_button("Turn off", f"pac:off:{chat_id}")]], refs=[])

    # ---- buttons -----------------------------------------------------------------------------------------------

    async def callback(self, data: str, message_id: int | None) -> str:
        """`pac:` buttons in the owner's DM (the caller has checked the sender and the chat). Returns the toast."""
        verb, _, rest = data.partition(":")
        now = self.ac.now()
        env = self.env()
        store = self.app.store
        try:
            if verb == "undo" and rest.isdigit():
                result = await store.pac_tx(control.undo, int(rest), "note", now, env)
                if result.withdraw_offer:
                    await self._confirm_withdraw(result.withdraw_offer, result.message)
                    return "See below"
                await self._after(result)
                return result.message
            if verb == "much":
                chats = await self._activity_chats(message_id)
                result = await store.pac_tx(control.too_much, chats, "note", now, env)
                await self._after(result)
                return result.message
            if verb == "pause":
                result = await store.pac_tx(control.pause, "note", now, env)
                await self._after(result)
                return result.message
            if verb == "resume":
                result = await store.pac_tx(control.resume, "note", now, env)
                await self._after(result)
                return result.message
            if verb in ("on", "onyes", "off") and _int(rest) is not None:
                rest = await store.resolve_chat_id(int(rest))  # a group that became a supergroup: the supergroup
            if verb == "on" and _int(rest) is not None:
                await self._starting_table(int(rest))
                return "See below"
            if verb == "onyes" and _int(rest) is not None:
                members = await self._member_count(int(rest))
                result = await store.pac_tx(control.chat_on, int(rest), members, "note", now, env)
                await self._after(result)
                return result.message
            if verb == "off" and _int(rest) is not None:
                result = await store.pac_tx(control.chat_off, int(rest), "note", now, env)
                await self._after(result)
                return result.message
            if verb == "withdraw":
                heard, _, event = rest.partition(":")
                if heard.isdigit():
                    result = await store.pac_tx(control.withdraw, [int(heard)], "note", now, env,
                                                expect_event=int(event) if event.isdigit() else None)
                    await self._after(result)
                    return result.message
            if verb == "wde" and rest.isdigit():
                rows = await store.pac_read(control.heard_of_event, int(rest))
                await self._confirm_withdraw([r["id"] for r in rows if r["ended"] != "withdrawn"], "Withdraw what chats heard?")
                return "See below"
            if verb == "wdyes":
                if rest.startswith("t:"):
                    token = rest[2:]

                    def withdraw_offer(conn: sqlite3.Connection) -> control.Result | None:
                        offers = db.state(conn)["notices"].get("withdraw_offers", [])
                        offer = next((item for item in offers if item["token"] == token), None)
                        return control.withdraw(conn, offer["ids"], offer["via"], now, env) if offer else None

                    result = await store.pac_tx(withdraw_offer)
                    if result is None:
                        return "That offer expired; see the dashboard"
                else:
                    ids = [int(part) for part in rest.split(",") if part.isdigit()]
                    if len(ids) >= LEGACY_WITHDRAW_LIMIT:
                        return "This offer may be incomplete. Withdraw from the dashboard."
                    via = "asked" if rest.endswith(",a") else "note"
                    result = await store.pac_tx(control.withdraw, ids, via, now, env)
                await self._after(result)
                return result.message
            if verb == "keep":
                return "Kept"
            if verb == "retry" and rest.isdigit():
                self.ac._enqueue(self.ac._job_for(int(rest)))
                return "Trying again"
            if verb == "checks":
                self.ac._spawn(self.ac.canary.run(reason="retry"))
                return "Running the checks"
            if verb in ("draft", "card"):
                return await self.ac.drafts.callback(verb, rest) if verb == "draft" else await self.ac.learning.callback(rest)
        except db.Refused as refused:
            return refused.message
        except sqlite3.Error:
            log.exception("activity sharing: a button failed")
            return "That didn't work; see the dashboard"
        return "Unknown button"

    async def _after(self, result: control.Result) -> None:
        if result.ok and result.ctx is not None:
            from dom.active_context.plan import Applied

            applied = Applied(events=result.events, lines=result.lines, ctx=result.ctx)
            await self.ac.after_commit(applied)

    async def _activity_chats(self, message_id: int | None) -> list[int]:
        notes = await self.app.store.pac_read(lambda c: db.state(c)["notices"].get("notes", {}))
        note = notes.get(str(message_id)) if message_id else None
        chats = note["chats"] if note else await self._note_chats()
        now = self.ac.now()
        out = []
        for chat in chats:
            view = db.effective(await self.app.store.pac_read(db.view_row, chat), now)
            if view.get("activity"):
                out.append(chat)
        return out

    async def _member_count(self, chat_id: int) -> int | None:
        if db.chat_class(chat_id) != "groups":
            return None
        try:
            return await self.app.bot.get_chat_member_count(chat_id)
        except Exception:
            return None  # stays NULL; the first daily check stores it without a line (N-8)

    async def _starting_table(self, chat_id: int) -> None:
        cls = db.chat_class(chat_id)
        rows = await self.app.store.pac_read(db.families)
        lines = []
        for row in rows:
            level = await self.app.store.pac_read(lambda c, s=f"f:{row['family']}": db.level_row(c, s, cls))
            lines.append(f"{row['family']}: {(level or {}).get('level', 'general')}")
        title = (await self.app.store.get_chat_auth_status(str(chat_id))).get("title") or str(chat_id)
        await self._send(
            f"Turn on {title}? It would hear, per family:\n" + "\n".join(lines),
            [[_button("Confirm", f"pac:onyes:{chat_id}"), _button("Keep off", "pac:keep")]], refs=[],
        )

    async def _confirm_withdraw(self, heard_ids: list[int], lead: str, *, asked: bool = False) -> None:
        if not heard_ids:
            return
        token = secrets.token_hex(6)
        via = "asked" if asked else "note"

        def store_offer(conn: sqlite3.Connection) -> None:
            st = db.state(conn)
            offers = st["notices"].get("withdraw_offers", [])
            offers.append({"token": token, "ids": list(dict.fromkeys(heard_ids)), "via": via})
            st["notices"]["withdraw_offers"] = offers[-WITHDRAW_OFFER_KEEP:]
            db.set_notices(conn, st["notices"])

        await self.app.store.pac_tx(store_offer)
        await self._send(
            f"{lead} Dom's replies from then will be hidden everywhere, that chat's search included.",
            [[_button("Withdraw", f"pac:wdyes:t:{token}"), _button("Keep", "pac:keep")]], refs=[],
        )


def _who(members: list[dict]) -> str:
    if len(members) == 1:
        chat = members[0]
        if chat.get("class_only"):
            return chat["title"].capitalize()
        title = chat.get("title") or str(chat["chat_id"])
        return f"{title} (DM)" if db.chat_class(chat["chat_id"]) == "friends" else title
    classes = {db.chat_class(chat["chat_id"]) for chat in members}
    if classes == {"groups"}:
        return f"Groups ({len(members)})"
    if classes == {"friends"}:
        return f"Friends ({len(members)})"
    return f"Chats ({len(members)})"


def _int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _reopen_card(conn: sqlite3.Connection, target: str | None, now: datetime) -> None:
    """An Allow whose note never arrived: its card reopens in Waiting for you, never showing as done (N-3)."""
    if not target or not target.startswith("level|e:"):
        return
    _, subject, audience = target.split("|", 2)
    if not audience.startswith("chat:"):
        return
    row = conn.execute("SELECT proposal_id FROM pac_evidence WHERE entry_id = ? AND chat_id = ?",
                       (int(subject[2:]), int(audience[5:]))).fetchone()
    if row and row[0]:
        conn.execute("UPDATE proposals SET status = 'pending', decided_at = NULL WHERE id = ?", (row[0],))
