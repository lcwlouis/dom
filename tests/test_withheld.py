"""A friend who chose "Don't pass anything on" looks like one who never answered, everywhere the owner can look: each
story here is told twice, once silent and once withheld, and everything outside the friend's own screen must be equal."""

import itertools
import json
import logging
import re

import pytest

import test_questions
from dom import agent, cli, llm, turn_log
from dom.telegram.handlers import handle_callback, handle_message
from test_cross_chat import call_tool, process_ready
from test_owner_controls import callback
from test_questions import QUESTION, delivered, friend_says, press, ready, reports, source_change, state, toast
from test_tracer import SAME_SITE, flush, rows, writer_for
from test_turn_delivery import owner_message
from test_turn_effects import Model, restart, use
from test_usage import online
from tghelpers import FRIEND, OWNER, drain_dispatch

LABEL = "Don't pass anything on"
PAGES = (
    "/api/between-chats", "/api/waiting", "/api/home", "/api/memory/carried", "/api/system/turns", "/api/health",
    "/api/chats/list", f"/api/chats/{FRIEND}/messages", f"/api/talk?chat={FRIEND}&trace=true",
    f"/api/talk?chat={OWNER}&trace=true",
)
# What differs between any two runs, with the home folder (`_plain`): random ids, real-clock times and how long
# things took (with the size of a trace, which holds them; its contents are compared whole).
_SCRUB = (
    (re.compile(r"(?!2026-01-0)\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?(\+\d\d:\d\d|Z)?"), "<now>"),  # not the test clock
    (re.compile(r"((?:event_id|user_hash|\w*ms|size)\W+)[0-9a-f]+"), r"\1<any>"),
    (re.compile(r"\bp[0-9a-f]{15}\b"), "<proposal>"),
)


def _plain(value, home):
    text = json.dumps(value, default=repr, sort_keys=True, ensure_ascii=False).replace(str(home), "<home>")
    for pattern, put in _SCRUB:
        text = pattern.sub(put, text)
    return text


async def look(app, writer, browser, caplog, *, settled):
    """Everything the owner can see now, by name. The raw `questions` row joins once it is settled: until then the
    buttons on the friend's message depend on it (docs/concepts/privacy.md says so)."""
    await process_ready(app)
    await drain_dispatch(app.dispatch)
    await flush(writer)
    seen = {
        "telegram": [call for call in app.bot.calls
                     if call[0] != "answer" and not (call[0] == "markup" and call[1] == FRIEND)],
        "waiting list": await call_tool(app, "owner_dm", OWNER, "between_chats", action="list"),
        "friend's turn note": await app.dispatch.cross_chat.questions.note(FRIEND),
        "still private": await app.store.question_pending(FRIEND, app.dispatch.now()),
        "traces": rows(writer),
        "logs": [(record.name, record.levelname, record.getMessage()) for record in caplog.records
                 if record.name.startswith("dom")],
        "transcripts": {path.name: path.read_text() for path in sorted(app.store.home.glob("transcripts/*"))},
    }
    conn = app.store._conn
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall():
        if "_fts_" in table:  # the search index's own pages; the rows it holds are compared
            continue
        if settled or table != "questions":
            seen[f"table {table}"] = sorted(repr(dict(row)) for row in conn.execute(f'SELECT * FROM "{table}"'))
    async with browser(app) as client:
        for page in PAGES:
            response = await client.get(page, headers=SAME_SITE)
            assert response.status_code == 200, (page, response.text)
            seen[page] = response.json()
    return {name: _plain(value, app.store.home) for name, value in seen.items()}


async def told(make_app, home, browser, caplog, monkeypatch, *, withhold, end, broken):
    """One story, looked at after each step."""
    monkeypatch.setattr(test_questions, "ASKING", itertools.count(200))
    for module in (agent, llm, turn_log):
        monkeypatch.setattr(module, "monotonic", lambda: 1000.0)
    caplog.clear()
    app = await ready(lambda: make_app(home=home))
    await online(app, FRIEND)
    writer = writer_for(app)
    turn_log.set_sink(writer.submit)
    try:
        question, _ = await delivered(app)
        if broken:  # the friend's Telegram takes neither the toast nor the redrawn buttons
            async def refused(*args, **kw):
                raise RuntimeError("Telegram is not taking this")

            monkeypatch.setattr(app.bot, "edit_message_reply_markup", refused)
            monkeypatch.setattr(app.bot, "answer_callback_query", refused)
        if end == "edited":
            await source_change(app, "edited")
        app.dispatch.now.advance(minutes=7)  # so that the time of the tap is its own
        caplog.clear()
        if withhold:
            await press(app, question, "x")
            await handle_callback(app, callback(app, FRIEND, "noop"))  # and the closed button that leaves behind
        looks = [await look(app, writer, browser, caplog, settled=False)]
        assert (await state(app, question))["state"] == ("withheld" if withhold else "open")

        use(app, Model())
        await friend_says(app, question, "Yes, but don't tell him why")
        looks.append(await look(app, writer, browser, caplog, settled=False))
        if end == "restart":
            restart(app, Model(), minutes=1)
        await handle_message(app, owner_message(app, 300, "What are you waiting on?"))
        looks.append(await look(app, writer, browser, caplog, settled=False))

        if end == "cancel":
            assert "Stopped waiting" in await app.dispatch.cross_chat.questions.cancel("Sora")
        elif end == "blocked":
            await app.store.set_chat_reachable(FRIEND, False, "blocked")
            await app.store.set_chat_reachable(FRIEND, True)
        else:
            app.dispatch.now.advance(hours=3, minutes=1)
        looks.append(await look(app, writer, browser, caplog, settled=True))
        app.dispatch.now.advance(minutes=11)
        looks.append(await look(app, writer, browser, caplog, settled=True))
        assert LABEL not in looks[-1]["traces"]
        return looks, await reports(app)
    finally:
        turn_log.set_sink(None)
        writer.store.close()


@pytest.mark.parametrize("end,broken", [
    ("deadline", False), ("deadline", True), ("cancel", False), ("edited", False), ("restart", False),
    ("blocked", False),
])
async def test_withheld_looks_like_silence_everywhere_the_owner_can_look(
    make_app, browser, caplog, monkeypatch, tmp_path, end, broken,
):
    caplog.set_level(logging.INFO)
    silent, silent_reports = await told(
        make_app, tmp_path / "one", browser, caplog, monkeypatch, withhold=False, end=end, broken=broken)
    withheld, withheld_reports = await told(
        make_app, tmp_path / "two", browser, caplog, monkeypatch, withhold=True, end=end, broken=broken)
    for step, (one, other) in enumerate(zip(silent, withheld, strict=True)):
        for name in one:
            assert one[name] == other[name], f"{name} differs at step {step}"
    assert silent_reports == withheld_reports and len(silent_reports) == (end not in ("cancel", "blocked"))


async def test_a_question_stays_active_in_the_friends_turn_after_they_keep_it_private(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    waiting = await app.dispatch.cross_chat.questions.note(FRIEND)
    await press(app, question, "x")
    assert await app.dispatch.cross_chat.questions.note(FRIEND) == waiting
    assert "once those are closed nothing more goes back" in waiting  # true of both: theirs have just closed
    assert "Don't ask it again" in waiting and "Nothing else they say goes to the owner" in waiting
    app.dispatch.now.advance(hours=3, minutes=1)
    assert "closed" in await app.dispatch.cross_chat.questions.note(FRIEND)


async def test_keeping_it_private_after_the_request_changed_says_nothing_early(make_app):
    app = await ready(make_app)
    question, _ = await delivered(app)
    await source_change(app, "edited")
    await press(app, question, "x")
    assert toast(app) == "Okay, nothing goes back."
    assert await reports(app) == []
    app.dispatch.now.advance(hours=3, minutes=1)
    [report] = await reports(app)
    assert report.startswith("I stopped waiting on Sora") and QUESTION in report


def test_a_tap_leaves_no_line_of_its_own_in_the_running_log(monkeypatch):
    """aiogram logs every update at INFO, a tap with no message to go with it included."""
    monkeypatch.setattr(logging, "basicConfig", lambda **kw: None)
    loggers = [logging.getLogger(name) for name in ("httpx", "aiogram.event")]
    levels = [logger.level for logger in loggers]
    try:
        cli._log_to_stderr()
        assert loggers[1].level == logging.WARNING
    finally:
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)
