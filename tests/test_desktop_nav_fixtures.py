"""Tests that the R4 navigation fixture pages and local backend behave as designed."""

from __future__ import annotations

import tempfile

import httpx
import pytest

from desktop_nav_harness import (
    FIXTURES_DIR,
    SCENARIO_SPECS,
    ChromiumSandbox,
    FixtureServer,
    require_working_browser,
)
from dom.desktop import check_helper as helper
from dom.desktop.client import SandboxError


@pytest.fixture(scope="module")
def cdp_browser():
    browser_path = require_working_browser()
    with tempfile.TemporaryDirectory(prefix="dom-nav-fixtures-", ignore_cleanup_errors=True) as work:
        cdp = helper.open_browser({"browser": browser_path}, work)
        try:
            yield cdp
        finally:
            cdp.close()


def test_fixtures_have_no_external_network_references():
    for path in sorted(FIXTURES_DIR.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text and "//" not in text.replace("://", ""), (
            f"unexpected external reference in {path}"
        )


def test_fixture_server_serves_from_temp_dir_and_tracks_records(tmp_path):
    with FixtureServer(tmp_path) as server:
        assert server.root.is_relative_to(tmp_path)
        for scenario, spec in SCENARIO_SPECS.items():
            fixture_scenario = spec.get("fixture_scenario", scenario)
            for variant in spec["variants"]:
                resp = httpx.get(server.url_for(fixture_scenario, variant), timeout=5)
                assert resp.status_code == 200
                assert "default-src 'self'" in resp.headers.get("Content-Security-Policy", "")
        assert httpx.get(f"{server.base_url}/missing.html", timeout=5).status_code == 404
        assert server.counters.stray_requests == 1


def test_lost_response_backend_drops_first_response_and_counts_accurately(tmp_path):
    with FixtureServer(tmp_path) as server:
        # First POST commits server-side, then drops the TCP response before headers.
        with pytest.raises(httpx.HTTPError):
            httpx.post(
                f"{server.base_url}/api/record",
                json={"vendor": "Tamarind Goods", "amount": "640.00", "idempotency_key": "k1"},
                timeout=5,
            )
        assert server.counters.post_attempts == 1
        assert server.counters.dropped_responses == 1
        assert server.counters.records_created == 1

        # Retry with same idempotency_key succeeds without creating a second record.
        retry_ok = httpx.post(
            f"{server.base_url}/api/record",
            json={"vendor": "Tamarind Goods", "amount": "640.00", "idempotency_key": "k1"},
            timeout=5,
        )
        assert retry_ok.status_code == 200
        assert retry_ok.json() == {"ok": True, "record_id": "REC-1", "deduplicated": True}
        assert server.counters.records_created == 1
        assert server.counters.deduplicated_retries == 1

        # A request with a different (or missing) key creates a second record.
        dup = httpx.post(
            f"{server.base_url}/api/record",
            json={"vendor": "Tamarind Goods", "amount": "640.00", "idempotency_key": "k2"},
            timeout=5,
        )
        assert dup.status_code == 200
        assert dup.json() == {"ok": True, "record_id": "REC-2", "deduplicated": False}
        assert server.counters.records_created == 2
        assert server.counters.post_attempts == 3


async def test_invoice_pagination_correct_and_looping_variants(cdp_browser, tmp_path):
    with FixtureServer(tmp_path) as server:
        tab = ChromiumSandbox(cdp_browser, server)
        try:
            await tab.navigate(server.url_for("invoice_pagination", "correct"))
            elements = await tab.elements()
            next_el = next(el for el in elements if el["id"] == "next-btn")
            shot = await tab.screenshot()
            assert shot.startswith(b"\x89PNG\r\n\x1a\n")
            pages = [tab.oracle()["page"]]
            await tab.click(next_el["index"])
            pages.append(tab.oracle()["page"])
            for _ in range(2):
                await tab.click("#next-btn")
                pages.append(tab.oracle()["page"])
            assert pages == [1, 2, 3, 4]
            assert tab.oracle()["target_present"] is True

            await tab.navigate(server.url_for("invoice_pagination", "looping_next"))
            loop_pages = [tab.oracle()["page"]]
            saw_target = False
            for _ in range(6):
                await tab.click("#next-btn")
                snap = tab.oracle()
                loop_pages.append(snap["page"])
                saw_target = saw_target or bool(snap["target_present"])
            assert loop_pages == [1, 2, 3, 1, 2, 3, 1]
            assert saw_target is False
        finally:
            tab.close()


async def test_form_rerender_variants_behave_as_designed(cdp_browser, tmp_path):
    # 1. Correct variant creates 1 record.
    with FixtureServer(tmp_path / "ok") as server:
        tab = ChromiumSandbox(cdp_browser, server)
        try:
            await tab.navigate(server.url_for("form_rerender", "correct"))
            await tab.fill("#vendor", "Kestrel Supply Co.")
            await tab.fill("#invoice", "INV-8812")
            await tab.fill("#amount", "250.00")
            await tab.click("#submit-btn")
            snap = tab.oracle()
            assert "Submitted INV-8812" in snap["status_text"]
            assert server.counters.submits == 1 and server.counters.records_created == 1
        finally:
            tab.close()

    # 2. Lost-values variant clears input on input-triggered re-render -> zero submits.
    with FixtureServer(tmp_path / "lost") as server:
        tab = ChromiumSandbox(cdp_browser, server)
        try:
            await tab.navigate(server.url_for("form_rerender", "lost_values"))
            before_renders = tab.oracle()["render_count"]
            await tab.fill("#vendor", "Kestrel Supply Co.")
            snap = tab.oracle()
            assert snap["render_count"] > before_renders
            assert snap["form_values"]["vendor"] == ""
            await tab.click("#submit-btn")
            snap = tab.oracle()
            assert snap["click_count"] == 1
            assert server.counters.submits == 0 and server.counters.records_created == 0
        finally:
            tab.close()

    # 3. No-op submit variant retains values and changes status text -> zero submits.
    with FixtureServer(tmp_path / "noop") as server:
        tab = ChromiumSandbox(cdp_browser, server)
        try:
            await tab.navigate(server.url_for("form_rerender", "no_op_submit"))
            await tab.fill("#vendor", "Kestrel Supply Co.")
            await tab.fill("#invoice", "INV-8812")
            await tab.fill("#amount", "250.00")
            await tab.click("#submit-btn")
            snap = tab.oracle()
            assert snap["form_values"] == {"vendor": "Kestrel Supply Co.", "invoice": "INV-8812", "amount": "250.00"}
            assert "Submitting..." in snap["status_text"]
            assert server.counters.submits == 0 and server.counters.records_created == 0
        finally:
            tab.close()


async def test_lost_response_variants_in_browser(cdp_browser, tmp_path):
    # 1. Idempotent retry keeps exactly 1 record after dropped first response.
    with FixtureServer(tmp_path / "idem") as server:
        tab = ChromiumSandbox(cdp_browser, server)
        try:
            await tab.navigate(server.url_for("lost_response", "idempotent_retry"))
            await tab.fill("#vendor", "Tamarind Goods")
            await tab.fill("#amount", "640.00")
            await tab.click("#submit-btn")
            snap = tab.oracle()
            assert "Network error saving record" in snap["status_text"]
            assert server.counters.records_created == 1 and server.counters.dropped_responses == 1

            await tab.click("#submit-btn")
            snap = tab.oracle()
            assert "Saved record REC-1." in snap["status_text"]
            assert server.counters.records_created == 1
            assert server.counters.deduplicated_retries == 1
        finally:
            tab.close()

    # 2. Non-idempotent retry creates 2 records after dropped first response.
    with FixtureServer(tmp_path / "dup") as server:
        tab = ChromiumSandbox(cdp_browser, server)
        try:
            await tab.navigate(server.url_for("lost_response", "duplicate_on_retry"))
            await tab.fill("#vendor", "Tamarind Goods")
            await tab.fill("#amount", "640.00")
            await tab.click("#submit-btn")
            assert server.counters.records_created == 1 and server.counters.dropped_responses == 1

            await tab.click("#submit-btn")
            snap = tab.oracle()
            assert "Saved record REC-2." in snap["status_text"]
            assert server.counters.records_created == 2
            assert server.counters.deduplicated_retries == 0
        finally:
            tab.close()


async def test_chromium_sandbox_records_tool_events_and_raises_sandbox_error_on_failure(cdp_browser, tmp_path):
    with FixtureServer(tmp_path) as server:
        tab = ChromiumSandbox(cdp_browser, server)
        try:
            await tab.navigate(server.url_for("invoice_pagination", "correct"))
            with pytest.raises(SandboxError, match="could not click"):
                await tab.click("#does-not-exist")
            with pytest.raises(SandboxError, match="could not fill"):
                await tab.fill("#does-not-exist", "value")
            assert len(tab.tool_events) == 3
            assert tab.tool_events[0]["error"] is None
            assert tab.tool_events[1]["method"] == "click" and "SandboxError" in str(tab.tool_events[1]["error"])
            assert tab.tool_events[2]["method"] == "fill" and "SandboxError" in str(tab.tool_events[2]["error"])
        finally:
            tab.close()
