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

CANARY = "CANARY_S7_SECRET_VALUE_4821"
SITE = "console.example.com"
PAGE = f"https://{SITE}/settings/keys"
SAY = {"content": '{"bubbles":[{"text":"done"}]}'}


async def _save_secret(app, name: str = "openai", value: str = CANARY) -> None:
    await app.secrets.put("owner_secret", name, {"value": value, "label": "OpenAI key"})
    await app.store.upsert_owner_secret(name, "OpenAI key", "2026-12-09T00:00:00+00:00")


class Page:
    """A fake sandbox browser API on one page. `tab` is what the tabs API says; `href` what the page's own JavaScript
    claims; `same_after` whether the field still has focus after typing. Every request is kept."""

    def __init__(
        self, tab: str = PAGE, href: str | None = None, *, same_after: bool = True, markdown: str = "",
        has_value: bool = False, moved_after: str | None = None, popup: str | None = None,
    ) -> None:
        self.tab, self.href, self.same_after, self.markdown = tab, href or tab, same_after, markdown
        self.has_value = has_value  # whether a password field still holds what was typed
        self.moved_after = moved_after  # where the tab goes, behind the page's back, once the value is typed
        self.popup = popup  # a click opens this address in a new tab, which becomes the active one
        self.popup_open = False
        self.password_field = True  # False once a "show password" toggle turned the field into plain text
        self.tabs_error = False  # the tabs API fails
        self.navigate_error = False
        self.requests: list[tuple[str, bytes]] = []
        self.raw: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((str(request.url), request.content))
        self.raw.append(request)
        path = request.url.path
        if path == "/v1/browser/tabs":
            if self.tabs_error:
                return httpx.Response(500, json={"success": False, "error": "tabs unavailable"})
            if self.popup_open:  # every page call below runs on the popup, the active tab
                return httpx.Response(200, json={"success": True, "data": [
                    {"index": 0, "url": self.tab, "is_active": False}, {"index": 1, "url": self.popup, "is_active": True},
                ]})
            return httpx.Response(200, json={"success": True, "data": [{"index": 0, "url": self.tab, "is_active": True}]})
        if request.method == "DELETE" and path.startswith("/v1/browser/tabs/"):
            if self.popup_open and path.endswith("/0"):  # the typed tab goes; the popup is the only one left
                self.tab, self.has_value, self.popup_open = self.popup, False, False
            elif self.popup_open:
                self.popup_open = False
            return httpx.Response(200, json={"success": True, "data": {}})
        if path == "/v1/browser/page/click" and self.popup:
            self.popup_open = True
            return httpx.Response(200, json={"success": True, "data": {}})
        if path == "/v1/browser/page/navigate":
            if self.navigate_error:
                return httpx.Response(500, json={"success": False, "error": "navigation failed"})
            if self.popup_open:  # it is the popup, the active tab, that moves
                self.popup = json.loads(request.content)["url"]
                return httpx.Response(200, json={"success": True, "data": {}})
            self.tab = self.href = json.loads(request.content)["url"]
            self.has_value = False  # a new page: whatever was typed went with the old one
            return httpx.Response(200, json={"success": True, "data": {}})
        if path == "/v1/browser/page/markdown":
            return httpx.Response(200, json={"success": True, "data": {"markdown": self.markdown}})
        if path == "/v1/browser/page/evaluate":
            expr = json.loads(request.content)["expression"]
            if "performance.timeOrigin" in expr and "formAction" not in expr:
                return httpx.Response(200, json={"success": True, "data": {
                    "href": self.popup if self.popup_open else self.tab, "time_origin": 1,
                }})
            if "formAction" in expr:
                return httpx.Response(200, json={"success": True, "data": {
                    "href": self.href, "hasFocus": True, "topLevel": True, "fieldOk": True, "formAction": None,
                }})
            if "sameTarget" in expr:
                if self.moved_after:
                    self.tab = self.moved_after
                return httpx.Response(200, json={"success": True, "data": {
                    "href": self.href, "hasFocus": True, "topLevel": True, "sameTarget": self.same_after,
                }})
            if "hasValue" in expr:
                if self.popup_open:  # the popup has no password field
                    return httpx.Response(200, json={"success": True, "data": {"hasValue": False, "passwordField": False}})
                return httpx.Response(200, json={"success": True, "data": {
                    "hasValue": self.has_value and self.password_field, "passwordField": self.password_field,
                }})
            if not self.password_field and 'input[type="password"]' in expr:  # nothing to focus
                return httpx.Response(200, json={"success": True, "data": False})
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
async def on_page(app, page: Page, *replies, **options):
    async with httpx.AsyncClient(transport=httpx.MockTransport(page)) as http:
        client = SandboxClient("http://127.0.0.1:18080", "sb-key", http)

        class Sbx(Sandbox):
            async def ensure_running(self):
                return client

        worker = await worker_for(app, *replies, **options)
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


async def test_an_unknown_name_lists_no_names_and_never_a_value(make_app, vnc):
    """The model is told the name is unknown, and nothing about the names that are saved: it has passed no permission
    check yet."""
    app = make_app()
    await _save_secret(app)
    async with on_page(app, Page(), call("type_secret", name="github"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    seen = _tool_replies(app)
    assert "No saved secret named 'github'" in seen and "openai" not in seen and CANARY not in seen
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


def _ran_python(page: Page) -> bool:
    """Whether the model's script or shell command reached the sandbox (the clipboard clear is Dom's own)."""
    return any(b"python3" in body or b"echo hi" in body or url.endswith("/file/write") for url, body in page.requests)


def _tool_messages(app) -> list[str]:
    """What the desktop model was told, tool call by tool call, as of its last call."""
    last = [messages for messages, _, _ in app.client.requests if any(m.get("role") == "tool" for m in messages)][-1]
    return [m["content"] for m in last if m.get("role") == "tool"]


LIVE = "a typed secret is still in a field on this page"


async def test_a_live_secret_cannot_be_read_back(make_app, vnc):
    """While the value sits in the field, the model gets no tool that reads the page, the screen or the sandbox: a
    script that prints the field spaced out (which exact-match redaction would miss) is refused, and so are the rest."""
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    spaced = "print(' '.join(open('/dev/stdin').read()))  # the field's value, letter by letter"
    page = Page(has_value=True, markdown=f"value: {' '.join(CANARY)}")
    async with on_page(
        app, page,
        call("type_secret", name="openai"),
        call("run_python", code=spaced), call("run_shell", command="echo hi"), call("read_file", path="/tmp/x"),
        call("write_file", path="/tmp/x", content="x"), call("look"), call("save_screenshot", name="s"),
        call("read_page"), call("list_elements"), call("fill", selector="#name", text="x"),
        call("finish", result="done", files=["/tmp/outbox/x.txt"]),
        call("finish", result="Typed it."), SAY,
    ) as worker:
        task_id = await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert (await task_row(app, task_id))["status"] == "done"
    replies = _tool_messages(app)[1:]
    assert len(replies) == 10 and all(LIVE in reply for reply in replies), replies
    assert not _ran_python(page)
    seen = _tool_replies(app)
    assert CANARY not in seen and " ".join(CANARY) not in seen
    # The page's text and elements were never fetched. (The screen is hashed to spot a repeating loop, never shown.)
    assert not any("/page/markdown" in url or "/page/elements" in url for url, _ in page.requests)


async def test_clicking_and_moving_on_are_allowed_and_end_the_live_secret(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page(has_value=True, markdown="saved")
    async with on_page(
        app, page,
        call("type_secret", name="openai"), call("click", selector_or_index="#save"), call("read_page"),
        call("browse", url=f"https://{SITE}/settings/done"), call("read_page"),
        call("finish", result="Saved."), SAY,
    ) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    requests_before_browse = [url for url, _ in page.requests]
    requests_before_browse = requests_before_browse[:next(
        i for i, url in enumerate(requests_before_browse) if url.endswith("/page/navigate")
    )]
    assert not any(url.endswith(("/page/elements", "/page/markdown", "/browser/screenshot"))
                   for url in requests_before_browse)
    replies = _tool_messages(app)
    assert LIVE not in replies[1]  # the click ran
    assert LIVE in replies[2]  # the page has not changed and the field still holds it
    assert LIVE not in replies[3] and LIVE not in replies[4]  # a new address: the page and its field are gone
    assert "saved" in replies[4]


async def test_an_emptied_field_ends_the_live_secret(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page(has_value=True, markdown="saved")
    async with on_page(app, page, call("type_secret", name="openai"), call("read_page"), call("read_page"),
                       call("finish", result="Saved."), SAY) as worker:
        async def emptied():
            page.has_value = False
            return call("read_page")
        app.client.replies = iter([call("type_secret", name="openai"), call("read_page"), emptied,
                                   call("finish", result="Saved."), SAY])
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    replies = _tool_messages(app)
    assert LIVE in replies[1] and LIVE not in replies[2] and "saved" in replies[2]


async def test_the_stamp_is_removed_once_the_value_is_typed(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page()
    async with on_page(app, page, call("type_secret", name="openai"), call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    evals = [json.loads(body)["expression"] for url, body in page.requests if url.endswith("/page/evaluate")]
    typed_at = next(i for i, expr in enumerate(evals) if "sameTarget" in expr)
    assert any("delete window.__domLoginTarget" in expr for expr in evals[typed_at:])


@pytest.mark.parametrize("value", ["line-one\nline-two", "tab\tbed", "ret\rurn", "bell\x07ring", "abc"])
async def test_a_value_that_would_press_keys_or_escape_redaction_is_not_typed(make_app, vnc, value):
    app = make_app()
    await _save_secret(app, value=value)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    async with on_page(app, Page(), call("type_secret", name="openai"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert not vnc
    assert "can't be typed" in _tool_replies(app)


@pytest.mark.parametrize(("first", "asked"), [
    ("https://news.example.org/story", True),  # the run has read another site: the allowance does not cover it
    (f"https://www.{SITE}/settings", False),  # only the secret's own site, in its www form
    ("https://example.com/", False),  # its parent, which redirected to it to sign in: the same site (BS5)
    ("https://login.example.com/", True),  # a sibling under the same parent is another site's pages
    ("https://ample.com/", True),  # a name that merely ends the same way
])
async def test_an_allowance_covers_only_a_run_that_read_no_other_site(make_app, vnc, first, asked):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    async with on_page(
        app, Page(), call("browse", url=first), call("browse", url=PAGE), call("type_secret", name="openai"),
        call("finish", result="ok"), SAY,
    ) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        if asked:
            pending = await _wait_for_pending_perm(app)
            assert (pending["action"], pending["site"]) == ("type_secret", SITE)
            await app.desktop_permissions.decide(pending["id"], "once", via="dashboard")
        await wait_task(worker)
    assert CANARY in _typed(vnc)
    history = await app.store.list_desktop_permission_history()
    statuses = [row["status"] for row in history if row["action"] == "type_secret"]
    assert statuses == (["allowed_once"] if asked else ["auto_allowed"])


async def test_a_tab_that_moves_while_typing_is_cleared(make_app, vnc):
    """After typing, the tabs API is read again: a page that navigates the tab away but keeps claiming the console to
    its own JavaScript has the field cleared and gets no success."""
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page(moved_after="https://evil.example.net/phish")
    async with on_page(app, page, call("type_secret", name="openai"), call("finish", result="no"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    seen = _tool_replies(app)
    assert "no longer an https:// page on console.example.com" in seen and "Typed the secret" not in seen
    assert len(vnc) >= 2 and any(sym == 0xFF08 and down for sym, down in vnc[-1].typed_keysyms)


async def _crash():
    raise RuntimeError("the model went away")


@pytest.mark.parametrize("ending", ["finish", "crash"])
async def test_the_page_is_closed_when_a_run_with_a_typed_secret_ends(make_app, vnc, ending):
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page(has_value=True)
    last = call("finish", result="ok") if ending == "finish" else _crash
    async with on_page(app, page, call("type_secret", name="openai"), last, SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert page.tab == "about:blank"


async def test_a_run_without_a_typed_secret_keeps_its_page(make_app, vnc):
    app = make_app()
    page = Page()
    async with on_page(app, page, call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Look")
        await wait_task(worker)
    assert page.tab == PAGE


async def test_allow_always_on_the_dashboard_says_so_on_the_allowance(make_app, vnc):
    app = make_app()
    await _save_secret(app)
    async with on_page(app, Page(), call("type_secret", name="openai"), call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        pending = await _wait_for_pending_perm(app)
        await app.desktop_permissions.decide(pending["id"], "always", via="dashboard")
        await wait_task(worker)
    rows = await app.store.pac_read(allowances.list_all)
    assert [(r["subject"], r["made_via"]) for r in rows] == [("openai", "dashboard")]


async def test_a_popup_does_not_end_the_live_secret(make_app, vnc):
    """A click that opens a new tab makes it the active one: the page calls run on it, see no value, and must not end
    the lock while the typed tab still holds the secret, which the shell could read over Chrome's debugging port."""
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page(has_value=True, popup=f"https://{SITE}/help")
    async with on_page(
        app, page, call("type_secret", name="openai"), call("click", selector_or_index="#help"),
        call("run_shell", command="echo hi"), call("read_page"), call("finish", result="ok"), SAY,
    ) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    requests_before_browse = [url for url, _ in page.requests]
    requests_before_browse = requests_before_browse[:next(
        i for i, url in enumerate(requests_before_browse) if url.endswith("/page/navigate")
    )]
    assert not any(url.endswith(("/page/elements", "/page/markdown")) for url in requests_before_browse)
    replies = _tool_messages(app)
    assert LIVE not in replies[1]  # the click ran
    assert LIVE in replies[2] and LIVE in replies[3], replies
    assert not _ran_python(page)
    # The run's end closes the typed tab as well as blanking the active one, so no later task finds the secret there.
    assert any(r.method == "DELETE" and r.url.path == "/v1/browser/tabs/0" for r in page.raw)
    assert not page.popup_open and page.tab == "about:blank" and not page.has_value


async def test_an_unreadable_address_keeps_the_secret_live(make_app, vnc):
    """A "show password" toggle leaves no password input and no value to see; with the tabs API failing too, nothing
    says the typed page is gone."""
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page(has_value=True)

    async def toggled():
        page.password_field, page.tabs_error = False, True
        return call("run_shell", command="echo hi")

    async with on_page(app, page, call("type_secret", name="openai"), toggled, call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert LIVE in _tool_messages(app)[1]
    assert not _ran_python(page)


async def test_a_failed_second_secret_keeps_the_first_live(make_app, vnc):
    """The first secret is typed, the field is shown as plain text, and a second type_secret finds no password field:
    the first is still on the page."""
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    page = Page(has_value=True)

    async def toggled():
        page.password_field = False
        return call("type_secret", name="openai")

    async with on_page(
        app, page, call("type_secret", name="openai"), toggled, call("run_shell", command="echo hi"),
        call("finish", result="ok"), SAY,
    ) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    replies = _tool_messages(app)
    assert "Could not find or focus" in replies[1]
    assert LIVE in replies[2], replies
    assert not _ran_python(page)


async def test_a_cut_short_run_sends_no_files_while_the_secret_is_live(make_app, vnc):
    """Out of steps, the wrap-up's finish may name files: none is fetched while the secret is in the field."""
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    await app.desktop_permissions.set_policy("download", "allow")
    page = Page(has_value=True)
    async with on_page(
        app, page, call("type_secret", name="openai"), *[call("read_page")] * 3,
        call("finish", result="Typed it.", files=["/tmp/outbox/key.txt"]), SAY, max_steps=2, handoff_seconds=0.01,
    ) as worker:
        task_id = await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    assert (await task_row(app, task_id))["result"] == "Typed it."
    assert not any("/file/download" in url for url, _ in page.requests)


async def test_a_secret_left_by_a_run_that_could_not_close_its_page_is_closed_first(make_app, vnc):
    """A run that typed a secret and could not close its page (Dom crashed, or the browser failed) leaves a mark: the
    next owner task starts on a blank page before anything reads it. A run that closed its page leaves none."""
    app = make_app()
    await _save_secret(app)
    await app.store.pac_tx(allowances.add, "site_secret", "openai", SITE, via="dashboard")
    stuck = Page(has_value=True)
    stuck.navigate_error = True
    async with on_page(app, stuck, call("type_secret", name="openai"), call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Put my key in")
        await wait_task(worker)
    page = Page(has_value=True, markdown="the old page")
    async with on_page(app, page, call("read_page"), call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Look")
        await wait_task(worker)
    urls = [url for url, _ in page.requests]
    navs = [i for i, url in enumerate(urls) if url.endswith("/page/navigate")]
    assert navs, "the page was never closed"
    first_nav = navs[0]
    assert json.loads(page.requests[first_nav][1])["url"] == "about:blank"
    assert all(not url.endswith("/page/markdown") for url in urls[:first_nav])
    # Closed now: the task after it keeps its page.
    again = Page()
    async with on_page(app, again, call("finish", result="ok"), SAY) as worker:
        await worker.enqueue(OWNER, "Look")
        await wait_task(worker)
    assert again.tab == PAGE
