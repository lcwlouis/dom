"""The navigation harness only gives up on a browser that never starts."""

import desktop_nav_harness as harness


def _probe_with(monkeypatch, answers):
    calls = []

    def works(path):
        calls.append(path)
        return answers[len(calls) - 1]

    monkeypatch.setattr(harness, "chromium", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(harness, "browser_works", works)
    harness.probe_browser.cache_clear()
    try:
        return harness.probe_browser(), calls
    finally:
        harness.probe_browser.cache_clear()


def test_one_slow_start_does_not_fail_the_module(monkeypatch):
    result, calls = _probe_with(monkeypatch, [(False, "checks"), (True, "")])
    assert result == (True, "")
    assert len(calls) == 2


def test_a_browser_that_never_starts_still_fails(monkeypatch):
    result, calls = _probe_with(monkeypatch, [(False, "checks")] * harness.PROBE_ATTEMPTS)
    assert result[0] is False and "checks" in result[1]
    assert len(calls) == harness.PROBE_ATTEMPTS


def test_no_browser_is_not_retried(monkeypatch):
    result, calls = _probe_with(monkeypatch, [(False, "no headless Chromium found")])
    assert result == (False, "no headless Chromium found")
    assert len(calls) == 1
