"""Desktop tasks for groups and friends (E111): the owner's card, the isolated container, the limits, what goes back."""

import asyncio
import time
import json
import re
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from dom import guest_desktop
from dom.config import Config, DesktopConfig, DesktopHost, GuestDesktopConfig, ModelEndpoint, validate_config
from dom.desktop import network
from dom.desktop import worker as worker_module
from dom.desktop.client import SandboxError
from dom.desktop.fleet import DesktopFleet
from dom.desktop.sandbox import BROWSER_POLICY_MOUNT, DEFAULT, GATEWAY_MOUNTS, GUEST, LocalSandbox, Refused, desktop_profile_path
from dom.desktop.worker import ENDED_SHORT, GUEST_SYSTEM_PROMPT, OwnRun, Run
from dom.llm import ChatClient
from dom.tools import REQUEST_GUEST_DESKTOP, TurnCtx, enabled_tools
from dom.usage import UsageRecorder
from test_desktop_sandbox import FakeDocker, local_config
from test_desktop_worker import Model, call
from test_selfwork import Box, guard_reply  # noqa: F401  (guard_reply: the fake's network guard answer)
from test_web_auth import POST_HEADERS
from tghelpers import FRIEND, GROUP, OWNER, png, ref

BRIEF = "find the opening hours of the botanic garden"
SAY = {"content": json.dumps({"no_response": False, "bubbles": [{"text": "It opens at 9, closes at 6."}]})}
REMOTE = DesktopHost(name="studio", mode="remote", url="https://studio.example.org", remote_isolation_confirmed=True)
PI = DesktopHost(name="pi", mode="local")


class Container(Box):
    """A fake container that holds a slot on its host, as a real one does, and obeys the host's admission check."""

    def __init__(self, host, name, mode="local"):
        super().__init__()
        self.host, self.name, self.state, self.port, self.remote = host, name, "stopped", None, mode == "remote"
        self.starts = 0  # containers started: a task that finds the container still ready would not add one
        self.resets = 0
        self._outbox: dict[str, bytes] = {}
        host.register(self)

    def __getattribute__(self, name):
        if name in ("reset_profile", "stop") and object.__getattribute__(self, "remote"):
            raise AttributeError(name)  # Dom neither stops a remote sandbox nor resets its profile
        return super().__getattribute__(name)

    async def screenshot(self) -> bytes:
        return png()

    async def upload_file(self, path: str, data: bytes) -> dict:
        self._outbox[path] = data
        return {"path": path}

    async def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        return self._outbox[path]

    async def reset_guest(self) -> None:
        self.resets += 1
        self.url = "about:blank"

    def status(self):
        return self.state

    async def markdown(self):
        return {"markdown": f"Text of the page at {self.url}"}

    redirect = None  # a page that sends the browser on to this address

    async def navigate(self, url):
        return await super().navigate(self.redirect if self.redirect and url != "about:blank" else url)

    async def ensure_running(self):
        if self.state != "ready":
            async with self.host.start_lock:
                await self.host.admit(self)
            self.starts += 1
        self.state = "ready"
        return self

    async def free_memory_mb(self):
        return self.host.free_memory()

    async def stop(self):
        self.stops += 1
        self.state = "stopped"


def guest_app(make_app, *replies, hosts=(), free=8000, handoff_seconds=0.05, **guest):
    app = make_app()
    app.config = app.config.model_copy(update={
        "desktop_mode": "local",
        "desktop": DesktopConfig(lan_probes=["192.0.2.1:443"], hosts=list(hosts), guest=GuestDesktopConfig(**guest)),
    })
    app.client = Model(*replies)
    # The container of each lane, every container ever built (a finished lane is dropped, so the next task builds
    # another), and what a test wants each of them to do.
    app.boxes, app.built, app.setup = {}, [], {}

    def build(host, name):
        app.boxes[name] = box = Container(host, name, host.config.mode)
        vars(box).update(app.setup)
        app.built.append(box)
        return box

    # Nobody answers a "keep going" card unless a test taps it: a task out of steps wraps up after this short wait.
    app.desktop_worker = DesktopFleet(app, free_memory=lambda: free, sandbox_factory=build, handoff_seconds=handoff_seconds)
    return app


def ask(app, chat=GROUP, sender=FRIEND, scope="group"):
    return TurnCtx(scope, chat, sender, app.home, app.store, OWNER, app=app)


async def approve(app, chat=GROUP, title="Book club"):
    await app.store.set_chat_auth_status(chat, "approved", title=title)


async def request(app, brief=BRIEF, **options):
    return await REQUEST_GUEST_DESKTOP.handler({"brief": brief}, ask(app, **options))


async def cards(app):
    """Wait for the owner's card, and return the pending permission request it belongs to."""
    async with asyncio.timeout(2):
        while not (pending := await app.store.pending_desktop_permission_requests()):
            await asyncio.sleep(0.001)
    return pending[0]


async def settled(app, chat=GROUP, count=1):
    async with asyncio.timeout(2):
        while len(app.bot.of("send", chat)) < count:
            await asyncio.sleep(0.001)
    await asyncio.sleep(0.01)
    return [call[2] for call in app.bot.of("send", chat)]


async def guest_task(app):
    async with asyncio.timeout(2):
        while not (rows := [row for row in await app.store.desktop_tasks(OWNER) if row["guest_chat_id"] is not None]):
            await asyncio.sleep(0.001)
    return rows[0]


async def thinking(app):
    """Wait for the task's first model call. A cancel before it would leave that reply to the report that follows, which
    waits it out."""
    async with asyncio.timeout(2):
        while not app.client.requests:
            await asyncio.sleep(0.001)


async def finished(app, task_id, status="done"):
    row = None
    try:
        async with asyncio.timeout(2):
            while (row := next(r for r in await app.store.desktop_tasks(OWNER) if r["id"] == task_id))["status"] != status:
                await asyncio.sleep(0.001)
    except TimeoutError:
        raise AssertionError(f"task {task_id} never became {status}: {row}") from None
    return row


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(network, "host_address", lambda control: "192.0.2.5")
    monkeypatch.setattr(worker_module, "GUEST_POLL_SECONDS", 0.01)


# ---- the card flow ---------------------------------------------------------------------------------------------------


async def test_a_request_sends_the_owner_a_card_with_allow_once_and_reject_and_never_allow_always(make_app):
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book club")

    assert "Asked the owner" in await request(app)
    pending = await cards(app)
    [(_, owner, text, kwargs)] = app.bot.of("send", OWNER)
    assert owner == OWNER and not app.bot.of("send", GROUP)  # the asker hears nothing from the card
    assert f"Chat: Book club (group, {GROUP})" in text and "Asked by: someone in the chat" in text
    assert BRIEF in text and "untrusted" in text and "Limits: 50 steps, 10 minutes" in text and "gets more once" in text
    assert "day pass: more read-only tasks without a card until midnight" in text
    buttons = [button.text for row in kwargs["reply_markup"].inline_keyboard for button in row]
    assert buttons == ["Allow for today", "Today + 3h screenshots", "Reject"]
    assert "Allow always" not in buttons
    perms = app.desktop_permissions
    assert await perms.decide(pending["id"], "always", via="dashboard") == (False, "this one is always asked")
    assert (await perms.get_policies())["guest_desktop"] == "ask"
    with pytest.raises(ValueError):
        await perms.set_policy("guest_desktop", "allow")  # there is no standing yes
    assert await app.store.desktop_tasks(OWNER) == []  # nothing runs until Allow once


async def test_allow_once_runs_the_task_and_only_a_written_answer_reaches_the_chat(make_app):
    app = guest_app(make_app, call("browse", url="https://garden.example.org"), call("read_page"),
                    call("finish", result="Open 9 to 6. See https://garden.example.org/hours", files=["/home/gem/outbox/a.png"]), SAY)
    await approve(app)
    await request(app)
    pending = await cards(app)
    assert await app.desktop_permissions.decide(pending["id"], "once", via="dashboard") == (True, "✅ Allowed for today")

    task = await guest_task(app)
    assert (task["guest_chat_id"], task["guest_chat_title"], task["container"]) == (GROUP, "Book club", GUEST)
    assert task["chat_id"] == OWNER  # the owner's row: the Work page shows it, cancel and delete work as usual
    row = await finished(app, task["id"])
    assert row["result"] == "Open 9 to 6. See https://garden.example.org/hours"

    sent = await settled(app)
    assert sent == ["It opens at 9, closes at 6."]
    assert {call[0] for call in app.bot.calls if call[1] == GROUP} == {"send", "action"}  # no photo, document or file
    notices = [text for _, _, text, _ in app.bot.of("send", OWNER)]
    assert any(text.startswith(f"Done: guest task #{task['public_id']} for Book club") for text in notices)
    assert app.boxes[GUEST].stops >= 1 and app.boxes[GUEST].files == {}  # the container (and its profile) is stopped afterwards


async def test_reject_and_an_unanswered_card_both_end_in_a_kind_vague_no(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    await request(app)
    await app.desktop_permissions.decide((await cards(app))["id"], "reject", via="dashboard")
    assert await settled(app) == ["It opens at 9, closes at 6."]  # in his voice, with no reason
    assert await app.store.desktop_tasks(OWNER) == []
    assert "Allowed" not in "".join(text for _, _, text, _ in app.bot.of("send", GROUP))

    expired = guest_app(make_app)  # no model reply to write one: the plain fallback
    await approve(expired)
    expired.script.contents.clear()
    guest_desktop.APPROVAL_TIMEOUT, original = 0.05, guest_desktop.APPROVAL_TIMEOUT
    try:
        await request(expired)
        assert await settled(expired) == [guest_desktop.NO]
    finally:
        guest_desktop.APPROVAL_TIMEOUT = original
    assert await expired.store.desktop_tasks(OWNER) == []
    assert await expired.store.pending_desktop_permission_requests() == []


async def test_only_groups_and_friends_may_ask_and_a_chat_may_not_flood_the_owner(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    assert "only for groups and friends" in await request(app, chat=OWNER, scope="owner_dm")
    assert "must be 1 to 300" in await request(app, brief="x" * 301)
    assert "must be 1 to 300" in await request(app, brief="  ")
    assert (await request(app, sender=OWNER)).startswith("Asked the owner")  # owner in group triggers DM approval card
    assert "already asked" in await request(app)  # one card per chat
    assert len(app.bot.of("send", OWNER)) <= 1


async def test_the_tool_is_offered_only_in_groups_and_friend_chats_and_never_beside_the_owners_secrets(make_app):
    app = guest_app(make_app)
    group = {tool.name for tool in await enabled_tools(app, "group")}
    friend = {tool.name for tool in await enabled_tools(app, "friend_dm")}
    owner = {tool.name for tool in await enabled_tools(app, "owner_dm")}
    assert "request_guest_desktop" in group and "request_guest_desktop" in friend and "request_guest_desktop" not in owner
    for scope_tools in (group, friend):
        assert not scope_tools & {"request_secret", "start_desktop_task", "message_chat"}
    await app.desktop_permissions.set_policy("guest_desktop", "never")
    assert "request_guest_desktop" not in {tool.name for tool in await enabled_tools(app, "group")}
    assert "off right now" in await request(app)
    off = guest_app(make_app, enabled=False)
    assert "request_guest_desktop" not in {tool.name for tool in await enabled_tools(off, "group")}


# ---- privacy of the brief ----------------------------------------------------------------------------------------------


async def test_a_brief_that_repeats_private_notes_or_a_credential_is_refused_in_code(make_app, monkeypatch):
    app = guest_app(make_app)
    await approve(app)
    private = app.home.root / "private"
    private.mkdir(exist_ok=True)
    (private / "NOTES.md").write_text("The owner keeps a safe behind the blue painting\n")
    (private / "USER.md").write_text("The owner has a lighthouse tattoo on the left shoulder\n")
    leaked = await request(app, brief="check where the owner keeps a safe behind the blue painting please")
    assert "repeats something private" in leaked
    assert "repeats something private" in await request(app, brief="find shops that do the owner has a lighthouse tattoo on the left shoulder")
    monkeypatch.setenv("MODEL_API_KEY_TEST", "sk-" + "live-0123456789abcdef")
    secret_app = guest_app(make_app)
    secret_app.config = secret_app.config.model_copy(update={"models": {"chat": ModelEndpoint(
        base_url="https://llm.test/v1", model="m", api_key_env="MODEL_API_KEY_TEST", input=("text",))}})
    await approve(secret_app)
    assert "repeats something private" in await request(secret_app, brief="look up sk-" + "live-0123456789abcdef online")
    assert app.bot.of("send", OWNER) == [] and await app.store.pending_desktop_permission_requests() == []


OWNER_ONLY = {  # what the owner shared in private, by where it lives
    "private/NOTES.md": "The owner keeps the spare key inside the blue teapot",
    "private/USER.md": "The owner has a lighthouse tattoo on the left shoulder",
    "private/journal/RECENT.md": "Through 2026-01-01\n\nThe owner cried over the marmalade incident",
    "memory/chats/{owner}.md": "The owner plans a surprise trip to Lisbon in March",
    "memory/MEMORY.md": "The owner dislikes his landlord {{chat {owner}}}",
    "memory/people/{friend}.md": "The friend borrowed money from the owner {{chat {owner}}}",
}
SHARED = "The friend plays the cello {any}"


async def test_a_group_or_friend_prompt_holds_nothing_the_owner_shared_in_private_so_a_brief_cannot_paraphrase_it(make_app):
    """The brief is written by the model in the asking chat's own turn. What that turn can see is scoped in code (notes
    by their chat tag, private/ and the owner's DM never), so there is nothing owner-only for a brief to restate."""
    from dom.presence import parse_habits
    from dom.telegram import handlers
    from tghelpers import FINAL, drain_dispatch, tg, turn_requests

    app = make_app(contents=(FINAL,) * 6)
    root = app.home.root
    for rel, text in OWNER_ONLY.items():
        path = root / rel.format(owner=OWNER, friend=FRIEND)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.format(owner=OWNER, friend=FRIEND) + "\n")
    (root / "memory/people" / f"{FRIEND}.md").write_text(
        (root / "memory/people" / f"{FRIEND}.md").read_text() + SHARED + "\n")
    await app.goals.create("Quietly plan the owner's surprise trip")
    secrets = [text.split("{")[0].strip().split("\n")[-1] for text in OWNER_ONLY.values()] + ["surprise trip"]

    async def turn(chat_id, sender, text, msg_id):
        before = len(turn_requests(app))
        await app.store.set_chat_auth_status(chat_id, "approved")
        await app.dispatch.presence.go_online(chat_id, parse_habits(""))
        await handlers.handle_message(app, tg(chat_id, sender, text, msg_id=msg_id))
        await drain_dispatch(app.dispatch)
        return json.dumps(turn_requests(app)[before:])

    owner_prompt = await turn(OWNER, OWNER, "hi dom", 10)
    # the controls: planted where the owner's own turn reads it (a chat-tagged line of the shared MEMORY.md is shown
    # nowhere, and a person's note only when they are in the chat)
    assert [secret for secret in secrets[:4] if secret not in owner_prompt] == []
    from dom.prompt import PromptCache

    held = PromptCache().snapshot(app.home, "owner_dm", OWNER, [FRIEND], app.dispatch.now())
    assert "borrowed money" in "\n".join(held.notes_blocks)
    assert "surprise trip" in await app.goals.turn_note("owner_dm", OWNER)
    for chat_id, text in ((GROUP, "hi dom, can you look something up?"), (FRIEND, "hi dom, can you look something up?")):
        prompt = await turn(chat_id, FRIEND, text, 20 + abs(chat_id) % 7)
        assert prompt, "the turn made no model request"
        assert "cello" in prompt  # what is shared with everyone is there
        assert not any(secret in prompt for secret in secrets), [secret for secret in secrets if secret in prompt]
        assert "private/" not in prompt and "PRIVATE" not in prompt


async def test_the_worker_sees_only_the_fixed_prompt_and_the_brief(make_app):
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await finished(app, task_id)
    system, user = app.client.requests[0][0]
    assert system["role"] == "system"
    assert system["content"].startswith(f"{GUEST_SYSTEM_PROMPT}\nBudget: step 0 of 50, 8 min left.")
    assert user == {"role": "user", "content": BRIEF}
    offered = {schema["function"]["name"] for schema in app.client.requests[0][1]}
    assert offered == {"browse", "read_page", "list_elements", "click", "fill", "press", "scroll", "finish"}


# ---- isolation ---------------------------------------------------------------------------------------------------------


async def run_container(tmp_path, name):
    docker = FakeDocker()

    def reply(request):
        return httpx.Response(200, json={"success": True, "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sandbox = LocalSandbox(local_config(tmp_path), run=docker, http=http, name=name)
        await sandbox.ensure_running()
        await sandbox.close()
    return docker, sandbox


async def test_the_guest_container_has_no_profile_no_logins_and_no_mounts_of_the_owners(tmp_path):
    docker, guest = await run_container(tmp_path, GUEST)
    [args] = docker.started()
    # The only mounts are Dom's read-only API gateway files (issue #233) and browser policy (issue #237), none of them
    # the owner's.
    mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "-v"]
    assert mounts == [arg for arg in (*GATEWAY_MOUNTS, *BROWSER_POLICY_MOUNT) if arg != "-v"]
    assert all(mount.endswith(":ro") for mount in mounts)
    assert not any("/home/gem" in arg or "/workspace" in arg or str(tmp_path) in arg for arg in args)
    assert not desktop_profile_path(local_config(tmp_path), GUEST).exists()  # no profile directory, on disk or anywhere
    assert docker.probes()  # the firewall is still proven before every start
    assert "--security-opt" in args and "--pids-limit" in args and "--memory" in args and not guest.workspace_mounted

    docker, _ = await run_container(tmp_path, DEFAULT)  # for contrast: the owner's container mounts all three, too
    [args] = docker.started()
    assert sum(arg == "-v" for arg in args) == 3 + (len(GATEWAY_MOUNTS) + len(BROWSER_POLICY_MOUNT)) // 2
    assert any(arg.endswith(":/home/gem/.config/browser") for arg in args) and any(arg.endswith(":/workspace") for arg in args)
    assert any(arg.endswith(":/projects") for arg in args)


async def test_a_guest_task_has_no_saved_logins_no_secrets_and_no_handoff_in_code(make_app):
    app = guest_app(make_app, call("saved_logins", site="example.org"), call("fill_saved_login", login_id=1), call("handoff", reason="log in"),
                    call("finish", result="Could not log in."), SAY)
    await approve(app)
    await app.desktop_permissions.save_login(site="example.org", label="x", username="u", password="p")
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await finished(app, task_id)
    replies = [message["content"] for message in app.client.requests[3][0] if message["role"] == "tool"]
    assert len(replies) == 3 and all("Tool error" in text and "example.org" not in text for text in replies)  # none ran

    # even if a tool were ever wired in, the owner-task wrappers refuse a guest run
    worker = app.desktop_worker.lanes[GUEST].worker
    run = Run(1, OWNER, "t", "p", "b", frozenset(), 5, 1e12, step=None, tool=None, guest=True, usage_chat=GROUP)
    for name in ("saved_logins", "fill_saved_login", "upload_file", "handoff"):
        assert (await worker._owner_tool(run, None, name, {"login_id": 1}))[:8] == "Blocked:"
    assert (await worker._fill_saved_login(run, None, {"login_id": 1}))[:8] == "Blocked:"
    assert "owner" in await request_secret(app, ask(app))


async def request_secret(app, ctx):
    from dom.tools import REQUEST_SECRET_TOOL

    return await REQUEST_SECRET_TOOL.handler({"label": "x", "reason": "y"}, ctx)


async def test_a_guest_browser_reads_only_public_pages_with_links_and_search(make_app):
    app = guest_app(make_app)
    worker = app.desktop_worker.guest_lane().worker
    box, own = Container(app.desktop_worker.hosts[0], "x"), OwnRun(None)
    for url in ("http://192.0.2.7/", "https://router" + ".local/", "file:///etc/passwd", "https://a.example.org:8443/", "https://user" + "@evil.example/"):
        assert (await worker._own_tool(own, box, "browse", {"url": url}))[:8] == "Blocked:"
    assert await worker._own_tool(own, box, "browse", {"url": "https://garden.example.org/hours"}) == {}
    assert (await worker._own_tool(own, box, "fill", {"selector": "#password", "text": "x"}))[:8] == "Blocked:"
    assert (await worker._own_tool(own, box, "click", {"selector_or_index": "button"}))[:8] == "Blocked:"
    box.url = "http://10.0.0" + ".1/"  # a page that redirected itself off the public web is closed before it is read
    box.navigated.clear()
    await worker._own_tool(own, box, "read_page", {})
    assert box.navigated == ["about:blank"]


async def test_a_never_site_rule_still_applies_to_a_guest_task(make_app):
    app = guest_app(make_app, call("browse", url="https://blocked.example.org/"), call("finish", result="Could not open it."), SAY)
    await app.desktop_permissions.set_site_rule("blocked.example.org", "visit_site", "never")
    await approve(app)
    await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    assert "set to Never on blocked.example.org" in app.client.requests[1][0][-1]["content"]
    assert app.boxes[GUEST].navigated == []  # refused before the page was opened


BLOCKED = "https://blocked.example.org/page"


@pytest.mark.parametrize("rule", ["never", "ask"])
async def test_a_link_to_a_blocked_site_ends_in_a_refusal_and_its_page_text_never_reaches_the_model(make_app, rule):
    """The site rule is checked after every page action, not only on `browse`. Ask counts as Never for a guest task,
    and no card is raised for it."""
    app = guest_app(make_app, call("browse", url="https://garden.example.org/links"), call("click", selector_or_index=1),
                    call("read_page"), call("finish", result="Could not get there."), SAY)
    await app.desktop_permissions.set_site_rule("blocked.example.org", "visit_site", rule)
    await approve(app)
    app.setup.update(element_list=[{"index": 1, "tag": "a", "text": "Away", "href": BLOCKED}], after_click=BLOCKED)
    await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    box = app.boxes[GUEST]
    seen = [m["content"] for request in app.client.requests for m in request[0] if m["role"] == "tool"]
    assert any("Blocked:" in text and "blocked.example.org" in text and "page was closed" in text for text in seen)
    assert not any("blocked.example.org" in text and "Text of the page" in text for text in seen)  # never read
    assert box.url == "about:blank"
    assert await app.store.pending_desktop_permission_requests() == []  # a guest task never raises an Ask card


async def test_a_redirect_to_a_never_site_is_refused_and_closed_on_every_page_tool(make_app):
    app = guest_app(make_app, call("browse", url="https://garden.example.org/go"), call("read_page"), call("list_elements"),
                    call("finish", result="Could not get there."), SAY)
    await app.desktop_permissions.set_site_rule("blocked.example.org", "visit_site", "never")
    await approve(app)
    app.setup.update(redirect=BLOCKED)  # the page the model was allowed to open sends the browser on
    await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    box = app.boxes[GUEST]
    seen = [m["content"] for request in app.client.requests for m in request[0] if m["role"] == "tool"]
    assert "blocked.example.org is set to Never" in seen[0] and "closed" in seen[0]
    assert box.url == "about:blank" and not any("Text of the page at https://blocked" in text for text in seen)


async def test_a_guest_task_may_follow_a_link_to_an_allowed_site(make_app):
    app = guest_app(make_app, call("browse", url="https://garden.example.org/links"), call("click", selector_or_index=1),
                    call("read_page"), call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    app.setup.update(element_list=[{"index": 1, "tag": "a", "text": "Hours", "href": "https://hours.example.org/"}],
                     after_click="https://hours.example.org/")
    await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    seen = [m["content"] for request in app.client.requests for m in request[0] if m["role"] == "tool"]
    assert any("Text of the page at https://hours.example.org/" in text for text in seen)


async def test_no_files_from_the_task_leave_it(make_app):
    app = guest_app(make_app, call("save_screenshot"), call("finish", result="Open 9 to 6.", files=["/home/gem/outbox/a.png"]), SAY)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await finished(app, task_id)
    await settled(app)
    assert not app.bot.of("document") and not any(call[0] in ("photo", "document") for call in app.bot.calls)
    assert "Tool error" in app.client.requests[1][0][-1]["content"]  # no screenshots are offered to a guest task


# ---- where it runs, and one at a time ------------------------------------------------------------------------------------


async def test_the_container_kept_for_guests_never_runs_the_owners_tasks(make_app):
    app = guest_app(make_app, hosts=[PI, REMOTE])
    fleet = app.desktop_worker
    assert fleet.guest_lane().name == GUEST and fleet.default == DEFAULT
    with pytest.raises(ValueError, match="kept for tasks that groups and friends ask for"):
        await fleet.enqueue(OWNER, "look at my account", GUEST)
    assert fleet.lane().name == DEFAULT and not fleet.for_guests(fleet.lane()) and not fleet.for_guests(fleet.lane("studio"))


async def test_without_a_guest_host_the_local_host_runs_a_guest_container_of_its_own(make_app):
    app = guest_app(make_app)
    assert app.desktop_worker.guest_lane().name == GUEST and app.desktop_worker.has_guest_host()
    remote = guest_app(make_app, hosts=[REMOTE])
    assert remote.desktop_worker.guest_lane() is None and not remote.desktop_worker.has_guest_host()
    assert not remote.guest_desktop.available()  # a remote sandbox cannot be reset between chats, so it never takes one
    with pytest.raises(ValueError, match="no desktop host"):
        await remote.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")


def test_a_remote_host_kept_for_guests_requires_remote_mode_and_confirmed_isolation(tmp_path):
    """A dedicated remote guest host is allowed only with mode='remote' and remote_isolation_confirmed=True."""
    with pytest.raises(ValueError, match="only for a dedicated remote desktop host"):
        DesktopHost.model_validate({"name": "studio", "mode": "local", "guest": True})
    with pytest.raises(ValueError, match="remote_isolation_confirmed = true"):
        DesktopHost.model_validate({"name": "studio", "mode": "remote", "url": "https://studio.example.org", "guest": True})
    raw = {"desktop": {"hosts": [{"name": "studio", "mode": "remote", "url": "https://studio.example.org", "guest": True}]}}
    with pytest.raises(ValueError, match="remote_isolation_confirmed"):
        validate_config(tmp_path, raw)
    # Confirmed isolated remote guest host is valid.
    confirmed = DesktopHost.model_validate({
        "name": "studio", "mode": "remote", "url": "https://studio.example.org",
        "remote_isolation_confirmed": True, "guest": True,
    })
    assert confirmed.guest is True and confirmed.remote_isolation_confirmed is True
    DesktopHost.model_validate({"name": "studio", "mode": "remote", "url": "https://studio.example.org", "guest": False})


async def test_two_guest_tasks_in_a_row_each_get_a_new_container_and_the_first_ones_is_gone(make_app):
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY, call("finish", result="Closed Mondays."), SAY)
    await approve(app)
    await approve(app, FRIEND, "Pat")
    first = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await finished(app, first)
    await settled(app)
    [one] = [box for box in app.built if box.name == GUEST]
    assert one.starts == 1 and one.stops >= 1 and one.status() == "stopped"  # removed, not kept for the next chat

    second = await app.desktop_worker.enqueue_guest("another lookup", FRIEND, "Pat", "Pat")
    await finished(app, second)
    guests = [box for box in app.built if box.name == GUEST]
    assert len(guests) == 2 and guests[1] is not one  # the next chat gets a container of its own
    assert guests[1].starts == 1 and guests[1].stops >= 1 and guests[1].status() == "stopped"
    assert one.starts == 1  # and the first one was never used again


@pytest.mark.parametrize("ending", ["failure", "cancel", "crash", "timeout"])
async def test_a_guest_container_is_removed_however_the_task_ends(make_app, ending):
    async def hang():
        await asyncio.sleep(30)

    async def out_of_time():
        raise TimeoutError  # what the task's time limit raises in whatever call it interrupts

    replies = {"failure": [lambda: asyncio.sleep(0, result=None)], "cancel": [hang], "crash": [lambda: 1 / 0], "timeout": [out_of_time]}[ending]
    app = guest_app(make_app, *replies, SAY)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    box = None
    async with asyncio.timeout(2):
        while (box := app.boxes.get(GUEST)) is None or box.starts < 1:  # a fast ending can pass "ready" unseen
            await asyncio.sleep(0.001)
    if ending == "cancel":
        await thinking(app)
        assert await app.desktop_worker.cancel(OWNER, task_id)
        await finished(app, task_id, "cancelled")
    else:
        await finished(app, task_id, "failed")
    await settled(app)
    assert box.starts == 1 and box.stops >= 1 and box.status() == "stopped"


async def test_a_restart_sweeps_a_guest_container_a_dead_process_left(make_app, tmp_path):
    from test_desktop_fleet import Docker, Gate, config

    app = make_app()
    docker = Docker()
    docker.running = {"dom-desktop-guest"}
    app.config = config(tmp_path).model_copy(update={"home": app.config.home})
    app.client = Gate()
    async with httpx.AsyncClient() as http:
        fleet = DesktopFleet(app, sandbox_factory=lambda host, name: LocalSandbox(app.config, run=docker, http=http, name=name, host=host))
        app.desktop_worker = fleet
        await fleet.recover()
        assert docker.running == set() and ("docker", "stop", "dom-desktop-guest") in docker.calls
        await fleet.close()


async def test_a_guest_task_queues_behind_an_owner_task_and_runs_when_it_ends(make_app):
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    fleet = app.desktop_worker
    owner_lane = fleet.lane()
    await owner_lane.sandbox.ensure_running()
    owner_lane.worker._job = asyncio.ensure_future(asyncio.sleep(30))  # the owner's task is working

    task_id = await fleet.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await asyncio.sleep(0.1)
    assert (await finished(app, task_id, "queued"))["status"] == "queued"  # waiting, not failed and not refused
    assert app.client.requests == []
    with pytest.raises(ValueError, match="on a task for someone else"):
        await fleet.enqueue_guest("another", FRIEND, "A friend", "Sam")  # one guest task at a time

    owner_lane.worker._job.cancel()
    owner_lane.sandbox.state = "stopped"
    row = await finished(app, task_id)
    assert row["status"] == "done" and row["result"] == "Open 9 to 6."


async def test_a_guest_task_stops_an_idle_owner_container_instead_of_waiting_out_its_timer(make_app):
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    fleet = app.desktop_worker
    owner_lane = fleet.lane()
    await owner_lane.sandbox.ensure_running()  # ready, with no task
    task_id = await fleet.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    assert (await finished(app, task_id))["status"] == "done"
    assert owner_lane.sandbox.stops == 1  # its logins stay in its profile on disk


async def test_an_owner_task_is_refused_while_a_guest_task_has_the_desktop(make_app):
    app = guest_app(make_app, lambda: asyncio.sleep(30), SAY)
    await approve(app)
    fleet = app.desktop_worker
    task_id = await fleet.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await thinking(app)
    with pytest.raises(ValueError, match="task for a chat"):
        await fleet.enqueue(OWNER, "my own errand")
    assert await fleet.cancel(OWNER, task_id)
    assert (await finished(app, task_id, "cancelled"))["status"] == "cancelled"


async def test_a_guest_task_gives_up_when_the_desktop_never_frees_up(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(
        update={"guest": GuestDesktopConfig(queue_minutes=0.01)})})
    fleet = app.desktop_worker
    owner_lane = fleet.lane()
    await owner_lane.sandbox.ensure_running()
    owner_lane.worker._job = asyncio.ensure_future(asyncio.sleep(30))
    task_id = await fleet.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    row = await finished(app, task_id, "failed")
    assert "the desktop stayed busy" in row["error"]
    assert await settled(app) == ["It opens at 9, closes at 6."]  # the chat hears a kind failure, in his voice
    owner_lane.worker._job.cancel()


# ---- the memory floor ----------------------------------------------------------------------------------------------------


async def test_the_free_memory_floor_holds_a_guest_task_back_until_there_is_room(make_app):
    free = [1000]
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    app.desktop_worker.hosts[0].free_memory = lambda: free[0]
    lane = app.desktop_worker.guest_lane()
    reason = await lane.worker.guest_admit()
    assert "not enough free memory on host default: 1000 MB free, 2112 MB needed" in reason  # 1600 + the 512 floor
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await asyncio.sleep(0.1)
    assert (await finished(app, task_id, "queued"))["status"] == "queued" and app.client.requests == []
    free[0] = 4000
    assert (await finished(app, task_id))["status"] == "done"


async def test_the_pi_runs_one_desktop_at_a_time():
    host = Container(__import__("dom.desktop.sandbox", fromlist=["Host"]).Host(PI, free_memory=lambda: 8000), "a")
    other = Container(host.host, GUEST)
    await host.ensure_running()
    with pytest.raises(Refused, match="Tasks for a chat run only while no other desktop container is running"):
        await other.ensure_running()
    await host.stop()
    await other.ensure_running()
    assert "task for a chat" in await host.host.refusal(host)


# ---- the limits --------------------------------------------------------------------------------------------------------


def reads(count):
    """Page reads that differ from one another, so the loop guard stays out of a test about budgets."""
    return [call("read_page", part=part) for part in range(1, count + 1)]


async def test_the_guest_step_limit_is_enforced_and_a_partial_report_still_counts(make_app):
    app = guest_app(make_app, *reads(10), call("finish", result="Only found the front page."), SAY, max_steps=5)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    row = await finished(app, task_id)
    # It extended itself once, nobody answered the card for a second time, and the report is never taken as done.
    assert (row["steps"], row["outcome"], row["error"], row["result"]) == (
        10, "partial", ENDED_SHORT["steps"], "Only found the front page.",
    )
    # Whatever Dom wrote, code adds the last line: the chat is never left thinking it finished.
    assert await settled(app, count=2) == ["It opens at 9, closes at 6.", "I only got part of the way."]
    assert "never claim you finished" in str(app.client.requests[-1][0])
    notice = app.bot.of("send", OWNER)[-1][2]
    assert notice.startswith("Partly done: guest task #") and "extended itself once without asking (+5 steps)" in notice

    spent = guest_app(make_app, *reads(10), SAY, max_steps=5)  # nothing from the wrap-up call: it fails
    await approve(spent)
    row = await finished(spent, await spent.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"), "failed")
    assert "step limit" in row["error"]


async def test_spend_per_task_and_per_day_stops_the_next_model_call_and_counts_for_that_chat(make_app):
    app = guest_app(make_app, task_cost_cap_usd=0.25, daily_cost_cap_usd=0.4)
    await approve(app)
    await approve(app, FRIEND, "Pat")
    now = datetime.now(timezone.utc)
    started = (now - timedelta(minutes=1)).isoformat()
    assert await app.guest_desktop.pause(GROUP, started) is None
    await app.store.record_usage(now.isoformat(), "desktop", "m", "example.org", GROUP, 0, 0, 0.3, 0)
    assert await app.guest_desktop.pause(GROUP, started) == "task cost cap of $0.25 reached"
    assert await app.guest_desktop.pause(FRIEND, started) is None  # another chat's spend is its own
    later = (now + timedelta(minutes=1)).isoformat()  # a new task today: the day's budget is what is left of it
    assert await app.guest_desktop.pause(GROUP, later) is None
    await app.store.record_usage(now.isoformat(), "desktop", "m", "example.org", GROUP, 0, 0, 0.2, 0)
    assert await app.guest_desktop.pause(GROUP, later) == "this chat's desktop budget for today is used"
    assert "budget for today is used" in await request(app)  # and it is not even offered the owner's card
    assert app.bot.of("send", OWNER) == []
    await app.store.set_chat_auth_status(GROUP, "blocked")
    assert await app.guest_desktop.pause(GROUP, later) == "model calls are not allowed"


async def test_the_task_cost_cap_stops_a_running_guest_task_and_its_calls_are_kind_desktop_for_the_chat(make_app):
    app = guest_app(make_app, task_cost_cap_usd=0.15)
    await approve(app)

    def respond(request):
        body = json.loads(request.content)
        reply = call("read_page") if body.get("tools") else {"content": "invalid"}
        return httpx.Response(200, json={"choices": [{"message": reply}], "usage": {"cost": 0.1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = ChatClient(app.config.models["chat"], None, http, usage=UsageRecorder(app.store))
        task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
        row = await finished(app, task_id, "failed")
        await settled(app)
    assert row["error"] == "task cost cap of $0.15 reached"
    rows = await app.store._run(lambda: app.store._conn.execute("SELECT kind, chat_id FROM usage ORDER BY id").fetchall())
    assert {tuple(r) for r in rows} == {("desktop", GROUP)} and len(rows) == 2  # two task calls, and none for the reply


async def test_a_task_at_its_cap_makes_no_further_paid_call_and_the_chat_hears_a_fixed_line(make_app):
    """The reply and the failure message are paid calls, so they run under the task and day caps like the steps."""
    app = guest_app(make_app, task_cost_cap_usd=0.15)
    await approve(app)
    paid = []

    def respond(request):
        body = json.loads(request.content)
        paid.append(bool(body.get("tools")))
        reply = call("read_page") if body.get("tools") else {"content": json.dumps({"bubbles": [{"text": "Made up reply"}]})}
        return httpx.Response(200, json={"choices": [{"message": reply}], "usage": {"cost": 0.1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app.client = ChatClient(app.config.models["chat"], None, http, usage=UsageRecorder(app.store))
        row = await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"), "failed")
        texts = await settled(app)
    assert row["error"] == "task cost cap of $0.15 reached"
    assert paid == [True, True]  # the task's two steps; no call to write the failure message
    assert texts == [guest_desktop.COULD_NOT]  # a fixed line, not the model's


async def test_guest_report_does_not_send_when_blocked_during_writing(make_app):
    async def revoke():
        await app.store.set_chat_auth_status(GROUP, "blocked")
        return SAY

    app = guest_app(make_app, revoke)
    await approve(app)
    await app.guest_desktop.say(GROUP, guest_desktop.NOTE_NO, guest_desktop.NO, filtered=True)
    assert (await app.store.get_chat_auth_status(GROUP))["authorization_status"] == "blocked"
    assert app.bot.of("send", GROUP) == []


async def test_a_chat_at_its_day_cap_gets_a_fixed_line_instead_of_a_written_answer(make_app):
    async def last_step():
        await app.store.record_usage(datetime.now(timezone.utc).isoformat(), "desktop", "m", "example.org", GROUP, 0, 0, 0.5, 0)
        return call("finish", result="Open 9 to 6.")

    app = guest_app(make_app, last_step, SAY, daily_cost_cap_usd=0.4)
    await approve(app)
    row = await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    assert row["result"] == "Open 9 to 6."
    assert await settled(app) == [guest_desktop.COULD_NOT]
    assert len(app.client.requests) == 1  # the answer was never written: the reply call was not made

    rejected = guest_app(make_app, SAY, daily_cost_cap_usd=0.4)  # the owner's No is also said in a paid call
    await approve(rejected)
    await rejected.store.record_usage(datetime.now(timezone.utc).isoformat(), "desktop", "m", "example.org", GROUP, 0, 0, 0.5, 0)
    await rejected.guest_desktop.say(GROUP, guest_desktop.NOTE_NO, guest_desktop.NO)
    assert await settled(rejected) == [guest_desktop.NO] and rejected.client.requests == []


async def test_the_tool_and_the_worker_respect_the_area_spend_cap(make_app):
    app = guest_app(make_app)
    await approve(app)
    app.config = app.config.model_copy(update={"area_spend_caps_usd": {"desktop": 0.01}})
    await app.dispatch.usage.record("desktop", "mock", "example.org", {"cost": 0.5})
    assert await app.guest_desktop.pause(GROUP, datetime.now(timezone.utc).isoformat()) == "paused by a spend cap"


# ---- what goes back to the chat ------------------------------------------------------------------------------------------


async def test_the_answer_has_no_links_and_never_repeats_private_notes(make_app):
    linked = {"content": json.dumps({"bubbles": [{"text": "Open 9 to 6, see https://garden.example.org/hours or www.garden.example.org"}]})}
    app = guest_app(make_app, call("finish", result="x"), linked)
    await approve(app)
    await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    [text] = await settled(app)
    assert "http" not in text and "www" not in text and text.startswith("Open 9 to 6")

    private = app.home.root / "private"
    private.mkdir(exist_ok=True)
    (private / "NOTES.md").write_text("The owner keeps a safe behind the blue painting\n")
    leak = {"content": json.dumps({"bubbles": [{"text": "FYI the owner keeps a safe behind the blue painting, by the way"}]})}
    other = guest_app(make_app, call("finish", result="x"), leak)
    await approve(other)
    await finished(other, await other.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    assert await settled(other) == [guest_desktop.COULD_NOT]


async def test_a_failed_or_cancelled_task_tells_the_chat_nothing_about_why(make_app):
    app = guest_app(make_app, lambda: asyncio.sleep(0, result=None), SAY)  # the first model call fails
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await finished(app, task_id, "failed")
    [text] = await settled(app)
    assert text == "It opens at 9, closes at 6."
    owner = " ".join(text for _, _, text, _ in app.bot.of("send", OWNER))
    assert f"Stopped: guest task #{ref(app, 'd', task_id)} for Book club" in owner  # the owner is told, with the reason


async def test_a_restart_fails_a_running_guest_task_and_the_chat_hears_it_did_not_work_out(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    store = app.store
    task_id = await store.enqueue_desktop_task(OWNER, BRIEF, GUEST, guest=(GROUP, "Book club", "Sam"))
    await store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    await app.desktop_worker.recover()
    row = await finished(app, task_id, "failed")
    assert row["error"] == "Dom restarted"
    assert await settled(app) == ["It opens at 9, closes at 6."]


async def test_the_dashboard_cannot_start_the_computer_kept_for_guests(make_app):
    from dom.web.desktop import run_computer_action

    app = guest_app(make_app)
    lane = app.desktop_worker.guest_lane()
    assert "kept for tasks that groups and friends ask for" in await run_computer_action(app, lane, "start")
    assert lane.status() == "stopped"
    owner = app.desktop_worker.lane()
    assert await run_computer_action(app, owner, "start") == "Computer ready."


def test_no_desktop_host_may_be_named_guest():
    from dom.config import DesktopHost
    with pytest.raises(ValueError, match="cannot be named guest"):
        DesktopHost(name="guest", mode="remote", url="http://box:8080")


async def test_a_page_whose_address_cannot_be_read_is_closed_for_a_guest_task(make_app, monkeypatch):
    """A guest task never keeps a page whose site could not be checked, so a slow URL read cannot let a Never site's
    text through."""
    app = guest_app(make_app, call("browse", url="https://garden.example.org/links"), call("read_page"),
                    call("finish", result="Could not read it."), SAY)
    await approve(app)

    from dom.desktop.worker import DesktopWorker

    async def unreadable(client):
        return None

    monkeypatch.setattr(DesktopWorker, "_browser_host", staticmethod(unreadable))
    await finished(app, await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    seen = [m["content"] for request in app.client.requests for m in request[0] if m["role"] == "tool"]
    assert any("address could not be read" in text and "closed" in text for text in seen), seen
    assert not any("Text of the page" in text for text in seen)
    assert app.boxes[GUEST].url == "about:blank"


async def test_session_approval_grants_timed_access_and_delivers_verified_screenshots(make_app):
    """Tapping Today + 3h screenshots grants a day pass and a screenshot window for that chat: subsequent tasks auto-start (even when
    asked by the owner in the group), save_screenshot is enabled, and verified PNG screenshots are sent to the chat."""
    from types import SimpleNamespace

    app = guest_app(
        make_app,
        call("browse", url="https://garden.example.org/"),
        call("save_screenshot", name="frontpage"),
        call("finish", result="Here is the front page.", files=["/home/gem/outbox/guest-frontpage.png"]),
        SAY,
        call("finish", result="Second lookup done."),
        SAY,
    )
    sent_photos = []

    async def fake_send_photo(chat_id, photo, **kwargs):
        sent_photos.append((chat_id, photo.filename, photo.data))
        return SimpleNamespace(message_id=999)

    app.bot.send_photo = fake_send_photo
    await approve(app)
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book club")

    assert "Asked the owner" in await request(app, brief="screenshot the front page")
    pending = await cards(app)
    ok, label = await app.desktop_permissions.decide(pending["id"], "session", via="dashboard")
    assert (ok, label) == (True, "✅ Allowed today (+ screenshots)")

    async with asyncio.timeout(5):
        while not await app.store.desktop_tasks(OWNER):
            await asyncio.sleep(0.01)
    first_id = (await app.store.desktop_tasks(OWNER))[0]["id"]
    await finished(app, first_id)
    assert await settled(app) == ["It opens at 9, closes at 6."]
    # The task's row reads done before its report is out: the screenshot follows the text, and the lane is free only
    # once both are sent, so wait for the guest lane to finish its job rather than for the text alone.
    async with asyncio.timeout(2):
        while app.desktop_worker.guest_lane().worker.busy():
            await asyncio.sleep(0.001)
    assert len(sent_photos) == 1 and sent_photos[0][0] == GROUP and sent_photos[0][1] == "screenshot.png"

    # During the active session, a second request (even from OWNER in the group!) auto-starts without a new card.
    assert await app.guest_desktop.session_grant(GROUP) is not None
    auto_reply = await request(app, sender=OWNER, brief="check opening hours")
    assert "day pass" in auto_reply
    assert await app.store.pending_desktop_permission_requests() == []


async def test_remote_isolated_guest_host_resets_before_and_after_each_task(make_app):
    """A dedicated remote host with guest=True and remote_isolation_confirmed=True runs guest tasks, refuses owner
    tasks, and calls reset_guest() before and after every task."""
    remote_guest = DesktopHost(
        name="macguest", mode="remote", url="https://guest.example.org",
        remote_isolation_confirmed=True, guest=True,
    )
    app = guest_app(make_app, call("finish", result="Checked remotely."), SAY, hosts=[remote_guest])
    fleet = app.desktop_worker
    assert fleet.has_guest_host() is True
    lane = fleet.guest_lane()
    assert lane is not None and lane.name == "macguest" and fleet.for_guests(lane) is True
    with pytest.raises(ValueError, match="kept for tasks that groups and friends ask for"):
        await fleet.enqueue(OWNER, "owner task", container="macguest")

    await approve(app)
    task_id = await fleet.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await finished(app, task_id)
    assert app.boxes["macguest"].resets == 2  # once before the task starts, once in finally after it ends


# ---- the step budget -------------------------------------------------------------------------------------------------


def test_the_guest_step_budget_follows_the_owners_unless_it_is_set():
    assert DesktopConfig(max_steps=40).guest_max_steps == 40
    assert DesktopConfig(max_steps=40, guest=GuestDesktopConfig(max_steps=12)).guest_max_steps == 12
    assert DesktopConfig().guest_max_steps == DesktopConfig().max_steps


async def test_a_guest_task_runs_on_the_owners_step_budget_by_default(make_app):
    app = guest_app(make_app, *reads(12), call("finish", result="Found it."), SAY)
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={"max_steps": 6})})
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    row = await finished(app, task_id)
    assert (row["steps"], row["steps_budget"], row["error"]) == (12, 6, ENDED_SHORT["steps"])  # the owner's 6, extended once


async def out_of_steps_card(app):
    async with asyncio.timeout(2):
        while not (cards := [c for c in app.bot.of("send", OWNER) if "Keep going" in str(c[3].get("reply_markup"))]):
            await asyncio.sleep(0.001)
    return cards[0]


async def test_a_guest_task_out_of_steps_asks_the_owner_and_keep_going_adds_steps(make_app):
    from test_desktop_budget import press

    app = guest_app(make_app, *reads(11), call("finish", result="All found."), SAY, max_steps=5, handoff_seconds=30)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    card = await out_of_steps_card(app)
    assert f"#{ref(app, 'd', task_id)}" in card[2] and "Book club" in card[2] and "10 steps" in card[2]
    keep, wrap = card[3]["reply_markup"].inline_keyboard[0]
    assert keep.text == "Keep going (+5 steps)" and wrap.text == "Wrap up now"
    await press(app, card, 0)
    row = await finished(app, task_id)
    assert (row["result"], row["steps_budget"], row["extra_steps"], row["steps"]) == ("All found.", 5, 10, 12)
    assert row["error"] is None
    assert await settled(app) == ["It opens at 9, closes at 6."]
    assert any("Kept going (+5 steps)" in str(c) for c in app.bot.of("markup"))


async def test_wrap_up_now_ends_a_guest_task_with_what_it_found(make_app):
    from test_desktop_budget import press

    app = guest_app(make_app, *reads(10), call("finish", result="Only the front page."), SAY, max_steps=5, handoff_seconds=30)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    await press(app, await out_of_steps_card(app), 1)
    row = await finished(app, task_id)
    assert (row["error"], row["result"], row["extra_steps"]) == (ENDED_SHORT["steps"], "Only the front page.", 5)


# ---- the owner starts a guest task from his DM -----------------------------------------------------------------------


def owner_ask(app):
    return TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app)


async def run_tool(app, chat="Book club", brief=BRIEF):
    from dom.tools import GUEST_DESKTOP_ACCESS

    return await GUEST_DESKTOP_ACCESS.handler({"action": "run", "chat": chat, "brief": brief}, owner_ask(app))


async def test_the_owner_run_asks_on_a_card_with_the_exact_brief_and_queues_nothing_before_he_allows(make_app):
    app = guest_app(make_app, call("finish", result="Opens at 9."), SAY)
    await approve(app)
    answer = await run_tool(app)
    assert "Sent the owner a card" in answer and "Queued" not in answer
    pending = await cards(app)
    [(_, owner, text, kwargs)] = app.bot.of("send", OWNER)
    assert owner == OWNER and not app.bot.of("send", GROUP)  # the chat asked nothing and hears nothing
    assert f"Chat: Book club (group, {GROUP})" in text and BRIEF in text and "exactly what will run" in text
    # The dashboard shows the same chat line, so two chats with one title are told apart there too.
    assert pending["detail"].startswith(f"Book club (group, {GROUP}): ")
    buttons = [button.text for row in kwargs["reply_markup"].inline_keyboard for button in row]
    assert buttons == ["Allow once", "Reject"]  # no timed session, no allow always
    assert await app.store.desktop_tasks(OWNER) == []  # nothing is queued until Allow once
    assert "already a card" in await run_tool(app)  # one card per chat
    assert await app.desktop_permissions.decide(pending["id"], "once", via="dashboard") == (True, "✅ Allowed once")
    row = await guest_task(app)
    assert (row["container"], row["guest_chat_id"], row["guest_chat_title"], row["guest_asker"], row["brief"]) == (
        GUEST, GROUP, "Book club", "the owner", BRIEF,  # the brief on the card, as written
    )
    await finished(app, row["id"])
    assert await settled(app) == ["It opens at 9, closes at 6."]  # the answer went to the group
    assert row["container"] != DEFAULT


async def test_an_owner_run_cannot_be_allowed_for_a_session_at_the_api_and_offers_none(make_app, browser):
    app = guest_app(make_app, call("finish", result="Opens at 9."), SAY)
    await approve(app)
    await run_tool(app)
    pending = await cards(app)
    async with browser(app) as client:
        view = (await client.get("/api/access")).json()
        [row] = view["pending_permissions"]
        assert row["can_allow_session"] is False
        [waiting] = (await client.get("/api/waiting")).json()["desktop_permissions"]
        assert waiting["can_allow_session"] is False
        refused = (await client.post("/api/access/decide", json={"id": pending["id"], "decision": "session"}, headers=POST_HEADERS)).json()
        assert refused["ok"] is False and "only be allowed once" in refused["message"]
        assert (await app.store.get_desktop_permission_request(pending["id"]))["status"] == "pending"
        assert await app.guest_desktop.session_grant(GROUP) is None
        allowed = (await client.post("/api/access/decide", json={"id": pending["id"], "decision": "once"}, headers=POST_HEADERS)).json()
    assert allowed["ok"] is True
    assert (await guest_task(app))["brief"] == BRIEF


async def test_a_guests_own_request_offers_a_session_on_the_dashboard(make_app, browser):
    app = guest_app(make_app, SAY)
    await approve(app)
    await request(app)
    await cards(app)
    async with browser(app) as client:
        [row] = (await client.get("/api/access")).json()["pending_permissions"]
    assert row["can_allow_session"] is True


async def test_an_owner_run_for_a_friends_dm_names_its_kind_and_id(make_app):
    app = guest_app(make_app, SAY)
    await approve(app, FRIEND, title="Book club")
    await run_tool(app, chat=str(FRIEND))
    pending = await cards(app)
    [(_, _, text, _)] = app.bot.of("send", OWNER)
    assert f"Chat: Book club (friend's DM, {FRIEND})" in text
    assert pending["detail"].startswith(f"Book club (friend's DM, {FRIEND}): ")


async def test_a_rejected_or_unanswered_owner_run_queues_nothing_and_the_chat_is_never_told(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    await run_tool(app)
    await app.desktop_permissions.decide((await cards(app))["id"], "reject", via="dashboard")
    await asyncio.sleep(0.05)
    assert await app.store.desktop_tasks(OWNER) == [] and app.bot.of("send", GROUP) == []

    expired = guest_app(make_app, SAY)
    await approve(expired)
    guest_desktop.APPROVAL_TIMEOUT, original = 0.05, guest_desktop.APPROVAL_TIMEOUT
    try:
        await run_tool(expired)
        await asyncio.sleep(0.3)
    finally:
        guest_desktop.APPROVAL_TIMEOUT = original
    assert await expired.store.desktop_tasks(OWNER) == [] and expired.bot.of("send", GROUP) == []
    assert await expired.store.pending_desktop_permission_requests() == []
    assert "already a card" not in await run_tool(expired)  # the chat can be asked about again


async def test_an_owner_run_card_brief_that_repeats_something_private_gets_no_card(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    private = app.home.root / "private"
    private.mkdir(exist_ok=True)
    (private / "USER.md").write_text("The owner has a lighthouse tattoo on the left shoulder\n")
    assert "repeats something private" in await run_tool(app, brief="find shops that do the owner has a lighthouse tattoo on the left shoulder")
    assert app.bot.of("send", OWNER) == [] and await app.store.pending_desktop_permission_requests() == []


async def test_the_guest_run_tool_refuses_what_the_card_flow_refuses(make_app):
    app = guest_app(make_app, SAY)
    await approve(app)
    private = app.home.root / "private"
    private.mkdir(exist_ok=True)
    (private / "USER.md").write_text("The owner has a lighthouse tattoo on the left shoulder\n")
    assert "repeats something private" in await run_tool(app, brief="find shops that do the owner has a lighthouse tattoo on the left shoulder")
    assert "1 to" in await run_tool(app, brief="  ")
    assert "Choose a single approved chat" in await run_tool(app, chat="Nowhere")
    friend_ctx = ask(app)
    from dom.tools import GUEST_DESKTOP_ACCESS

    refused = await GUEST_DESKTOP_ACCESS.handler({"action": "run", "chat": "Book club", "brief": BRIEF}, friend_ctx)
    assert "Only the owner" in refused
    assert await app.store.desktop_tasks(OWNER) == []


async def test_the_guest_run_tool_waits_for_a_busy_guest_desktop_and_a_used_up_day(make_app):
    app = guest_app(make_app, call("finish", result="Opens at 9."), SAY)
    await approve(app)
    assert "Sent the owner a card" in await run_tool(app)
    await app.desktop_permissions.decide((await cards(app))["id"], "once", via="dashboard")
    await guest_task(app)
    async with asyncio.timeout(2):  # the card's own bookkeeping ends a moment after the task row appears
        while app.guest_desktop._pending:
            await asyncio.sleep(0.001)
    assert "already on a task for someone else" in await run_tool(app)  # one guest task at a time


async def test_the_guest_run_tool_stops_at_the_chats_daily_spend_cap(make_app):
    capped = guest_app(make_app, SAY, daily_cost_cap_usd=0.01)
    await approve(capped)

    async def spent(chat_id):
        return 0.5

    capped.guest_desktop.spent_today = spent
    assert "budget for today is used" in await run_tool(capped)


# ---- the day pass ------------------------------------------------------------------------------------------------------


async def allow_one(app, decision="once"):
    """A chat asks, the owner allows it, and the task runs to its end."""
    assert "Asked the owner" in await request(app)
    assert (await app.desktop_permissions.decide((await cards(app))["id"], decision, via="dashboard"))[0]
    row = await guest_task(app)
    await finished(app, row["id"])
    await settled(app)
    async with asyncio.timeout(2):
        while app.desktop_worker.guest_lane().worker.busy():
            await asyncio.sleep(0.001)
    return row


def passes(app):
    return [c for c in app.bot.of("send", OWNER) if c[2].startswith("Day pass: ")]


async def test_after_one_allow_a_chat_runs_read_only_tasks_without_a_card_until_midnight(make_app):
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY, call("finish", result="Closed Mondays."), SAY)
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.presence.tz = ZoneInfo("Asia/Singapore")
    app.dispatch.now = lambda: datetime(2026, 3, 4, 15, 30, tzinfo=timezone.utc)  # 23:30 for the owner
    await approve(app)
    first = await allow_one(app)

    grant = await app.guest_desktop.session_grant(GROUP)
    assert grant["until"] == datetime(2026, 3, 4, 16, 0, tzinfo=timezone.utc)  # his midnight, not UTC's
    assert grant["screenshots"] is False and await app.guest_desktop.screenshots_allowed(GROUP) is False
    [(_, _, text, kwargs)] = passes(app)
    assert text.startswith("Day pass: Book club") and "read-only tasks need no card until midnight." in text
    assert "Never logins, uploads, downloads or other forms." in text
    [revoke] = [b for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert (revoke.text, revoke.callback_data) == ("Revoke day pass", f"gpass:revoke:{GROUP}")
    report = [c for c in app.bot.of("send", OWNER) if c[2].startswith("Done: guest task")][-1]
    assert "Day pass: read-only tasks need no card until midnight." in report[2]
    assert "gpass:revoke" in str(report[3]["reply_markup"])
    # Kept in the store, so a restart keeps it.
    assert await guest_desktop.GuestDesktop(app).session_grant(GROUP) == grant

    assert not [c for c in app.bot.of("send", OWNER) if "started on a day pass" in c[2]]  # the first had its card
    assert "day pass" in await request(app, brief="check the closing days")
    [(_, _, started, kwargs)] = [c for c in app.bot.of("send", OWNER) if "started on a day pass" in c[2]]
    assert started.startswith("Guest task started on a day pass: Book club") and "check the closing days" in started
    assert kwargs["disable_notification"] is True  # silent: there is nothing to tap
    [revoke] = [b for row in kwargs["reply_markup"].inline_keyboard for b in row if b.text == "Revoke day pass"]
    assert revoke.callback_data == f"gpass:revoke:{GROUP}"
    second = await app.desktop_worker.guest_lane().worker.app.store.desktop_tasks(OWNER)
    newest = max(second, key=lambda row: row["id"])
    assert newest["id"] != first["id"]
    await finished(app, newest["id"])
    assert await app.store.pending_desktop_permission_requests() == []
    offered = {schema["function"]["name"] for schema in app.client.requests[2][1]}
    assert offered == {"browse", "read_page", "list_elements", "click", "fill", "press", "scroll", "finish"}  # still read-only
    history = await app.desktop_permissions.history(action="guest_desktop")
    assert [(row["status"], row["decided_via"]) for row in history][0] == ("auto_allowed", "day_pass")

    app.dispatch.now = lambda: datetime(2026, 3, 4, 16, 1, tzinfo=timezone.utc)
    assert await app.guest_desktop.session_grant(GROUP) is None


async def test_the_owner_revokes_a_day_pass_with_its_button_and_nobody_else_can(make_app):
    from test_desktop_budget import tap

    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    await allow_one(app)
    await tap(app, f"gpass:revoke:{GROUP}", user=FRIEND)
    assert await app.guest_desktop.session_grant(GROUP) is not None
    await tap(app, f"gpass:revoke:{GROUP}")
    assert await app.guest_desktop.session_grant(GROUP) is None
    assert any("Day pass revoked" in str(c) for c in app.bot.of("markup"))
    assert "Asked the owner" in await request(app, brief="check the closing days")  # a card again
    await cards(app)


@pytest.mark.parametrize("answer", ["reject", "owner run"])
async def test_a_rejected_request_and_an_owner_run_give_no_day_pass(make_app, answer):
    app = guest_app(make_app, call("finish", result="Opens at 9."), SAY)
    await approve(app)
    if answer == "reject":
        await request(app)
        await app.desktop_permissions.decide((await cards(app))["id"], "reject", via="dashboard")
        await settled(app)
    else:
        await run_tool(app)
        await app.desktop_permissions.decide((await cards(app))["id"], "once", via="dashboard")
        await finished(app, (await guest_task(app))["id"])
        await settled(app)
    assert await app.guest_desktop.session_grant(GROUP) is None and passes(app) == []


async def test_a_day_pass_never_shortens_what_the_chat_has(make_app):
    app = guest_app(make_app)
    app.dispatch.presence.tz = ZoneInfo("UTC")
    app.dispatch.now = lambda: datetime(2026, 3, 4, 22, 0, tzinfo=timezone.utc)
    guests = app.guest_desktop
    long = await guests.grant_session(GROUP, hours=12)
    assert await guests.grant_day_pass(GROUP) == long and (await guests.session_grant(GROUP))["screenshots"]
    await guests.revoke_session(GROUP)
    # Three hours of screenshots run past midnight, and so does the pass that carries them.
    assert await guests.grant_day_pass(GROUP, screenshot_hours=3) == datetime(2026, 3, 5, 1, 0, tzinfo=timezone.utc)
    app.dispatch.now = lambda: datetime(2026, 3, 4, 23, 0, tzinfo=timezone.utc)
    await guests.grant_day_pass(GROUP)
    assert (await guests.session_grant(GROUP))["screenshots_until"] == datetime(2026, 3, 5, 1, 0, tzinfo=timezone.utc)


async def test_a_session_stored_by_an_earlier_version_still_reads(make_app):
    app = guest_app(make_app)
    app.dispatch.now = lambda: datetime(2026, 3, 4, 12, 0, tzinfo=timezone.utc)
    for shots in (True, False):
        await app.store.kv_set(
            f"{guest_desktop.SESSION_KEY_PREFIX}{GROUP}",
            json.dumps({"until": "2026-03-04T13:00:00+00:00", "screenshots": shots}),
        )
        assert (await app.guest_desktop.session_grant(GROUP))["screenshots"] is shots


async def test_a_chat_is_told_in_code_when_a_task_got_only_part_of_the_way_or_stuck(make_app):
    for outcome, line in (("partial", "I only got part of the way."), ("blocked", "I got stuck.")):
        app = guest_app(make_app, call("finish", result="The front page.", outcome=outcome), SAY)
        await approve(app)
        task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
        await finished(app, task_id)
        assert await settled(app, count=2) == ["It opens at 9, closes at 6.", line]
    done = guest_app(make_app, call("finish", result="Opens at 9."), SAY)
    await approve(done)
    await finished(done, await done.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam"))
    assert await settled(done) == ["It opens at 9, closes at 6."]


async def test_no_day_pass_is_given_when_the_allowed_task_could_not_be_queued(make_app):
    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)

    async def busy(*args, **kwargs):
        raise ValueError("I'm already on a task for someone else")

    app.desktop_worker.enqueue_guest = busy
    assert "Asked the owner" in await request(app)
    assert (await app.desktop_permissions.decide((await cards(app))["id"], "once", via="dashboard"))[0]
    assert await settled(app) == [guest_desktop.NO]
    assert await app.guest_desktop.session_grant(GROUP) is None and passes(app) == []


async def test_revoking_a_day_pass_cancels_the_tasks_still_waiting_to_start(make_app):
    from test_desktop_budget import tap

    app = guest_app(make_app, call("finish", result="Open 9 to 6."), SAY)
    await approve(app)
    await app.guest_desktop.grant_day_pass(GROUP)
    fleet = app.desktop_worker
    owner_lane = fleet.lane()
    await owner_lane.sandbox.ensure_running()
    owner_lane.worker._job = asyncio.ensure_future(asyncio.sleep(30))  # the owner's task holds the desktop
    task_id = await fleet.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    other = await app.store.enqueue_desktop_task(OWNER, "another", "pi", guest=(FRIEND, "A friend", "Sam"))
    assert (await finished(app, task_id, "queued"))["status"] == "queued"
    await tap(app, f"gpass:revoke:{GROUP}")
    assert (await finished(app, task_id, "cancelled"))["status"] == "cancelled"
    assert await app.guest_desktop.session_grant(GROUP) is None
    assert (await app.store.get_desktop_task(OWNER, other))["status"] == "queued"  # another chat's task is left alone
    assert await settled(app) == [guest_desktop.NO]  # the chat is told kindly that it cannot be done now
    assert "stopped 1 waiting task" in str(await app.store.get_recent_chat_window(str(OWNER), 40))
    owner_lane.worker._job.cancel()


async def test_turning_guest_tasks_off_ends_every_day_pass(make_app):
    app = guest_app(make_app)
    await app.guest_desktop.grant_day_pass(GROUP)
    await app.guest_desktop.grant_day_pass(FRIEND, screenshot_hours=3)
    await app.desktop_permissions.set_policy("guest_desktop", "ask")
    assert await app.guest_desktop.session_grant(GROUP) is not None
    await app.desktop_permissions.set_policy("guest_desktop", "never")
    assert await app.guest_desktop.session_grant(GROUP) is None and await app.guest_desktop.session_grant(FRIEND) is None


async def test_the_dashboard_card_tells_the_screenshot_window_the_owner_configured(make_app):
    app = guest_app(make_app, call("finish", result="x"), SAY)
    app.config = app.config.model_copy(update={"desktop": app.config.desktop.model_copy(update={
        "guest": app.config.desktop.guest.model_copy(update={"session_hours": 5}),
    })})
    await approve(app)
    await request(app)
    await cards(app)
    [card] = await app.desktop_permissions.pending_requests()
    assert card["can_allow_session"] is True and card["session_hours"] == 5


async def test_a_guest_task_that_runs_out_of_time_wraps_up_and_is_not_extended(make_app, monkeypatch):
    async def stuck():
        # The page read hangs; the event loop's clock jumps to just past the point where the work stops (the budget less
        # the part kept for the wrap-up), so nothing here depends on how fast the machine is.
        loop = asyncio.get_running_loop()
        real = loop.time
        monkeypatch.setattr(loop, "time", lambda: real() + 55)
        await asyncio.Future()

    app = guest_app(make_app, call("read_page"), call("finish", result="Got the front page."), SAY, max_minutes=1)
    app.setup["markdown"] = stuck
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    # `finished` times out on the loop's clock, which this test moves: wait on the real one instead.
    ends = time.monotonic() + 30
    while (row := next(r for r in await app.store.desktop_tasks(OWNER) if r["id"] == task_id))["status"] != "done":
        assert time.monotonic() < ends, row
        await asyncio.sleep(0.001)
    assert (row["outcome"], row["error"], row["result"]) == ("partial", ENDED_SHORT["time"], "Got the front page.")
    assert row["auto_extra_steps"] == 0 and row["extra_steps"] == 0  # a time-out alone adds no steps
    assert not [c for c in app.bot.of("send", OWNER) if "Keep going" in str(c[3].get("reply_markup"))]
    assert await settled(app, count=2) == ["It opens at 9, closes at 6.", "I only got part of the way."]


async def test_the_first_extension_of_a_guest_task_adds_steps_and_no_time(make_app):
    app = guest_app(make_app, *reads(7), call("finish", result="Found it."), SAY, max_steps=5)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest(BRIEF, GROUP, "Book club", "Sam")
    row = await finished(app, task_id)
    assert (row["outcome"], row["steps"], row["auto_extra_steps"]) == ("done", 8, 5)
    after = [m["content"] for m in app.client.requests[7][0] if m["role"] == "tool"][-1]
    # The working time is the guest's 10 minutes less the part kept for the wrap-up (about 8), not 20 minutes more.
    assert re.search(r"step 7 of 10, [89] min left", after)
