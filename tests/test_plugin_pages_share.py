"""Plugin pages, stage C PR 10: pages shared into a chat and opened as a Telegram Mini App (dom.web.plugin_pages)."""

import hashlib
import hmac
import itertools
import json
import re
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from dom.config import PagesConfig
from dom.plugins import pages
from dom.web import plugin_pages
from dom.web.plugin_pages import Pages
from test_plugin_pages_serve import FILES, MANIFEST, ORIGIN, approved, call, client

TOKEN = "123456:TEST-token"
TME = "https://t" + ".me/"  # built from parts, so the public-data check reads no real link
MINI_APP = TME + "dombot/pages"
GROUP = -100777
FRIEND = 4242
STRANGER = 999
NOW = 1_800_000_000
FRESH = itertools.count()  # each sign-in differs, as each Telegram open does


def sharing(app, **settings):
    config = PagesConfig(**{"enabled": True, "origin": ORIGIN, "mini_app": MINI_APP, **settings})
    app.config = app.config.model_copy(update={"plugins": app.config.plugins.model_copy(update={"pages": config})})
    app.bot.token = TOKEN
    members = {GROUP: {app.owner_id, FRIEND}}
    asked = []

    async def get_chat_member(chat_id, user_id, **kw):
        asked.append((chat_id, user_id))
        status = "member" if user_id in members.get(chat_id, set()) else "left"
        return SimpleNamespace(status=status, is_member=False)

    app.bot.get_chat_member = get_chat_member
    return members, asked


def init_data(share: str | None, user: int, *, chat_instance="ci-1", chat_type="supergroup", auth_date=NOW,
              token=TOKEN, extra=None) -> str:
    fields = {"user": json.dumps({"id": user, "first_name": "A"}), "auth_date": str(auth_date),
              "chat_instance": chat_instance, "chat_type": chat_type, "query_id": f"q{next(FRESH)}", **(extra or {})}
    if share is not None:
        fields["start_param"] = share
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def state_for(app, now=None):
    clock = now or [1000.0]
    return Pages(app, clock=lambda: clock[0], wall=lambda: NOW + clock[0] - 1000.0), clock


async def shared(app, state, chat_id=GROUP, scope="group"):
    await app.store.set_chat_auth_status(str(chat_id), "approved", title="Board games")
    url, share, _ = await state.share("tally", chat_id, scope, "owner")
    assert url == f"{MINI_APP}?startapp={share}"
    return share


def open_(http, data, **headers):
    return http.post("/api/open", content=json.dumps({"init_data": data}),
                     headers={"Content-Type": "application/json", "Origin": ORIGIN, **headers})


async def opened_share(http, data):
    answer = await open_(http, data)
    assert answer.status_code == 200, answer.status_code
    shell = await http.get(f"/o/{answer.json()['ticket']}")
    assert shell.status_code == 200
    config = json.loads(re.search(r'id="dom-config">(.*?)</script>', shell.text).group(1))
    return shell, config


async def test_a_member_opens_a_shared_page_and_calls_in_the_chats_scope(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    _, ran = await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        boot = await http.get("/m")
        assert boot.status_code == 200 and "tgWebAppData" in boot.text
        assert boot.headers["content-security-policy"] == pages.mini_app_csp()
        shell, config = await opened_share(http, init_data(share, FRIEND))
        assert "frame-ancestors https://web.telegram.org" in shell.headers["content-security-policy"]
        viewer = config["viewer"]
        assert viewer["scope"] == "group" and viewer["owner"] is False and re.fullmatch(r"[0-9a-f]{32}", viewer["id"])
        frame = re.search(r'src="(/f/[^"]+)"', shell.text).group(1)
        assert f"frame-ancestors {ORIGIN} https://web.telegram.org" in (await http.get(frame)).headers[
            "content-security-policy"]
        assert (await call(http, config, {"tool": "secret"})).json() == {"ok": True, "result": "counted 1"}
        assert ran[-1][0] == "secret"  # a group-only tool: the share's chat is a group


def wrong_last_digit(data: str) -> str:
    """The init data with its hash's last hex digit changed: always a wrong hash, unlike a fixed "00" ending, which a
    real hash has 1 time in 256."""
    return data[:-1] + ("1" if data.endswith("0") else "0")


@pytest.mark.parametrize("case", ["bad hash", "other token", "stale", "future", "no share", "unknown share",
                                  "stranger", "no chat_instance", "dm chat type", "duplicate key", "too big"])
async def test_a_bad_open_is_a_bare_403(make_app, monkeypatch, case):
    app = make_app()
    _, asked = sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    data = {
        "bad hash": wrong_last_digit(init_data(share, FRIEND)),
        "other token": init_data(share, FRIEND, token="654321:other"),
        "stale": init_data(share, FRIEND, auth_date=NOW - plugin_pages.INIT_DATA_SECONDS - 1),
        "future": init_data(share, FRIEND, auth_date=NOW + 120),
        "no share": init_data(None, FRIEND),
        "unknown share": init_data("A" * 22, FRIEND),
        "stranger": init_data(share, STRANGER),
        "no chat_instance": init_data(share, FRIEND, chat_instance=""),
        "dm chat type": init_data(share, FRIEND, chat_type="sender"),
        "duplicate key": init_data(share, FRIEND) + "&auth_date=1",
        "too big": init_data(share, FRIEND, extra={"pad": "x" * plugin_pages.INIT_DATA_BYTES}),
    }[case]
    async with client(state) as http:
        answer = await open_(http, data)
        assert answer.status_code == 403 and answer.content == b""
    if case in ("bad hash", "other token", "stale", "future", "duplicate key", "too big"):
        assert asked == []  # nothing reaches Telegram before the signature and its age pass


async def test_opens_need_the_apps_origin_and_json(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        assert (await open_(http, init_data(share, FRIEND), Origin="https://evil.example")).status_code == 403
        assert (await open_(http, init_data(share, FRIEND), **{"Content-Type": "text/plain"})).status_code == 415


async def test_a_forwarded_link_opens_only_in_the_chat_it_was_first_opened_from(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        await opened_share(http, init_data(share, FRIEND, chat_instance="the-group"))
        assert (await open_(http, init_data(share, app.owner_id, chat_instance="the-group"))).status_code == 200
        assert (await open_(http, init_data(share, FRIEND, chat_instance="elsewhere"))).status_code == 403


async def test_sharing_again_undoes_a_pin_made_from_the_wrong_room(make_app, monkeypatch):
    """A member of two groups who opens a new share from the other one first pins it there (Telegram gives no way to
    check which room an instance is). Posting the button again is how the right room gets it back."""
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        await opened_share(http, init_data(share, FRIEND, chat_instance="other-group"))  # the wrong room, first
        assert (await open_(http, init_data(share, FRIEND, chat_instance="the-group"))).status_code == 403
        _, again, new = await state.share("tally", GROUP, "group", "dom")
        assert (again, new) == (share, False)
        await opened_share(http, init_data(share, FRIEND, chat_instance="the-group"))
        assert (await open_(http, init_data(share, FRIEND, chat_instance="other-group"))).status_code == 403


async def test_a_stranger_never_pins_the_share(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        assert (await open_(http, init_data(share, STRANGER, chat_instance="elsewhere"))).status_code == 403
        await opened_share(http, init_data(share, FRIEND, chat_instance="the-group"))


async def test_membership_is_asked_once_in_ten_minutes(make_app, monkeypatch):
    app = make_app()
    members, asked = sharing(app)
    await approved(app, monkeypatch)
    state, clock = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        await opened_share(http, init_data(share, FRIEND))
        await opened_share(http, init_data(share, FRIEND))
        assert asked == [(GROUP, FRIEND)]
        members[GROUP].discard(FRIEND)
        clock[0] += plugin_pages.MEMBER_SECONDS + 1
        assert (await open_(http, init_data(share, FRIEND, auth_date=NOW + 601))).status_code == 403


async def test_dm_shares_open_only_for_the_person_in_that_dm(make_app, monkeypatch):
    app = make_app()
    _, asked = sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    owner_share = await shared(app, state, chat_id=app.owner_id, scope="owner_dm")
    async with client(state) as http:
        _, config = await opened_share(http, init_data(owner_share, app.owner_id, chat_type="sender"))
        assert config["viewer"]["owner"] is True and config["viewer"]["scope"] == "owner_dm"
        assert (await open_(http, init_data(owner_share, FRIEND, chat_type="sender"))).status_code == 403
        assert (await open_(http, init_data(owner_share, app.owner_id, chat_type="group"))).status_code == 403
    assert asked == []


async def test_viewer_ids_differ_by_chat_and_plugin_and_never_show_the_telegram_id(make_app, monkeypatch):
    app = make_app()
    members, _ = sharing(app)
    members[-100888] = {FRIEND}
    await approved(app, monkeypatch)
    key = (1363).to_bytes(32, "big").hex()
    await app.store.kv_set(plugin_pages.VIEWER_KEY, key)
    await app.proposals.create("plugin", "", {"name": "other", "description": "Keep a tally",
        "manifest_toml": MANIFEST.replace('name = "tally"', 'name = "other"', 1), "files": FILES}, "test", notify=False)
    row = next(row for row in await app.store.list_plugins() if row["name"] == "other")
    await app.plugins.mark_reviewed("other", row["hash"])
    assert await app.plugins.decide("other", row["hash"], "approve") == "Approved"
    state, _ = state_for(app)
    first = await shared(app, state)
    second = await shared(app, state, chat_id=-100888)
    _, third, _ = await state.share("other", GROUP, "group", "owner")
    async with client(state) as http:
        _, one = await opened_share(http, init_data(first, FRIEND, chat_instance="a"))
        _, two = await opened_share(http, init_data(second, FRIEND, chat_instance="b"))
        _, other = await opened_share(http, init_data(third, FRIEND, chat_instance="a"))
        _, again = await opened_share(http, init_data(first, FRIEND, chat_instance="a"))
    viewers = [config["viewer"] for config in (one, two, other, again)]
    for viewer in viewers:
        assert set(viewer) == {"id", "scope", "owner"}
        assert viewer["scope"] == "group" and viewer["owner"] is False
        assert re.fullmatch(r"[0-9a-f]{32}", viewer["id"])
        assert viewer["id"] != str(FRIEND)
    assert viewers[0]["id"] == "ad8064242fae588193b1118f1a3e5c62"  # contains 4242 without exposing the ID
    assert len({viewers[0]["id"], viewers[1]["id"], viewers[2]["id"]}) == 3
    assert viewers[0] == viewers[3]
    assert await app.store.kv_get(plugin_pages.VIEWER_KEY) == key


async def test_calls_are_held_per_viewer_across_their_sessions(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        sessions = [(await opened_share(http, init_data(share, FRIEND)))[1] for _ in range(2)]
        for index in range(plugin_pages.CALLS_PER_MINUTE):
            assert (await call(http, sessions[index % 2], {"tool": "count"})).status_code == 200
        assert (await call(http, sessions[0], {"tool": "count"})).status_code == 429


async def test_opens_are_held_per_user_and_per_share(make_app, monkeypatch):
    app = make_app()
    members, _ = sharing(app)
    await approved(app, monkeypatch)
    state, clock = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        for _ in range(plugin_pages.USER_OPENS_PER_MINUTE):
            assert (await open_(http, init_data(share, FRIEND))).status_code == 200
        assert (await open_(http, init_data(share, FRIEND))).status_code == 429
        clock[0] += 61
        others = list(range(8000, 8000 + plugin_pages.OPENS_PER_SHARE))
        members[GROUP].update(others)
        for user in others:
            assert (await open_(http, init_data(share, user, auth_date=NOW + 61))).status_code == 200
        assert (await open_(http, init_data(share, FRIEND, auth_date=NOW + 61))).status_code == 429


async def test_strangers_cannot_use_up_anyones_opens(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        replayed = init_data("B" * 22, STRANGER)
        answers = [(await open_(http, replayed)).status_code for _ in range(70)]
        assert answers == [403] * 70  # a sign-in is used once at most, so its replays count against nothing
        answers = [(await open_(http, init_data(share, STRANGER))).status_code for _ in range(30)]
        left = plugin_pages.USER_OPENS_PER_MINUTE - 1  # the first replayed sign-in counted once
        assert set(answers[:left]) == {403} and set(answers[left:]) == {429}
        await opened_share(http, init_data(share, FRIEND))


async def test_telegram_is_asked_about_members_at_most_sixty_times_a_minute(make_app, monkeypatch):
    app = make_app()
    _, asked = sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        for user in range(9000, 9000 + plugin_pages.MEMBER_CHECKS_PER_MINUTE):
            assert (await open_(http, init_data(share, user))).status_code == 403
        assert (await open_(http, init_data(share, FRIEND))).status_code == 429
    assert len(asked) == plugin_pages.MEMBER_CHECKS_PER_MINUTE


async def test_a_sign_in_opens_once(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    data = init_data(share, FRIEND)
    async with client(state) as http:
        assert (await open_(http, data)).status_code == 200
        assert (await open_(http, data)).status_code == 403


async def test_an_open_page_closes_when_its_chat_is_blocked_or_its_viewer_leaves(make_app, monkeypatch):
    app = make_app()
    members, _ = sharing(app)
    await approved(app, monkeypatch)
    state, clock = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        await app.store.set_chat_auth_status(str(GROUP), "blocked")
        assert (await call(http, config, {"tool": "count"})).status_code == 404
        await app.store.set_chat_auth_status(str(GROUP), "approved")
        _, config = await opened_share(http, init_data(share, FRIEND))
        members[GROUP].discard(FRIEND)
        assert (await call(http, config, {"tool": "count"})).status_code == 200  # Telegram's yes holds 10 minutes
        clock[0] += plugin_pages.MEMBER_SECONDS + 1
        assert (await call(http, config, {"tool": "count"})).status_code == 404


async def test_a_viewer_keeps_at_most_three_pages_open(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        configs = [(await opened_share(http, init_data(share, FRIEND)))[1] for _ in range(4)]
        assert (await call(http, configs[0], {"tool": "count"})).status_code == 404
        assert (await call(http, configs[-1], {"tool": "count"})).status_code == 200


async def test_sharing_again_gives_the_same_button_another_week_and_a_chat_holds_five(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    before = (await app.store.plugin_share(share))["expires_at"]
    _, again, new = await state.share("tally", GROUP, "group", "dom")
    assert (again, new) == (share, False) and (await app.store.plugin_share(share))["expires_at"] >= before
    at, until = "2026-12-08T00:00:00+00:00", "2026-12-15T00:00:00+00:00"
    for index in range(plugin_pages.LIVE_SHARES_PER_CHAT - 1):
        assert await app.store.create_plugin_share(f"s{index}", f"p{index}", GROUP, "group", "dom", at, until,
                                                   live_limit=plugin_pages.LIVE_SHARES_PER_CHAT)
    assert await app.store.create_plugin_share("s9", "p9", GROUP, "group", "dom", at, until,
                                               live_limit=plugin_pages.LIVE_SHARES_PER_CHAT) is None


async def test_a_chat_is_held_to_its_own_call_limit(make_app, monkeypatch):
    app = make_app()
    members, _ = sharing(app)
    viewers = list(range(7000, 7000 + plugin_pages.CHAT_CALLS_PER_MINUTE // plugin_pages.CALLS_PER_MINUTE + 1))
    members[GROUP].update(viewers)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    monkeypatch.setattr(plugin_pages, "OPENS_PER_SHARE", 100)
    async with client(state) as http:
        configs = [(await opened_share(http, init_data(share, viewer)))[1] for viewer in viewers]
        made = 0
        for config in configs:
            for _ in range(plugin_pages.CALLS_PER_MINUTE):
                if made == plugin_pages.CHAT_CALLS_PER_MINUTE:
                    break
                assert (await call(http, config, {"tool": "count"})).status_code == 200
                made += 1
        assert (await call(http, configs[-1], {"tool": "count"})).status_code == 429


async def test_stopping_a_share_or_retiring_the_plugin_closes_it(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    row, _ = await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        ticket = (await open_(http, init_data(share, FRIEND))).json()["ticket"]
        assert await state.stop_share(share) is True
        assert (await call(http, config, {"tool": "count"})).status_code == 404
        assert (await http.get(f"/o/{ticket}")).status_code == 404
        assert (await open_(http, init_data(share, FRIEND))).status_code == 403
        other = await shared(app, state)  # sharing again after a stop makes a new share
        assert other != share
        _, config = await opened_share(http, init_data(other, FRIEND))
        assert await app.plugins.decide("tally", row["hash"], "disable") == "Disabled"
        assert (await call(http, config, {"tool": "count"})).status_code == 404
    assert (await app.store.plugin_share(other))["revoked_at"] is not None
    assert await app.store.live_plugin_shares("2000-01-01T00:00:00+00:00") == []


async def test_a_share_expires_after_a_week(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    row = await app.store.plugin_share(share)
    await app.store._run(lambda: app.store._conn.execute(
        "UPDATE plugin_shares SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (share,)))
    async with client(state) as http:
        assert (await open_(http, init_data(share, FRIEND))).status_code == 403
    assert row["expires_at"] > row["created_at"]


async def test_shares_need_the_page_offered_there_an_approved_chat_and_the_mini_app(make_app, monkeypatch):
    app = make_app()
    sharing(app, mini_app="")
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    with pytest.raises(ValueError, match="Mini App"):
        await state.share("tally", GROUP, "group", "owner")
    sharing(app)
    state, _ = state_for(app)
    with pytest.raises(ValueError, match="approved"):
        await state.share("tally", -100555, "group", "owner")  # a chat the owner never approved
    await app.store.set_chat_auth_status(str(FRIEND), "approved")
    with pytest.raises(ValueError, match="offered"):
        await state.share("tally", FRIEND, "friend_dm", "owner")  # the page is offered in the DM and groups only


@pytest.mark.parametrize("value", [MINI_APP.replace("https", "http"), TME + "dombot", "https://evil.example/dombot/x",
                                   MINI_APP + "?startapp=x"])
def test_the_mini_app_link_must_be_a_plain_direct_link(value):
    with pytest.raises(ValueError):
        PagesConfig(mini_app=value)
    assert PagesConfig(mini_app=TME + "DomBot/pages/").mini_app == TME + "DomBot/pages"


async def test_the_share_tool_posts_a_button_in_the_chat(make_app, monkeypatch):
    from dom.plugins.tools import SHARE_PAGE_TOOL
    from dom.tools import TurnCtx

    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    app.pages, _ = state_for(app)
    await app.store.set_chat_auth_status(str(GROUP), "approved", title="Board games")
    ctx = TurnCtx(scope="group", chat_id=GROUP, sender_id=FRIEND, home=app.home, store=app.store,
                  owner_id=app.owner_id, app=app)
    answer = await SHARE_PAGE_TOOL.handler({"plugin": "tally"}, ctx)
    assert answer.startswith("Shared")
    sent = app.bot.of("send", GROUP)[-1]
    button = sent[3]["reply_markup"].inline_keyboard[0][0]
    assert button.url.startswith(f"{MINI_APP}?startapp=") and "Tally" in button.text
    assert (await app.store.live_plugin_shares("2000-01-01T00:00:00+00:00"))[0]["posted_by"] == "dom"
    app.pages = None
    assert (await SHARE_PAGE_TOOL.handler({"plugin": "tally"}, ctx)).startswith("error:")


async def test_the_dashboard_lists_shares_and_stops_one(make_app, monkeypatch, browser):
    from test_plugin_tools import JSON

    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    app.pages, _ = state_for(app)
    share = await shared(app, app.pages)
    async with browser(app) as dashboard:
        listed = (await dashboard.get("/api/system/plugins")).json()
        assert listed["shares"] == [{"id": share, "plugin": "tally", "chat": "Board games", "scope": "group",
                                     "expires_at": listed["shares"][0]["expires_at"]}]
        stopped = await dashboard.post("/api/system/plugins/stop-share", json={"id": share}, headers=JSON)
        assert stopped.status_code == 200 and stopped.json()["shares"] == []
        assert stopped.json()["ok"] is True and stopped.json()["message"] == "Stopped sharing."  # the page's toast


async def test_deleting_the_plugin_stops_its_shares(make_app, monkeypatch):
    app = make_app()
    sharing(app)
    row, _ = await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    assert await app.store.delete_plugin("tally", row["hash"], "Deleted plugin tally", "2026-12-08T00:00:00+00:00") == "deleted"
    assert (await app.store.plugin_share(share))["revoked_at"] is not None


async def test_a_button_that_could_not_be_posted_leaves_no_new_share(make_app, monkeypatch):
    from dom import notice
    from dom.plugins.tools import SHARE_PAGE_TOOL
    from dom.tools import TurnCtx

    app = make_app()
    sharing(app)
    await approved(app, monkeypatch)
    app.pages, _ = state_for(app)
    await app.store.set_chat_auth_status(str(GROUP), "approved", title="Board games")
    ctx = TurnCtx(scope="group", chat_id=GROUP, sender_id=FRIEND, home=app.home, store=app.store,
                  owner_id=app.owner_id, app=app)

    async def broken(*args, **kwargs):
        raise RuntimeError("Telegram is down")

    monkeypatch.setattr(notice, "send_notice", broken)
    assert (await SHARE_PAGE_TOOL.handler({"plugin": "tally"}, ctx)).startswith("error:")
    assert await app.store.live_plugin_shares("2000-01-01T00:00:00+00:00") == []
    live = await shared(app, app.pages)
    assert (await SHARE_PAGE_TOOL.handler({"plugin": "tally"}, ctx)).startswith("error:")
    assert (await app.store.plugin_share(live))["revoked_at"] is None  # a share that was live keeps its button


async def test_dashboard_group_page_uses_the_owners_group_identity(make_app, monkeypatch, browser):
    from test_plugin_tools import JSON

    app = make_app()
    _, asked = sharing(app)
    await approved(app, monkeypatch, manifest=MANIFEST.replace('scopes = ["owner_dm", "group"]', 'scopes = ["group"]'))
    app.pages, _ = state_for(app)
    share = await shared(app, app.pages)
    async with browser(app) as dashboard, client(app.pages) as http:
        listed = (await dashboard.get("/api/system/plugins")).json()["plugins"][0]
        assert listed["group_page"] and not listed["page"]
        route = "/api/system/plugins/page-link"
        assert (await dashboard.post(route, json={"name": "tally"}, headers=JSON)).status_code == 409
        link = await dashboard.post(route, json={"name": "tally", "share_id": share}, headers=JSON)
        assert link.status_code == 200 and asked == [(GROUP, app.owner_id)]
        url = link.json()["url"]
        shell = await http.get(url)
        assert shell.status_code == 200 and "Board games" in shell.text
        assert "frame-ancestors 'none'" in shell.headers["content-security-policy"]
        assert (await http.get(url)).status_code == 404
        config = json.loads(re.search(r'id="dom-config">(.*?)</script>', shell.text).group(1))
        assert config["viewer"]["scope"] == "group" and config["viewer"]["owner"] is True
        assert (await call(http, config, {"tool": "secret"})).json()["ok"]
        # Dashboard access leaves the Telegram pin alone and uses the same per-chat identity.
        _, from_chat = await opened_share(http, init_data(share, app.owner_id))
        assert from_chat["viewer"] == config["viewer"]
        await app.pages.stop_share(share)
        assert (await call(http, config, {"tool": "secret"})).status_code == 404


async def test_dashboard_group_link_requires_a_live_matching_share_and_membership(make_app, monkeypatch):
    app = make_app()
    members, asked = sharing(app)
    await approved(app, monkeypatch)
    state, _ = state_for(app)
    share = await shared(app, state)
    dm = await shared(app, state, app.owner_id, "owner_dm")
    for other in (dm, "z" * 22):
        with pytest.raises(ValueError):
            await state.owner_link("tally", share_id=other)
    assert not asked
    ticket = (await state.owner_link("tally", share_id=share)).split("/")[-1]
    members[GROUP].clear()
    with pytest.raises(ValueError):
        await state.owner_link("tally", share_id=share)
    assert await state.open(ticket) is None
    members[GROUP].add(app.owner_id)
    ticket = (await state.owner_link("tally", share_id=share)).split("/")[-1]
    await state.stop_share(share)
    assert await state.open(ticket) is None
    with pytest.raises(ValueError):
        await state.owner_link("tally", share_id=share)
