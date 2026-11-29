"""The owner always hears when a desktop task ends, even when the in-voice report cannot be delivered."""

import pytest

from dom.telegram import executor
from tghelpers import FINAL, OWNER


class Voice:
    async def complete(self, messages, tools, *, once=False):
        return {"content": FINAL}


def failed_row(task_id=2):
    return {
        "id": task_id, "public_id": f"d{task_id:015x}", "chat_id": OWNER, "status": "failed", "result": "Stopped after 12 steps: desktop task time limit reached",
        "error": "desktop task time limit reached", "container": "default", "started_at": None,
        "created_at": "2026-01-01T00:00:00+00:00", "brief": "find the map",
    }


@pytest.mark.parametrize("failure", ["empty", "raises"])
async def test_a_timed_out_task_still_reaches_the_owner_when_the_report_sends_nothing(make_app, monkeypatch, failure):
    app = make_app()
    app.client = Voice()

    async def perform(*args, **kwargs):
        if failure == "raises":
            raise RuntimeError("telegram is down")
        return executor.PerformResult()

    monkeypatch.setattr(executor, "perform", perform)
    await app.dispatch.report_desktop_task(failed_row())
    texts = [call[2] for call in app.bot.of("send", OWNER)]
    assert len(texts) == 1 and texts[0].startswith("Stopped:")
    assert "time limit" in texts[0]


async def test_the_report_is_logged_as_sent_only_when_something_was_delivered(make_app, monkeypatch):
    app = make_app()
    app.client = Voice()
    logged = []

    async def record(text):
        logged.append(text)

    monkeypatch.setattr(app.store, "record_owner_event", record)

    async def nothing(*args, **kwargs):
        return executor.PerformResult()

    monkeypatch.setattr(executor, "perform", nothing)
    await app.dispatch.report_desktop_task(failed_row(2))
    assert not any(text.startswith("Dom reported") for text in logged)
    assert any("result sent as plain text" in text for text in logged)


async def test_a_report_that_cannot_be_sent_at_all_is_logged_for_dom(make_app, monkeypatch):
    app = make_app()
    app.client = Voice()
    logged = []

    async def record(text):
        logged.append(text)

    monkeypatch.setattr(app.store, "record_owner_event", record)

    async def broken(*args, **kwargs):
        raise RuntimeError("telegram is down")

    monkeypatch.setattr(executor, "perform", broken)
    monkeypatch.setattr("dom.notice.send_notice", broken)
    await app.dispatch.report_desktop_task(failed_row(5))
    assert any("could not tell you" in text and f"#{failed_row(5)['public_id']}" in text for text in logged)
