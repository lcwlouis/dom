"""One note to the owner when the studio is on but has refused every job for a day (dom.studio.refusals)."""

import json
from datetime import timedelta

import httpx
import pytest

from dom.studio.client import AWAY_MAX, StudioClient
from dom.studio.refusals import KEY, tell_owner_if_refusing
from dom.stt import SttClient
from test_studio_diagnostics import ADDRESS, FakeStudio
from test_web_services import STUDIO_TOKEN
from tghelpers import OWNER

LOW = (503, {"error": "low-memory"})


@pytest.fixture
def studio_app(make_app):
    app, studio = make_app(), FakeStudio()
    app.studio, app.stt = studio.client, None
    studio.answers["/v1/voice"] = LOW
    return app, studio


async def ask(app, studio, hours=0.0):
    """One voice job, `hours` later, and the loop's next look."""
    app.dispatch.now.advance(hours=hours)
    studio.clock += AWAY_MAX + hours * 3600
    await studio.client.refresh()
    made = await studio.client.voice("hello")
    await tell_owner_if_refusing(app)
    return made


def notes(app):
    return [call[2] for call in app.bot.of("send", OWNER)]


async def events(app):
    return [row.text for row in await app.store.get_recent_chat_window(OWNER, 20) if row.role == "event"]


async def test_a_day_of_refusals_is_told_once_with_the_reason(studio_app):
    app, studio = studio_app
    for hours in (0, 10, 10):
        assert await ask(app, studio, hours) is None
    assert notes(app) == []  # not a day yet
    await ask(app, studio, 5)
    [note] = notes(app)
    assert "refused all 4 since" in note and "not enough free memory" in note
    assert ADDRESS not in note and STUDIO_TOKEN not in note
    await ask(app, studio, 30)
    assert len(notes(app)) == 1 and len(await events(app)) == 1


async def test_one_that_works_ends_the_run_and_a_later_one_is_its_own(studio_app):
    app, studio = studio_app
    for hours in (0, 23):
        await ask(app, studio, hours)
    studio.answers["/v1/voice"] = (200, None)
    assert await ask(app, studio, 0.5)
    assert await app.store.kv_get(KEY) is None
    studio.answers["/v1/voice"] = LOW
    for hours in (1, 10, 10):
        await ask(app, studio, hours)
    assert notes(app) == []
    await ask(app, studio, 5)
    assert len(notes(app)) == 1
    studio.answers["/v1/voice"] = (200, None)
    await ask(app, studio, 1)
    assert (await events(app))[-1] == "The studio takes jobs again." and len(notes(app)) == 1


async def test_two_refusals_a_day_apart_are_not_enough(studio_app):
    app, studio = studio_app
    await ask(app, studio)
    await ask(app, studio, 48)
    assert notes(app) == []


async def test_a_restart_keeps_the_run(studio_app):
    app, studio = studio_app
    for hours in (0, 10):
        await ask(app, studio, hours)
    app.studio = studio.client = StudioClient(studio.client.config, STUDIO_TOKEN, studio.http, lambda: studio.clock)
    await ask(app, studio, 15)
    assert "refused all 3 since" in notes(app)[0]


async def test_a_note_telegram_did_not_take_is_tried_at_the_next_refusal(studio_app, monkeypatch):
    app, studio = studio_app

    async def down(*args, **kwargs):
        raise RuntimeError("no network")

    for hours in (0, 10):
        await ask(app, studio, hours)
    with monkeypatch.context() as patch:
        patch.setattr("dom.notice.send_notice", down)
        await ask(app, studio, 15)
    assert notes(app) == [] and json.loads(await app.store.kv_get(KEY))["told"] is False
    await ask(app, studio, 1)
    assert len(notes(app)) == 1 and len(await events(app)) == 1


@pytest.mark.parametrize("stored", ["{", "[]", "{}", '{"since": "x", "count": 1, "reason": "", "told": false}'])
async def test_a_damaged_record_starts_over(studio_app, stored):
    app, studio = studio_app
    await app.store.kv_set(KEY, stored)
    await ask(app, studio)
    assert json.loads(await app.store.kv_get(KEY))["count"] == 1


async def test_a_request_that_was_wrong_and_a_studio_that_is_off_do_not_count(studio_app):
    app, studio = studio_app
    studio.answers["/v1/voice"] = (422, {"error": "invalid-request"})
    await ask(app, studio)
    studio.answers["/v1/voice"] = httpx.ConnectError("off")
    await ask(app, studio, 1)
    assert await app.store.kv_get(KEY) is None


@pytest.mark.parametrize("address, counts", [(ADDRESS + "/v1", True), ("http://whisper.example.test:9000/v1", False)])
async def test_voice_notes_count_when_the_studio_is_what_hears_them(studio_app, address, counts):
    app, studio = studio_app
    answers = [httpx.Response(503, json={"error": "low-memory"}), httpx.Response(200, json={"text": "hi"})]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: answers.pop(0))) as http:
        app.stt = SttClient(http, address)
        with pytest.raises(httpx.HTTPStatusError):
            await app.stt.transcribe(b"audio")
        await tell_owner_if_refusing(app)
        state = await app.store.kv_get(KEY)
        assert (state is not None and json.loads(state)["reason"] == "low_memory") is counts
        assert await app.stt.transcribe(b"audio") == "hi"
        await tell_owner_if_refusing(app)
        assert await app.store.kv_get(KEY) is None
