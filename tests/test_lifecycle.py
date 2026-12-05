"""The owner's shutdown and start notices (dom.lifecycle)."""

import asyncio
import os
import time
from types import SimpleNamespace

import pytest

from dom import cli, lifecycle, release
from dom.claim import try_claim
from dom.config import load_config
from dom.home import init_home
from dom.store import Store
from tghelpers import OWNER


def sent(app):
    return [(call[1], call[2]) for call in app.bot.calls if call[0] == "send"]


async def events(app):
    return [m.text for m in await app.store.get_recent_chat_window(OWNER, 20) if m.role == "event"]


async def test_a_clean_stop_sends_one_notice_and_notes_it(make_app):
    app = make_app()
    assert await lifecycle.mark_started(app, "v1.0.0") is None  # a first run owes nothing
    await lifecycle.stopping(app)
    await lifecycle.stopping(app)
    assert sent(app) == [(OWNER, "⏻ Dom is shutting down (stopped)")]
    [event] = await events(app)
    assert "Dom is shutting down (stopped)" in event and "no need to bring it up" in event
    assert await app.store.kv_get(lifecycle.RUNNING_KEY) is None


async def test_a_clean_restart_on_the_same_version_is_quiet(make_app):
    app = make_app()
    await lifecycle.mark_started(app, "v1.0.0")
    await lifecycle.stopping(app)
    assert await lifecycle.mark_started(app, "v1.0.0") is None


async def test_a_run_that_never_stopped_owes_a_notice(make_app):
    app = make_app()
    await lifecycle.mark_started(app, "v1.0.0")
    notice = await lifecycle.mark_started(app, "v1.0.0")
    assert notice == "Dom is back after an unexpected stop"
    await lifecycle.announce(app, notice)
    assert sent(app) == [(OWNER, "⏻ Dom is back after an unexpected stop")]
    assert len(await events(app)) == 1


async def test_a_new_version_owes_a_notice(make_app):
    app = make_app()
    await lifecycle.mark_started(app, "v1.0.0")
    await lifecycle.stopping(app)
    assert await lifecycle.mark_started(app, "v1.1.0") == "Dom is back on v1.1.0"
    assert await lifecycle.mark_started(app, "v1.2.0") == "Dom is back on v1.2.0 after an unexpected stop"


async def test_an_unknown_version_is_neither_stored_nor_announced(make_app):
    app = make_app()
    await lifecycle.mark_started(app, "v1.0.0")
    await lifecycle.stopping(app)
    assert await lifecycle.mark_started(app, "unknown") is None
    assert await app.store.kv_get(lifecycle.VERSION_KEY) == "v1.0.0"


@pytest.mark.parametrize("off", [True, False])
async def test_nothing_is_said_when_switched_off_or_without_an_owner(make_app, off):
    app = make_app() if off else make_app(owner_id=None)
    if off:
        app.config = app.config.model_copy(update={"lifecycle_notices": False})
    await lifecycle.mark_started(app, "v1.0.0")
    await lifecycle.announce(app, "Dom is back on v1.0.0")
    await lifecycle.stopping(app)
    assert sent(app) == []
    assert await app.store.kv_get(lifecycle.RUNNING_KEY) is None  # the mark is kept up either way
    if off:
        assert await events(app) == []


async def test_a_failed_send_does_not_raise(make_app, caplog):
    app = make_app()

    async def refuse(chat_id, text, **kw):
        raise RuntimeError("https://api.telegram.org/botSECRET/sendMessage")

    app.bot.send_message = refuse
    await lifecycle.mark_started(app, "v1.0.0")
    await lifecycle.stopping(app)
    assert await app.store.kv_get(lifecycle.RUNNING_KEY) is None
    assert "RuntimeError" in caplog.text and "SECRET" not in caplog.text


async def test_a_hanging_send_is_cut_off(make_app, monkeypatch):
    app = make_app()
    assert lifecycle.SEND_TIMEOUT == 3.0
    monkeypatch.setattr(lifecycle, "SEND_TIMEOUT", 0.2)

    async def hang(chat_id, text, **kw):
        await asyncio.Event().wait()

    app.bot.send_message = hang
    await asyncio.wait_for(lifecycle.stopping(app), timeout=2)


async def test_a_broken_store_still_lets_the_notice_out(make_app, monkeypatch):
    app = make_app()

    async def broken(*args, **kw):
        raise OSError("disk")

    for name in ("kv_get", "kv_delete", "record_owner_event"):
        monkeypatch.setattr(app.store, name, broken)
    assert await lifecycle.mark_started(app, "v1.0.0") is None
    await lifecycle.stopping(app)
    assert sent(app) == [(OWNER, "⏻ Dom is shutting down (stopped)")]


async def test_the_reason_names_a_restart_or_the_update_in_progress(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(lifecycle, "VERSION", "v1.0.0")
    home = app.home.root
    release.write_state(home, {"status": "pending", "tag": "v1.1.0"})
    assert lifecycle.shutdown_reason(app) == "updating to v1.1.0"
    app.restart_requested = True
    assert lifecycle.shutdown_reason(app) == "restarting"
    app.restart_requested = False
    old = time.time() - lifecycle.UPDATE_STOP_WINDOW - 60
    os.utime(home / release.STATE, (old, old))  # left behind by a deploy that died
    assert lifecycle.shutdown_reason(app) == "stopped"
    release.write_state(home, {"status": "pending", "tag": "v1.0.0"})  # the new release, stopped to roll back
    assert lifecycle.shutdown_reason(app) == "stopped"
    release.write_state(home, {"status": "done", "tag": "v1.1.0"})
    assert lifecycle.shutdown_reason(app) == "stopped"


@pytest.mark.parametrize("crash", [False, True])
async def test_run_announces_a_requested_stop_and_remembers_a_crash(tmp_path, monkeypatch, crash):
    home = tmp_path / "home"
    init_home(home)
    (home / ".claim").write_text("AB12CD34")
    assert try_claim(home, load_config(home), OWNER, "private", "AB12CD34")
    (home / ".env").write_text("TELEGRAM_BOT_TOKEN=t\nOPENROUTER_API_KEY=k\n")
    said, order = [], []

    class Bot:
        def __init__(self, token):
            self.session = SimpleNamespace(close=self._close)

        async def _close(self):
            order.append("session closed")

        async def get_me(self):
            return SimpleNamespace(id=999, username="dombot")

        async def send_message(self, chat_id, text, **kw):
            if text.startswith("⏻"):
                said.append((chat_id, text))
                order.append("notice")
            return SimpleNamespace(message_id=1)

        async def set_my_commands(self, *args, **kw):
            pass

    class Dispatcher:
        def include_router(self, router):
            pass

        async def start_polling(self, bot, **kwargs):
            if crash:
                raise RuntimeError("polling died")

    monkeypatch.setattr(cli, "Bot", Bot)
    monkeypatch.setattr(cli, "Dispatcher", Dispatcher)
    if crash:
        with pytest.raises(RuntimeError, match="polling died"):
            await cli.run(home)
        assert said == []
    else:
        await cli.run(home)
        assert said == [(OWNER, "⏻ Dom is shutting down (stopped)")]
        assert order == ["notice", "session closed"]
    store = Store(home, OWNER)
    try:
        assert (await store.kv_get(lifecycle.RUNNING_KEY) is not None) is crash
    finally:
        store.close()
