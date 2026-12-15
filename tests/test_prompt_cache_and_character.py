"""Tests for W5 (prompt cache: fixed-shape tool list, deferred note/memory swaps, changed lines in the turn note)
and W14 (in character about Dom's machinery, coarse availability note, owner-DM timings in self_inspect)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from tghelpers import FINAL, FRIEND, GROUP, OWNER, drain_dispatch, tg, turn_requests

from dom import window as chat_window
from dom.models import StoredMessage
from dom.plugins.manifest import Manifest, Plugin, ToolManifest
from dom.presence import parse_habits
from dom.prompt import FRAME, online_window_note
from dom.tools import SELF_INSPECT_TOOL, TurnCtx, enabled_tools
from dom.traits import AUTO, GLOBAL_PRESET_KEY

BASE = datetime(2025, 12, 1, 10, 0, tzinfo=timezone.utc)
OWNER_ONLY_NAMES = {
    "remind", "draft_plugin", "write_brief", "self_inspect", "own_code",
    "find_devices", "task_mode", "start_desktop_task",
    "coding_overview", "coding_thread", "coding_search", "coding_send",
}


async def test_dated_fact_correction_checks_the_notes_and_asks_in_the_owner_dm(make_app):
    app = make_app(contents=(FINAL,))
    _write(app, "private/NOTES.md", "- The sample meetup is on 5 Dec (until 2026-12-05)")
    owner = _msg(1, text="nope, that was last Saturday")
    await app.dispatch._compose_turn(
        OWNER, "owner_dm", owner, None, [owner], app.dispatch.now() + timedelta(minutes=5),
        0, False, parse_habits(""),
    )

    first = turn_requests(app)[0]["messages"]
    assert "check your notes" in first[0]["content"].lower()
    assert "The sample meetup is on 5 Dec" in first[1]["content"]
    assert "ask whether" in first[1]["content"].split("</chat_window>")[1].lower()
    tail = first[1]["content"].split("</chat_window>")[1]
    for machinery in ("notes_changed below", "the tool is available"):  # v0.9.6 review (Fable): no machinery wording
        assert machinery not in tail


async def test_the_two_week_calendar_uses_local_dates_and_leaves_the_cache_prefix_stable(make_app):
    app = make_app(contents=(FINAL, FINAL))
    app.config = app.config.model_copy(update={"timezone": "Asia/Singapore"})
    app.dispatch.presence.tz = ZoneInfo(app.config.timezone)
    owner = _msg(1, text="what day is the 5th?")
    for instant in (datetime(2026, 11, 30, 23, tzinfo=timezone.utc), datetime(2026, 12, 1, 23, tzinfo=timezone.utc)):
        app.dispatch.now.at = instant
        await app.dispatch._compose_turn(
            OWNER, "owner_dm", owner, None, [owner], app.dispatch.now() + timedelta(minutes=5),
            0, False, parse_habits(""),
        )

    first, second = [request["messages"] for request in turn_requests(app)]
    assert first[0] == second[0]
    tail = first[1]["content"].split("</chat_window>")[1]
    assert (
        "Tue 1 Dec, Wed 2 Dec, Thu 3 Dec, Fri 4 Dec, Sat 5 Dec, Sun 6 Dec, Mon 7 Dec, "
        "Tue 8 Dec, Wed 9 Dec, Thu 10 Dec, Fri 11 Dec, Sat 12 Dec, Sun 13 Dec, Mon 14 Dec"
    ) in tail
    assert "Tue 15 Dec" in second[1]["content"].split("</chat_window>")[1]


def _ctx(app, scope="owner_dm", chat_id=OWNER, sender_id=OWNER, participant_ids=()):
    return TurnCtx(
        scope, chat_id, sender_id, app.home, app.store, OWNER, app=app, participant_ids=tuple(participant_ids),
    )


def _msg(n: int, *, chat_id: int = OWNER, sender: int = OWNER, size: int = 20, text: str | None = None):
    return StoredMessage(
        chat_id=str(chat_id),
        msg_id=n,
        sender_user_id=sender,
        sender_name="Owner" if sender == OWNER else "Fran",
        role="user",
        visibility_scope=f"chat:{chat_id}",
        text=text if text is not None else f"msg-{n} " + "a" * size,
        created_at=(BASE + timedelta(minutes=n)).isoformat(),
    )


def _write(app, rel: str, text: str) -> None:
    path = app.home.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


async def _noop() -> None:
    return None


def _fake_plugin(name: str, tool_name: str, scopes: tuple[str, ...]) -> tuple[Plugin, ToolManifest]:
    tool = ToolManifest(
        name=tool_name,
        description=f"Plugin {name} {tool_name}",
        parameters={"type": "object", "properties": {}},
        scopes=scopes,
    )
    manifest = Manifest(
        name=name, description=f"Plugin {name}", version="1.0.0",
        network=False, timeout_seconds=10, memory_mb=64, tools=(tool,),
    )
    return Plugin(manifest=manifest, files={}, hash="0" * 64), tool


# ---- W5: fixed-shape tool list -------------------------------------------------------------


async def test_tool_list_puts_shared_first_owner_last_and_keeps_scopes_separate(make_app, monkeypatch):
    app = make_app()
    app.desktop_worker = SimpleNamespace(owner_task_unavailable=lambda **_: None, has_guest_host=lambda: False, close=_noop)
    app.t3 = SimpleNamespace(available=lambda: True)
    await app.store.kv_set(GLOBAL_PRESET_KEY, AUTO)

    shared_plugin = _fake_plugin("weather", "forecast", ("owner_dm", "friend_dm", "group"))
    owner_plugin = _fake_plugin("alpha", "secret", ("owner_dm",))

    async def fake_entries(scope: str):
        # Intentionally return in unsorted order so sorting is exercised.
        items = [owner_plugin, shared_plugin]
        return [(p, t) for p, t in items if scope in t.scopes]

    monkeypatch.setattr(app.plugins, "entries", fake_entries)
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: True)

    group_tools = await enabled_tools(app, "group")
    friend_tools = await enabled_tools(app, "friend_dm")
    owner_tools = await enabled_tools(app, "owner_dm")

    group_names = [t.name for t in group_tools]
    friend_names = [t.name for t in friend_tools]
    owner_names = [t.name for t in owner_tools]

    # Groups and friend DMs never see any owner-only tool names (core or plugin).
    assert not (set(group_names) & OWNER_ONLY_NAMES)
    assert not (set(friend_names) & OWNER_ONLY_NAMES)
    assert "plugin_alpha_secret" not in group_names
    assert "plugin_alpha_secret" not in friend_names

    # Owner DM starts with the exact shared prefix in the exact same order and schemas.
    assert group_names == friend_names
    assert group_names[-1] == "tell_owner" and owner_names[-1] == "message_chat"
    assert owner_names[: len(group_names) - 1] == group_names[:-1]
    assert [t.openai_schema() for t in owner_tools[: len(group_tools) - 1]] == [
        t.openai_schema() for t in group_tools[:-1]
    ]

    # Owner-only tools come strictly after shared tools, with dynamic tools after core owner tools.
    owner_tail = owner_names[len(group_names) - 1:]
    assert "remind" in owner_tail and "self_inspect" in owner_tail
    assert owner_tail.index("remind") < owner_tail.index("start_desktop_task")
    assert owner_tail.index("start_desktop_task") < owner_tail.index("coding_overview")
    assert owner_tail.index("coding_send") < owner_tail.index("plugin_alpha_secret")


async def test_dynamic_tools_coming_and_going_do_not_reshape_shared_part(make_app, monkeypatch):
    app = make_app()
    desktop_on = False
    t3_on = False
    plugin_entries: list[tuple[Plugin, ToolManifest]] = []

    app.desktop_worker = SimpleNamespace(
        owner_task_unavailable=lambda **_: None if desktop_on else "desktop unavailable",
        has_guest_host=lambda: False, close=_noop,
    )
    app.t3 = SimpleNamespace(available=lambda: t3_on)

    async def fake_entries(scope: str):
        return [(p, t) for p, t in plugin_entries if scope in t.scopes]

    monkeypatch.setattr(app.plugins, "entries", fake_entries)
    monkeypatch.setattr(app.plugin_runner, "self_test", lambda: True)

    base_shared = [t.openai_schema() for t in (await enabled_tools(app, "group"))[:-1]]
    base_owner_all = await enabled_tools(app, "owner_dm")
    assert [t.openai_schema() for t in base_owner_all[: len(base_shared)]] == base_shared
    core_owner_schemas = [t.openai_schema() for t in base_owner_all[len(base_shared):-1]]

    # 1) Toggle desktop on -> shared prefix and core owner-only tools stay identical.
    desktop_on = True
    after_desktop = await enabled_tools(app, "owner_dm")
    assert [t.openai_schema() for t in after_desktop[: len(base_shared)]] == base_shared
    assert [t.openai_schema() for t in after_desktop[len(base_shared): len(base_shared) + len(core_owner_schemas)]] == core_owner_schemas

    # 2) Toggle T3 on -> shared prefix and core owner-only tools still identical.
    t3_on = True
    after_t3 = await enabled_tools(app, "owner_dm")
    assert [t.openai_schema() for t in after_t3[: len(base_shared)]] == base_shared
    assert [t.openai_schema() for t in after_t3[len(base_shared): len(base_shared) + len(core_owner_schemas)]] == core_owner_schemas

    # 3) Add an owner-only plugin -> shared prefix and core owner-only tools still identical.
    plugin_entries.append(_fake_plugin("ztool", "run", ("owner_dm",)))
    after_owner_plugin = await enabled_tools(app, "owner_dm")
    assert [t.openai_schema() for t in after_owner_plugin[: len(base_shared)]] == base_shared
    assert [t.openai_schema() for t in after_owner_plugin[len(base_shared): len(base_shared) + len(core_owner_schemas)]] == core_owner_schemas
    assert [t.openai_schema() for t in (await enabled_tools(app, "group"))[:-1]] == base_shared

    # 4) Toggle vibe switch on and add a shared plugin -> fixed shared core prefix never reorders or reshapes.
    await app.store.kv_set(GLOBAL_PRESET_KEY, AUTO)
    plugin_entries.append(_fake_plugin("calc", "add", ("owner_dm", "friend_dm", "group")))
    group_now = await enabled_tools(app, "group")
    owner_now = await enabled_tools(app, "owner_dm")
    assert [t.openai_schema() for t in group_now[: len(base_shared)]] == base_shared
    assert [t.openai_schema() for t in owner_now[: len(group_now) - 1]] == [t.openai_schema() for t in group_now[:-1]]
    assert group_now[len(base_shared)].name == "switch_vibe"
    assert group_now[len(base_shared) + 1].name == "plugin_calc_add"


# ---- W5: prompt hashes stay stable until trim / hourly refresh ------------------------------


async def test_same_chat_keeps_the_prefix_with_unchanged_notes_and_a_new_preset(make_app):
    app = make_app(contents=(FINAL, FINAL))
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    _write(app, "private/NOTES.md", "- unchanged note")
    _write(app, "presets/a.md", "---\ntraits:\n  humor: 0.2\n---\nUnderstated.")
    _write(app, "presets/b.md", "---\ntraits:\n  humor: 0.8\n---\nPlayful.")

    for n, preset in enumerate(("a", "b"), start=1):
        await app.store.set_chat_preset(OWNER, preset)
        app.dispatch.now.advance(minutes=1)
        await app.store.record_new_message(_msg(n))
        await app.dispatch.tick()
        await drain_dispatch(app.dispatch)

    first, second = turn_requests(app)
    assert first["tools"] == second["tools"]
    assert first["messages"][0] == second["messages"][0]
    first_prefix, _, first_suffix = first["messages"][1]["content"].partition("<chat_window")
    second_prefix, _, second_suffix = second["messages"][1]["content"].partition("<chat_window")
    assert first_prefix.encode() == second_prefix.encode()
    assert "unchanged note" in first_prefix
    assert "msg-1" in first_suffix and "humor=0.2" in first_suffix and "Understated." in first_suffix
    assert "msg-2" in second_suffix and "humor=0.8" in second_suffix and "Playful." in second_suffix
    calls = [json.loads(row["model_calls"])[0] for row in await app.store.recent_turns(str(OWNER))]
    assert len(calls) == 2
    assert calls[0]["user_prefix_hash"] == calls[1]["user_prefix_hash"]
    assert calls[0]["user_hash"] != calls[1]["user_hash"]


async def test_hashes_hold_when_notes_and_memory_change_until_trim_and_hour(make_app):
    app = make_app(contents=(FINAL, FINAL, FINAL, FINAL))
    app.config = app.config.model_copy(update={"window_budget_tokens": 2200, "window_keep_tokens": 1300})
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    await chat_window.measure(app.store, OWNER, [], 100)

    _write(app, "memory/MEMORY.md", "- world v1\n")
    _write(app, "private/USER.md", "- user v1\n")
    _write(app, "private/NOTES.md", "- notes v1\n")
    _write(app, f"memory/chats/{OWNER}.md", "- chat v1\n")
    _write(app, f"memory/people/{OWNER}.md", "- person v1\n")

    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    await app.store.record_new_message(_msg(1, size=200))
    await app.store.advance_memory_cursor(OWNER, 1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    # Mutate every note file + shared MEMORY.md between Turn 1 and Turn 2 (within 1 hour, no trim).
    _write(app, "memory/MEMORY.md", "- world v1\n- world v2\n")
    _write(app, "private/USER.md", "- user v1\n- user v2\n")
    _write(app, "private/NOTES.md", "- notes v1\n- notes v2\n")
    _write(app, f"memory/chats/{OWNER}.md", "- chat v1\n- chat v2\n")
    _write(app, f"memory/people/{OWNER}.md", "- person v1\n- person v2\n")

    app.dispatch.now.advance(minutes=5)
    await app.store.record_new_message(_msg(2, size=200))
    await app.store.advance_memory_cursor(OWNER, 2)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    # Push past budget to trigger a window trim on Turn 3 (still within 1 hour of Turn 1).
    for n in range(3, 25):
        await app.store.record_new_message(_msg(n, size=350))
    # The window is in arrival order, so Dom's own earlier bubbles (the fake bot numbers them from 5001) sit among
    # the rows a trim would drop, and the memory pass must have read past them too.
    await app.store.advance_memory_cursor(OWNER, 5002)
    app.dispatch.now.advance(minutes=5)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    # Advance past 1 hour from Turn 1 -> MEMORY.md refreshes on Turn 4.
    app.dispatch.now.advance(minutes=55)
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    await app.store.record_new_message(_msg(25, size=50))
    await app.store.advance_memory_cursor(OWNER, 25)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    rows = list(reversed(await app.store.recent_turns(str(OWNER))))
    assert len(rows) == 4
    calls = [json.loads(row["model_calls"])[0] for row in rows]
    reqs = turn_requests(app)

    # Turn 1 -> Turn 2 (notes & MEMORY.md changed, no trim): all three prefix hashes stay identical!
    assert calls[0]["system_hash"] == calls[1]["system_hash"]
    assert calls[0]["tools_hash"] == calls[1]["tools_hash"]
    assert calls[0]["user_prefix_hash"] == calls[1]["user_prefix_hash"]
    assert calls[0]["user_prefix_hash"] is not None
    assert "- notes v1" in reqs[1]["messages"][1]["content"]
    assert "- notes v2" not in reqs[1]["messages"][1]["content"].partition("<chat_window")[0]
    note = reqs[1]["messages"][1]["content"].rsplit("</chat_window>", 1)[1]
    assert "<notes_changed since=" in note
    for rel in ("memory/MEMORY.md", "private/USER.md", "private/NOTES.md", f"memory/chats/{OWNER}.md"):
        assert rel in note
    assert "new: - notes v2" in note and "notes v1" not in note
    assert "read_notes" not in note

    # Turn 3 (after window trim, still < 1 hour): per-chat notes swapped in, MEMORY.md still cached!
    assert calls[2]["system_hash"] == calls[0]["system_hash"]
    assert calls[2]["tools_hash"] == calls[0]["tools_hash"]
    assert calls[2]["user_prefix_hash"] != calls[1]["user_prefix_hash"]
    assert "- notes v2" in reqs[2]["messages"][1]["content"]
    assert "- world v1" in reqs[2]["messages"][0]["content"]
    # MEMORY.md is still behind disk, so the turn note still lists its changed lines, and only those.
    note = reqs[2]["messages"][1]["content"].rsplit("</chat_window>", 1)[1]
    assert "new: - world v2" in note and "world v1" not in note
    assert "notes v" not in note

    # Turn 4 (> 1 hour later): MEMORY.md refreshes, nothing is stale anymore.
    assert calls[3]["system_hash"] != calls[0]["system_hash"]
    assert calls[3]["tools_hash"] == calls[0]["tools_hash"]
    assert "- world v2" in reqs[3]["messages"][0]["content"]
    assert "<notes_changed" not in reqs[3]["messages"][1]["content"]


async def test_group_user_prefix_hash_holds_even_when_new_participant_joins_before_trim(make_app):
    app = make_app(contents=(FINAL, FINAL, FINAL))
    await app.store.set_chat_auth_status(GROUP, "approved", title="Study Group")
    _write(app, f"memory/chats/{GROUP}.md", "- group note v1\n")
    _write(app, f"memory/people/{FRIEND}.md", "- fran v1\n")
    _write(app, "memory/people/333.md", "- sam fresh note\n")

    await app.dispatch.presence.wake(GROUP, parse_habits(""))
    await app.store.record_new_message(_msg(1, chat_id=GROUP, sender=FRIEND, text="first"))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    # New participant (333) joins with non-empty notes and chat notes change (within 1 hour, no trim).
    _write(app, f"memory/chats/{GROUP}.md", "- group note v1\n- group note v2\n")
    app.dispatch.now.advance(minutes=3)
    await app.store.record_new_message(_msg(2, chat_id=GROUP, sender=333, text="joining in"))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    # After 1 hour (slow cadence, no trim), notes swap in including 333's notes.
    app.dispatch.now.advance(minutes=65)
    await app.dispatch.presence.wake(GROUP, parse_habits(""))
    await app.store.record_new_message(_msg(3, chat_id=GROUP, sender=333, text="an hour later"))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)

    rows = list(reversed(await app.store.recent_turns(str(GROUP))))
    calls = [json.loads(row["model_calls"])[0] for row in rows]
    reqs = turn_requests(app)

    assert calls[0]["system_hash"] == calls[1]["system_hash"]
    assert calls[0]["tools_hash"] == calls[1]["tools_hash"]
    assert calls[0]["user_prefix_hash"] == calls[1]["user_prefix_hash"]
    note = reqs[1]["messages"][1]["content"].rsplit("</chat_window>", 1)[1]
    assert "new: - group note v2" in note
    # a joiner's lines are not news, only not in the notes above (review #151 S2)
    assert "memory/people/333.md (not in the notes above):\n  - sam fresh note" in note and "new: - sam" not in note

    # Hourly cadence swapped the fresh notes in.
    assert calls[2]["user_prefix_hash"] != calls[1]["user_prefix_hash"]
    assert "- group note v2" in reqs[2]["messages"][1]["content"]
    assert "- sam fresh note" in reqs[2]["messages"][1]["content"]
    assert "<notes_changed" not in reqs[2]["messages"][1]["content"]


# ---- changed lines in the turn note (there is no read_notes tool) --------------------------


def _changed_note(app, which: int = -1) -> str:
    return turn_requests(app)[which]["messages"][1]["content"].rsplit("</chat_window>", 1)[1]


async def _turn(app, chat_id, sender, n, text="hi", *, minutes=2):
    app.dispatch.now.advance(minutes=minutes)
    await app.store.record_new_message(_msg(n, chat_id=chat_id, sender=sender, text=text))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)


async def test_a_line_saved_mid_hour_reaches_the_next_turn_note_and_the_prefix_bytes_hold(make_app):
    app = make_app(contents=(FINAL, FINAL, FINAL))
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    _write(app, f"memory/chats/{OWNER}.md", "- likes tea\n- plays chess\n")
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    await _turn(app, OWNER, OWNER, 1, minutes=0)
    assert "<notes_changed" not in _changed_note(app)

    _write(app, f"memory/chats/{OWNER}.md", "- likes tea\n- plays chess\n- got a puppy\n")
    await _turn(app, OWNER, OWNER, 2)
    first, second = turn_requests(app)[:2]
    note = _changed_note(app)
    assert "new: - got a puppy" in note and "plays chess" not in note
    assert "likes tea" not in note  # an unchanged line is not repeated
    assert first["messages"][0] == second["messages"][0]
    assert first["tools"] == second["tools"]
    assert first["messages"][1]["content"].partition("<chat_window")[0] == (
        second["messages"][1]["content"].partition("<chat_window")[0])
    assert "likes tea" in second["messages"][1]["content"].partition("<chat_window")[0]
    assert "got a puppy" not in second["messages"][1]["content"].partition("<chat_window")[0]

    # Saved again: the block keeps saying what differs from the prompt's copy, until the hour or a trim loads it.
    await _turn(app, OWNER, OWNER, 3)
    assert "new: - got a puppy" in _changed_note(app)


async def test_an_over_cap_change_loads_the_notes_into_the_prompt_with_no_block(make_app):
    app = make_app(contents=(FINAL, FINAL))
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    _write(app, f"memory/chats/{OWNER}.md", "- likes tea\n")
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    await _turn(app, OWNER, OWNER, 1, minutes=0)

    big = "".join(f"- fact number {n} " + "x" * 80 + "\n" for n in range(25))
    assert len(big) > 1500
    _write(app, f"memory/chats/{OWNER}.md", "- likes tea\n" + big)
    await _turn(app, OWNER, OWNER, 2)
    request = turn_requests(app)[1]["messages"][1]["content"]
    assert "<notes_changed" not in request
    assert "fact number 24" in request.partition("<chat_window")[0]  # now in the prompt itself


async def test_a_group_turn_never_lists_a_private_or_other_chats_line(make_app):
    app = make_app(contents=(FINAL, FINAL))
    await app.store.set_chat_auth_status(GROUP, "approved", title="Study Group")
    _write(app, f"memory/chats/{GROUP}.md", "- group likes tea\n")
    _write(app, f"memory/chats/{OWNER}.md", "- owner chat line\n")
    _write(app, "memory/MEMORY.md", "- shared world\n")
    _write(app, "private/NOTES.md", "- private v1\n")
    await app.dispatch.presence.wake(GROUP, parse_habits(""))
    await _turn(app, GROUP, FRIEND, 1, minutes=0)

    _write(app, f"memory/chats/{GROUP}.md", "- group likes tea\n- group likes coffee\n")
    _write(app, f"memory/chats/{OWNER}.md", "- owner chat OTHER-CHAT-SECRET\n")
    _write(app, "memory/MEMORY.md", "- shared world\n- told in the owner chat OWNER-CHAT-TAGGED {chat " + str(OWNER) + "}\n")
    _write(app, "private/NOTES.md", "- PRIVATE-SECRET\n")
    _write(app, f"memory/people/{FRIEND}.md", "- fran is shared {any}\n- fran told the owner FRAN-ELSEWHERE {chat " + str(OWNER) + "}\n")
    await _turn(app, GROUP, FRIEND, 2)
    note = _changed_note(app)
    assert "new: - group likes coffee" in note and "fran is shared" in note
    for secret in ("PRIVATE-SECRET", "private/", "OTHER-CHAT-SECRET", "OWNER-CHAT-TAGGED", "FRAN-ELSEWHERE", "{chat", "{any"):
        assert secret not in note


async def test_read_notes_is_offered_in_no_scope(make_app):
    app = make_app()
    for scope in ("owner_dm", "friend_dm", "group"):
        assert "read_notes" not in {tool.name for tool in await enabled_tools(app, scope)}


# ---- W14: in character about machinery (E46) & owner-DM self_inspect timings ---------------


@pytest.mark.parametrize(("minutes", "expected"), [
    (0.0, "availability: you're about to head off"),
    (1.5, "availability: you're about to head off"),
    (5.0, "availability: you'll be heading off soon"),
    (9.1, "availability: you'll be heading off soon"),
    (15.0, "availability: you're around for a bit longer"),
    (45.0, "availability: you're around for a while"),
])
def test_online_window_note_is_coarse_and_never_quotable_minutes(minutes, expected):
    line = online_window_note(minutes)
    assert line == expected
    assert "minute" not in line.lower()
    assert not re.search(r"\d", line)


@pytest.mark.parametrize("scope,chat_id,sender,away,remaining_min,late", [
    ("group", GROUP, FRIEND, 0, 1.5, False),
    ("group", GROUP, FRIEND, 12, 9.1, False),
    ("friend_dm", FRIEND, FRIEND, 0, 15.0, True),
    ("owner_dm", OWNER, OWNER, 4, 40.0, False),
])
async def test_replay_over_sample_turn_notes_carries_machinery_rule_and_no_countdown(
    make_app, scope, chat_id, sender, away, remaining_min, late,
):
    app = make_app(contents=(FINAL,))
    await app.store.set_chat_auth_status(chat_id, "approved", title="Sample Chat")
    now = app.dispatch.now()
    msg_time = now - timedelta(minutes=5 if late else 0)
    stored = StoredMessage(
        chat_id=str(chat_id), msg_id=1, sender_user_id=sender, sender_name="Alex", role="user",
        visibility_scope=f"chat:{chat_id}", text="hey are you still around?", created_at=msg_time.isoformat(),
    )
    await app.store.record_new_message(stored)
    until = now + timedelta(minutes=remaining_min)

    await app.dispatch._compose_turn(
        chat_id, scope, stored, None, [stored], until, away, False, parse_habits(""),
    )
    req = turn_requests(app)[-1]
    system_text = req["messages"][0]["content"]
    user_text = req["messages"][1]["content"]
    turn_note = user_text.rsplit("</chat_window>", 1)[1]

    # FRAME carries the E46 machinery rule in every scope's system prompt.
    assert FRAME in system_text
    lower_frame = FRAME.lower()
    for term in ("machinery", "online minutes left", "restarts", "versions", "timings", "tool names", "in-life reason"):
        assert term in lower_frame
    assert "owner's dm" in lower_frame and "answer plainly" in lower_frame

    # Turn note keeps what Dom needs (availability + arrivals while away) without quotable countdowns.
    assert "state: online" in turn_note
    assert f"messages that arrived while away: {away}" in turn_note
    assert online_window_note(remaining_min) in turn_note
    assert "online minutes left" not in turn_note
    assert f"{remaining_min:.1f}" not in turn_note


async def test_self_inspect_returns_recent_timings_only_in_owner_dm(make_app):
    app = make_app()
    now = app.dispatch.now()
    await app.store.record_turn(
        now - timedelta(minutes=2), GROUP, "group", 1,
        ["triage", "final", "debounce@1200", "triage@300", "model@4100", "typing@600", "send@150"],
        "chat-model", False, 6350, "Replied in 1 bubble",
        model_calls=[{
            "kind": "chat", "model": "chat-model", "fallback": False,
            "system_hash": "aaa", "tools_hash": "bbb", "user_hash": "ccc", "user_prefix_hash": "ddd",
            "duration_ms": 4100, "status": 200, "input_tokens": 9000, "output_tokens": 45, "cached_tokens": 8200,
        }],
        first_bubble_ms=6200, last_bubble_ms=6350,
    )
    await app.store.record_turn(
        now, OWNER, "owner_dm", 2,
        ["final", "debounce@2500", "model@9000", "fallback_model@1800", "typing@400"],
        "fallback-model", True, 13700, "Replied in 2 bubbles",
        model_calls=[
            {
                "kind": "chat", "model": "chat-model", "fallback": False,
                "system_hash": "aaa", "tools_hash": "bbb", "user_hash": "eee", "user_prefix_hash": "ddd",
                "duration_ms": 9000, "status": 503, "input_tokens": None, "output_tokens": None, "cached_tokens": None,
            },
            {
                "kind": "chat", "model": "fallback-model", "fallback": True,
                "system_hash": "aaa", "tools_hash": "bbb", "user_hash": "eee", "user_prefix_hash": "ddd",
                "duration_ms": 1800, "status": 200, "input_tokens": 9200, "output_tokens": 60, "cached_tokens": 0,
            },
        ],
        first_bubble_ms=13300, last_bubble_ms=13700,
    )

    # Without include_timings, recent_timings is omitted (keeps normal self_inspect compact).
    plain = json.loads(await SELF_INSPECT_TOOL.handler({}, _ctx(app)))
    assert "recent_timings" not in plain

    # With include_timings=True in owner DM, timings come back newest first without chat_id.
    detailed = json.loads(await SELF_INSPECT_TOOL.handler({"include_timings": True, "limit": 5}, _ctx(app)))
    timings = detailed["recent_timings"]
    assert len(timings) == 2
    assert timings[0]["scope"] == "owner_dm"
    assert timings[0]["fallback"] is True
    assert timings[0]["first_bubble_ms"] == 13300
    assert timings[0]["stages_ms"] == {"debounce": 2500, "model": 9000, "fallback_model": 1800, "typing": 400}
    assert timings[0]["model_calls"][0]["status"] == 503
    assert timings[1]["model_calls"][0]["cached_tokens"] == 8200
    assert all("chat_id" not in row for row in timings)

    # Limit parameter caps the returned rows.
    one = json.loads(await SELF_INSPECT_TOOL.handler({"include_timings": True, "limit": 1}, _ctx(app)))
    assert len(one["recent_timings"]) == 1

    # Non-owner scopes never get timings (nor anything else from self_inspect).
    for scope, cid, sid in (("group", GROUP, FRIEND), ("group", GROUP, OWNER), ("friend_dm", FRIEND, FRIEND)):
        denied = await SELF_INSPECT_TOOL.handler({"include_timings": True}, _ctx(app, scope, cid, sid))
        assert denied.startswith("error:")
        assert "recent_timings" not in denied
        assert "13300" not in denied

    assert "include_timings" in SELF_INSPECT_TOOL.description
    assert "why a reply was slow" in SELF_INSPECT_TOOL.description


def _cache_snapshot(app, cache, participants=(), minutes=0, scope="group", chat=GROUP):
    from dom.prompt import PromptCache  # noqa: F401  (the cache under test is passed in)

    return cache.snapshot(app.home, scope, chat, list(participants), BASE + timedelta(minutes=minutes))


def test_a_small_memory_change_stays_in_the_block_when_the_chats_notes_reload(make_app):
    """Review #151 S3: an over-cap change to the chat's notes reloads them, never MEMORY.md (every chat's prefix)."""
    from dom.prompt import PromptCache

    app, cache = make_app(), PromptCache()
    _write(app, "memory/MEMORY.md", "- shared v1\n")
    _write(app, f"memory/chats/{GROUP}.md", "- group v1\n")
    first = _cache_snapshot(app, cache)
    _write(app, "memory/MEMORY.md", "- shared v1\n- shared v2\n")
    _write(app, f"memory/chats/{GROUP}.md", "".join(f"- fact {n} " + "x" * 80 + "\n" for n in range(25)))
    snap = _cache_snapshot(app, cache, minutes=1)
    assert snap.memory_text == first.memory_text  # MEMORY.md still held: the system prefix holds
    assert list(snap.changed) == ["memory/MEMORY.md"] and snap.changed["memory/MEMORY.md"].added == ("- shared v2",)
    assert any("fact 24" in block for block in snap.notes_blocks)  # the chat's notes reloaded


def test_a_newcomers_long_note_is_carried_in_the_block_without_reloading_the_notes(make_app):
    """Review #151 S1: a person new to the chat with a note over 1,500 characters doesn't bust the chat's prefix."""
    from dom.prompt import PromptCache

    app, cache = make_app(), PromptCache()
    _write(app, f"memory/chats/{GROUP}.md", "- group v1\n")
    first = _cache_snapshot(app, cache, participants=[FRIEND])
    _write(app, "memory/people/333.md", "".join(f"- sam fact {n} " + "y" * 60 + "\n" for n in range(25)))
    snap = _cache_snapshot(app, cache, participants=[FRIEND, 333], minutes=1)
    assert snap.notes_blocks == first.notes_blocks
    assert snap.changed["memory/people/333.md"].joined and "not in the notes above" in snap.changed_block(timezone.utc)


def test_a_line_gone_from_a_note_reloads_it_and_is_never_quoted(make_app):
    """Gate (Sol): a line deleted, moved or retagged to a narrower audience must leave the chat's prompt at its next
    turn, never be held for the hour or quoted back in the block."""
    from dom.prompt import PromptCache

    app, cache = make_app(), PromptCache()
    _write(app, "memory/MEMORY.md", "- shared\n- the surprise party plan\n")
    _write(app, f"memory/chats/{GROUP}.md", "- sam's birthday is 3 May\n- group v1\n")
    first = _cache_snapshot(app, cache)
    assert "surprise party" in first.memory_text
    _write(app, "memory/MEMORY.md", f"- shared\n- the surprise party plan {{chat {OWNER}}}\n")  # narrowed to the owner
    _write(app, f"memory/chats/{GROUP}.md", "- group v1\n")
    snap = _cache_snapshot(app, cache, minutes=1)
    assert "surprise party" not in snap.memory_text and "surprise party" not in snap.changed_block(timezone.utc)
    assert not any("sam's birthday" in block for block in snap.notes_blocks)
    assert "sam's birthday" not in snap.changed_block(timezone.utc) and not snap.changed


def test_notes_reach_the_prompt_without_dashes_and_the_files_keep_theirs(make_app):
    """v0.9.3 A3 (P1): the changed-lines block, memory, the chat's notes, the chat-specific MEMORY.md lines and the
    local pack carry no em, en or figure dash to the model; the files on disk are never rewritten."""
    from dom.prompt import PromptCache, prefix_blocks

    app, cache = make_app(), PromptCache()
    dashed = "- sam likes tea — green, not black 9–11 ‒ ok\n"
    _write(app, "memory/MEMORY.md", "- shared\n")
    _write(app, f"memory/chats/{GROUP}.md", "- group v1\n")
    _write(app, "memory/LOCAL.md", dashed)
    _cache_snapshot(app, cache)
    _write(app, "memory/MEMORY.md", "- shared\n" + dashed + f"- only here — yes {{chat {GROUP}}}\n")
    _write(app, f"memory/chats/{GROUP}.md", "- group v1\n" + dashed)
    snap = _cache_snapshot(app, cache, minutes=1)
    seen = [snap.changed_block(timezone.utc), snap.memory_text, *snap.notes_blocks, *(t for _, t in prefix_blocks(app.home))]
    assert "sam likes tea" in snap.changed_block(timezone.utc)
    reloaded = _cache_snapshot(app, PromptCache(), minutes=1)  # a fresh cache loads the notes and memory whole
    from dom.prompt import _read_chat_notes
    seen += [*reloaded.notes_blocks, reloaded.memory_text, *_read_chat_notes(app.home, "group", GROUP, []).values()]
    assert "sam likes tea" in "".join(seen) and "only here, yes" in "".join(seen) and not any(dash in "".join(seen) for dash in "‒–—―")
    assert "—" in (app.home.root / "memory/LOCAL.md").read_text()  # the file is untouched
