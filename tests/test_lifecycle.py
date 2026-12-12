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


def claimed_home(tmp_path):
    home = tmp_path / "home"
    init_home(home)
    (home / ".claim").write_text("AB12CD34")
    assert try_claim(home, load_config(home), OWNER, "private", "AB12CD34")
    (home / ".env").write_text("TELEGRAM_BOT_TOKEN=t\nOPENROUTER_API_KEY=k\n")
    return home


def fake_telegram(monkeypatch, *, crash=False):
    """A bot that records the owner's ⏻ notices, and polling that stops at once (or dies, with `crash`)."""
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
    return said, order


@pytest.mark.parametrize("crash", [False, True])
async def test_run_announces_a_requested_stop_and_remembers_a_crash(tmp_path, monkeypatch, crash):
    home = claimed_home(tmp_path)
    said, order = fake_telegram(monkeypatch, crash=crash)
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


# ---- Ask first after another release (K2 design §7.2, "Rolling forward again") ------------------------------------

# What an older release leaves after the owner turned groups on and off again there: a naive read revives Ask first.
TOGGLED = {("openers", "groups"): False, ("ask_first", "enabled"): True, ("ask_first", "openers_groups"): True}
GROUPS = "“Start conversations in groups”"


def set_config(path, values):
    import tomlkit

    from dom.web.model_settings import set_value

    document = tomlkit.parse(path.read_text())
    for key, value in values.items():
        set_value(document, key, value)
    path.write_text(tomlkit.dumps(document))


def asking_home(make_app, tmp_path, values=TOGGLED):
    home = tmp_path / "home"
    init_home(home)
    set_config(home / "config.toml", values)
    app = make_app(home=home)
    app.config = load_config(home)
    return app, home / "config.toml"


async def start(app, version):
    """What a start does: the reset, then the running mark and the versions (cli.run)."""
    reset = await lifecycle.reset_ask_first(app, version)
    await lifecycle.mark_started(app, version, ask_first_settled=reset.settled)
    return reset


async def rolled_back(app):
    """1.1.0 (knows Ask first) ran, then 1.0.0 (which can't see it); the owner's choices there are in config.toml."""
    await start(app, "v1.1.0")
    await lifecycle.mark_started(app, "v1.0.0")  # an older release writes only the version that ran last
    await app.store.kv_set(lifecycle.ASK_FIRST_RAN, "v1.1.0")  # ...and leaves this as 1.1.0 wrote it


def level(config):
    from dom import access

    return access.level(config, "openers_groups")


async def test_another_release_in_between_resets_ask_first_and_says_so(make_app, tmp_path):
    app, path = asking_home(make_app, tmp_path)
    assert level(app.config) == "ask"
    await rolled_back(app)
    reset = await start(app, "v1.1.0")
    assert reset == lifecycle.AskFirstReset(
        f"Another Dom release ran since this one last did, so Ask first was cleared: {GROUPS} is now Off. "
        "Set it again in Settings"
    )
    assert level(app.config) == "off" and level(load_config(app.config.home)) == "off"
    text = path.read_text()
    assert "openers_groups" not in text and "enabled = true" in text and "groups = false" in text
    assert await app.store.kv_get(lifecycle.ASK_FIRST_RAN) == "v1.1.0"
    assert await start(app, "v1.1.0") == lifecycle.AskFirstReset()  # once: nothing is left to reset

    app.config = app.config.model_copy(update={"lifecycle_notices": False})
    await lifecycle.announce(app, reset.notice, always=True)  # it changed what Dom may do: said even with notices off
    assert sent(app) == [(OWNER, f"⏻ {reset.notice}")]


async def test_a_switch_turned_on_in_the_older_release_is_named_as_allow(make_app, tmp_path):
    """Review of K2: the owner turned groups on in the older release, so Dom starts conversations there unasked."""
    app, path = asking_home(make_app, tmp_path)
    await rolled_back(app)
    set_config(path, {("openers", "groups"): True})
    app.config = load_config(app.config.home)
    reset = await start(app, "v1.1.0")
    assert f"{GROUPS} is now Allow" in reset.notice and "Off" not in reset.notice
    assert level(app.config) == "allow" and "openers_groups" not in path.read_text()


@pytest.mark.parametrize(("this", "last"), [(None, "v1.0.0"), ("v1.1.0", "v1.1.0"), ("v1.1.0", None)])
async def test_only_releases_that_know_ask_first_ran_so_it_stays(make_app, tmp_path, this, last):
    """The first start that knows Ask first, or no other release since the last one that did."""
    app, path = asking_home(make_app, tmp_path)
    before = path.read_text()
    await app.store.kv_set_many({key: value for key, value in (
        (lifecycle.ASK_FIRST_RAN, this), (lifecycle.VERSION_KEY, last),
    ) if value is not None})
    assert await start(app, "v1.1.0") == lifecycle.AskFirstReset()
    assert path.read_text() == before and level(app.config) == "ask"
    assert await app.store.kv_get(lifecycle.ASK_FIRST_RAN) == "v1.1.0"


async def test_an_upgrade_stopped_at_start_resets_nothing(make_app, tmp_path):
    """Review of K2: both versions are written in one go, so a stop can't leave them apart on an ordinary upgrade."""
    app, path = asking_home(make_app, tmp_path)
    before = path.read_text()
    await start(app, "v1.1.0")
    assert await lifecycle.reset_ask_first(app, "v1.2.0") == lifecycle.AskFirstReset()  # then stopped, before mark_started
    assert await start(app, "v1.2.0") == lifecycle.AskFirstReset()
    assert path.read_text() == before


async def test_with_nothing_set_to_ask_first_the_file_is_left_alone(make_app, tmp_path):
    app, path = asking_home(make_app, tmp_path, values={("openers", "groups"): True})
    before = path.read_text()
    await rolled_back(app)
    assert await start(app, "v1.1.0") == lifecycle.AskFirstReset()
    assert path.read_text() == before


async def test_a_failed_write_is_tried_again_at_the_next_start(make_app, tmp_path, monkeypatch):
    """Review of K2: 1.1.0, 1.0.0, then 1.1.0 again whose write fails. That start records 1.1.0 as the version that
    ran last; the reset is still pending, so the next start of the same 1.1.0 tries again and owes the notice."""
    from dom.web import model_settings

    app, path = asking_home(make_app, tmp_path)
    await rolled_back(app)

    async def fails(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(model_settings, "save_values", fails)
        assert await start(app, "v1.1.0") == lifecycle.AskFirstReset(settled=False)
    assert level(app.config) == "off"  # this run reads its switch
    assert "openers_groups = true" in path.read_text()
    assert await app.store.kv_get(lifecycle.VERSION_KEY) == "v1.1.0"
    assert await app.store.kv_get(lifecycle.ASK_FIRST_RAN) == "pending:openers_groups"

    app.config = load_config(app.config.home)  # the next start reads the file again
    assert level(app.config) == "ask"
    reset = await start(app, "v1.1.0")
    assert reset.settled and f"{GROUPS} is now Off" in reset.notice
    assert "openers_groups" not in path.read_text() and level(app.config) == "off"
    assert await app.store.kv_get(lifecycle.ASK_FIRST_RAN) == "v1.1.0"


async def test_a_stop_after_the_write_still_owes_the_notice(make_app, tmp_path):
    app, path = asking_home(make_app, tmp_path)
    await rolled_back(app)
    assert (await lifecycle.reset_ask_first(app, "v1.1.0")).notice  # then stopped, before mark_started
    assert "openers_groups" not in path.read_text()
    reset = await start(app, "v1.1.0")
    assert reset.settled and f"{GROUPS} is now Off" in reset.notice
    assert await start(app, "v1.1.0") == lifecycle.AskFirstReset()


async def test_an_unknown_version_records_nothing_and_owes_nothing_after(make_app, tmp_path):
    app, path = asking_home(make_app, tmp_path)
    assert await start(app, "unknown") == lifecycle.AskFirstReset()
    assert await app.store.kv_get(lifecycle.ASK_FIRST_RAN) is None
    await rolled_back(app)
    await lifecycle.reset_ask_first(app, "v1.1.0")  # pending, then stopped; a dev build starts next
    assert (await start(app, "unknown")).notice
    assert await app.store.kv_get(lifecycle.ASK_FIRST_RAN) is None
    assert await start(app, "unknown") == lifecycle.AskFirstReset()


async def test_run_resets_ask_first_before_anything_reads_a_level(tmp_path, monkeypatch):
    from dom import access
    from dom.dispatch import Dispatcher

    home = claimed_home(tmp_path)
    set_config(home / "config.toml", TOGGLED)
    store = Store(home, OWNER)
    try:
        await store.kv_set_many({lifecycle.ASK_FIRST_RAN: "v0.0.1", lifecycle.VERSION_KEY: "v0.0.0"})
    finally:
        store.close()
    fake_telegram(monkeypatch)
    seen = []
    begin = Dispatcher.start

    def started(self):
        seen.append(access.level(self.app.config, "openers_groups"))
        return begin(self)

    monkeypatch.setattr(Dispatcher, "start", started)
    await cli.run(home)
    assert seen == ["off"]
    assert "openers_groups" not in (home / "config.toml").read_text()
