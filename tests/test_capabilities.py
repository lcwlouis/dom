import re

import pytest

from dom import capabilities
from dom._version import VERSION
from dom.config import DesktopConfig
from dom.desktop.fleet import DesktopFleet
from dom.tools import Tool, enabled_tools
from test_desktop_worker import Sandbox
from test_usage import deliver, online
from test_google import setup  # noqa: F401  (a fixture)
from tghelpers import GROUP, OWNER, tg, turn_requests
from types import SimpleNamespace

TAIL_MARKER = "</chat_window>"
REPLY = '{"no_response": false, "react": null, "bubbles": [{"text": "x"}]}'


def _ready_desktop(app, mode, *, builds_enabled=True, guest=False):
    host = {"name": "box", "mode": mode}
    if mode == "remote":
        host.update(url="https://desktop.example.test", guest=guest, remote_isolation_confirmed=guest)
    desktop = DesktopConfig(hosts=[host], builds={"enabled": builds_enabled})
    app.config = app.config.model_copy(update={"desktop_mode": mode, "desktop": desktop})
    app.desktop_worker = DesktopFleet(app, sandbox_factory=lambda host, name: Sandbox())


@pytest.mark.parametrize(("mode", "builds_enabled", "reason"), [
    ("off", True, "builds are off here"),
    ("local", False, "builds are off here"),
    ("remote", True, "builds run only in a local desktop container"),
])
async def test_draft_plugin_is_hidden_without_a_build_backend(make_app, mode, builds_enabled, reason):
    app = make_app()
    if mode != "off":
        _ready_desktop(app, mode, builds_enabled=builds_enabled)
    tools = await enabled_tools(app, "owner_dm")
    assert "draft_plugin" not in {tool.name for tool in tools}
    assert reason in await capabilities.live(app, "owner_dm", OWNER, tools=tools)


async def test_start_desktop_task_is_hidden_with_only_a_guest_host(make_app):
    app = make_app()
    _ready_desktop(app, "remote", guest=True)
    tools = await enabled_tools(app, "owner_dm")
    assert "start_desktop_task" not in {tool.name for tool in tools}
    assert "kept for tasks that groups and friends ask for" in await capabilities.live(app, "owner_dm", OWNER, tools=tools)


@pytest.mark.parametrize(("mode", "expected"), [
    ("local", {"draft_plugin", "start_desktop_task"}),
    ("remote", {"start_desktop_task"}),
])
async def test_owner_desktop_tools_are_offered_with_a_capable_host(make_app, mode, expected):
    app = make_app()
    _ready_desktop(app, mode)
    owner_tools = {"draft_plugin", "start_desktop_task"}
    assert expected <= {tool.name for tool in await enabled_tools(app, "owner_dm")}
    for scope in ("friend_dm", "group"):
        assert not {tool.name for tool in await enabled_tools(app, scope)} & owner_tools


def describer(*, client, stt):
    """What the media settings leave on the app: a media model, a speech-to-text engine, both or neither."""
    return SimpleNamespace(client=client, stt=stt)


def _sheet(text: str) -> str:
    return re.search(r"<capabilities>.*?</capabilities>", text, re.DOTALL).group(0)


@pytest.mark.parametrize("scope", ["group", "friend_dm", "owner_dm"])
async def test_the_sheet_is_generated_from_the_scope_version_and_settings(make_app, scope):
    app = make_app()
    owner_tool = Tool("example_tool", "Only here.", {}, None, {"owner_dm"})
    tools = [*await enabled_tools(app, scope), owner_tool]
    sheet = await capabilities.sheet(app, scope, tools)
    assert sheet.startswith("<capabilities>") and sheet.endswith("</capabilities>")
    assert "source of truth" in sheet and f"version: {VERSION}" in sheet
    assert ("example_tool" in sheet) == (scope == "owner_dm")  # a tool another scope offers never names itself here
    assert all(tool.name in sheet for tool in tools if scope in tool.scopes)
    assert "understands: text\n" in sheet and all(word not in sheet.split("understands:")[1].split("\n")[0] for word in ("photos", "GIFs"))
    assert "desktop: off" in sheet and "GIFs: off" in sheet
    assert ("T3 bridge: off" in sheet) == (scope == "owner_dm")
    assert all(phrase in sheet for phrase in ("read receipts", "deleted messages", "chats he isn't in"))
    assert "never save it" in sheet

    app.media_describer = describer(client=object(), stt=None)
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    sheet = await capabilities.sheet(app, scope, tools)
    assert "understands: text, photos, GIFs, video, voice" in sheet
    assert ("desktop: on (local)" in sheet) == (scope == "owner_dm")


async def test_the_sheet_leaves_out_everything_that_moves_during_the_day(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    sheet = await capabilities.sheet(app, "owner_dm", await enabled_tools(app, "owner_dm"))
    assert "unavailable" not in sheet and "reachable" not in sheet and "starts on use" not in sheet
    assert "desktop now" in await capabilities.live(app, "owner_dm", OWNER, tools=[])  # the state itself is in the tail


async def test_the_sheet_is_in_the_cached_prefix_and_the_tail_has_only_what_moves(make_app):
    app = make_app()
    await online(app)
    await deliver(app, tg())
    messages = turn_requests(app)[-1]["messages"]
    assert "understands: text" in _sheet(messages[0]["content"])
    assert "<capabilities>" not in messages[1]["content"] and "understands: text" not in messages[1]["content"]
    assert messages[0]["content"].rstrip().endswith("</capabilities>")  # last, so the prefix chats share stays shared


async def test_the_prefix_stays_byte_stable_while_state_and_grants_move(make_app, monkeypatch):
    app = make_app(contents=(
        '{"no_response": false, "react": null, "bubbles": [{"text": "a"}]}',
        '{"no_response": false, "react": null, "bubbles": [{"text": "b"}]}',
        '{"no_response": false, "react": null, "bubbles": [{"text": "c"}]}',
    ))
    monkeypatch.setattr(app.guest_desktop, "available", lambda: True)  # a host that can run a guest desktop
    await online(app)
    await deliver(app, tg(text="one", msg_id=1))
    app.dispatch.now.advance(minutes=11)  # past the yield after his last line
    await online(app)
    await app.guest_desktop.grant_session(GROUP, 0.25, screenshots=True)  # a grant appears between turns
    await deliver(app, tg(text="two", msg_id=2))
    app.dispatch.now.advance(minutes=20)  # and expires
    await online(app)
    await deliver(app, tg(text="three", msg_id=3))
    first, second, third = (request["messages"] for request in turn_requests(app))
    assert first[0]["content"].encode() == second[0]["content"].encode() == third[0]["content"].encode()
    tail = lambda messages: messages[1]["content"].rsplit(TAIL_MARKER, 1)[1]
    assert "guest desktop day pass" not in tail(first) and "guest desktop day pass" not in tail(third)
    assert "guest desktop day pass" in tail(second) and "screenshots allowed" in tail(second)
    assert "<capabilities>" not in "".join(tail(m) for m in (first, second, third))


async def test_a_settings_change_changes_the_sheet_once(make_app):
    app = make_app(contents=tuple('{"no_response": false, "react": null, "bubbles": [{"text": "x"}]}' for _ in range(3)))
    await online(app)
    prefixes = []
    for n in (1, 2, 3):
        if n == 3:
            app.media_describer = describer(client=object(), stt=None)  # a setting changed between turns two and three
        await deliver(app, tg(text=str(n), msg_id=n))
        prefixes.append(turn_requests(app)[-1]["messages"][0]["content"])
        app.dispatch.now.advance(minutes=11)
        await online(app)
    assert prefixes[0] == prefixes[1] != prefixes[2]
    assert "understands: text, photos, GIFs, video, voice" in prefixes[2]
    assert prefixes[0].replace("understands: text\n", "") == prefixes[2].replace("understands: text, photos, GIFs, video, voice\n", "")


async def test_the_owner_dm_tail_has_the_desktop_state_and_a_tool_free_turn_says_so(make_app):
    app = make_app()
    app.config = app.config.model_copy(update={"desktop_mode": "local"})
    live = await capabilities.live(app, "owner_dm", OWNER, tools=[], tool_free=True)
    assert "tools this turn: none" in live and "desktop now: unavailable" in live
    assert await capabilities.live(app, "group", GROUP, tools=[]) == ""  # nothing moving in a group with no grant


@pytest.mark.parametrize("line", [
    "Dom can't see photos yet",
    "Dom cannot send voice notes",
    "I have no desktop access",
    "Dominic doesn't have a calendar tool",
    "Dom's tools are limited to search",
    "the bot is unable to read read receipts",
    "Dom has access to the owner's Gmail now",
])
def test_notes_never_hold_what_dom_himself_can_or_cannot_do(line):
    assert capabilities.states_own_capability(line)


@pytest.mark.parametrize("line", [
    "Lou can't send photos while driving",
    "Sam has no calendar and misses meetings",
    "Dom gave Sam a lift on Friday",
    "Dom likes the photos Lou took in Kyoto",
    "Likes voice notes more than texts",
])
def test_ordinary_facts_are_not_mistaken_for_capability_claims(line):
    assert not capabilities.states_own_capability(line)


# --- the cached sheet holds only the version and settings --------------------------------------------------------


async def test_a_probe_result_changing_between_turns_leaves_the_system_message_byte_identical(make_app, monkeypatch):
    from dom.plugins import tools as plugin_tools

    app = make_app(contents=(REPLY, REPLY, REPLY))
    await online(app)
    state = {"plugins": False}

    async def offered(app, scope):
        return [Tool("plugin_demo_run", "A plugin.", {}, None, {"owner_dm", "friend_dm", "group"}, live=True)] if state["plugins"] else []

    monkeypatch.setattr(plugin_tools, "offered", offered)
    taking = {"value": frozenset()}

    async def lookup(endpoint):
        return taking["value"]

    monkeypatch.setattr(app.dispatch.native.modalities, "lookup", lookup)
    await deliver(app, tg(text="one", msg_id=1))
    app.dispatch.now.advance(minutes=11)  # past the yield after his last line
    await online(app)
    taking["value"], state["plugins"] = frozenset({"text", "image", "audio"}), True  # a media probe and a plugin probe came back
    await deliver(app, tg(text="two", msg_id=2))
    first, second = (request["messages"] for request in turn_requests(app))
    assert first[0]["content"].encode() == second[0]["content"].encode()
    tail = second[1]["content"].rsplit(TAIL_MARKER, 1)[1]
    assert "plugin_demo_run" in tail and "photos" in tail  # live state is told with the turn
    assert "plugin_demo_run" not in first[1]["content"].rsplit(TAIL_MARKER, 1)[1]


@pytest.mark.parametrize(("client", "stt", "understood"), [
    (None, None, "text"),
    (object(), None, "text, photos, GIFs, video, voice"),
    (None, object(), "text, voice"),  # speech-to-text alone hears voice and nothing else
])
async def test_each_advertised_kind_comes_from_its_own_path(make_app, client, stt, understood):
    app = make_app()
    app.media_describer = None if client is None and stt is None else describer(client=client, stt=stt)
    sheet = await capabilities.sheet(app, "owner_dm", [])
    assert f"understands: {understood}\n" in sheet


async def test_the_chat_model_that_sees_images_adds_only_photos_in_the_tail(make_app, monkeypatch):
    app = make_app()

    async def lookup(endpoint):
        return frozenset({"text", "image"})

    monkeypatch.setattr(app.dispatch.native.modalities, "lookup", lookup)
    await app.dispatch.native.accepted()
    tail = await capabilities.live(app, "owner_dm", OWNER, tools=[])
    assert "without a description: photos" in tail and "voice" not in tail and "video" not in tail


@pytest.mark.parametrize("scope", ["friend_dm", "group"])
async def test_a_guest_desktop_the_owner_disabled_is_not_advertised(make_app, monkeypatch, scope):
    app = make_app()
    monkeypatch.setattr(app.guest_desktop, "available", lambda: True)
    assert "desktop: guest sessions" in await capabilities.sheet(app, scope, [])
    await app.guest_desktop.grant_session(GROUP, 0.25, screenshots=True)
    assert "guest desktop day pass" in await capabilities.live(app, "group", GROUP, tools=[])

    async def never(action, site=None):
        return "never"

    monkeypatch.setattr(app.desktop_permissions, "resolve", never)
    assert "desktop: off" in await capabilities.sheet(app, scope, [])
    assert await capabilities.live(app, "group", GROUP, tools=[]) == ""


# --- what counts as a claim about Dom himself ---------------------------------------------------------------------


@pytest.mark.parametrize("line", [
    "Dom can read screenshots",
    "Dom can now see photos",
    "Dom is able to see images",
    "I can send voice notes",
    "Dom no longer sees photos",
    "Dom lost access to the calendar",
    "Dominic will be able to search the web soon",
    "Dom no longer has web search",
    "Dom doesn't support voice notes",
    "Dom only understands text",
    "Dom hasn't got a desktop",
])
def test_paraphrased_claims_about_dom_are_caught(line):
    assert capabilities.states_own_capability(line)


@pytest.mark.parametrize("line", [
    "Sam keeps his tools in the garage",
    "Lou keeps my tools in the shed",
    "Dom can make tea, and Lou likes photos",
    "I can come at five and Lou will bring photos",
    "Lou can read screenshots on his phone",
    "Dom gave Sam a lift to the studio",
    "Lou lets me know about photos",
    "Lou said I can send the photos later",
    "I can take a photo of the menu tomorrow",
    "Lou: I can't access the web at work",
    "Lou's camera broke; I can check photos later",
    "I have no idea what pictures she meant",
])
def test_ordinary_lines_that_share_words_with_a_claim_are_kept(line):
    assert not capabilities.states_own_capability(line)


@pytest.mark.parametrize("line", [
    "Lou said Dom can't send stickers in the work group",
    "Lou allowed Dom to send photos to the family group",
    "Lou lets Dom use the desktop for shopping research",
    "Lou lets me read screenshots",
    "Lou doesn't let me see photos",
    "Sam told Dom he can't post photos in the group",
])
@pytest.mark.parametrize("first_person", [True, False])
def test_a_rule_or_permission_someone_else_gives_is_their_directive_and_kept(line, first_person):
    assert not capabilities.states_own_capability(line, first_person=first_person)


@pytest.mark.parametrize("line", [
    "Dom can't see videos",
    "Dom can browse the web",
    "Dom is allowed to use the desktop",
    "the setting lets Dom read screenshots",
    "Dom said he can't see photos",
    "Lou said Dom can't send stickers; Dom can browse the web",
])
@pytest.mark.parametrize("first_person", [True, False])
def test_a_bare_claim_about_dom_is_refused_whoever_i_is(line, first_person):
    assert capabilities.states_own_capability(line, first_person=first_person)


@pytest.mark.parametrize("line", ["I can't see photos", "I have no desktop access", "I can send voice notes"])
def test_i_is_dom_in_his_own_pass_and_the_owner_in_an_import(line):
    assert capabilities.states_own_capability(line)
    assert not capabilities.states_own_capability(line, first_person=False)


def test_i_reporting_a_rule_is_dom_in_his_pass_and_the_owner_in_an_import():
    assert capabilities.states_own_capability("I said Dom can browse the web")
    assert not capabilities.states_own_capability("I said Dom can browse the web", first_person=False)


async def test_building_a_prompt_reads_soul_once(make_app, monkeypatch):
    from dom.home import Home
    from dom.prompt import build_messages

    app = make_app()
    reads = []
    original = Home.soul
    monkeypatch.setattr(Home, "soul", lambda self: reads.append(1) or original(self))
    build_messages(app.home, "owner_dm", OWNER, [OWNER], "<chat_window></chat_window>", "note")
    assert len(reads) == 1


# --- a lapsed Google sign-in and the media model's own limits -------------------------------------------------------


async def test_a_lapsed_google_sign_in_leaves_the_cached_sheet_byte_identical(setup):
    from dom.google import GoogleError
    from test_google import CALENDAR_API, ready

    app, fake, _ = await ready(setup, "calendar_read", "calendar_write", "gmail_read", "drive_files", "contacts_read")
    scopes = ("owner_dm", "friend_dm", "group")

    async def state():
        tools = {scope: await enabled_tools(app, scope) for scope in scopes}
        sheets = {scope: await capabilities.sheet(app, scope, tools[scope]) for scope in scopes}
        tails = {scope: await capabilities.live(app, scope, OWNER, tools=tools[scope]) for scope in scopes}
        return sheets, tails

    before, tail_before = await state()
    assert all(name in tail_before["owner_dm"] for name in ("calendar", "gmail", "drive", "contacts"))
    assert "booking" in tail_before["friend_dm"] and "booking" in tail_before["group"]  # told with the turn, not cached
    assert not any(name in sheet.split("tools:")[1].split("\n")[0] for sheet in before.values() for name in ("calendar", "gmail", "drive", "contacts"))

    now = app.google.wall()
    app.google.wall = lambda: now + 7200
    fake.revoked = True
    with pytest.raises(GoogleError):
        await app.google.call("GET", f"{CALENDAR_API}/calendars/primary/events")
    after, tail_after = await state()
    assert [sheet.encode() for sheet in after.values()] == [sheet.encode() for sheet in before.values()]
    assert "calendar" not in tail_after["owner_dm"] and "booking" not in tail_after["friend_dm"]
    assert "Google: signed out, needs reconnecting, so no Google Calendar" in tail_after["owner_dm"]


async def test_the_owners_dm_is_told_googles_real_state_over_any_note(setup, make_app):
    """R2-3: with no Google client set up, Dom said Calendar and Gmail were "wired in", from a note that they were
    connected in November. Each owner-DM turn now says what Google really is."""
    from dom.config import set_dotenv
    from test_google import ready

    bare = make_app()
    tail = await capabilities.live(bare, "owner_dm", OWNER, tools=[])
    assert "Google: not set up (no Google client yet), so no Google Calendar, Gmail, Drive or Contacts now" in tail
    assert "whatever a note or an earlier message says" in tail
    assert "Google" not in await capabilities.live(bare, "group", GROUP, tools=[])

    app, _, _ = setup()
    assert "Google: not connected, so no Google Calendar" in await capabilities.live(app, "owner_dm", OWNER, tools=[])
    app, _, _ = await ready(setup, "calendar_read", "gmail_read")
    tail = await capabilities.live(app, "owner_dm", OWNER, tools=[])
    assert "Google: connected; on now: reading his calendar, reading his mail" in tail
    # Review of #387: with the client's credentials gone, a stored connection says nothing works, not "connected".
    set_dotenv(app.home.root, "GOOGLE_CLIENT_SECRET", None)
    tail = await capabilities.live(app, "owner_dm", OWNER, tools=[])
    assert "connected; on now" not in tail and "Google: not set up (no Google client yet)" in tail


async def test_a_media_model_that_does_not_see_images_is_said_so_in_the_tail_not_the_sheet(make_app, monkeypatch):
    import httpx

    from dom.config import ModelEndpoint
    from dom.llm import ChatClient

    app = make_app()
    endpoint = ModelEndpoint(base_url="https://media.test/v1", model="m", api_key_env=None, input=("text",))
    app.media_describer = describer(client=ChatClient(endpoint, None, httpx.AsyncClient()), stt=None)
    sheet = await capabilities.sheet(app, "owner_dm", [])
    assert "understands: text, photos, GIFs, video, voice" in sheet  # configured, so the cached sheet says so
    tail = await capabilities.live(app, "owner_dm", OWNER, tools=[])
    assert "media model" in tail and all(word in tail for word in ("photos", "GIFs", "video", "voice"))

    app.media_describer = describer(client=ChatClient(endpoint.model_copy(update={"input": ("text", "image")}), None, httpx.AsyncClient()), stt=None)
    tail = await capabilities.live(app, "owner_dm", OWNER, tools=[])
    assert "photos" not in tail and "voice" in tail  # sees images, still no audio

    app.media_describer = describer(client=ChatClient(endpoint, None, httpx.AsyncClient()), stt=object())
    tail = await capabilities.live(app, "owner_dm", OWNER, tools=[])
    assert "voice" not in tail  # speech-to-text hears it
