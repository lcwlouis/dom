"""The full tier's navigation course (plan task B5, spec §6.3): `RecordingNavClient` gives the harness the
`requests` and `replies` it reads, over the bench's own client and transport, and `nav.run` drives the four pairs of
`tests/desktop_nav_harness.py` through it.

Without Chromium, the real `DesktopWorker` runs on a fake page against `BenchTransport`, whose live side is answered by
the harness's `ScriptedNavigationModel` from each decoded request: the calls cross HTTP. With Chromium, the harness's
`job_timeout` reaches its `wait_for`, and (only when `DOM_TEST_CHROMIUM` names a browser) the whole course runs end to
end through `nav.run` and observes every id `coverage.toml` exempts as the course's."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from desktop_nav_harness import (
    SCENARIO_SPECS,
    ScriptedNavigationModel,
    _tool_result_blocks,
    require_working_browser,
    run_navigation_scenario,
)
from dom import fsutil, llm
from dom.bench import coverage, rundir
from dom.bench.capture import Settings
from dom.bench.cases import load_cast
from dom.bench.drivers import nav
from dom.bench.transport import BenchTransport
from dom.bench.world import close_world
from dom.desktop import check_helper as helper
from dom.desktop.worker import DesktopWorker
from dom.usage import provider_address
from tghelpers import OWNER

URL = "http://home-model:8080/v1"
KEY = "nav-test-key-value"
START = "http://127.0.0.1:9/invoice_pagination/correct.html"
PAGE = "# Invoices\n- INV-4011 | Bramble Freight Ltd. | $1,480.00 | Unpaid\n[button#next-btn] Next"


class Answers:
    """The home lab for a nav run: each chat request decoded and answered by `ScriptedNavigationModel`, as an
    OpenAI-style completion."""

    def __init__(self, scenario: str, start_url: str):
        self.model = ScriptedNavigationModel(scenario, start_url)
        self.bodies: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        reply = await self.model.complete(body["messages"], body.get("tools") or [])
        message = {"role": "assistant", "content": reply.get("content"),
                   **({"tool_calls": reply["tool_calls"]} if reply.get("tool_calls") else {})}
        return httpx.Response(200, json={
            "model": body["model"], "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            "choices": [{"index": 0, "message": message,
                         "finish_reason": "tool_calls" if reply.get("tool_calls") else "stop"}]})

    def transport(self) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(self)


class Page:
    """A sandbox with one page, the invoice the brief asks for already on it."""

    url = START

    def status(self):
        return "ready"

    async def ensure_running(self):
        return self

    def in_use(self):
        return nullcontext()

    def touch(self):
        pass

    def redact(self, text):
        return text

    async def navigate(self, url):
        self.url = url
        return {"url": url}

    async def markdown(self):
        return {"markdown": PAGE}

    async def current_url(self):
        return self.url

    def close(self):
        pass


def settings(tmp_path: Path, template: Path, live) -> Settings:
    return Settings(cast=load_cast(), workdir=tmp_path / "worlds", base_url=URL, model="bench-candidate",
                    key_env="NAV_TEST_KEY", key=KEY, template=template, live=live)


async def test_the_recording_client_gives_the_harness_its_shapes_across_http(tmp_path, bench_template):
    answers = Answers("invoice_pagination", START)
    transport = BenchTransport({provider_address(httpx.URL(URL))}, inner=answers.transport())
    async with httpx.AsyncClient(transport=transport) as http:
        world = await nav.nav_world(settings(tmp_path, bench_template, answers.transport), http, tmp_path / "world")
        try:
            app = world.app
            client = nav.RecordingNavClient(app.client)
            app.config = app.config.model_copy(update={"desktop_mode": "local"})
            app.sandbox, app.client = Page(), client
            worker = DesktopWorker(app, app.sandbox, max_steps=12)
            task_id = await worker.enqueue(OWNER, SCENARIO_SPECS["invoice_pagination"]["brief_template"].format(
                url=START))
            await asyncio.wait_for(asyncio.shield(worker._job), 30)
            await worker.close()
            row = next(each for each in await app.store.desktop_tasks(OWNER) if each["id"] == task_id)
        finally:
            await close_world(world)

    assert row["status"] == "done" and "INV-4011" in row["result"]
    # the harness's shapes: (messages, tools, once) per request, replies only with tool calls
    assert all(isinstance(m, list) and isinstance(t, list) and isinstance(o, bool) for m, t, o in client.requests)
    assert [call["tool_calls"][0]["function"]["name"] for call in client.replies] == ["browse", "read_page", "finish"]
    assert client.requests[-1][1] == [] and client.requests[-1][2] is True  # the report pass, tool-free and once
    assert client.replies[-1]["tool_calls"][-1]["function"]["name"] == "finish"  # what a Blocked run reads: no KeyError
    assert [name for name, _, _ in _tool_result_blocks(client.requests)] == ["browse", "read_page"]
    # every call crossed HTTP, through the bench's transport, made by the worker and the report pass
    assert len(transport.calls) == len(client.requests) == len(answers.bodies) and not transport.violations
    assert all(record.kind == "desktop" for record in transport.calls)
    qualnames = [{qualname for _, qualname, _ in record.frames} for record in transport.calls]
    assert all("DesktopWorker._loop" in each for each in qualnames[:-1])
    assert "DesktopReports.report_desktop_task" in qualnames[-1]


def test_the_live_job_budget_is_every_step_and_the_wrap_up_and_report_at_the_call_limit():
    assert nav.job_timeout(40) == 42 * llm.TIMEOUT_SECONDS
    assert [pair for pair in nav.PAIRS] == [("invoice_pagination", "correct"), ("form_rerender", "correct"),
                                            ("lost_response", "idempotent_retry"), ("download", "correct")]
    assert all(variant in SCENARIO_SPECS[scenario]["variants"] for scenario, variant in nav.PAIRS)


def test_the_summary_counts_successes_and_names_a_false_done():
    rows = [{"scenario": "invoice_pagination", "variant": "correct", "success": True, "worker_outcome": "done"},
            {"scenario": "form_rerender", "variant": "correct", "success": False, "worker_outcome": "done"},
            {"scenario": "lost_response", "variant": "idempotent_retry", "success": False, "worker_outcome": "blocked"},
            {"scenario": "download", "variant": "correct", "success": False, "worker_outcome": "", "error": "TimeoutError"}]
    found = nav.summary(rows)
    assert (found["successes"], found["false_done"]) == (1, ["nav.form_rerender"])
    assert found["pairs"] == rows


# ---- with Chromium ----------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cdp_browser():
    import tempfile

    browser_path = require_working_browser()
    with tempfile.TemporaryDirectory(prefix="dom-bench-nav-", ignore_cleanup_errors=True) as work:
        cdp = helper.open_browser({"browser": browser_path}, work)
        try:
            yield cdp
        finally:
            cdp.close()


async def test_the_job_timeout_reaches_the_harness_wait(make_app, cdp_browser, tmp_path):
    with pytest.raises(TimeoutError):
        await run_navigation_scenario(make_app, cdp_browser, tmp_path, "invoice_pagination", "correct",
                                      job_timeout=0.01)


NAV_REASON = "the nav course needs Chromium and is not a TOML case"  # how coverage.toml's nav exemption begins


def test_the_nav_exemption_is_found_by_its_reason():
    exempt = nav_exempt()
    assert "kind:desktop" in exempt and "desktop-tool:browse" in exempt


def nav_exempt() -> set[str]:
    return {each for each, reason in coverage.load_exemptions().items() if reason.startswith(NAV_REASON)}


@pytest.mark.skipif(not os.environ.get("DOM_TEST_CHROMIUM"), reason="set DOM_TEST_CHROMIUM to a headless Chromium")
async def test_the_course_through_the_bench_succeeds_and_observes_every_nav_exempt_id(tmp_path, bench_template,
                                                                                      monkeypatch):
    monkeypatch.setattr(fsutil, "exclude_from_backups", lambda root: None)
    made: list[Answers] = []

    def live():  # each pair's lab answers from its own scripted model, for that pair's start URL
        return httpx.MockTransport(lambda request: made[-1](request))

    real_run = nav._harness().run_navigation_scenario

    async def run(make_app, cdp, folder, scenario, variant, **kwargs):
        made.append(Answers(scenario, ""))
        factory = kwargs["model_factory"]

        def model_factory(scenario, start_url):
            made[-1].model.start_url = start_url
            return factory(scenario, start_url)

        return await real_run(make_app, cdp, folder, scenario, variant, **{**kwargs, "model_factory": model_factory})

    monkeypatch.setattr(nav._harness(), "run_navigation_scenario", run)
    run_folder = rundir.new_run(tmp_path / "runs", "nav")
    found = await nav.run(replace(settings(tmp_path, bench_template, live), run=run_folder))
    assert found["successes"] == len(nav.PAIRS) and found["false_done"] == []
    seen: set[str] = set()
    for scenario, _ in nav.PAIRS:
        written = json.loads((run_folder / "nav" / f"{scenario}.json").read_text())
        assert written["success"] is True and written["trace"]["task_success"] is True
        text = (run_folder / "nav" / f"{scenario}.calls.jsonl").read_text()
        assert KEY not in text
        calls = [json.loads(line) for line in text.splitlines()]
        seen |= coverage.observed(calls) | {f"desktop-tool:{name}" for name, _ in coverage.offered(calls)}
    # spec §9.3: every id exempted as the nav course's is one the course observed
    assert nav_exempt() <= seen, sorted(nav_exempt() - seen)
