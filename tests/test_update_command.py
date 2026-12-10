"""/update in Telegram: owner DM only, one confirmation, deploy launched detached."""

from pathlib import Path

import pytest

from dom import release
from dom.telegram.handlers import handle_callback, handle_message
from test_owner_controls import buttons, callback
from tghelpers import FRIEND, GROUP, OWNER, tg

OFFER = release.Release("v0.10.0", "b" * 40, "## [0.10.0] - 2026-11-20\n\nRelease notes")


@pytest.fixture
def fake_release(tmp_path, monkeypatch):
    layout = release.Layout(tmp_path / "dom")
    checked, launched = [], []
    monkeypatch.setattr(release.Layout, "installed", classmethod(lambda cls, base=None: layout))

    def check(lay, url, current):
        checked.append(url)
        return OFFER

    monkeypatch.setattr(release, "check", check)
    monkeypatch.setattr(release, "launch", lambda lay, home, offer, python=None: launched.append((offer.tag, offer.commit)))
    return checked, launched


def sent(app):
    return [call for call in app.bot.calls if call[0] == "send"]


async def test_update_is_owner_dm_only(make_app, fake_release):
    checked, _ = fake_release
    app = make_app()
    await handle_message(app, tg(chat_id=FRIEND, sender=FRIEND, text="/update"))
    await handle_message(app, tg(chat_id=GROUP, sender=OWNER, text="/update"))
    assert checked == []


async def test_offer_shows_notes_and_deploys_once_on_the_owners_confirmation(make_app, fake_release):
    checked, launched = fake_release
    app = make_app()
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    assert checked == [app.config.update.repo_url]
    _, chat_id, text, kw = sent(app)[-1]
    assert chat_id == OWNER and "v0.10.0" in text and "Release notes" in text
    [[(label, data), (_, cancel)]] = buttons(kw["reply_markup"])
    assert "v0.10.0" in label and data.startswith("update:go:")

    await handle_callback(app, callback(app, FRIEND, data))
    assert launched == []
    await handle_callback(app, callback(app, OWNER, data))
    await handle_callback(app, callback(app, OWNER, data))
    assert launched == [(OFFER.tag, OFFER.commit)]
    assert ("answer", "cb1", "already handled") in app.bot.calls

    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    data = buttons(sent(app)[-1][3]["reply_markup"])[0][1][1]
    await handle_callback(app, callback(app, OWNER, data))  # "Not now" discards the offer
    await handle_callback(app, callback(app, OWNER, buttons(sent(app)[-1][3]["reply_markup"])[0][0][1]))
    assert launched == [(OFFER.tag, OFFER.commit)]


async def test_a_stale_button_cannot_deploy_a_newer_offer(make_app, fake_release):
    _, launched = fake_release
    app = make_app()
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    old = buttons(sent(app)[-1][3]["reply_markup"])[0][0][1]
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    await handle_callback(app, callback(app, OWNER, old))
    assert launched == []


async def test_up_to_date_and_unreleased_layouts_are_reported(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(release.Layout, "installed", classmethod(lambda cls, base=None: release.Layout(Path("/x"))))
    monkeypatch.setattr(release, "check", lambda lay, url, current: None)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    assert "up to date" in sent(app)[-1][2]

    def not_release(cls, base=None):
        raise release.DeployError("Dom is not running from a release folder")

    monkeypatch.setattr(release.Layout, "installed", classmethod(not_release))
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    assert "release folder" in sent(app)[-1][2]


async def test_update_is_refused_like_restart_while_desktop_work_would_be_lost_and_the_offer_is_kept(make_app, fake_release):
    from test_web_restart import fleet

    _, launched = fake_release
    app = make_app()
    app.desktop_worker = fleet(busy=True, handoff=True)
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    go = buttons(sent(app)[-1][3]["reply_markup"])[0][0][1]
    await handle_callback(app, callback(app, OWNER, go))
    assert launched == [] and not app.restart_requested
    assert sent(app)[-1][2] == "Not started: A desktop task is waiting for you to log in. Finish or cancel it first."

    app.desktop_worker = fleet()  # the task finished: the same button now deploys
    await handle_callback(app, callback(app, OWNER, go))
    assert launched == [(OFFER.tag, OFFER.commit)]


async def test_admission_stays_closed_from_the_update_tap_until_the_deploy_stops_dom(make_app, fake_release, monkeypatch):
    app = make_app()
    seen = []

    def launch(layout, home, offer, python=None):
        seen.append(app.stopping)  # closed while the launch runs
        release.write_state(home, {"status": "pending", "tag": offer.tag})

    monkeypatch.setattr(release, "launch", launch)
    assert not app.stopping
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    await handle_callback(app, callback(app, OWNER, buttons(sent(app)[-1][3]["reply_markup"])[0][0][1]))
    assert seen == [True] and not app.restart_requested
    assert app.stopping  # the deploy's pending state keeps it closed until it stops Dom
    release.write_state(app.home.root, {"status": "done", "ok": False, "message": "Could not stage v0.10.0."})
    assert not app.stopping  # a deploy that ended without stopping him opens it again


async def test_no_desktop_task_starts_while_a_deploy_is_under_way(make_app):
    from test_desktop_worker import worker_for

    app = make_app()
    worker = await worker_for(app)
    release.write_state(app.home.root, {"status": "pending", "tag": "v0.10.0"})
    with pytest.raises(ValueError, match="Dom is restarting"):
        await worker.enqueue(OWNER, "Example")
    assert not worker.busy()


async def test_a_refused_launch_keeps_the_offer_for_another_tap(make_app, fake_release, monkeypatch):
    _, launched = fake_release
    app = make_app()
    await handle_message(app, tg(chat_id=OWNER, sender=OWNER, text="/update"))
    go = buttons(sent(app)[-1][3]["reply_markup"])[0][0][1]

    def busy(layout, home, offer, python=None):
        raise release.DeployBusy("An update is already running.")

    monkeypatch.setattr(release, "launch", busy)
    await handle_callback(app, callback(app, OWNER, go))
    assert sent(app)[-1][2] == "An update is already running."
    monkeypatch.setattr(release, "launch", lambda lay, home, offer, python=None: launched.append(offer.tag))
    await handle_callback(app, callback(app, OWNER, go))
    assert launched == [OFFER.tag]
