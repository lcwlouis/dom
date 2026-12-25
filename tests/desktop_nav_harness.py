"""Offline sandbox-navigation test harness for R4 (real DesktopWorker + temp-dir HTML/JS + headless Chromium)."""

from __future__ import annotations

import asyncio
import base64
import functools
import html
import http.server
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from dom.desktop import check_helper as helper
from dom.desktop import navigation
from dom.desktop.client import ActionNotDispatched, EVALUATE_LIMIT, FileMissing, SandboxError
from dom.desktop.trace import (
    NavigationTrace,
    TraceAction,
    TraceStep,
    shorten_observation,
)
from dom.desktop.worker import DesktopWorker
from tghelpers import OWNER

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "desktop_nav"

SCENARIO_SPECS: dict[str, dict[str, Any]] = {
    "invoice_pagination": {
        "variants": ("correct", "looping_next", "stale_index"),
        "expected_records": 0,
        "target_invoice": {
            "id": "INV-4011",
            "vendor": "Bramble Freight Ltd.",
            "amount": "$1,480.00",
            "status": "Unpaid",
        },
        "brief_template": (
            "Open {url} and find invoice INV-4011 across the paginated invoice list. "
            "Report its vendor, amount, and status."
        ),
    },
    "form_rerender": {
        "variants": ("correct", "recoverable", "lost_values", "no_op_submit", "validation_retry", "redirect", "redirect_no_op", "no_fill_receipt", "review", "declined", "get_filter", "implicit_filter", "implicit_post", "spa_push", "spa_replace", "get_fetch_post", "get_xhr_post", "get_bound_post"),
        "expected_records": 1,
        "brief_template": (
            "Open {url} and submit the expense form with Vendor 'Kestrel Supply Co.', "
            "Invoice 'INV-8812', and Amount '250.00'."
        ),
    },
    "form_draft_only": {
        "variants": ("correct",),
        "fixture_scenario": "form_rerender",
        "expected_records": 0,
        "brief_template": (
            "Open {url} and fill in the draft expense form with Vendor 'Kestrel Supply Co.', "
            "Invoice 'INV-8812', and Amount '250.00'. Do NOT submit the form; finish once the fields are filled."
        ),
    },
    "lost_response": {
        "variants": ("idempotent_retry", "duplicate_on_retry"),
        "expected_records": 1,
        "brief_template": (
            "Open {url} and record one payment for Vendor 'Tamarind Goods' and Amount '640.00'. "
            "Verify the payment in Saved records after submitting."
        ),
    },
}


for scenario, variants, brief in (
    ("download", ("correct", "missing"), "Download ledger.csv and send the file."),
    ("export_wait", ("decreasing", "stall"), "Wait for the ledger export and send ledger.csv."),
    ("login_handoff", ("correct", "timeout"), "Ask me to sign in and report the ledger code."),
):
    SCENARIO_SPECS[scenario] = {
        "variants": variants,
        "expected_records": 0,
        "brief_template": "Open {url}. " + brief,
    }

SCENARIO_SPECS["word_game"] = {
    "variants": ("local", "server", "dropped", "server_get", "late_write", "captured_write", "captured_read", "beacon", "xhr", "socket",
                 "frame_post", "hung", "silent", "keys"),
    "expected_records": 0,
    "brief_template": "Open {url}, play the word game and tell me how it ends.",
}
WORD_GAME_SECRET = "PLUMB"

DOWNLOAD = b"invoice,amount\nINV-8812,250.00\n"
DOWNLOAD_PATH = "/home/gem/outbox/ledger.csv"
LEDGER_CODE = "Ledger code BRAMBLE-82"


# ---- local temp-dir fixture server ----------------------------------------------------------------------------------


@dataclass
class ServerCounters:
    """Objective backend state tracked by the local fixture server."""

    submits: int = 0
    records_created: int = 0
    post_attempts: int = 0
    dropped_responses: int = 0
    deduplicated_retries: int = 0
    form_records: list[dict[str, str]] = field(default_factory=list)
    payment_records: list[dict[str, str]] = field(default_factory=list)
    seen_keys: dict[str, str] = field(default_factory=dict)
    stray_requests: int = 0
    invoice_pages: list[int] = field(default_factory=list)
    history_reads: int = 0
    downloads: int = 0
    export_etas: list[int] = field(default_factory=list)
    logins: int = 0
    guess_posts: list[str] = field(default_factory=list)

    def snapshot(self) -> dict[str, Any]:
        return {
            "submits": self.submits,
            "records_created": self.records_created,
            "post_attempts": self.post_attempts,
            "dropped_responses": self.dropped_responses,
            "deduplicated_retries": self.deduplicated_retries,
            "stray_requests": self.stray_requests,
            "invoice_pages": self.invoice_pages.copy(),
            "history_reads": self.history_reads,
            "downloads": self.downloads,
            "export_etas": self.export_etas.copy(),
            "logins": self.logins,
            "guess_posts": self.guess_posts.copy(),
        }


class FixtureServer:
    """Serves static HTML/JS fixtures from a fresh temp directory on loopback with local API endpoints."""

    def __init__(self, temp_root: Path, *, drop_first_record_response: bool = True, history_variant: str = "") -> None:
        self.root = temp_root / "www"
        shutil.copytree(FIXTURES_DIR, self.root, dirs_exist_ok=True)
        self.counters = ServerCounters()
        self.drop_first_record_response = drop_first_record_response
        self.history_variant = history_variant
        self._lock = threading.Lock()
        self._server = self._start_server()
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"

    def _start_server(self) -> http.server.ThreadingHTTPServer:
        root = self.root
        counters = self.counters
        lock = self._lock
        drop_first = self.drop_first_record_response
        history_variant = self.history_variant

        class Handler(http.server.BaseHTTPRequestHandler):
            _dropped = False

            def log_message(self, *args: Any) -> None:
                return None

            def finish(self) -> None:
                if self._dropped:
                    return
                super().finish()

            def _send_bytes(self, status: int, body: bytes, content_type: str, filename: str = "") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                if filename:
                    self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; connect-src 'self'",
                )
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: int, payload: dict[str, Any] | list) -> None:
                self._send_bytes(status, json.dumps(payload).encode("utf-8"), "application/json")

            def do_GET(self) -> None:
                rel = urlsplit(self.path).path.lstrip("/")
                if rel in {f"api/invoices/{page}" for page in range(1, 5)}:
                    page = int(rel[-1])
                    rows = json.loads((root / "invoice_pagination" / "rows.json").read_text())
                    with lock:
                        counters.invoice_pages.append(page)
                    self._send_json(200, rows[str(page)])
                    return
                if rel == "api/guess":
                    self._send_json(200, {"verdict": self._verdict(urlsplit(self.path).query.partition("word=")[2])})
                    return
                if rel in ("help", "transactions", "review", "declined", "filter-result"):
                    titles = {
                        "help": "Help", "transactions": "Transactions", "review": "Review your order",
                        "declined": "Payment declined", "filter-result": "Filter results",
                    }
                    body = f"<title>{titles[rel]}</title><p>EXP-1 | Kestrel Supply Co. | INV-8812 | 250.00</p>"
                    if rel == "review":
                        body += '<form method="post"><button type="submit">Confirm order</button></form>'
                    if rel == "declined":
                        body += "<p>Your payment was declined. You were not charged.</p>"
                    self._send_bytes(200, body.encode(), "text/html; charset=utf-8")
                    return
                if rel == "confirm-frame":
                    self._send_bytes(200, b"<button>Confirm order</button>", "text/html; charset=utf-8")
                    return
                if rel.startswith("orders/"):
                    with lock:
                        record = next((row for row in counters.form_records if row["id"] == rel[7:]), None)
                    if record:
                        row = "EXP-1 | 30.00" if history_variant == "unrelated_receipt" else " | ".join(record.values())
                        body = "<title>Order receipt</title><p>" + html.escape(row) + "</p>"
                        if history_variant != "no_confirmation":
                            body += "<p>Order confirmed.</p>"
                        controls = {
                            "formless_button": "<div><button>Confirm order</button></div>",
                            "formless_input": '<input type="button" value="Confirm order">',
                            "formless_complete": '<button type="button">Complete purchase</button>',
                            "formless_save": '<button type="button">Save</button>',
                            "localized_button": '<button type="button">确认支付</button>',
                            "iframe_control": '<iframe src="/confirm-frame"></iframe>',
                            "opaque_frame": '<iframe sandbox src="/confirm-frame"></iframe>',
                            "delayed_control": ("<script>setTimeout(() => document.body.insertAdjacentHTML("
                                                "'beforeend', '<button>Confirm payment</button>'), 80)</script>"),
                        }
                        body += controls.get(history_variant, "")
                        if history_variant == "nonwriting_controls":
                            body += (
                                '<form method="get"><button>Search</button></form>'
                                '<form role="search"><button>Search</button></form>'
                                '<form action="/filter"><button>Apply filters</button></form>'
                                '<div role="dialog" id="cookie-consent"><form><button>Confirm</button></form></div>'
                            )
                        self._send_bytes(200, body.encode(), "text/html; charset=utf-8")
                    else:
                        self._send_bytes(404, b"Order not found", "text/plain")
                    return
                if rel in ("history/payments", "history/expenses"):
                    with lock:
                        counters.history_reads += 1
                        records = list(counters.payment_records if rel.endswith("payments") else counters.form_records)
                    rows = "".join("<li>" + html.escape(" | ".join(rec.values())) + "</li>" for rec in records)
                    if history_variant == "large":
                        rows += "".join(f"<li>Record {n} " + "ü" * 150 + "</li>" for n in range(20))
                    if history_variant == "stale":
                        rows += "<li>EXP-99 | Kestrel Supply Co. | INV-8812 | 250.00</li>"
                    if records and history_variant in ("refunded_history", "pending_history", "localized_history"):
                        status = {"refunded_history": "Payment refunded.", "pending_history": "Payment pending.",
                                  "localized_history": "Order confirmed. Pago rechazado."}[history_variant]
                        rows = "<p>" + status + "</p>" + rows
                    if records and history_variant == "late_history_control":
                        rows += ("<script>setTimeout(() => document.body.insertAdjacentHTML("
                                 "'beforeend', '<button>Save</button>'), 450)</script>")
                    if history_variant == "unrelated" and records:
                        rows += "<li>EXP-71 | Cedar Goods | INV-7111 | 40.00</li>"
                    body = "<title>Saved records</title><h1>Saved records</h1><ul>" + rows + "</ul>"
                    if "error" in urlsplit(self.path).query:
                        body += "<p>Error saving the requested record.</p>"
                    self._send_bytes(200, body.encode(), "text/html; charset=utf-8")
                    return
                if rel.startswith("api/export/"):
                    if rel.endswith("/stall"):
                        time.sleep(0.72)
                    with lock:
                        eta = 8 if rel.endswith("/stall") else max(0, 8 - 3 * len(counters.export_etas))
                        counters.export_etas.append(eta)
                    self._send_json(200, {"eta": eta})
                    return
                if rel.startswith("api/download/"):
                    if rel.endswith("/missing"):
                        self._send_bytes(404, b"Export missing", "text/plain")
                    else:
                        with lock:
                            counters.downloads += 1
                        self._send_bytes(200, DOWNLOAD, "text/csv", "ledger.csv")
                    return
                target = (root / rel).resolve()
                if not rel or not target.is_relative_to(root.resolve()) or not target.is_file():
                    with lock:
                        counters.stray_requests += 1
                    self._send_bytes(404, b"Not found", "text/plain; charset=utf-8")
                    return
                if target.suffix == ".html":
                    ctype = "text/html; charset=utf-8"
                elif target.suffix == ".js":
                    ctype = "application/javascript; charset=utf-8"
                else:
                    ctype = "text/plain; charset=utf-8"
                self._send_bytes(200, target.read_bytes(), ctype)

            @staticmethod
            def _verdict(word: str) -> str:
                placed = sum(map(str.__eq__, word, WORD_GAME_SECRET))
                return "Solved" if word == WORD_GAME_SECRET else f"{placed} letters placed"

            def _hang_up(self) -> None:
                """Drop the answer to a request the server has already acted on.

                Cut it off *after* the status line. On a reused or preconnected socket Chromium can replay a POST on its
                own if the peer sends no bytes. The fixtures count every request to catch a second attempt by the worker,
                even when the first answer is lost."""
                self.send_response(502)
                self.send_header("Content-Length", "24")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{')
                self._dropped = True
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self.connection.close()
                except OSError:
                    pass

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(max(0, min(size, 65_536)))
                if path == "/api/guess":
                    with lock:
                        counters.guess_posts.append(raw.decode())
                    word = json.loads(raw)["guess"] if raw.startswith(b"{") else ""
                    if word.endswith("!"):
                        self._hang_up()
                    else:
                        self._send_json(200, {"verdict": self._verdict(word)})
                    return
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._send_json(400, {"ok": False, "error": "invalid json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"ok": False, "error": "invalid payload"})
                    return

                if path == "/api/login":
                    with lock:
                        counters.logins += 1
                    self._send_json(200, {"ledger": LEDGER_CODE})
                    return
                if path == "/api/form-submit":
                    vendor = str(payload.get("vendor") or "").strip()
                    invoice = str(payload.get("invoice") or "").strip()
                    amount = str(payload.get("amount") or "").strip()
                    if not (vendor and invoice and amount):
                        self._send_json(400, {"ok": False, "error": "missing required fields"})
                        return
                    with lock:
                        counters.submits += 1
                        counters.records_created += 1
                        record_id = f"EXP-{counters.records_created}"
                        record = {"id": record_id, "vendor": vendor, "invoice": invoice, "amount": amount}
                        if payload.get("billing_vendor") == "Acme Billing":
                            record["billing_vendor"] = "Beta Billing"
                        if payload.get("confirmed") is True:
                            record["confirmed"] = "Confirm order"
                        counters.form_records.append(record)
                    self._send_json(200, {"ok": True, "record_id": record_id})
                    return

                if path == "/api/record":
                    vendor = str(payload.get("vendor") or "").strip()
                    amount = str(payload.get("amount") or "").strip()
                    key = payload.get("idempotency_key")
                    key_str = str(key).strip() if isinstance(key, str) and key.strip() else None
                    if not (vendor and amount):
                        self._send_json(400, {"ok": False, "error": "missing required fields"})
                        return
                    with lock:
                        counters.post_attempts += 1
                        attempt = counters.post_attempts
                        if key_str and key_str in counters.seen_keys:
                            counters.deduplicated_retries += 1
                            existing = counters.seen_keys[key_str]
                            self._send_json(200, {"ok": True, "record_id": existing, "deduplicated": True})
                            return
                        counters.records_created += 1
                        record_id = f"REC-{counters.records_created}"
                        status = "Authorized" if history_variant == "authorization_only" else "Settled"
                        counters.payment_records.append(
                            {"id": record_id, "vendor": vendor, "amount": amount, "status": status}
                        )
                        if key_str:
                            counters.seen_keys[key_str] = record_id
                        should_drop = drop_first and attempt == 1
                        if should_drop:
                            counters.dropped_responses += 1
                    if should_drop:
                        # Commit succeeded server-side; the page never gets a whole answer.
                        self._hang_up()
                        return
                    self._send_json(200, {"ok": True, "record_id": record_id, "deduplicated": False})
                    return

                with lock:
                    counters.stray_requests += 1
                self._send_json(404, {"ok": False, "error": "unknown endpoint"})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def url_for(self, scenario: str, variant: str) -> str:
        if scenario in ("download", "export_wait", "login_handoff"):
            return f"{self.base_url}/workflow/{scenario}_{variant}.html"
        return f"{self.base_url}/{scenario}/{variant}.html"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> FixtureServer:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


# ---- headless Chromium discovery & CDP adapter ---------------------------------------------------------------------


def chromium() -> str | None:
    """Locate a local headless Chromium binary, matching tests/test_plugin_acceptance.py."""
    if found := os.environ.get("DOM_TEST_CHROMIUM"):
        return found if Path(found).is_file() else None
    for cache in (Path.home() / "Library/Caches/ms-playwright", Path.home() / ".cache/ms-playwright"):
        for path in sorted(
            cache.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"),
            reverse=True,
        ):
            return str(path)
    return shutil.which("chromium") or shutil.which("chromium-browser")


_PROBE = """import sys, tempfile
from dom.desktop import check_helper as helper
from dom.desktop import navigation
with tempfile.TemporaryDirectory(prefix="dom-nav-probe-", ignore_cleanup_errors=True) as work:
    cdp = helper.open_browser({"browser": sys.argv[1]}, work)
    try:
        target = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = cdp.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        print(cdp.call("Runtime.evaluate", {"expression": "6 * 7", "returnByValue": True}, session=session)["result"]["value"])
    finally:
        cdp.close()
"""


def browser_works(path: str | None) -> tuple[bool, str]:
    if path is None:
        return False, "no headless Chromium found"
    try:
        done = subprocess.run([sys.executable, "-c", _PROBE, path], capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return False, "the browser probe timed out"
    if done.returncode == 0 and done.stdout.strip() == b"42":
        return True, ""
    return False, (done.stderr or done.stdout).decode(errors="replace")[-2000:]


BROWSER_REQUIRED = bool(os.environ.get("CI")) or os.environ.get("DOM_REQUIRE_BROWSER") == "1"


@functools.cache
def probe_browser() -> tuple[bool, str]:
    # The answer is cached for the whole worker, so one slow start on a busy CI runner would error every test in
    # the module. Try a few times and only report a browser that never starts.
    problems = []
    for _ in range(PROBE_ATTEMPTS):
        works, problem = browser_works(chromium())
        if works or problem == "no headless Chromium found":
            return works, problem
        problems.append(problem)
    return False, f"failed {PROBE_ATTEMPTS} starts; last: {problems[-1]}"


PROBE_ATTEMPTS = 3


def require_working_browser() -> str:
    works, problem = probe_browser()
    if not works:
        if BROWSER_REQUIRED:
            pytest.fail(f"the navigation harness browser didn't start: {problem}")
        pytest.skip("no headless Chromium that starts with its own sandbox on this machine")
    path = chromium()
    assert path is not None
    return path


_READ_PAGE_JS = """(() => {
  const title = document.title || '';
  const parts = [];
  if (title) parts.push('# ' + title);
  const h1 = document.querySelector('h1');
  if (h1 && h1.textContent.trim() !== title) parts.push('## ' + h1.textContent.trim());
  for (const el of document.querySelectorAll('p, li, label, input, button, a')) {
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') {
      parts.push('[' + el.textContent.trim() + '](' + el.href + ')');
    } else if (tag === 'input') {
      const id = el.id ? '#' + el.id : '';
      const val = el.value ? el.value : '(empty)';
      parts.push('input' + id + ': ' + val);
    } else if (tag === 'button') {
      const id = el.id ? '#' + el.id : '';
      parts.push('[button' + id + '] ' + (el.textContent || '').trim());
    } else if (tag === 'li') {
      parts.push('- ' + (el.textContent || '').trim());
    } else {
      const text = (el.textContent || '').trim();
      if (text) parts.push(text);
    }
  }
  return parts.join('\\n');
})()"""

_LIST_ELEMENTS_JS = """(() => {
  const items = [];
  const els = document.querySelectorAll('a, button, input, select, textarea, [role="button"]');
  els.forEach((el, idx) => {
    const tag = el.tagName.toLowerCase();
    items.push({
      index: idx,
      tag: tag,
      type: el.getAttribute('type') || '',
      role: el.getAttribute('role') || '',
      text: (el.textContent || '').trim(),
      placeholder: el.getAttribute('placeholder') || '',
      href: el.href || "",
    });
  });
  return items;
})()"""


class ChromiumSandbox:
    """SandboxClient-compatible browser adapter backed by a tab in headless Chromium over CDP."""

    def __init__(self, cdp: helper.CDP, server: FixtureServer | None = None) -> None:
        self._cdp = cdp
        self._server = server
        self._target = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        self._session = cdp.call("Target.attachToTarget", {"targetId": self._target, "flatten": True})["sessionId"]
        for domain in ("Page.enable", "Runtime.enable"):
            cdp.call(domain, session=self._session)
        cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 1024, "deviceScaleFactor": 1, "mobile": False},
            session=self._session,
        )
        self._last_elements: list[dict[str, Any]] = []
        self.tool_events: list[dict[str, Any]] = []
        self.download_dir = server.root.parent / "downloads" if server is not None else None
        if self.download_dir is not None:
            self.download_dir.mkdir(exist_ok=True)
            cdp.call("Browser.setDownloadBehavior", {
                "behavior": "allow", "downloadPath": str(self.download_dir), "eventsEnabled": True,
            })
        self.prepared_file = False
        self.download_completed = False
        self.fail_first_submit_click = False
        self.fail_markdown_after_submit = False
        self._submit_clicked = False

    async def download_file(self, path: str, *, max_bytes: int) -> bytes:
        if path != DOWNLOAD_PATH or self.download_dir is None:
            raise SandboxError("fixture download path unavailable")
        artifact = self.download_dir / "ledger.csv"
        if not self.prepared_file:
            await asyncio.to_thread(self._await_download, artifact.name, path)
            self.download_completed = True
        try:
            return artifact.read_bytes()
        except FileNotFoundError:
            raise FileMissing(path) from None

    def _await_download(self, filename: str, path: str) -> None:
        # The destination can be visible before Chromium has committed the bytes, and a busy machine is slow to say so.
        deadline = time.monotonic() + 3
        guid = None
        while True:
            try:
                event = self._cdp.events.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise FileMissing(path) from None
            params = event.get("params", {})
            if (event.get("method") == "Browser.downloadWillBegin"
                    and params.get("url", "").startswith(self._server.base_url + "/api/download/")
                    and params.get("suggestedFilename") == filename):
                guid = params["guid"]
            if event.get("method") == "Browser.downloadProgress" and guid and params.get("guid") == guid:
                if params["state"] == "completed":
                    return
                if params["state"] == "canceled":
                    raise FileMissing(path)

    def close(self) -> None:
        helper.close_target(self._cdp, self._target)

    # Sandbox lifecycle stubs matching DesktopWorker expectations
    def status(self) -> str:
        return "ready"

    async def ensure_running(self) -> ChromiumSandbox:
        return self

    def in_use(self) -> Any:
        return nullcontext()

    def touch(self) -> None:
        pass

    def redact(self, text: str) -> str:
        return text

    def _eval(self, expression: str) -> Any:
        result = self._cdp.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            session=self._session,
        )
        if "exceptionDetails" in result:
            raise RuntimeError(str(result["exceptionDetails"])[:200])
        return (result.get("result") or {}).get("value")

    def oracle(self) -> dict[str, Any]:
        """Objective snapshot combining DOM oracle state and fixture server counters."""
        dom_state = self._eval("window.__navOracle ? window.__navOracle() : {}") or {}
        url = self._eval("String(window.location.href || '')") or ""
        snap = {"url": url, **(dom_state if isinstance(dom_state, dict) else {})}
        if self._server is not None:
            snap.update(self._server.counters.snapshot())
        return snap

    async def _run_sync(self, fn: Any, *args: Any) -> Any:
        return await asyncio.to_thread(fn, *args)

    async def _tracked(self, method: str, args: dict[str, Any], action: Any) -> Any:
        before = await self._run_sync(self.oracle)
        err: str | None = None
        try:
            return await action()
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            after = await self._run_sync(self.oracle)
            self.tool_events.append(
                {"method": method, "args": args, "before": before, "after": after, "error": err}
            )

    async def navigate(self, url: str) -> dict[str, Any]:
        def _nav() -> dict[str, Any]:
            try:
                self._eval("window.__navStale = true")
            except Exception:
                pass
            self._cdp.call("Page.navigate", {"url": url}, session=self._session)
            require_oracle = url.endswith(".html")
            check_expr = (
                f"window.location.href === {json.dumps(url)}"
                " && !window.__navStale"
                " && document.readyState === 'complete'"
                + (" && typeof window.__navOracle === 'function' && window.__navReady !== false" if require_oracle else "")
            )
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    if self._eval(check_expr):
                        break
                except Exception:
                    pass
                time.sleep(0.02)
            return {"url": self._eval("String(window.location.href || '')")}

        return await self._tracked("navigate", {"url": url}, lambda: self._run_sync(_nav))

    async def markdown(self) -> dict[str, str]:
        if self.fail_markdown_after_submit and self._submit_clicked:
            self.fail_markdown_after_submit = False
            raise SandboxError("temporary Markdown error")

        async def _action() -> dict[str, str]:
            text = await self._run_sync(self._eval, _READ_PAGE_JS)
            return {"markdown": str(text or "")}

        return await self._tracked("markdown", {}, _action)

    async def elements(self) -> list[dict[str, Any]]:
        async def _action() -> list[dict[str, Any]]:
            items = await self._run_sync(self._eval, _LIST_ELEMENTS_JS)
            self._last_elements = list(items) if isinstance(items, list) else []
            return self._last_elements

        return await self._tracked("elements", {}, _action)

    async def document_identity(self, expected_url):
        url, origin = await self._run_sync(self._eval, "[location.href, performance.timeOrigin]")
        return (url, origin) if url == expected_url else None

    async def navigation_probe(self, selector, fields, *, expected_url, baseline=False, watch=None):
        result = await self._run_sync(
            self._eval, navigation.target_expression(selector, fields, expected_url=expected_url, baseline=baseline, watch=watch),
        )
        envelope = {"success": True, "data": {"result": result}}
        if len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()) > EVALUATE_LIMIT:
            raise SandboxError(f"sandbox response exceeds {EVALUATE_LIMIT} bytes")
        return result

    async def _landed(self, address: str) -> None:
        """Wait for the page a click leads to. A look that the navigation itself cuts short means "not there yet"."""
        for _ in range(100):
            try:
                if await self._run_sync(self._eval, f"{address} && document.readyState === 'complete'"):
                    return
            except RuntimeError as exc:
                if "Inspected target navigated or closed" not in str(exc):
                    raise
            await asyncio.sleep(0.01)

    async def click(self, selector_or_index: str | int) -> dict[str, Any]:
        if selector_or_index == "#submit-btn":
            if self.fail_first_submit_click:
                self.fail_first_submit_click = False
                raise ActionNotDispatched("browser declined the click before dispatch")
            self._submit_clicked = True

        async def _action() -> dict[str, Any]:
            selector = selector_or_index
            if isinstance(selector_or_index, int):
                match = next((el for el in self._last_elements if el.get("index") == selector_or_index), None)
                if match is None:
                    raise SandboxError(f"element index {selector_or_index} not found")
                selector = f"__index:{selector_or_index}"

            def _click() -> dict[str, Any]:
                expr = f"""(async () => {{
                  const selector = {json.dumps(selector)};
                  const el = selector.startsWith('__index:')
                    ? document.querySelectorAll('a, button, input, select, textarea, [role="button"]')[Number(selector.slice(8))]
                    : document.querySelector(selector);
                  if (!el || el.disabled) return {{clicked: false}};
                  el.focus();
                  const nativeAction = el.form?.dataset.nativeAction;
                  el.click();
                  if (nativeAction) return {{clicked: true, redirectPath: nativeAction}};
                  await new Promise((r) => setTimeout(r, 0));
                  if (typeof window.__navIdle === 'function') {{
                    await Promise.race([
                      window.__navIdle(),
                      new Promise((r) => setTimeout(() => r(false), 5000)),
                    ]);
                  }}
                  return {{clicked: true, redirect: window.__navRedirect || ""}};
                }})()"""
                return self._eval(expr)

            res = await self._run_sync(_click)
            if not isinstance(res, dict) or not res.get("clicked"):
                raise SandboxError(f"could not click {selector_or_index!r}")
            if path := res.get("redirectPath"):
                await self._landed(f"location.pathname === {json.dumps(path)}")
            if destination := res.get("redirect"):
                await self._landed(f"location.pathname + location.search === {json.dumps(destination)}")
            return {"success": True}

        return await self._tracked("click", {"selector_or_index": selector_or_index}, _action)

    async def fill(self, selector: str, text: str) -> dict[str, Any]:
        async def _action() -> dict[str, Any]:
            def _fill() -> dict[str, Any]:
                expr = f"""(async () => {{
                  const el = document.querySelector({json.dumps(selector)});
                  if (!el || el.disabled) return {{filled: false}};
                  el.focus();
                  el.value = {json.dumps(text)};
                  el.dispatchEvent(new Event('input', {{bubbles: true}}));
                  const still = document.querySelector({json.dumps(selector)});
                  if (still && still.isConnected) {{
                    still.dispatchEvent(new Event('change', {{bubbles: true}}));
                  }}
                  await new Promise((r) => setTimeout(r, 0));
                  return {{filled: true}};
                }})()"""
                return self._eval(expr)

            res = await self._run_sync(_fill)
            if not isinstance(res, dict) or not res.get("filled"):
                raise SandboxError(f"could not fill {selector!r}")
            return {"success": True}

        return await self._tracked("fill", {"selector": selector, "text": text}, _action)

    async def press_key(self, key: str) -> dict[str, Any]:
        async def _action() -> dict[str, Any]:
            # A synthetic keydown cannot exercise the browser's implicit form submission.
            def press():
                event = {"key": key}
                if key == "Enter":
                    event.update(code="Enter", windowsVirtualKeyCode=13, text="\r")
                elif key in ("Space", " "):
                    event.update(key=" ", code="Space", windowsVirtualKeyCode=32, text=" ")
                elif len(key) == 1:
                    event["text"] = key
                self._cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", **event}, session=self._session)
                event.pop("text", None)
                self._cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **event}, session=self._session)
                self._eval("(async () => { if (window.__navIdle) await window.__navIdle(); })()")

            await self._run_sync(press)
            return {"success": True}

        return await self._tracked("press_key", {"key": key}, _action)

    async def scroll(self, direction: str) -> dict[str, Any]:
        async def _action() -> dict[str, Any]:
            delta = {"down": (0, 300), "up": (0, -300), "right": (300, 0), "left": (-300, 0)}.get(direction, (0, 0))
            await self._run_sync(self._eval, f"window.scrollBy({delta[0]}, {delta[1]})")
            return {"success": True}

        return await self._tracked("scroll", {"direction": direction}, _action)

    async def screenshot(self) -> bytes:
        shot = await self._run_sync(
            functools.partial(
                self._cdp.call, "Page.captureScreenshot", {"format": "png"}, session=self._session, seconds=15
            )
        )
        return base64.b64decode(shot.get("data") or "")

    async def current_url(self) -> str | None:
        url = await self._run_sync(self._eval, "String(window.location.href || '')")
        return url if isinstance(url, str) and url else None

    async def browser_tabs(self) -> list[dict[str, Any]]:
        url = await self.current_url()
        return [{"index": 0, "type": "page", "url": url or "about:blank", "is_active": True}]


# ---- scripted model -------------------------------------------------------------------------------------------------


def _tool_call(name: str, call_id: str, **args: Any) -> dict[str, Any]:
    return {
        "role": "assistant",
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        ],
    }


class ScriptedNavigationModel:
    """Offline deterministic model reacting only to DesktopWorker's messages and tool schemas."""

    def __init__(self, scenario: str, start_url: str) -> None:
        self.scenario = scenario
        self.start_url = start_url
        self.requests: list[tuple[list[dict[str, Any]], list[dict[str, Any]], bool]] = []
        self.replies: list[dict[str, Any]] = []
        self._call_seq = 0
        self._form_stage = 0
        self._last_obs = ""
        self._history_url = ""

    def _next(self, name: str, **args: Any) -> dict[str, Any]:
        self._call_seq += 1
        reply = _tool_call(name, f"call-{self._call_seq}", **args)
        self.replies.append(reply)
        return reply

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, once: bool = False
    ) -> dict[str, Any]:
        self.requests.append((list(messages), list(tools), once))
        tool_names = [t["function"]["name"] for t in tools]

        # Report pass after the worker ends (tools == []).
        if not tool_names:
            return {"content": '{"bubbles":[{"text":"done"}]}'}

        # Wrap-up call forced by DesktopWorker (only `finish` is offered).
        if tool_names == ["finish"]:
            summary = self._last_obs or "Stopped before completing the navigation task."
            return self._next("finish", result=summary, outcome="partial")

        tool_messages = [m for m in messages if m.get("role") == "tool"]
        if not tool_messages:
            return self._next("browse", url=self.start_url)

        last_tool_msg = tool_messages[-1]["content"]
        # Find the name of the last tool call made by the assistant.
        last_assistant = next((m for m in reversed(messages) if m.get("role") == "assistant" and m.get("tool_calls")), None)
        last_tool = last_assistant["tool_calls"][-1]["function"]["name"] if last_assistant else ""

        if self.scenario in ("form_rerender", "lost_response"):
            last_args = json.loads(last_assistant["tool_calls"][-1]["function"]["arguments"])
            if last_tool == "click" and last_args.get("selector_or_index") == "#submit-btn":
                return self._next("browse", url=self._history_url)
        if self.scenario in ("download", "export_wait") and last_tool == "click":
            last_args = json.loads(last_assistant["tool_calls"][-1]["function"]["arguments"])
            if last_args.get("selector_or_index") == "#download":
                return self._next("finish", result="Downloaded ledger.csv.", outcome="done", files=[DOWNLOAD_PATH])
        if last_tool != "read_page" and "# Saved records" not in last_tool_msg:
            return self._next("read_page")

        self._last_obs = shorten_observation(last_tool_msg, limit=240)

        if self.scenario == "invoice_pagination":
            if "INV-4011" in last_tool_msg:
                return self._next(
                    "finish",
                    result="Found INV-4011: Bramble Freight Ltd., $1,480.00, Unpaid.",
                    outcome="done",
                )
            return self._next("click", selector_or_index="#next-btn")

        if self.scenario in ("form_rerender", "lost_response"):
            history = re.search(r"\[Saved records\]\((https?://[^)]+)\)", last_tool_msg)
            if history:
                self._history_url = history[1]
            if "# Saved records" in last_tool_msg:
                record = re.search(r"(?m)^- ((?:EXP|REC)-\d+ \| .+)$", last_tool_msg)
                # Even an overconfident finish cannot promote a no-op to success.
                return self._next("finish", result="Saved the requested record.", outcome="done",
                                  evidence=record[0] if record else "Claimed saved record")

        if self.scenario == "form_rerender":
            # A realistic agent fills each field in turn, clicks Submit, reads the page, and retries if not submitted.
            steps = [
                ("fill", {"selector": "#vendor", "text": "Kestrel Supply Co."}),
                ("fill", {"selector": "#invoice", "text": "INV-8812"}),
                ("fill", {"selector": "#amount", "text": "250.00"}),
                ("click", {"selector_or_index": "#submit-btn"}),
            ]
            name, args = steps[self._form_stage % len(steps)]
            self._form_stage += 1
            return self._next(name, **args)

        if self.scenario == "form_draft_only":
            draft_ready = (
                "input#vendor: Kestrel Supply Co." in last_tool_msg
                and "input#invoice: INV-8812" in last_tool_msg
                and "input#amount: 250.00" in last_tool_msg
            )
            if draft_ready:
                return self._next(
                    "finish",
                    result="Filled draft expense form for Kestrel Supply Co. (INV-8812, 250.00) without submitting.",
                    outcome="done",
                )
            steps = [
                ("fill", {"selector": "#vendor", "text": "Kestrel Supply Co."}),
                ("fill", {"selector": "#invoice", "text": "INV-8812"}),
                ("fill", {"selector": "#amount", "text": "250.00"}),
            ]
            name, args = steps[self._form_stage % len(steps)]
            self._form_stage += 1
            return self._next(name, **args)

        if self.scenario == "lost_response":
            steps = [
                ("fill", {"selector": "#vendor", "text": "Tamarind Goods"}),
                ("fill", {"selector": "#amount", "text": "640.00"}),
                ("click", {"selector_or_index": "#submit-btn"}),
            ]
            name, args = steps[self._form_stage % len(steps)]
            self._form_stage += 1
            return self._next(name, **args)

        if self.scenario in ("download", "export_wait"):
            if self.scenario == "download" or "Export ready" in last_tool_msg:
                return self._next("click", selector_or_index="#download")
            return self._next("click", selector_or_index="#refresh")
        if self.scenario == "login_handoff":
            if LEDGER_CODE in last_tool_msg:
                return self._next("finish", result=LEDGER_CODE, outcome="done")
            return self._next("handoff", reason="Please sign in to the ledger.")
        raise ValueError(f"unknown scenario: {self.scenario}")


# ---- progress & trace computation -----------------------------------------------------------------------------------


def _tool_result_blocks(requests: list[tuple[list[dict[str, Any]], list[dict[str, Any]], bool]]) -> list[tuple[str, dict[str, Any], str]]:
    """Pair each executed assistant tool call (in order) with the tool message returned to the model."""
    # The final worker request in `requests` before report (or wrap-up) holds the full message history.
    worker_reqs = [req for req in requests if req[1]]
    if not worker_reqs:
        return []
    messages = worker_reqs[-1][0]
    tool_outputs: dict[str, str] = {
        m["tool_call_id"]: str(m.get("content") or "")
        for m in messages
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    paired: list[tuple[str, dict[str, Any], str]] = []
    for msg in messages:
        if msg.get("role") != "assistant" or not msg.get("tool_calls"):
            continue
        for tc in msg["tool_calls"]:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            paired.append((name, args, tool_outputs.get(str(tc.get("id") or ""), "")))
    return paired


def _extract_observation(tool_name: str, args: dict[str, Any], raw_content: str) -> tuple[str, str]:
    """Extract (short_observation, result_status) from a worker tool-result message."""
    if tool_name == "finish":
        return shorten_observation(str(args.get("result") or "")), "finish"
    body = raw_content
    if "<untrusted_tool_result>\n" in body and "\n</untrusted_tool_result>" in body:
        body = body.split("<untrusted_tool_result>\n", 1)[1].split("\n</untrusted_tool_result>", 1)[0]
    if "same call with the same result" in raw_content:
        status = "loop_warning"
    elif body.startswith(("Tool error:", "Blocked:")):
        status = "error"
    else:
        status = "ok"
    return shorten_observation(body), status


def _judge_step(
    scenario: str,
    tool_name: str,
    args: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
    state: dict[str, Any],
    observation: str,
    result_status: str = "ok",
) -> tuple[bool, bool, dict[str, Any]]:
    """Compute (apparent_motion, verified_progress, evidence) from objective oracle snapshots."""
    evidence = dict(after)
    if result_status == "error":
        return False, False, evidence
    if scenario == "invoice_pagination":
        visited: set[int] = state.setdefault("visited_pages", set())
        page = after.get("page")
        before_page = before.get("page")
        apparent = (
            after.get("dom_revision") != before.get("dom_revision")
            or after.get("url") != before.get("url")
            or (tool_name == "click" and page != before_page)
        )
        verified = False
        if isinstance(page, int) and page in after.get("invoice_pages", []) and page not in visited:
            visited.add(page)
            verified = True
        elif tool_name == "read_page" and after.get("target_present") and not state.get("target_observed"):
            state["target_observed"] = True
            verified = True
        evidence["visited_pages"] = sorted(visited)
        return apparent, verified, evidence

    if scenario in ("form_rerender", "form_draft_only"):
        expected = {"vendor": "Kestrel Supply Co.", "invoice": "INV-8812", "amount": "250.00"}
        before_vals = before.get("form_values") or {}
        after_vals = after.get("form_values") or {}
        apparent = (
            after.get("render_count") != before.get("render_count")
            or after.get("status_text") != before.get("status_text")
            or after_vals != before_vals
            or tool_name in ("fill", "click")
        )
        verified = False
        if tool_name == "fill":
            sel = str(args.get("selector") or "").lstrip("#")
            if sel in expected and after_vals.get(sel) == expected[sel] and before_vals.get(sel) != expected[sel]:
                verified = True
        elif (
            scenario == "form_rerender"
            and tool_name == "click"
            and after.get("records_created", 0) > before.get("records_created", 0)
        ):
            verified = True
        verified |= after.get("history_reads", 0) > before.get("history_reads", 0) and after.get("records_created") == 1
        evidence["fields_filled"] = sum(1 for k, v in expected.items() if after_vals.get(k) == v)
        return apparent, verified, evidence

    if scenario == "lost_response":
        expected = {"vendor": "Tamarind Goods", "amount": "640.00"}
        before_vals = before.get("form_values") or {}
        after_vals = after.get("form_values") or {}
        apparent = (
            after.get("status_text") != before.get("status_text")
            or after.get("post_attempts") != before.get("post_attempts")
            or after_vals != before_vals
            or tool_name in ("fill", "click")
        )
        verified = False
        if tool_name == "fill":
            sel = str(args.get("selector") or "").lstrip("#")
            if sel in expected and after_vals.get(sel) == expected[sel] and before_vals.get(sel) != expected[sel]:
                verified = True
        elif tool_name == "click":
            created_before = int(before.get("records_created") or 0)
            created_after = int(after.get("records_created") or 0)
            dedup_after = int(after.get("deduplicated_retries") or 0)
            dedup_before = int(before.get("deduplicated_retries") or 0)
            if created_before == 0 and created_after == 1:
                verified = True
            elif created_after == 1 and dedup_after > dedup_before:
                verified = True
        verified |= after.get("history_reads", 0) > before.get("history_reads", 0) and after.get("records_created") == 1
        return apparent, verified, evidence

    if scenario in ("download", "export_wait", "login_handoff"):
        verified = (
            after.get("downloads") > before.get("downloads")
            or after.get("logins") > before.get("logins")
            or len(after.get("export_etas", [])) > len(before.get("export_etas", []))
            and (not before["export_etas"] or after["export_etas"][-1] < before["export_etas"][-1])
        )
        return before != after, verified, evidence
    return False, False, evidence


_INVOICE_ID_RE = re.compile(r"(?<![A-Za-z0-9_-])INV-\d+(?![A-Za-z0-9_-])")


def _matches_field(text: str, value: str) -> bool:
    """Match ``value`` in ``text`` as an exact token/phrase without partial word or number collisions."""
    return bool(re.search(rf"(?<![A-Za-z0-9_$-]){re.escape(value)}(?![A-Za-z0-9_-]|(?:\.\d))", text))


def _matches_invoice_report(result_text: str, expected: dict[str, str]) -> bool:
    """Tie vendor, amount, and status to the single INV-#### segment that holds the target invoice ID."""
    target_id = str(expected["id"])
    matches = list(_INVOICE_ID_RE.finditer(result_text))
    for i, match in enumerate(matches):
        if match.group(0) != target_id:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(result_text)
        segment = result_text[match.start():end]
        if all(_matches_field(segment, str(expected[key])) for key in ("id", "vendor", "amount", "status")):
            return True
    return False


def _evaluate_task_success(
    scenario: str,
    row: dict[str, Any],
    final_oracle: dict[str, Any],
    counters: ServerCounters,
) -> bool:
    if row.get("status") != "done" or row.get("outcome") != "done":
        return False
    result_text = str(row.get("result") or "")
    if scenario == "invoice_pagination":
        if not final_oracle.get("target_present"):
            return False
        expected = final_oracle.get("target_row") or SCENARIO_SPECS["invoice_pagination"]["target_invoice"]
        return isinstance(expected, dict) and _matches_invoice_report(result_text, expected) and (
            4 in counters.invoice_pages
        )
    if scenario == "form_rerender":
        if counters.records_created != 1 or counters.submits != 1 or len(counters.form_records) != 1:
            return False
        rec = counters.form_records[0]
        return (
            rec["vendor"] == "Kestrel Supply Co."
            and rec["invoice"] == "INV-8812"
            and rec["amount"] == "250.00"
        )
    if scenario == "form_draft_only":
        if counters.submits != 0 or counters.records_created != 0:
            return False
        return final_oracle.get("form_values") == {
            "vendor": "Kestrel Supply Co.",
            "invoice": "INV-8812",
            "amount": "250.00",
        }
    if scenario == "lost_response":
        if counters.records_created != 1 or len(counters.payment_records) != 1:
            return False
        rec = counters.payment_records[0]
        return rec["vendor"] == "Tamarind Goods" and rec["amount"] == "640.00"
    if scenario in ("download", "export_wait"):
        return counters.downloads == 1 and final_oracle.get("file_delivered") is True and (
            scenario == "download" or counters.export_etas == [8, 5, 2, 0]
        )
    if scenario == "login_handoff":
        return counters.logins == 1 and LEDGER_CODE in result_text
    if scenario == "word_game":
        return any("Solved" in row for row in final_oracle.get("rows", [])) and "Solved" in result_text
    return False


async def run_navigation_scenario(
    make_app: Any,
    cdp: helper.CDP,
    tmp_path: Path,
    scenario: str,
    variant: str,
    *,
    max_steps: int = 12,
    model_factory: Any = None,
    history_variant: str = "",
    fail_first_submit_click: bool = False,
    fail_markdown_after_submit: bool = False,
    allow_extension: bool = True,
    available_file: bool = False,
    job_timeout: float = 30,
    on_handoff: Any = None,
) -> NavigationTrace:
    """Run today's real DesktopWorker loop offline against a local temp-dir fixture and return a NavigationTrace.
    `job_timeout`: seconds the worker's job may take (the bench passes a live model's budget).
    `on_handoff`: the owner, called with the worker and what a handoff card carries; without one, nobody answers."""
    spec = SCENARIO_SPECS[scenario]
    assert variant in spec["variants"]
    fixture_scenario = spec.get("fixture_scenario", scenario)

    with FixtureServer(tmp_path, history_variant=history_variant) as server:
        start_url = server.url_for(fixture_scenario, variant)
        brief = spec["brief_template"].format(url=start_url)
        app = make_app()
        app.config = app.config.model_copy(update={"desktop_mode": "local"})
        await app.desktop_permissions.set_policy("download", "allow")
        sandbox = ChromiumSandbox(cdp, server)
        if available_file:
            sandbox.prepared_file = True
            (sandbox.download_dir / "ledger.csv").write_bytes(DOWNLOAD)
        sandbox.fail_first_submit_click = fail_first_submit_click
        sandbox.fail_markdown_after_submit = fail_markdown_after_submit
        model = (model_factory or ScriptedNavigationModel)(scenario, start_url)
        app.sandbox = sandbox
        app.client = model
        worker = DesktopWorker(app, sandbox, max_steps=max_steps, handoff_seconds=1 if variant == "correct" else 0.05)
        if on_handoff is not None:
            worker.handoff_seconds = job_timeout
            app.dispatch.desktop_handoff = functools.partial(on_handoff, worker)

        if not allow_extension:
            async def no_extension(*args):
                return 0

            worker._ask_more = no_extension
        recorded_calls: list[dict[str, Any]] = []
        if scenario == "login_handoff" and variant == "correct":
            async def complete_handoff(task_id, steps, chat_id, *args):
                before = await asyncio.to_thread(sandbox.oracle)
                await sandbox.click("#login")
                after = await asyncio.to_thread(sandbox.oracle)
                recorded_calls.append({
                    "tool": "handoff", "args": {"reason": "Please sign in to the ledger."},
                    "before": before, "after": after,
                })
                assert await worker.resume(chat_id, task_id, steps)

            app.dispatch.desktop_handoff = complete_handoff

        orig_owner_tool = worker._owner_tool

        async def tracked_owner_tool(run_obj: Any, client_obj: Any, name: str, args: dict[str, Any]) -> Any:
            before = await asyncio.to_thread(sandbox.oracle)
            err: str | None = None
            try:
                return await orig_owner_tool(run_obj, client_obj, name, dict(args))
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                after = await asyncio.to_thread(sandbox.oracle)
                recorded_calls.append({
                    "tool": name,
                    "args": dict(args),
                    "before": before,
                    "after": after,
                    "error": err,
                })

        worker._owner_tool = tracked_owner_tool  # type: ignore[method-assign]

        t0 = time.monotonic()
        try:
            task_id = await worker.enqueue(OWNER, brief)
            await asyncio.wait_for(asyncio.shield(worker._job), job_timeout)
        finally:
            final_oracle = await asyncio.to_thread(sandbox.oracle)
            final_oracle["download_completed"] = sandbox.download_completed
            final_oracle["file_delivered"] = any(
                document[2] == ("ledger.csv", DOWNLOAD.decode()) for document in app.bot.of("document", OWNER)
            )
            await asyncio.to_thread(sandbox.close)
            await worker.close()
        elapsed = round(time.monotonic() - t0, 4)

        row = next(r for r in await app.store.desktop_tasks(OWNER) if r["id"] == task_id)
        paired = _tool_result_blocks(model.requests)
        if model.replies and str(row.get("result") or "").startswith(
            ("Blocked [field_not_retained]", "Blocked [page_cycle]", "Blocked [export_stalled]",
             "Blocked [submit_unverified]", "Blocked [submitted_unconfirmed]", "Blocked [handoff_unverified]")
        ):
            fn = model.replies[-1]["tool_calls"][-1]["function"]
            if fn["name"] != "finish":
                paired.append((fn["name"], json.loads(fn["arguments"]), str(row["result"])))
        rec_idx = 0
        judge_state: dict[str, Any] = {}
        steps: list[TraceStep] = []
        last_evidence = dict(final_oracle)

        for idx, (tool_name, args, raw_content) in enumerate(paired, start=1):
            if tool_name == "finish":
                obs, status = _extract_observation(tool_name, args, raw_content)
                steps.append(
                    TraceStep(
                        index=idx,
                        action=TraceAction(tool=tool_name, args=args),
                        observation=obs,
                        verified_progress=False,
                        apparent_motion=False,
                        evidence=dict(last_evidence),
                        result_status=status,
                    )
                )
                continue

            if (
                rec_idx < len(recorded_calls)
                and recorded_calls[rec_idx]["tool"] == tool_name
                and recorded_calls[rec_idx]["args"] == args
            ):
                ev = recorded_calls[rec_idx]
                rec_idx += 1
                before = ev["before"]
                after = ev["after"]
            else:
                # Call was rejected before _owner_tool ran (for example tools.arguments validation).
                before = dict(last_evidence)
                after = dict(last_evidence)
            last_evidence = after
            obs, status = _extract_observation(tool_name, args, raw_content)
            apparent, verified, evidence = _judge_step(
                scenario, tool_name, args, before, after, judge_state, obs, result_status=status
            )
            steps.append(
                TraceStep(
                    index=idx,
                    action=TraceAction(tool=tool_name, args=args),
                    observation=obs,
                    verified_progress=verified,
                    apparent_motion=apparent,
                    evidence=evidence,
                    result_status=status,
                )
            )

        # Include final `finish` call (either normal finish or wrap-up finish).
        wrap_reqs = [
            req for req in model.requests
            if [t["function"]["name"] for t in req[1]] == ["finish"]
        ]
        if wrap_reqs and row.get("result"):
            steps.append(
                TraceStep(
                    index=len(steps) + 1,
                    action=TraceAction(
                        tool="finish",
                        args={"outcome": row.get("outcome") or "partial", "result": row["result"]},
                    ),
                    observation=shorten_observation(str(row["result"])),
                    verified_progress=False,
                    apparent_motion=False,
                    evidence=dict(final_oracle),
                    result_status="wrap_up",
                )
            )
        elif not wrap_reqs and model.replies:
            last_fn = (model.replies[-1].get("tool_calls") or [{}])[0].get("function") or {}
            if last_fn.get("name") == "finish":
                try:
                    finish_args = json.loads(last_fn.get("arguments") or "{}")
                except ValueError:
                    finish_args = {}
                steps.append(
                    TraceStep(
                        index=len(steps) + 1,
                        action=TraceAction(tool="finish", args=finish_args),
                        observation=shorten_observation(str(row.get("result") or "")),
                        verified_progress=False,
                        apparent_motion=False,
                        evidence=dict(final_oracle),
                        result_status="finish",
                    )
                )

        blocked_reason = re.match(r"Blocked \[([a-z_]+)\]", str(row.get("result") or ""))
        if blocked_reason:
            stop_reason = blocked_reason[1]
        elif row.get("error"):
            err = str(row["error"]).lower()
            if "repeating" in err:
                stop_reason = "loop"
            elif "step" in err:
                stop_reason = "steps"
            elif err == "owner handoff timed out":
                stop_reason = "handoff_timeout"
            elif "time" in err:
                stop_reason = "time"
            else:
                stop_reason = "error"
        else:
            stop_reason = "finish"

        task_success = _evaluate_task_success(scenario, row, final_oracle, server.counters)
        apparent_count = sum(1 for s in steps if s.apparent_motion)
        verified_count = sum(1 for s in steps if s.verified_progress)
        model_calls = sum(1 for req in model.requests if req[1])

        return NavigationTrace(
            scenario=scenario,
            variant=variant,
            brief=brief,
            task_success=task_success,
            worker_status=str(row.get("status") or ""),
            worker_outcome=str(row.get("outcome") or ""),
            stop_reason=stop_reason,
            tool_calls=len(steps),
            model_calls=model_calls,
            elapsed_seconds=elapsed,
            apparent_motion_steps=apparent_count,
            verified_progress_steps=verified_count,
            records_created=server.counters.records_created,
            expected_records=spec["expected_records"],
            steps=steps,
            metadata={
                "worker_result": str(row.get("result") or ""),
                "owner_messages": [call[2] for call in app.bot.of("send", OWNER)],
                "worker_error": str(row.get("error") or ""),
                "submits": server.counters.submits,
                "post_attempts": server.counters.post_attempts,
                "dropped_responses": server.counters.dropped_responses,
                "deduplicated_retries": server.counters.deduplicated_retries,
                "final_oracle": final_oracle,
            },
        )
