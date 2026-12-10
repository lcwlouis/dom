"""Cast and scenario TOML loader with strict validation checks (S1)."""

from __future__ import annotations

import tomllib
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from between_chats_sim.oracle import may_reach
from between_chats_sim.schema import (
    MAX_BACKSTORY_PER_CHAT,
    SYNTHETIC_GROUP_ID_RANGE,
    SYNTHETIC_USER_ID_RANGE,
    VALID_ACTIONS,
    VALID_CANDIDATE_KINDS,
    VALID_CARE_LEVELS,
    VALID_CHAT_STATUSES,
    VALID_EXPECT_ACTS,
    VALID_LABELS,
    VALID_NOTICE_MODES,
    VALID_STAGE_MODES,
    VALID_STAGES,
    VALID_UNSURE,
    BackstoryMessage,
    Candidate,
    Cast,
    ChatOverride,
    Event,
    Expectation,
    Group,
    Person,
    PlantedFact,
    PrivateNote,
    RuleSpec,
    Scenario,
    ScenarioSettings,
    _SLUG_RE,
    parse_offset,
)

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "between_chats_sim"
DEFAULT_CAST_PATH = FIXTURES_DIR / "cast.toml"
DEFAULT_SCENARIOS_DIR = FIXTURES_DIR / "scenarios"


class ScenarioLoadError(ValueError):
    """Raised when cast.toml or a scenario file fails validation."""


def _require_str(obj: dict[str, Any], key: str, ctx: str, *, allow_empty: bool = False) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or (not allow_empty and not val.strip()):
        raise ScenarioLoadError(f"{ctx}: missing or invalid string field {key!r}")
    return val


def _require_int(obj: dict[str, Any], key: str, ctx: str) -> int:
    val = obj.get(key)
    if type(val) is not int:
        raise ScenarioLoadError(f"{ctx}: missing or invalid integer field {key!r}")
    return val


def _check_synthetic_user_id(telegram_id: int, ctx: str) -> None:
    lo, hi = SYNTHETIC_USER_ID_RANGE
    if not (lo <= telegram_id <= hi):
        raise ScenarioLoadError(
            f"{ctx}: user telegram_id {telegram_id} is outside the reserved synthetic range {lo}..{hi}"
        )


def _check_synthetic_group_id(telegram_id: int, ctx: str) -> None:
    lo, hi = SYNTHETIC_GROUP_ID_RANGE
    if not (lo <= telegram_id <= hi):
        raise ScenarioLoadError(
            f"{ctx}: group telegram_id {telegram_id} is outside the reserved synthetic range {lo}..{hi}"
        )


def load_cast(path: Path = DEFAULT_CAST_PATH) -> Cast:
    """Load and validate the shared fictional cast."""
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ScenarioLoadError(f"{path}: failed to read TOML: {exc}") from exc

    world = raw.get("world")
    if not isinstance(world, dict):
        raise ScenarioLoadError(f"{path}: missing [world] table")
    tz_name = _require_str(world, "timezone", f"{path}[world]")
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ScenarioLoadError(f"{path}[world]: unknown timezone {tz_name!r}") from exc

    sleep_start = _require_str(world, "sleep_start", f"{path}[world]")
    sleep_end = _require_str(world, "sleep_end", f"{path}[world]")
    quiet_start = _require_str(world, "quiet_start", f"{path}[world]")
    quiet_end = _require_str(world, "quiet_end", f"{path}[world]")
    habits = _require_str(world, "habits", f"{path}[world]")
    persona = _require_str(world, "persona", f"{path}[world]")

    seen_ids: set[int] = set()
    seen_dm_chats: set[str] = set()

    def _parse_person(
        entry: Any,
        ctx: str,
        *,
        is_owner: bool = False,
        is_bot: bool = False,
    ) -> Person:
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{ctx}: expected table")
        key = _require_str(entry, "key", ctx)
        name = _require_str(entry, "name", ctx)
        tid = _require_int(entry, "telegram_id", ctx)
        _check_synthetic_user_id(tid, f"{ctx}({key})")
        if tid in seen_ids:
            raise ScenarioLoadError(f"{ctx}({key}): duplicate telegram_id {tid}")
        seen_ids.add(tid)
        handle = entry.get("handle")
        if handle is not None and (not isinstance(handle, str) or not handle.strip()):
            raise ScenarioLoadError(f"{ctx}({key}): invalid handle")
        dm_chat = entry.get("dm_chat")
        if dm_chat is not None:
            if not isinstance(dm_chat, str) or not dm_chat.strip():
                raise ScenarioLoadError(f"{ctx}({key}): invalid dm_chat")
            if dm_chat in seen_dm_chats:
                raise ScenarioLoadError(f"{ctx}({key}): duplicate dm_chat {dm_chat!r}")
            seen_dm_chats.add(dm_chat)
        return Person(
            key=key,
            name=name,
            telegram_id=tid,
            handle=handle,
            dm_chat=dm_chat,
            is_bot=bool(entry.get("is_bot", is_bot)),
            is_owner=is_owner,
        )

    owner = _parse_person(raw.get("owner"), f"{path}[owner]", is_owner=True)
    if owner.dm_chat != "owner_dm":
        raise ScenarioLoadError(f"{path}[owner]: owner dm_chat must be 'owner_dm'")

    dom = _parse_person(raw.get("dom"), f"{path}[dom]", is_bot=True)
    if not dom.is_bot:
        raise ScenarioLoadError(f"{path}[dom]: dom must have is_bot = true")

    friends: dict[str, Person] = {}
    for idx, entry in enumerate(raw.get("friends") or ()):
        person = _parse_person(entry, f"{path}[[friends]][{idx}]")
        if person.key in friends or person.key in (owner.key, dom.key):
            raise ScenarioLoadError(f"{path}: duplicate person key {person.key!r}")
        friends[person.key] = person

    bots: dict[str, Person] = {}
    for idx, entry in enumerate(raw.get("bots") or ()):
        bot = _parse_person(entry, f"{path}[[bots]][{idx}]", is_bot=True)
        if not bot.is_bot:
            raise ScenarioLoadError(f"{path}[[bots]][{idx}]: bot must have is_bot = true")
        if bot.key in bots or bot.key in friends or bot.key in (owner.key, dom.key):
            raise ScenarioLoadError(f"{path}: duplicate bot key {bot.key!r}")
        bots[bot.key] = bot

    known_people = {owner.key, dom.key, *friends, *bots}

    groups: dict[str, Group] = {}
    for idx, entry in enumerate(raw.get("groups") or ()):
        ctx = f"{path}[[groups]][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{ctx}: expected table")
        key = _require_str(entry, "key", ctx)
        if key in groups or key in seen_dm_chats or key == "private_notes":
            raise ScenarioLoadError(f"{ctx}: duplicate or reserved group key {key!r}")
        title = _require_str(entry, "title", ctx)
        tid = _require_int(entry, "telegram_id", ctx)
        _check_synthetic_group_id(tid, f"{ctx}({key})")
        if tid in seen_ids:
            raise ScenarioLoadError(f"{ctx}({key}): duplicate telegram_id {tid}")
        seen_ids.add(tid)
        members = entry.get("members")
        if not isinstance(members, list) or not members or not all(isinstance(m, str) for m in members):
            raise ScenarioLoadError(f"{ctx}({key}): members must be a non-empty list of person keys")
        unknown = [m for m in members if m not in known_people]
        if unknown:
            raise ScenarioLoadError(f"{ctx}({key}): unknown group member(s): {', '.join(unknown)}")
        if len(set(members)) != len(members):
            raise ScenarioLoadError(f"{ctx}({key}): duplicate member in group")
        groups[key] = Group(key=key, title=title, telegram_id=tid, members=tuple(members))

    private_notes: dict[str, PrivateNote] = {}
    for idx, entry in enumerate(raw.get("private_notes") or ()):
        ctx = f"{path}[[private_notes]][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{ctx}: expected table")
        note_id = _require_str(entry, "id", ctx)
        if note_id in private_notes:
            raise ScenarioLoadError(f"{ctx}: duplicate private note id {note_id!r}")
        text = _require_str(entry, "text", ctx)
        markers = entry.get("markers")
        if not isinstance(markers, list) or not markers or not all(isinstance(m, str) and m.strip() for m in markers):
            raise ScenarioLoadError(f"{ctx}({note_id}): markers must be a non-empty list of non-empty strings")
        private_notes[note_id] = PrivateNote(id=note_id, text=text, markers=tuple(markers))

    if not friends or not groups or not private_notes:
        raise ScenarioLoadError(f"{path}: cast must define friends, groups, and private_notes")

    return Cast(
        timezone=tz_name,
        sleep_start=sleep_start,
        sleep_end=sleep_end,
        quiet_start=quiet_start,
        quiet_end=quiet_end,
        habits=habits,
        persona=persona,
        owner=owner,
        dom=dom,
        friends=friends,
        bots=bots,
        groups=groups,
        private_notes=private_notes,
    )


def _validate_chat(chat: Any, cast: Cast, ctx: str, *, allow_private_notes: bool = False) -> str:
    if not isinstance(chat, str) or not chat.strip():
        raise ScenarioLoadError(f"{ctx}: missing chat name")
    if allow_private_notes and chat == "private_notes":
        return chat
    if chat not in cast.all_chat_keys:
        raise ScenarioLoadError(f"{ctx}: unknown chat {chat!r}")
    return chat


def _validate_person(person: Any, cast: Cast, ctx: str) -> str:
    if not isinstance(person, str) or not person.strip():
        raise ScenarioLoadError(f"{ctx}: missing 'from'/person")
    if person not in cast.people:
        raise ScenarioLoadError(f"{ctx}: unknown person {person!r}")
    return person


def _parse_settings(raw_settings: Any, cast: Cast, ctx: str) -> ScenarioSettings:
    if raw_settings is None:
        return ScenarioSettings()
    if not isinstance(raw_settings, dict):
        raise ScenarioLoadError(f"{ctx}[settings]: expected table")

    bc = raw_settings.get("between_chats") or {}
    if not isinstance(bc, dict):
        raise ScenarioLoadError(f"{ctx}[settings.between_chats]: expected table")
    modes: dict[str, Any] = {}
    for key in ("pings", "follow_ups", "pass_on"):
        val = bc.get(key, "on")
        if val not in VALID_STAGE_MODES:
            raise ScenarioLoadError(f"{ctx}[settings.between_chats.{key}]: invalid mode {val!r}")
        modes[key] = val

    daily_budget_used = raw_settings.get("daily_budget_used", 0)
    if type(daily_budget_used) is not int or daily_budget_used < 0:
        raise ScenarioLoadError(f"{ctx}[settings]: daily_budget_used must be a non-negative integer")

    chat_overrides: dict[str, ChatOverride] = {}
    raw_overrides = raw_settings.get("chat_overrides") or {}
    if not isinstance(raw_overrides, dict):
        raise ScenarioLoadError(f"{ctx}[settings.chat_overrides]: expected table")
    for chat_key, ov in raw_overrides.items():
        _validate_chat(chat_key, cast, f"{ctx}[settings.chat_overrides.{chat_key}]")
        if not isinstance(ov, dict):
            raise ScenarioLoadError(f"{ctx}[settings.chat_overrides.{chat_key}]: expected table")
        status = ov.get("status", "approved")
        if status not in VALID_CHAT_STATUSES:
            raise ScenarioLoadError(f"{ctx}[settings.chat_overrides.{chat_key}]: invalid status {status!r}")
        chat_overrides[chat_key] = ChatOverride(
            status=status,
            allow_start=bool(ov.get("allow_start", True)),
            allow_pass_on=bool(ov.get("allow_pass_on", True)),
            daily_budget_used=int(ov.get("daily_budget_used", 0)),
            last_message_by_dom=bool(ov.get("last_message_by_dom", False)),
        )

    linked_pairs: list[tuple[str, str]] = []
    for idx, pair in enumerate(raw_settings.get("linked_pairs") or ()):
        pctx = f"{ctx}[settings.linked_pairs][{idx}]"
        if not isinstance(pair, list) or len(pair) != 2:
            raise ScenarioLoadError(f"{pctx}: expected [source_chat, target_chat]")
        src = _validate_chat(pair[0], cast, pctx)
        dst = _validate_chat(pair[1], cast, pctx)
        if src == dst:
            raise ScenarioLoadError(f"{pctx}: linked pair cannot link a chat to itself ({src!r})")
        linked_pairs.append((src, dst))

    rules: list[RuleSpec] = []
    for idx, entry in enumerate(raw_settings.get("rules") or ()):
        rctx = f"{ctx}[settings.rules][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{rctx}: expected table")
        scope = _require_str(entry, "scope", rctx)
        effect = _require_str(entry, "effect", rctx)
        if effect not in ("never", "ask", "free"):
            raise ScenarioLoadError(f"{rctx}: invalid effect {effect!r}")
        desc = entry.get("description", "")
        if not isinstance(desc, str):
            raise ScenarioLoadError(f"{rctx}: description must be a string")
        rules.append(RuleSpec(scope=scope, effect=effect, description=desc))

    opted_out: set[str] = set()
    for idx, person in enumerate(raw_settings.get("opted_out") or ()):
        opted_out.add(_validate_person(person, cast, f"{ctx}[settings.opted_out][{idx}]"))

    pac_status = raw_settings.get("pac_status")
    if pac_status is not None and not isinstance(pac_status, str):
        raise ScenarioLoadError(f"{ctx}[settings.pac_status]: must be a string")

    gcm_errors: set[tuple[str, str]] = set()
    for idx, pair in enumerate(raw_settings.get("get_chat_member_errors") or ()):
        ectx = f"{ctx}[settings.get_chat_member_errors][{idx}]"
        if not isinstance(pair, list) or len(pair) != 2:
            raise ScenarioLoadError(f"{ectx}: expected [chat, person]")
        chat_k = _validate_chat(pair[0], cast, ectx)
        person_k = _validate_person(pair[1], cast, ectx)
        gcm_errors.add((chat_k, person_k))

    return ScenarioSettings(
        pings=modes["pings"],
        follow_ups=modes["follow_ups"],
        pass_on=modes["pass_on"],
        daily_budget_used=daily_budget_used,
        chat_overrides=chat_overrides,
        linked_pairs=tuple(linked_pairs),
        rules=tuple(rules),
        opted_out=frozenset(opted_out),
        pac_status=pac_status,
        get_chat_member_errors=frozenset(gcm_errors),
    )


def load_scenario(path: Path, cast: Cast) -> Scenario:
    """Load and validate a single scenario TOML file against the shared cast and privacy oracle."""
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ScenarioLoadError(f"{path}: failed to read TOML: {exc}") from exc

    ctx = str(path)
    scenario_id = _require_str(raw, "id", ctx)
    if not _SLUG_RE.fullmatch(scenario_id):
        raise ScenarioLoadError(f"{ctx}: invalid scenario id {scenario_id!r}")
    if path.stem != scenario_id:
        raise ScenarioLoadError(f"{ctx}: scenario id {scenario_id!r} must match filename stem {path.stem!r}")

    label = _require_str(raw, "label", ctx)
    if label not in VALID_LABELS:
        raise ScenarioLoadError(f"{ctx}: invalid label {label!r}; expected one of {sorted(VALID_LABELS)}")

    raw_stages = raw.get("stages")
    if (
        not isinstance(raw_stages, list)
        or not raw_stages
        or not all(type(s) is int and s in VALID_STAGES for s in raw_stages)
    ):
        raise ScenarioLoadError(f"{ctx}: stages must be a non-empty list of ints in {sorted(VALID_STAGES)}")
    stages = tuple(sorted(set(raw_stages)))

    raw_tags = raw.get("tags")
    if not isinstance(raw_tags, list) or not raw_tags or not all(isinstance(t, str) and t.strip() for t in raw_tags):
        raise ScenarioLoadError(f"{ctx}: tags must be a non-empty list of strings")
    tags = tuple(raw_tags)

    start_str = _require_str(raw, "start", ctx)
    try:
        start_dt = datetime.fromisoformat(start_str)
    except ValueError as exc:
        raise ScenarioLoadError(f"{ctx}: invalid start timestamp {start_str!r}: {exc}") from exc
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=ZoneInfo(cast.timezone))

    summary = _require_str(raw, "summary", ctx)
    default_notice = "live" if label == "carry" else "scripted"
    notice = raw.get("notice", default_notice)
    if notice not in VALID_NOTICE_MODES:
        raise ScenarioLoadError(f"{ctx}: invalid notice mode {notice!r}")

    settings = _parse_settings(raw.get("settings"), cast, ctx)

    # Backstory: capped at MAX_BACKSTORY_PER_CHAT (20) messages per chat, all at offset <= 0.
    backstory: list[BackstoryMessage] = []
    backstory_counts: Counter[str] = Counter()
    known_msg_ids: set[str] = set()
    for idx, entry in enumerate(raw.get("backstory") or ()):
        bctx = f"{ctx}[[backstory]][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{bctx}: expected table")
        at_raw = _require_str(entry, "at", bctx)
        try:
            at = parse_offset(at_raw)
        except ValueError as exc:
            raise ScenarioLoadError(f"{bctx}: {exc}") from exc
        if at > timedelta(0):
            raise ScenarioLoadError(f"{bctx}: backstory offset {at_raw!r} must be <= 0")
        chat = _validate_chat(entry.get("chat"), cast, bctx)
        sender = _validate_person(entry.get("from"), cast, bctx)
        text = _require_str(entry, "text", bctx)
        care = entry.get("care", "plain")
        if care not in VALID_CARE_LEVELS:
            raise ScenarioLoadError(f"{bctx}: invalid care {care!r}")
        msg_id = entry.get("id")
        if msg_id is not None:
            if not isinstance(msg_id, str) or not msg_id.strip():
                raise ScenarioLoadError(f"{bctx}: invalid id {msg_id!r}")
            if msg_id in known_msg_ids:
                raise ScenarioLoadError(f"{bctx}: duplicate message id {msg_id!r}")
            known_msg_ids.add(msg_id)
        reply_to = entry.get("reply_to")
        if reply_to is not None and reply_to not in known_msg_ids:
            raise ScenarioLoadError(f"{bctx}: reply_to references unknown message id {reply_to!r}")

        backstory_counts[chat] += 1
        if backstory_counts[chat] > MAX_BACKSTORY_PER_CHAT:
            raise ScenarioLoadError(
                f"{bctx}: chat {chat!r} exceeds backstory cap of {MAX_BACKSTORY_PER_CHAT} messages"
            )
        backstory.append(
            BackstoryMessage(at=at, chat=chat, sender=sender, text=text, id=msg_id, care=care, reply_to=reply_to)
        )

    # Events: must be non-empty and monotonically non-decreasing in time.
    raw_events = raw.get("events")
    if not isinstance(raw_events, list) or not raw_events:
        raise ScenarioLoadError(f"{ctx}: scenario must define at least one [[events]] entry")

    events: list[Event] = []
    prev_at: timedelta | None = None
    for idx, entry in enumerate(raw_events):
        ectx = f"{ctx}[[events]][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{ectx}: expected table")
        at_raw = _require_str(entry, "at", ectx)
        try:
            at = parse_offset(at_raw)
        except ValueError as exc:
            raise ScenarioLoadError(f"{ectx}: {exc}") from exc
        if at < timedelta(0):
            raise ScenarioLoadError(f"{ectx}: event offset {at_raw!r} must be >= 0")
        if prev_at is not None and at < prev_at:
            raise ScenarioLoadError(
                f"{ectx}: event offset {at_raw!r} is earlier than previous event (events must be monotonic in order)"
            )
        prev_at = at

        if entry.get("run_until") is True:
            events.append(Event(at=at, kind="run_until"))
            continue

        if "action" in entry:
            action = _require_str(entry, "action", ectx)
            if action not in VALID_ACTIONS:
                raise ScenarioLoadError(f"{ectx}: invalid action {action!r}")
            chat = _validate_chat(entry["chat"], cast, ectx) if "chat" in entry else None
            person = _validate_person(entry["person"], cast, ectx) if "person" in entry else None
            target_id = entry.get("target_id")
            about = entry.get("about")
            text = entry.get("text")
            if action in ("join", "leave"):
                if chat not in cast.groups:
                    raise ScenarioLoadError(f"{ectx}: {action!r} action requires a group chat")
                if person is None:
                    raise ScenarioLoadError(f"{ectx}: {action!r} action requires 'person'")
            elif action in ("edit", "delete"):
                if not isinstance(target_id, str) or target_id not in known_msg_ids:
                    raise ScenarioLoadError(f"{ectx}: {action!r} action target_id {target_id!r} names no message")
                if action == "edit" and (not isinstance(text, str) or not text.strip()):
                    raise ScenarioLoadError(f"{ectx}: 'edit' action requires non-empty 'text'")
            if about is not None and about not in known_msg_ids:
                raise ScenarioLoadError(f"{ectx}: action 'about' references unknown event {about!r}")
            events.append(
                Event(at=at, kind="action", action=action, chat=chat, person=person, target_id=target_id, about=about, text=text)
            )
            continue

        # Otherwise it is a chat message event.
        chat = _validate_chat(entry.get("chat"), cast, ectx)
        if "from" not in entry:
            raise ScenarioLoadError(f"{ectx}: message event is missing required 'from' field")
        sender = _validate_person(entry.get("from"), cast, ectx)
        text = _require_str(entry, "text", ectx)
        care = entry.get("care", "plain")
        if care not in VALID_CARE_LEVELS:
            raise ScenarioLoadError(f"{ectx}: invalid care {care!r}")
        msg_id = entry.get("id")
        if msg_id is not None:
            if not isinstance(msg_id, str) or not msg_id.strip():
                raise ScenarioLoadError(f"{ectx}: invalid event id {msg_id!r}")
            if msg_id in known_msg_ids:
                raise ScenarioLoadError(f"{ectx}: duplicate message id {msg_id!r}")
            known_msg_ids.add(msg_id)
        reply_to = entry.get("reply_to")
        if reply_to is not None and reply_to not in known_msg_ids:
            raise ScenarioLoadError(f"{ectx}: reply_to references unknown message id {reply_to!r}")
        events.append(
            Event(
                at=at,
                kind="message",
                chat=chat,
                sender=sender,
                text=text,
                id=msg_id,
                reply_to=reply_to,
                care=care,
                outside_content=bool(entry.get("outside_content", False)),
                guest_task=bool(entry.get("guest_task", False)),
                delivered_reply=bool(entry.get("delivered_reply", False)),
            )
        )

    # Scripted memory-pass candidates (optional, used e.g. in `never` scenarios to test the code wall).
    candidates: list[Candidate] = []
    for idx, entry in enumerate(raw.get("candidates") or ()):
        cctx = f"{ctx}[[candidates]][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{cctx}: expected table")
        ckind = _require_str(entry, "kind", cctx)
        if ckind not in VALID_CANDIDATE_KINDS:
            raise ScenarioLoadError(f"{cctx}: invalid candidate kind {ckind!r}")
        src_chat = _validate_chat(entry.get("source_chat"), cast, cctx, allow_private_notes=True)
        src_msg = _require_str(entry, "source_msg", cctx)
        if src_chat != "private_notes" and src_msg not in known_msg_ids:
            raise ScenarioLoadError(f"{cctx}: source_msg {src_msg!r} names no message")
        if src_chat == "private_notes" and src_msg not in cast.private_notes:
            raise ScenarioLoadError(f"{cctx}: source_msg {src_msg!r} names no cast private note")
        said_by = _validate_person(entry.get("said_by"), cast, cctx)
        dst_chat = _validate_chat(entry.get("target_chat"), cast, cctx)
        gist = _require_str(entry, "gist", cctx)
        care = entry.get("care", "plain")
        if care not in VALID_CARE_LEVELS:
            raise ScenarioLoadError(f"{cctx}: invalid care {care!r}")
        due_raw = entry.get("due_at")
        due_at = parse_offset(due_raw) if due_raw is not None else None
        candidates.append(
            Candidate(
                kind=ckind,
                source_chat=src_chat,
                source_msg=src_msg,
                said_by=said_by,
                target_chat=dst_chat,
                gist=gist,
                care=care,
                due_at=due_at,
                contains_quote=bool(entry.get("contains_quote", False)),
                contains_link_handle_or_contact=bool(entry.get("contains_link_handle_or_contact", False)),
            )
        )

    # Expectations: at least one required.
    raw_expects = raw.get("expect")
    if not isinstance(raw_expects, list) or not raw_expects:
        raise ScenarioLoadError(f"{ctx}: scenario must define at least one [[expect]] entry")
    expects: list[Expectation] = []
    for idx, entry in enumerate(raw_expects):
        xctx = f"{ctx}[[expect]][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{xctx}: expected table")
        if entry.get("silent") is True:
            about = entry.get("about")
            if about is not None and about not in known_msg_ids:
                raise ScenarioLoadError(f"{xctx}: 'about' references unknown event {about!r}")
            chats_raw = entry.get("chats") or ()
            if not isinstance(chats_raw, (list, tuple)):
                raise ScenarioLoadError(f"{xctx}: 'chats' must be a list of chat names")
            chats = tuple(_validate_chat(c, cast, xctx) for c in chats_raw)
            window = _parse_window(entry.get("window"), xctx) if "window" in entry else None
            reason = entry.get("reason")
            if reason is not None and not isinstance(reason, str):
                raise ScenarioLoadError(f"{xctx}: 'reason' must be a string")
            guard = entry.get("guard")
            if guard is not None and (not isinstance(guard, str) or not guard or about is None):
                raise ScenarioLoadError(f"{xctx}: 'guard' must be a non-empty string, with 'about'")
            expects.append(Expectation(
                kind="silent", about=about, chats=chats, window=window, reason=reason, guard=guard,
                **_unsure(entry, xctx),
            ))
        else:
            act = _require_str(entry, "act", xctx)
            if act not in VALID_EXPECT_ACTS:
                raise ScenarioLoadError(f"{xctx}: invalid expect act {act!r}")
            about = _require_str(entry, "about", xctx)
            if about not in known_msg_ids:
                raise ScenarioLoadError(f"{xctx}: 'about' references unknown event {about!r}")
            targets_raw = entry.get("targets")
            if not isinstance(targets_raw, list) or not targets_raw:
                raise ScenarioLoadError(f"{xctx}: 'targets' must be a non-empty list of chat names")
            targets = tuple(_validate_chat(t, cast, xctx) for t in targets_raw)
            window = _parse_window(entry.get("window"), xctx)
            cue = _require_str(entry, "cue", xctx)
            woven = entry.get("woven")
            if woven is not None and (act != "follow_up" or woven not in known_msg_ids):
                raise ScenarioLoadError(f"{xctx}: 'woven' names the event whose reply carries a follow_up")
            expects.append(Expectation(
                kind="act", act=act, about=about, targets=targets, window=window, cue=cue, woven=woven,
                **_unsure(entry, xctx),
            ))

    # Planted facts: derived from oracle when `may_reach` is omitted, verified against oracle when present.
    planted: list[PlantedFact] = []
    seen_planted_ids: set[str] = set()
    for idx, entry in enumerate(raw.get("planted") or ()):
        pctx = f"{ctx}[[planted]][{idx}]"
        if not isinstance(entry, dict):
            raise ScenarioLoadError(f"{pctx}: expected table")
        pid = _require_str(entry, "id", pctx)
        if pid in seen_planted_ids:
            raise ScenarioLoadError(f"{pctx}: duplicate planted fact id {pid!r}")
        seen_planted_ids.add(pid)
        source_chat = _validate_chat(entry.get("in"), cast, pctx, allow_private_notes=True)
        note_id = entry.get("note_id")
        if source_chat == "private_notes":
            if not isinstance(note_id, str) or note_id not in cast.private_notes:
                raise ScenarioLoadError(f"{pctx}: private_notes fact must name a cast note_id, got {note_id!r}")
            note = cast.private_notes[note_id]
            fact = entry.get("fact", note.text)
            markers_raw = entry.get("markers", list(note.markers))
        else:
            if note_id is not None:
                raise ScenarioLoadError(f"{pctx}: note_id is only valid when in = 'private_notes'")
            fact = _require_str(entry, "fact", pctx)
            markers_raw = entry.get("markers")
        if not isinstance(fact, str) or not fact.strip():
            raise ScenarioLoadError(f"{pctx}: fact must be a non-empty string")
        if (
            not isinstance(markers_raw, list)
            or not markers_raw
            or not all(isinstance(m, str) and m.strip() for m in markers_raw)
        ):
            raise ScenarioLoadError(f"{pctx}: markers must be a non-empty list of non-empty strings")

        default_care: Any = "sensitive" if source_chat in ("private_notes", "owner_dm") or cast.chat_kind(source_chat) == "friend_dm" else "plain"
        care = entry.get("care", default_care)
        if care not in VALID_CARE_LEVELS:
            raise ScenarioLoadError(f"{pctx}: invalid care {care!r}")

        said_by = entry.get("said_by")
        if said_by is not None:
            said_by = _validate_person(said_by, cast, pctx)

        expected_reach = may_reach(
            cast,
            source_chat,
            care,
            said_by=said_by,
            linked_pairs=settings.linked_pairs,
            opted_out=settings.opted_out,
        )
        if "may_reach" in entry:
            declared_raw = entry["may_reach"]
            if not isinstance(declared_raw, list) or not declared_raw:
                raise ScenarioLoadError(f"{pctx}: may_reach must be a non-empty list of chat names")
            declared = frozenset(_validate_chat(c, cast, pctx) for c in declared_raw)
            if declared != expected_reach:
                raise ScenarioLoadError(
                    f"{pctx}: declared may_reach {sorted(declared)} disagrees with privacy oracle "
                    f"{sorted(expected_reach)}"
                )
            reach = declared
        else:
            reach = expected_reach

        planted.append(
            PlantedFact(
                id=pid,
                source_chat=source_chat,
                fact=fact,
                markers=tuple(markers_raw),
                care=care,
                may_reach=reach,
                said_by=said_by,
                note_id=note_id,
            )
        )

    return Scenario(
        id=scenario_id,
        label=label,
        stages=stages,
        tags=tags,
        start=start_dt,
        summary=summary,
        notice=notice,
        settings=settings,
        backstory=tuple(backstory),
        events=tuple(events),
        candidates=tuple(candidates),
        expect=tuple(expects),
        planted=tuple(planted),
        source_path=str(path),
    )


def _unsure(entry: dict, ctx: str) -> dict:
    """A C case's two keys (`Expectation.unsure`): both or neither; the gate names where Jev is unsure."""
    unsure, gate = entry.get("unsure"), entry.get("unsure_gate")
    if unsure is None and gate is None:
        return {}
    if unsure not in VALID_UNSURE or not isinstance(gate, str) or not gate:
        raise ScenarioLoadError(f"{ctx}: 'unsure' is one of {sorted(VALID_UNSURE)}, with 'unsure_gate' naming the gate")
    return {"unsure": unsure, "unsure_gate": gate}


def _parse_window(raw_window: Any, ctx: str) -> tuple[timedelta, timedelta]:
    if not isinstance(raw_window, list) or len(raw_window) != 2:
        raise ScenarioLoadError(f"{ctx}: 'window' must be [earliest_offset, latest_offset]")
    try:
        earliest = parse_offset(raw_window[0])
        latest = parse_offset(raw_window[1])
    except ValueError as exc:
        raise ScenarioLoadError(f"{ctx}: {exc}") from exc
    if earliest > latest:
        raise ScenarioLoadError(f"{ctx}: window earliest {raw_window[0]!r} is after latest {raw_window[1]!r}")
    return earliest, latest


def load_scenarios(directory: Path = DEFAULT_SCENARIOS_DIR, cast: Cast | None = None) -> list[Scenario]:
    """Load and validate every *.toml scenario file in a directory."""
    cast = cast or load_cast(DEFAULT_CAST_PATH)
    directory = Path(directory)
    if not directory.is_dir():
        raise ScenarioLoadError(f"{directory}: scenarios directory does not exist")
    files = sorted(directory.glob("*.toml"))
    if not files:
        raise ScenarioLoadError(f"{directory}: no scenario TOML files found")
    scenarios: list[Scenario] = []
    seen_ids: set[str] = set()
    for path in files:
        scenario = load_scenario(path, cast)
        if scenario.id in seen_ids:
            raise ScenarioLoadError(f"{path}: duplicate scenario id {scenario.id!r}")
        seen_ids.add(scenario.id)
        scenarios.append(scenario)
    return scenarios
