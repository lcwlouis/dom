"""Desktop model failures have a cause and a receipt. They never repeat the task or send a second model prompt."""

import asyncio

import httpx
import pytest

import test_build_fixtures as fixtures
from dom import projects
from test_desktop_limits import INVALID, last_notice, run
from test_desktop_worker import call, worker_for
from tghelpers import OWNER


@pytest.mark.parametrize("error,reason", [
    (httpx.ReadTimeout, "model timed out"),
    (httpx.ConnectError, "model was unavailable"),
    (TimeoutError, "model timed out"),
])
async def test_model_stops_after_a_step(make_app, error, reason):
    async def stall():
        raise error("secret provider data")

    app = make_app()
    worker = await worker_for(app, call("read_page"), stall, call("finish", result="Success"), INVALID)
    _, row = await run(app, worker)
    assert row["status"] == "failed" and reason in row["error"]
    assert "1 step" in row["result"] and row["auto_extra_steps"] == 0
    assert reason in last_notice(app) and "secret provider data" not in str(row) + last_notice(app)
    assert len(app.client.requests) == 2


async def test_no_extension_or_wrap_up_when_waiting_for_first_model_call(make_app):
    async def stall():
        await asyncio.Future()

    app = make_app()
    worker = await worker_for(app, stall, call("finish", result="Success"), INVALID, work_seconds=0.5)
    _, row = await run(app, worker)
    assert row["status"] == "failed" and "time limit waiting for the first model reply" in row["error"]
    assert row["auto_extra_steps"] == 0 and len(app.client.requests) == 1
    assert "time limit waiting for the first model reply" in last_notice(app)


async def test_model_stall_keeps_independent_build_receipt(make_app, monkeypatch):
    complete = fixtures.Engine.complete
    extra = []

    async def before_finish(self, messages, tools, *, once=False):
        if len(self.queue) == 1:
            extra.append(once)
            raise httpx.ReadTimeout("private endpoint")
        return await complete(self, messages, tools, once=once)

    monkeypatch.setattr(fixtures.Engine, "complete", before_finish)
    row, receipt, _, app = await fixtures.run_fixture(make_app, "fix-the-bug")
    assert receipt and receipt["engine"] is None and receipt["outcome"] == "partial"
    assert projects.passed(receipt)["tests"] and not receipt.get("card")
    assert row["status"] == "failed" and row["outcome"] == "partial"
    assert (app.home.root / "projects" / "owner" / "fix-the-bug" / "calc.py").exists()
    assert "model timed out" in last_notice(app) and "private endpoint" not in str(app.bot.of("send", OWNER))
    assert extra == [False]


async def test_an_unfinished_model_claim_never_becomes_a_receipt(make_app):
    async def fail():
        raise httpx.ReadTimeout("private endpoint")

    app = make_app()
    worker = await worker_for(app, {"content": "I published it."}, fail, INVALID)
    _, row = await run(app, worker)
    assert "published" not in row["result"] + last_notice(app)


async def test_no_spending_room_still_returns_local_checks(make_app, monkeypatch):
    from dom.usage import ModelCallSkipped

    complete = fixtures.Engine.complete

    async def out_of_budget(self, messages, tools, *, once=False):
        if len(self.queue) == 1:
            raise ModelCallSkipped()
        return await complete(self, messages, tools, once=once)

    monkeypatch.setattr(fixtures.Engine, "complete", out_of_budget)
    row, receipt, _, _ = await fixtures.run_fixture(make_app, "fix-the-bug")
    assert row["status"] == "failed" and "cap" in row["error"]
    assert receipt and receipt["engine"] is None and row["outcome"] == receipt["outcome"] == "partial"
    assert projects.passed(receipt)["tests"] and not receipt.get("card")
