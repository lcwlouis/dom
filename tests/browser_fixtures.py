"""Fixtures shared by the navigation test modules: a module-scoped headless Chromium and a press spy."""

import tempfile

import pytest
from desktop_nav_harness import require_working_browser
from dom.desktop import check_helper as helper
from dom.desktop.worker import DesktopWorker


@pytest.fixture(scope="module")
def cdp_browser():
    browser_path = require_working_browser()
    with tempfile.TemporaryDirectory(prefix="dom-cdp-", ignore_cleanup_errors=True) as work:
        cdp = helper.open_browser({"browser": browser_path}, work)
        try:
            yield cdp
        finally:
            cdp.close()


@pytest.fixture
def pressed(monkeypatch):
    """What reached the browser, past every guard: (tool name, selector or key)."""
    sent = []
    tool = DesktopWorker._tool

    async def track(worker, client, name, args):
        if name in ("click", "press"):
            sent.append((name, args.get("selector_or_index", args.get("key"))))
        return await tool(worker, client, name, args)

    monkeypatch.setattr(DesktopWorker, "_tool", track)
    return sent
