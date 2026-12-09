"""S7 (docs/superpowers/specs/2026-12-08-stage5-safety.md §4.5): type a saved secret on the desktop.

The saved-login path, reused for one named secret: the HTTPS origin from the tabs API, focus checked before and after,
keystrokes over VNC only, the per-run redaction set, and no submit. A `site_secret` allowance or an Allow on a card that
names the secret and the site. Owner tasks only."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from dom import allowances
from dom.desktop import tools as desktop_tools
from dom.desktop.client import SandboxClient
from dom.desktop.worker import OWN_BUILD_TOOLS, Run
from dom.telegram.handlers import handle_callback
from dom.web.api_access import _access_view
from test_credentials_and_permissions import FakeVncSocket, _owner_callback, _wait_for_pending_perm, decode_typed_chars
from test_desktop_worker import Sandbox, call, task_row, wait_task, worker_for
from tghelpers import GROUP, OWNER

CANARY = "sk-CANARY-S7-0123456789abcdef"
SITE = "console.example.com"
PAGE = f"https://{SITE}/settings/keys"
SAY = {"content": '{"bubbles":[{"text":"done"}]}'}


async def _save_secret(app, name: str = "openai", value: str = CANARY) -> None:
    await app.secrets.put("owner_secret", name, {"value": value, "label": "OpenAI key"})
    await app.store.upsert_owner_secret(name, "OpenAI key", "2026-12-09T00:00:00+00:00")


class Page:
    """A fake sandbox browser API on one page. `tab` is what the tabs API says; `href` what the page's own JavaScript
    claims; `same_after` whether the field still has focus after typing. Every request is kept."""

    def __init__(self, tab: str = PAGE, href: str | None = None, *, same_after: bool = True, markdown: str = "") -> None:
        self.tab, self.href, self.same_after, self.markdown = tab, href or tab, same_after, markdown
        self.requests: list[tuple[str, bytes]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((str(request.url), request.content))
        path = request.url.path
        if path == "/v1/browser/tabs":
            return httpx.Response(200, json={"success": True, "data": [{"url": self.tab, "is_active": True}]})
        if path == "/v1/browser/page/markdown":
            return httpx.Response(200, json={"success": True, "data": {"markdown": self.markdown}})
        if path == "/v1/browser/page/evaluate":
            expr = json.loads(request.content)["expression"]
            if "formAction" in expr:
                return httpx.Response(200, json={"success": True, "data": {
                    "href": self.href, "hasFocus": True, "topLevel": True, "fieldOk": True, "formAction": None,
                }})
            if "sameTarget" in expr:
                return httpx.Response(200, json={"success": True, "data": {
                    "href": self.href, "hasFocus": True, "topLevel": True, "sameTarget": self.same_after,
                }})
            if "hasValue" in expr:
                return httpx.Response(200, json={"success": True, "data": {"hasValue": False}})
            return httpx.Response(200, json={"success": True, "data": True})
        return httpx.Response(200, json={"success": True, "data": {"exit_code": 0, "stdout": "", "stderr": ""}})


@pytest.fixture
def vnc(monkeypatch):
    sessions: list[FakeVncSocket] = []

    @asynccontextmanager
    async def connect(url, **kwargs):
        session = FakeVncSocket()
        sessions.append(session)
        yield session

    monkeypatch.setattr("dom.desktop.vnc_type.connect_vnc", connect)
    return sessions


@asynccontextmanager
async def on_page(app, page: Page, *replies):
    async with httpx.AsyncClient(transport=httpx.MockTransport(page)) as http:
        client = SandboxClient("http://127.0.0.1:18080", "sb-key", http)

        class Sbx(Sandbox):
            async def ensure_running(self):
                return client

        worker = await worker_for(app, *replies)
        worker.sandbox = Sbx()
        app.sandbox = worker.sandbox
        yield worker


def _typed(sessions) -> str:
    return decode_typed_chars([item for session in sessions for item in session.typed_keysyms])


def _pressed(sessions, keysym: int) -> bool:
    return any(sym == keysym and down for session in sessions for sym, down in session.typed_keysyms)


def _tool_replies(app) -> str:
    return json.dumps(app.client.requests, default=str)


async def test_a_secret_never_leaves_the_keystrokes(make_app, vnc, caplog):
    """The canary: typed over VNC and nowhere else. Not in a model request, a tool argument or result, a sandbox HTTP
    request, a trace, the turn log, a report, a Telegram message, a log line or any file under Dom's home."""
    caplog.set_level(logging.DEBUG)
    app = make_app()
    await _save_secret(app)
    page = Page(markdown=f"API key saved: {CANARY}")  # a page that shows the key back must not hand it to the model
    async with on_page(
        app, page,
        call("type_secret", name="openai", password_selector="#api-key"), call("read_page"),
        call("finish", result="Typed the key into the settings page."), SAY,
    ) as worker:
        task_id = await worker.enqueue(OWNER, "Put my OpenAI key into the console settings")
        pending = await _wait_for_pending_perm(app)
        assert (pending["action"], pending["site"]) == ("type_secret", SITE)
        assert "openai" in pending["detail"] and CANARY not in pending["detail"]
        markup = app.bot.of("send", OWNER)[-1][3]["reply_markup"]
        buttons = {btn.text: btn.callback_data for row in markup.inline_keyboard for btn in row}
        assert list(buttons)[:3] == ["Allow once", "Allow always", "Reject"]
        await handle_callback(app, _owner_callback(buttons["Allow always"]))
        await wait_task(worker)

    assert (await task_row(app, task_id))["status"] == "done"
    assert CANARY in _typed(vnc)
    assert not _pressed(vnc, 0xFF0D)  # no submit: the task saves the form itself
    for url, body in page.requests:
        assert "/page/type" not in url and "/page/fill" not in url
        assert CANARY.encode() not in body
    seen = _tool_replies(app)
    assert CANARY not in seen
    assert f"Typed the secret 'openai' into the field on {SITE}" in seen.replace('\\"', '"')
    assert "[redacted]" in seen  # the page that echoed it was scrubbed

    # Allow always made exactly one allowance: this secret, this site.
    rows = await app.store.pac_read(allowances.list_all)
    assert [(r["kind"], r["subject"], r["target"], r["made_via"]) for r in rows] == [("site_secret", "openai", SITE, "card")]
    assert await app.desktop_permissions.resolve("type_secret", SITE) == "ask"  # no site-wide policy was saved

    assert CANARY not in str(app.bot.calls) and CANARY not in caplog.text
    for path in Path(app.home.root).rglob("*"):
        if path.is_file():
            assert CANARY.encode() not in path.read_bytes(), path


async def test_an_allowance_types_without_a_card_and_only_on_its_site(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    async with on_page(app, Page(), call("type_secret", name="openai"), call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert CANARY in _typed(vnc)
    assert not await app.desktop_permissions.pending_requests()
    history = await app.store.list_desktop_permission_history()
    assert history[0]["action"] == "type_secret" and history[0]["status"] == "auto_allowed"

    # The same secret on another site is asked about, and a Reject types nothing.
    vnc.clear()
    other = Page("https://other.example.net/keys")
    async with on_page(app, other, call("type_secret", name="openai"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        pending = await _wait_for_pending_perm(app)
        assert pending["site"] == "other.example.net"
        await app.desktop_permissions.decide(pending["id"], "reject", via="dashboard")
        await wait_task(worker)
    assert not vnc
    assert "Owner rejected permission for type secret" in _tool_replies(app)


async def test_never_turns_it_off_even_with_an_allowance(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    await app.desktop_permissions.set_policy("type_secret", "never")
    async with on_page(app, Page(), call("type_secret", name="openai"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert not vnc
    assert "Blocked: type secret is set to Never" in _tool_replies(app)
    with pytest.raises(ValueError):  # a whole-desktop Allow would type any secret anywhere: only allowances do that
        await app.desktop_permissions.set_policy("type_secret", "allow")


@pytest.mark.parametrize(("page", "refusal"), [
    (Page("http://console.example.com/keys"), "https:// page"),  # no HTTP path
    (Page("https://192.0.2.10/keys"), "https:// page"),  # an address, not a site
    (Page(PAGE, "https://evil.example.net/keys"), "not an https:// page on console.example.com"),  # the page disagrees
])
async def test_a_wrong_origin_types_nothing(make_app, vnc, page, refusal):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    async with on_page(app, page, call("type_secret", name="openai"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert CANARY not in _typed(vnc)
    assert refusal in _tool_replies(app)


async def test_a_tab_that_moves_while_the_card_waits_types_nothing(make_app, vnc):
    """The tabs API is read again right before typing: a page that navigates away while the owner reads the card, and
    lies about it to the page's own JavaScript, gets nothing."""
    app = make_app()
    await _save_secret(app)
    page = Page()
    async with on_page(app, page, call("type_secret", name="openai"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        pending = await _wait_for_pending_perm(app)
        page.tab = "https://evil.example.net/phish"  # `href` still claims the console
        await app.desktop_permissions.decide(pending["id"], "once", via="dashboard")
        await wait_task(worker)
    assert not vnc
    assert "no longer an https:// page on console.example.com" in _tool_replies(app)


async def test_lost_focus_clears_the_field_and_alerts_the_owner(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    async with on_page(app, Page(same_after=False), call("type_secret", name="openai"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert not _pressed(vnc, 0xFF0D)
    assert len(vnc) >= 2 and any(sym == 0xFF08 and down for sym, down in vnc[-1].typed_keysyms)  # cleared after typing
    assert "focus left the password field" in _tool_replies(app)
    dm = " ".join(str(c) for c in app.bot.of("send", OWNER))
    assert "Security alert" in dm and CANARY not in dm


async def test_an_unknown_name_lists_the_names_and_never_a_value(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    async with on_page(app, Page(), call("type_secret", name="github"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    seen = _tool_replies(app)
    assert "No saved secret named 'github'" in seen and "openai" in seen and CANARY not in seen
    assert not vnc


async def test_guest_and_self_directed_tasks_are_never_offered_it(make_app):
    assert "type_secret" in desktop_tools.NAMES
    for offered in (desktop_tools.OWN, desktop_tools.GUEST, desktop_tools.GUEST_WITH_SCREENSHOTS, OWN_BUILD_TOOLS):
        assert "type_secret" not in offered
    app = make_app()
    await _save_secret(app)
    worker = await worker_for(app)
    for kind in ({"guest": True, "usage_chat": GROUP}, {"is_own": True}):
        run = Run(1, OWNER, "t", "p", "b", frozenset(), 5, 1e12, step=None, tool=None, **kind)
        assert (await worker._owner_tool(run, None, "type_secret", {"name": "openai"}))[:8] == "Blocked:"


async def test_the_access_page_offers_no_allow_for_typing_a_secret(make_app):
    app = make_app()
    actions = {a["id"]: a for a in (await _access_view(app))["actions"]}
    assert actions["type_secret"]["asks_every_time"] is True and actions["type_secret"]["policy"] == "ask"
