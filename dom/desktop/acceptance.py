"""The acceptance run (R2): before Dom calls a plugin with a page ready, his own code uses the page the way people
will, and the builder never grades its own work.

What the page must do comes from the owner's request, never from what the build made: `draft_plugin` states it as a
page spec (projects.check_page_spec), which rides the build and its start card. The plugin's own manifest only says
what it has. So a request for a shared tally fails a plugin whose manifest keeps no storage, offers the page elsewhere
or has no page at all, before anything runs (`requirement`).

Then the run, in the same kind of throwaway check container as the page check (dom.desktop.checks `run_page`; the
browser half is `accept` in check_helper.py), with the plugin's calls answered in its plugin sandbox
(PluginRunner.page_call). The state is throwaway: one JSON blob per chat partition, in memory here, written by the
plugin exactly as a live call writes Dom's store, and split by the very rule live calls use
(runner.storage_partition). Nothing is kept, and nothing but loopback is reached.

For editable records, record_script fills the requested fields and checks exact visible results, draft values and
the chat's stored rows. Expected results never go in the browser script. The counter script presses the spec's buttons by their labels and reads the number the page shows after the spec's value
label, and every read is held to the exact number the spec's changes make. Viewers A and B share a chat, C is in
another one; each "world" starts empty. For a tally (+1, -1) in a group:

1. A sees 0, presses + twice and sees 1 then 2; reopened, the page shows 2.
2. B opens and sees 2, presses - and sees 1; A reopens and sees 1.
3. C, in another group, starts at 0, presses + and sees 1, and A still sees 1; C reopened sees 1.
4. A and B both look at 0 and press + one after the other: reopened, the page shows 2.
5. A's press changes the stored state but its answer is lost (the connection dropped), and A presses again: A's own
   tab then shows 1, and reopened the page shows 1. The lost answer is the press's first call that changed the
   stored state (a read before it is answered); the check proves something only if such an answer was dropped and the
   press after it replayed that very call or read the state back (`retry_unproven`): otherwise unverified.

Every button the request names is pressed by its label, and only when a person could press it: in the layout, shown,
enabled and not hidden from assistive technology. A named button that isn't there, or is there but unusable, fails.

In a DM, B is A again in another tab, and in the owner's DM there is no C: the receipt names only the checks that ran.
What viewers see is never shown or kept: the receipt says which check failed, in Dom's words. A run that could not
happen (no plugin sandbox, no check container or browser, the run cut off) or a spec without a supported interaction is
"unverified", never "passed".
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field

from dom import projects
from dom.desktop import checks, inspection
from dom.plugins import pages
from dom.plugins.manifest import MAX_PARAMETERS, Plugin
from dom.plugins.runner import PluginBusy, PluginError, PluginsUnavailable, storage_partition

log = logging.getLogger(__name__)

ACCEPT_SECONDS = 300  # the whole run: about fifteen page opens and ten presses
CALL_RESULT = 16 * 1024  # of a tool's text, back to the page (as the page check)
BUSY_TRIES = 20
DROPPED = "The connection dropped. Try again."

PASSED, FAILED, UNVERIFIED, SKIPPED = "passed", "failed", "unverified", "skipped"
# Why it failed, could not run or was not run: keys of projects.ACCEPTANCE_REASONS, which says them in Dom's words.
# What the builder is told to do about a failure, in its fix round (`problem`).
FIXES = {
    "record": "Use the named fields, exact result rows and records storage format from the page specification.",
    "record_choice": "Use a named single select for each choices field with the exact enabled labels and values "
                     "in order. The Save tool must reject other values with a message and no write.",
    "record_order": "Show matching rows first on every render, including after edits. Keep storage in insertion order.",
    "record_scale": "Keep decimal entry in the trusted template and pass whole-cent strings to the save tool.",
    "record_total": "Declare the requested list_total money field and return the full list from read and save.",
    "record_retry": "Keep the operation id and replay the identical Save. Deduplicate in the tool before writing.",
    "conflict": "Compare revision in the tool. Return and display exactly 'revision conflict' in [data-message] "
                "and keep the draft while refreshing. Put any explanation outside [data-message].",
    "record_silent": "Save showed no visible warning. The sandbox blocks form submission. On custom pages use "
                     "a type=button click handler, not a submit listener. Show the warning in [data-message].",
    "record_warning": "The invalid entry was rejected, but the warning differed. Check the field schema and approved warning.",
    "validation": "Show the exact warning in [data-message] and leave storage unchanged.",
    "record_leak": "Only read and save the current chat's storage blob.",
    "picker": "Use the Dom template without entry, page files or send. Check fields, columns, read and submit.",
    "missing_page": "Add the [page] the request asked for.",
    "wrong_scope": "Offer the page, and the tools it calls, in the scope the request names.",
    "no_state": "Set storage = true and keep the page's state with load_storage and save_storage.",
    "no_button": "Give the page a button with each label the request names, exactly.",
    "missing_control": "Show each button the request names: not hidden, disabled, invisible or aria-hidden.",
    "no_value": "Show the number right after the value label the request names (such as \"Count: 2\").",
    "wrong_start": "Start the number where the request says, for a chat that has nothing saved yet.",
    "inert": "Each button must call a tool that changes the stored state, and show what the tool answers.",
    "wrong_change": "Each button must change the number by exactly what the request says.",
    "lost_write": "Save with save_storage in the tool a press calls, and show the saved state when the page opens "
                  "(call a tool that reads it on dom:ready).",
    "not_shared": "Keep the state per chat, not per viewer: everyone in the chat shares the one storage blob.",
    "leak": "Keep each chat's state in its own storage: never key it by anything the page sends.",
    "lost_update": "Let the tool change the stored state (add to what is stored), never set a value the page "
                   "worked out from what it showed.",
    "retry": "Send an id with each press and keep it until the call succeeds; have the tool ignore an id it has seen, "
             "and show the count it answers.",
}

# Made-up chats: two groups, two friends' DMs, or the owner's DM (one chat, so C is left out there).
CHATS = {"group": (-101, -102), "friend_dm": (201, 202), "owner_dm": (301, None)}


@dataclass(frozen=True)
class Viewer:
    tab: str  # its browser tab and shell: letter and world, such as "a1"
    world: int  # a fresh, empty set of storage blobs
    chat: int
    id: str  # what the page knows the viewer by (dom.viewer.id)


def result(verdict: str, reason: str | None, calls: int = 0, ran: list[str] | None = None) -> dict:
    """The receipt's record of the run: fixed keys only, never the page's text. `ran`: the checks that ran."""
    return {"result": verdict, "reason": reason, "calls": calls, "ran": list(ran or [])}


def requirement(plugin: Plugin, spec: dict | None) -> dict | None:
    """What the request decides before anything runs: None when there is a run to make, or nothing was asked of a
    page; otherwise the result. The request says what is needed and the manifest only what the plugin has, so a
    plugin that lacks what is needed fails here."""
    page = plugin.manifest.page
    if spec is not None and spec.get("none"):  # the owner asked for no page: one the build added anyway is unchecked
        return result(UNVERIFIED, "no_spec") if page is not None else None
    if spec is None or spec.get("unstated"):
        # No request says what the page must do (a build no one stated it for, or an old snapshot whose page record
        # can't be read). A page is then never called ready unchecked, a stub as much as a counter: a page that keeps
        # no state gets an explicit shared_state false from draft_plugin. A plugin with no page needs nothing here,
        # unless a page was asked for.
        if page is not None or (spec or {}).get("unstated"):
            return result(UNVERIFIED, "no_spec")
        return None
    if page is None:
        return result(FAILED, "missing_page")
    if page.uploads and (page.entry or page.send or any(path.startswith("page/") for path in plugin.files)):
        return result(FAILED, "picker")
    if spec["scope"] not in page.scopes:
        return result(FAILED, "wrong_scope")
    if spec.get("image_intake") == "parse":
        return result(UNVERIFIED, "unsupported")
    if spec.get("image_intake") == "picker":
        if not page.uploads:
            return result(FAILED, "picker")
        if spec.get("records") and ([f["name"] for f in page.fields] != spec["records"]["fields"]
                                    or not page.read or not page.submit):
            return result(FAILED, "picker")
    if not spec["shared_state"]:
        if spec.get("image_intake") == "picker":
            return None
        return result(SKIPPED, "stateless")  # the page check is all a page that keeps nothing needs
    if not plugin.manifest.storage:
        return result(FAILED, "no_state")
    if records := spec.get("records"):
        if records.get("choices") and page.uploads:
            return result(FAILED, "record_choice")
        if records.get("show_first") and page.uploads:
            return result(FAILED, "record_order")
        if records.get("list_total") and (page.list_total != records["list_total"]
                or [f["name"] for f in page.fields] != records["fields"]):
            return result(FAILED, "record_total")
        return None
    if not spec.get("value_label") or not spec.get("buttons"):
        # No record examples or complete counter contract: there is no verifiable result.
        return result(UNVERIFIED, "unsupported")
    return None


def record_entry(case: dict) -> dict:
    return {"values": case.get("input", case["values"]), "saved_values": case["values"]}


def list_total_text(records: dict, expected: list) -> str:
    name = records["list_total"]
    position = records["fields"].index(name)
    units, cents = divmod(sum(int(case["values"][position]) for case, _ in expected), 100)
    return f"List total ({name}): {units}.{cents:02d} units"


def record_script(records: dict, decimal_fields: set[str]) -> tuple[dict[str, Viewer], list[dict], list[str]]:
    """A holds an edit open while B commits. C's valid input doubles as A's distinct stale draft."""
    first, other = CHATS["group"]
    viewers = {tab: Viewer(tab, 1, other if tab == "c" else first, f"viewer-{tab}") for tab in "abc"}
    steps = []
    create, edit, separate = (records[key] for key in ("create", "edit", "other"))
    money_list = "list_total" in records
    edit_target = {"target": 1} if money_list else {}
    first = records.get("show_first")

    def matches(case):
        return case["values"][records["fields"].index(first["field"])] == first["value"]

    if first and matches(separate) and not matches(create):
        edit_target = {"edit_index": 1}  # the original record is now second in the UI
    create_draft = []
    for name, entry in zip(records["fields"], record_entry(create)["values"]):
        if name in decimal_fields:
            units, _, cents = entry.partition(".")
            entry = f"{units}.{cents.ljust(2, '0')}"
        create_draft.append(entry)

    def add(tab, action, **options):
        steps.append({"tab": tab, "do": action, "names": records["fields"], **options})

    def read(tab, case=None, reason="record", *, single=False, extra=None, **options):
        expected = []
        if case:
            expected.append((case, 2 if case is edit else 1))
            if tab != "c" and not single:
                expected.append((separate, 1))
            if extra:
                expected.append((extra, 1))
        if first:
            # The blob stays in creation order. Only the view is a stable partition.
            options["display"] = [item["row"] for item, _ in sorted(expected, key=lambda pair: not matches(pair[0]))]
        if money_list:
            options["total"] = list_total_text(records, expected)
        if records.get("choices"):
            options["choices"] = records["choices"]
        add(tab, "read", expected=expected, reason=reason, **options)

    add("a", "open")
    read("a")
    for invalid in records["reject"]:
        add("a", "press", label="Save", values=invalid["values"])
        read("a", reason="validation", message=invalid["message"])
    add("a", "press", label="Save", **record_entry(create), drop=True)
    add("a", "press", label="Save", retry=True)
    read("a", create, "record_retry", single=True)
    add("a", "press", label="Save", **record_entry(separate), commit=True)
    read("a", create)
    add("a", "press", label="Edit", **edit_target)
    read("a", create, draft=create_draft)
    add("b", "open")
    read("b", create)
    add("b", "press", label="Edit", **edit_target)
    read("b", create, draft=create_draft)
    add("b", "press", label="Save", **record_entry(edit), commit=True, edit=True)
    read("b", edit)
    add("a", "press", label="Save", **record_entry(separate), stale=True)
    read("a", edit, "conflict", message="revision conflict", draft=record_entry(separate)["values"])
    for tab in "ab":
        add(tab, "close")
        add(tab, "open")
        read(tab, edit)
        add(tab, "close")
    add("c", "open")
    read("c", reason="record_leak")
    add("c", "press", label="Save", **record_entry(separate), commit=True)
    read("c", separate)
    add("c", "close")
    for tab, case in (("a", edit), ("c", separate)):
        add(tab, "open")
        read(tab, case, "record_leak")
        if tab == "c" and first and not matches(separate):
            # In the first chat, insertion order alone could pass. Add a later priority
            # record here so every accepted specification exercises a visible reorder.
            preferred = create if matches(create) else edit
            add(tab, "press", label="Save", **record_entry(preferred), commit=True)
            read(tab, separate, extra=preferred)
            add(tab, "close")
            add(tab, "open")
            read(tab, separate, extra=preferred)
        add(tab, "close")
    ran = ["records", "record_retry", "conflict", "isolated"]
    if first:
        ran.append("record_order")
    if records.get("choices"):
        ran.append("record_choice")
    if money_list:
        ran.append("money_list")
    if records["reject"]:
        ran.append("validation")
    return viewers, steps, ran


def script(spec: dict, *, decimal_fields: set[str] | None = None) -> tuple[dict[str, Viewer], list[dict], list[str]]:
    """The run for a page spec with a number and buttons: (the viewers by tab, the steps, the checks it makes). A
    read step's "expect" is the exact number it must show and "reason" what a different one means ("press": inert
    when unchanged, else the wrong change); a press names its button's label and may "drop" its first answer."""
    if spec.get("records"):
        return record_script(spec["records"], decimal_fields or set())
    scope = spec["scope"]
    first, other = CHATS[scope]
    group = scope == "group"  # in a DM, B is A again in another tab: only a group has two people in one chat
    viewers: dict[str, Viewer] = {}

    def viewer(letter: str, world: int) -> str:
        who = "a" if letter == "b" and not group else letter
        chat = other if letter == "c" else first
        tab = f"{letter}{world}"
        viewers[tab] = Viewer(tab, world, chat, f"viewer-{who}-{abs(chat)}")
        return tab

    up = spec["buttons"][0]
    down = spec["buttons"][1] if len(spec["buttons"]) > 1 else up
    start = spec.get("start", 0)
    a1, b1, a2, b2, a3 = viewer("a", 1), viewer("b", 1), viewer("a", 2), viewer("b", 2), viewer("a", 3)
    c1 = viewer("c", 1) if other is not None else None
    steps: list[dict] = []
    add = lambda do, tab, **more: steps.append({"do": do, "tab": tab, **more})  # noqa: E731

    def read(tab: str, expect: int, reason: str, before: int | None = None) -> None:
        add("read", tab, expect=expect, reason=reason, **({"before": before} if before is not None else {}))

    def press(tab: str, button: dict, now: int, **more) -> int:
        add("press", tab, label=button["label"], **more)
        read(tab, now + button["change"], "press", before=now)
        steps[-1]["press"] = len(steps) - 2  # the press this read follows
        return now + button["change"]

    def look(tab: str, expect: int, reason: str) -> None:
        add("open", tab)
        read(tab, expect, reason)
        add("close", tab)

    # World 1: A's presses are kept; B sees them and changes them; C's chat stays apart.
    add("open", a1)
    read(a1, start, "wrong_start")
    value = press(a1, up, start)
    value = press(a1, up, value)
    add("close", a1)
    look(a1, value, "lost_write")
    add("open", b1)
    read(b1, value, "not_shared")
    value = press(b1, down, value)
    for button in spec["buttons"][2:]:  # every other button the request names, once each
        value = press(b1, button, value)
    add("close", b1)
    look(a1, value, "not_shared")
    if c1:
        add("open", c1)
        read(c1, start, "leak")
        mine = press(c1, up, start)
        add("close", c1)
        look(a1, value, "leak")
        look(c1, mine, "lost_write")
    # World 2: A and B both look at the empty state, then press one after the other.
    add("open", a2)
    add("open", b2)
    add("press", a2, label=up["label"])
    add("press", b2, label=up["label"])
    add("close", a2)
    add("close", b2)
    look(a2, start + 2 * up["change"], "lost_update")
    # World 3: A's first press reaches the plugin and its answer is lost; A presses again.
    add("open", a3)
    add("press", a3, label=up["label"], drop=True)
    add("press", a3, label=up["label"], retry=True)
    read(a3, start + up["change"], "retry")  # the retried tab itself recovers: it shows the stored count
    add("close", a3)
    look(a3, start + up["change"], "retry")
    ran = ["values", "kept", *(["shared"] if group else []), *(["isolated"] if c1 else []), "race", "retry"]
    return viewers, steps, ran


# The signs a page may write a negative number with: a hyphen, a minus sign or an en dash (built from code points, so
# no dash is typed in Dom's source).
MINUS = "-" + chr(0x2212) + chr(0x2013)


def value_of(text: str | None, label: str) -> int | None:
    """The number a page shows right after `label` ("Count: 2", "Count 2", "Count: −1"), or None."""
    if text is None:
        return None
    found = re.search(rf"(?<!\w){re.escape(label)}\s*:?\s*([{MINUS}]?)\s*(\d{{1,9}})(?![\d.])", text, re.IGNORECASE)
    if found is None:
        return None
    return -int(found[2]) if found[1] else int(found[2])


@dataclass
class Run:
    """What the run saw, step by step: whether each press found its button, and each read's text."""

    pressed: dict[int, bool] = field(default_factory=dict)
    texts: dict[int, str | None] = field(default_factory=dict)
    calls: dict[int, int] = field(default_factory=dict)  # the pressing viewer's calls that reached the plugin, by step
    cut: set[int] = field(default_factory=set)  # reads whose text was too long to send whole
    unkept: set[int] = field(default_factory=set)  # presses with a call that answered ok and stored nothing
    dropped: bool = False  # a state-changing answer was dropped (the retry check's first half)
    dropped_call: tuple | None = None  # its tool and args, to tell a replay of it from a new write
    # The retried press's calls that answered ok: (tool, args, whether it changed the stored state).
    retried: list[tuple] = field(default_factory=list)
    unusable: set[int] = field(default_factory=set)  # presses whose button is there but hidden or unusable
    storage: dict[int, str | None] = field(default_factory=dict)
    writes: dict[int, int] = field(default_factory=dict)
    saves: dict[int, dict] = field(default_factory=dict)
    edit_tool: str | None = None
    backend_conflict: bool = False
    gap: str | None = None


def record_problem(run: Run, step: dict, index: int, ids: dict[tuple[str, int], str]) -> str | None:
    """Check both the rendered result and the actual chat blob. Never retain either in a receipt."""
    try:
        view = json.loads(run.texts[index])
        stored = json.loads(run.storage[index]) if run.storage[index] is not None else {}
    except (ValueError, RecursionError):
        return step["reason"]
    if not isinstance(view, dict) or not isinstance(stored, dict):
        return step["reason"]
    for choice in step.get("choices", []):
        dropdowns = view.get("dropdowns")
        pos = step["names"].index(choice["field"])
        if not isinstance(dropdowns, list) or pos >= len(dropdowns) or dropdowns[pos] != choice["options"]:
            return "record_choice"
    expected = step["expected"]
    shown = reversed(expected) if "total" in step else expected
    expected_rows = step.get("display", [case["row"] for case, _ in shown])
    rows = view.get("rows")
    if rows != expected_rows:
        if ("display" in step and isinstance(rows, list) and all(isinstance(row, str) for row in rows)
                and sorted(rows) == sorted(expected_rows)):
            return "record_order"
        return step["reason"]
    if "total" in step and view.get("total") != step["total"]:
        return "record_total"
    if "draft" in step and view.get("draft") != step["draft"]:
        return step["reason"]
    rows = stored.get("records", [])
    if not isinstance(rows, list) or len(rows) != len(expected):
        return step["reason"]
    group = "first" if step["tab"] in ("a", "b") else step["tab"]
    for position, (row, (case, revision)) in enumerate(zip(rows, expected)):
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                or row["id"] != ids.setdefault((group, position), row["id"])
                or type(row.get("revision")) is not int or row["revision"] != revision
                or row.get("values") != case["values"]):
            return step["reason"]
    if len({row["id"] for row in rows}) != len(rows):
        return step["reason"]
    if "message" in step and view.get("message") != step["message"]:
        if step["reason"] == "validation":
            return "record_warning" if view.get("message") else "record_silent"
        return step["reason"]
    return None


def response_message(text: str) -> str:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return ""
    message = data.get("message") if isinstance(data, dict) else None
    return message if isinstance(message, str) else ""


def invalid_choices(records: dict, seen: Run, edit_index: int):
    """Try a new row and a current edit, changing just one constrained field each time."""
    if seen.dropped_call is None:  # the missing retry evidence already prevents a pass
        return
    create_tool, create = seen.dropped_call
    for choice in records.get("choices", []):
        position = records["fields"].index(choice["field"])
        unknown = secrets.token_hex(6)
        while unknown in choice["options"]:
            unknown += "x"
        example = choice["options"][0]
        misspelling = example.lower() if example.lower() != example else example.upper()
        if misspelling in choice["options"] or len(misspelling) > 40:
            misspelling = unknown
        for tool, saved, case, value, revision in (
            (create_tool, create, "create", unknown, 0),
            (seen.edit_tool, seen.saves[edit_index], "edit", misspelling, 2),
        ):
            values = list(records[case]["values"])
            values[position] = value
            yield tool, {**saved, "op": secrets.token_hex(16), "values": values, "revision": revision}


def judge_records(run: Run, steps: list[dict]) -> tuple[str, str | None]:
    if run.gap:
        return UNVERIFIED, run.gap
    ids = {}
    for index, step in enumerate(steps):
        if step["do"] == "press":
            if index not in run.pressed:
                return UNVERIFIED, "incomplete"
            if not run.pressed[index]:
                return FAILED, "missing_control" if index in run.unusable else "no_button"
            if step.get("drop") and not run.dropped:
                return UNVERIFIED, "no_drop"
            if step.get("retry") and not any((tool, args) == run.dropped_call and not wrote
                                             for tool, args, wrote in run.retried):
                return FAILED, "record_retry"
            if step.get("drop") or step.get("commit") or step.get("stale"):
                args = run.saves.get(index, {})
                editing = step.get("edit") or step.get("stale")
                revision = 1 if editing else 0
                if (args.get("values") != step["saved_values"] or type(args.get("revision")) is not int
                        or args["revision"] != revision or not isinstance(args.get("op"), str) or not args["op"]
                        or args.get("key") != (ids.get(("first", 0)) if editing else "")):
                    return FAILED, "conflict" if step.get("stale") else "record"
        if run.writes.get(index, 0) != int(bool(step.get("drop") or step.get("commit"))):
            if step.get("stale"):
                return FAILED, "conflict"
            if step.get("retry"):
                return FAILED, "record_retry"
            if step.get("label") == "Save" and not step.get("commit"):
                return FAILED, "validation"
            return FAILED, "record"
        if step["do"] == "read":
            if index not in run.storage or run.texts.get(index) is None or index in run.cut:
                return UNVERIFIED, "incomplete"
            if reason := record_problem(run, step, index, ids):
                return FAILED, reason
    if any(step.get("stale") for step in steps) and not run.backend_conflict:
        return FAILED, "conflict"
    return PASSED, None


def judge(run: Run, steps: list[dict], label: str) -> tuple[str, str | None]:
    """The verdict and its reason key: the first step of the script that went wrong, or unverified when one could not
    run."""
    if steps and "names" in steps[0]:
        return judge_records(run, steps)
    if run.gap is not None:
        return UNVERIFIED, run.gap
    for index, step in enumerate(steps):
        if step["do"] == "press" and not run.pressed.get(index):
            if index not in run.pressed:
                return UNVERIFIED, "incomplete"
            return FAILED, "missing_control" if index in run.unusable else "no_button"
        if step["do"] != "read":
            continue
        if index not in run.texts or run.texts[index] is None:
            return UNVERIFIED, "incomplete"
        value = value_of(run.texts[index], label)
        if value is None:
            return (UNVERIFIED, "incomplete") if index in run.cut else (FAILED, "no_value")
        if value != step["expect"]:
            if step["reason"] == "press":
                if value != step["before"]:
                    return FAILED, "wrong_change"
                # Unchanged: the tool answered and kept nothing, or the press never reached it.
                return FAILED, "lost_write" if step.get("press") in run.unkept else "inert"
            return FAILED, step["reason"]
    return PASSED, None


async def run(runner, plugin: Plugin, user: tuple[int, int], plugins, *, spec: dict | None = None,
              partition=storage_partition, timings: dict[str, list[float]] | None = None) -> dict | None:
    """Pass an empty timings dict for synthetic benchmarks. Durations in seconds stay outside the verdict."""
    started = time.monotonic()
    try:
        found = await _run(runner, plugin, user, plugins, spec=spec, partition=partition, timings=timings)
    except Exception:
        await inspection.record("accept", "accept", "failed", "page", "acceptance")
        raise
    if timings is not None:
        timings["total"] = [time.monotonic() - started]
    if found is not None and found.get("result") != SKIPPED:
        outcome = {PASSED: "ok", FAILED: "failed"}.get(found.get("result"), "unknown")
        reason = found.get("reason")
        fallback = "record" if reason in ("record_scale", "record_total") else None
        await inspection.record("accept", "accept", outcome, "page", inspection.reason_key(reason, fallback))
    return found


async def _run(runner, plugin: Plugin, user: tuple[int, int], plugins, *, spec: dict | None = None,
              partition=storage_partition, timings: dict[str, list[float]] | None = None) -> dict | None:
    """The acceptance run of a plugin whose trial and page check passed, against the owner's page spec. None when no
    page was asked for. `runner` starts the check container (checks.Docker); `plugins` is the plugin runner the calls
    run in. `partition` is the storage rule under test: live calls' own, unless a test swaps it."""
    if (decided := requirement(plugin, spec)) is not None or spec is None or spec.get("none"):
        return decided
    if plugins is None:
        return result(UNVERIFIED, "no_sandbox")
    if runner is None:
        return result(UNVERIFIED, "no_browser")
    try:
        frame = pages.frame_document(plugin)
    except ValueError:
        return result(UNVERIFIED, "incomplete")  # the page check refuses such a page first
    scope, page = spec["scope"], plugin.manifest.page
    records = spec.get("records")
    money_list = bool(records and "list_total" in records)
    decimal_fields = {field["name"] for field in page.fields if money_list and field["type"] == "money"}
    viewers, steps, ran = script(spec, decimal_fields=decimal_fields) if spec["shared_state"] else ({}, [], [])
    picker = spec.get("image_intake") == "picker"
    if picker:
        # A fresh world keeps the upload probe independent of the shared-state examples.
        viewers["picker"] = Viewer("picker", 4, CHATS[scope][0], "viewer-picker")
        steps.append({"tab": "picker", "do": "open"})
        probe = {"tab": "picker", "do": "picker"}
        if records:
            probe.update(names=records["fields"], label="Save", **record_entry(records["create"]), commit=True)
        elif page.fields:
            probe["values"] = ["1" for _ in page.fields]
        steps.append(probe)
        if records:
            read = {"tab": "picker", "do": "read", "names": records["fields"],
                    "expected": [(records["create"], 1)], "reason": "picker"}
            if money_list:
                read["total"] = list_total_text(records, read["expected"])
            steps.append(read)
        steps.append({"tab": "picker", "do": "close"})
        ran.append("picker")
    shells = {tab: pages.shell_document(page.title, f"/{tab}/f", {
        "call": f"/{tab}/api/call", "confirm": f"/{tab}/api/confirm",
        **pages.intake_config(plugin, "Everyone in Group A" if scope == "group" else "Private chat"),
        "viewer": {"scope": scope, "owner": scope == "owner_dm", "id": viewer.id}})
        for tab, viewer in viewers.items()}
    spec_out = {"shells": shells, "shell_csp": pages.shell_csp("'self'", uploads=page.uploads), "frame": frame,
                "frame_csp": f"{pages.FRAME_CSP}; sandbox {pages.SANDBOX}",
                "steps": [{key: step[key] for key in ("do", "tab", "label", "names", "values", "target", "edit_index") if key in step}
                          for step in steps]}
    if timings is not None:
        spec_out["measure"] = True
    tools = pages.callable_tools(plugin, scope)
    blobs: dict[tuple[int, int | None], str] = {}
    seen = Run()
    picker_passed = False
    gates = {tab: pages.Confirmation() for tab in viewers}

    async def call(viewer: Viewer, tool: object, args: object) -> tuple[bool, str, bool]:
        """The viewer's call, in their chat's blob: (ok, text, whether it changed the blob)."""
        if not isinstance(tool, str) or tool not in tools:
            return False, "This tool is not offered here.", False
        if not isinstance(args, dict) or len(json.dumps(args, ensure_ascii=False).encode("utf-8")) > MAX_PARAMETERS:
            return False, "A call's args must be an object of at most 4 KB.", False
        key = (viewer.world, partition(scope, viewer.chat))
        before = blobs.get(key)
        storage = (lambda: blobs.get(key), lambda value: blobs.__setitem__(key, value))
        for _ in range(BUSY_TRIES):
            try:
                text = await asyncio.to_thread(plugins.page_call, plugin, tool, args, storage)
            except PluginBusy:  # one plugin process at a time: wait for the other call
                await asyncio.sleep(1)
                continue
            except PluginsUnavailable:
                seen.gap = seen.gap or "no_sandbox"
                return False, "The plugin sandbox is not available.", False
            except PluginError as error:
                return False, str(error)[:300] or "The call failed.", False
            return True, str(text)[:CALL_RESULT], blobs.get(key) != before
        seen.gap = seen.gap or "busy"
        return False, "The plugin sandbox stayed busy.", False

    calls = 0
    try:
        if prepare := getattr(runner, "prepare", None):
            await prepare()
        handle = await runner.start("accept", {"action": "accept"}, user=user, stdin=asyncio.subprocess.PIPE,
                                    limit=ACCEPT_SECONDS)
    except checks.CheckError:
        return result(UNVERIFIED, "no_browser")
    try:
        stdin = handle.process.stdin
        stdin.write(json.dumps(spec_out).encode() + b"\n")
        await stdin.drain()
        end = time.monotonic() + ACCEPT_SECONDS
        while True:
            answer = await checks._line(handle, max(1.0, end - time.monotonic()))
            if isinstance(request := answer.get("call"), dict):
                index, viewer = request.get("step"), viewers.get(request.get("tab"))
                step = steps[index] if type(index) is int and 0 <= index < len(steps) else None
                if viewer and step and page.uploads:
                    gate = gates[viewer.tab]
                    tool, args = request.get("tool"), request.get("args")
                    if request.get("confirm"):
                        if (money_list and "saved_values" in step and isinstance(args, dict)
                                and args.get("values") != step["saved_values"]):
                            return result(FAILED, "record_scale", calls)
                        grant = gate.issue(page, tool, args, time.monotonic())
                        if not grant:
                            return result(FAILED, "picker", calls)
                        stdin.write(json.dumps({"id": request["id"], "ok": True, "result": grant}).encode() + b"\n")
                        await stdin.drain()
                        continue
                    args = gate.redeem(page, tool, args, request.get("confirmation"), time.monotonic())
                    if args is None:
                        return result(FAILED, "picker", calls)
                    request["args"] = args
                    if step["do"] == "picker" and tool != page.read and args["values"] != step["saved_values"]:
                        return result(FAILED, "picker", calls)
                if viewer is None or step is None:
                    ok, text = False, "The call failed."
                else:  # any open viewer's call is answered from their own chat: a tab may read while another presses
                    ok, text, wrote = await call(viewer, request.get("tool"), request.get("args"))
                    pressing = step["tab"] == viewer.tab
                    if wrote:
                        seen.writes[index] = seen.writes.get(index, 0) + 1
                    if pressing:
                        seen.calls[index] = seen.calls.get(index, 0) + 1
                        if ok and not wrote:
                            seen.unkept.add(index)
                        if ok and spec.get("records"):
                            if wrote:
                                seen.saves[index] = request["args"]
                                if step.get("edit"):
                                    seen.edit_tool = request["tool"]
                            elif (step.get("stale") and request["tool"] == seen.edit_tool
                                  and response_message(text) == "revision conflict"):
                                seen.saves[index] = request["args"]
                    # The first call of the dropped press that changed the stored state: it was kept, and the page
                    # hears the line went down. A read before it is answered as usual.
                    if pressing and step.get("retry") and ok:
                        seen.retried.append((request.get("tool"), request.get("args"), wrote))
                    if pressing and step.get("drop") and ok and wrote and not seen.dropped:
                        seen.dropped = True
                        seen.dropped_call = (request.get("tool"), request.get("args"))
                        ok, text = False, DROPPED
                if page.uploads and ok:
                    text = gate.present(page, text)
                calls += 1
                stdin.write(json.dumps({"id": request.get("id"), "ok": ok, "result" if ok else "error": text}).encode()
                            + b"\n")
                await stdin.drain()
            elif type(index := answer.get("picker")) is int and 0 <= index < len(steps):
                if steps[index]["do"] != "picker" or not answer.get("ok"):
                    return result(FAILED, "picker", calls)
                picker_passed = True
            elif type(index := answer.get("pressed")) is int and 0 <= index < len(steps):
                seen.pressed[index] = answer.get("found") is True
                if answer.get("unusable") is True:
                    seen.unusable.add(index)
            elif type(index := answer.get("read")) is int and 0 <= index < len(steps):
                seen.texts[index] = answer["text"] if isinstance(answer.get("text"), str) else None
                if answer.get("cut") is True:
                    seen.cut.add(index)
                if spec.get("records"):
                    viewer = viewers[steps[index]["tab"]]
                    seen.storage[index] = blobs.get((viewer.world, partition(scope, viewer.chat)))
                if index and steps[index - 1].get("edit") and seen.edit_tool:
                    # B committed revision 2. Bypass the client and attempt a distinct, valid edit at revision 1.
                    # A tool that ignores the revision or merely ignores unknown operations cannot pass.
                    args = {**seen.saves[index - 1], "op": secrets.token_hex(16),
                            "values": spec["records"]["create"]["values"]}
                    ok, text, wrote = await call(viewers["a"], seen.edit_tool, args)
                    calls += 1
                    seen.backend_conflict = ok and not wrote and response_message(text) == "revision conflict"
                    # Probe the actual save tool in throwaway storage. A select alone cannot
                    # prevent another caller from saving a misspelling or an unknown status.
                    for tool, invalid in invalid_choices(records, seen, index - 1):
                        ok, text, wrote = await call(viewers["a"], tool, invalid)
                        calls += 1
                        if seen.gap:
                            return result(UNVERIFIED, seen.gap, calls)
                        if not ok or wrote or response_message(text).strip() in ("", "revision conflict"):
                            return result(FAILED, "record_choice", calls)
                if judge(seen, steps[:index + 1], spec.get("value_label", ""))[0] == FAILED:
                    break  # a failure decides it: the rest of the script can't undo it
            elif answer.get("done") is True:
                if timings is not None and isinstance(answer.get("timings"), dict):
                    timings.update(answer["timings"])
                break
            else:
                raise checks._failure(answer)
    except checks.CheckError as error:
        log.info("plugin %s: the acceptance run stopped (%s)", plugin.manifest.name, error.key)
        return result(UNVERIFIED, "no_browser" if error.key == "runner" else "incomplete", calls)
    except (BrokenPipeError, ConnectionResetError):
        return result(UNVERIFIED, "incomplete", calls)
    finally:
        started = time.monotonic()
        await runner.stop(handle)
        if timings is not None:
            timings["runner_stop"] = [time.monotonic() - started]
    verdict, reason = judge(seen, steps, spec.get("value_label", ""))
    if verdict == PASSED and picker and not picker_passed:
        return result(UNVERIFIED, "incomplete", calls)
    if verdict == PASSED and spec["shared_state"] and (gap := retry_unproven(seen, steps)):
        verdict, reason = UNVERIFIED, gap  # the retry check passed without a retry to judge: never a pass
    return result(verdict, reason, calls, ran if verdict == PASSED else [])


def retry_unproven(run: Run, steps: list[dict]) -> str | None:
    """Why the retry check proves nothing, or None. It proves something only when a press's state-changing answer was
    dropped, and the press after it either replayed that very call (same tool and args, so the plugin could tell it
    was a retry) or read the stored state back to reconcile (a call that changed nothing). Any other call, or none,
    is no proof. The retried tab's own number, and the reopened page's, are checked as values."""
    if not run.dropped:
        return "no_drop"
    replayed = any((tool, args) == run.dropped_call or not wrote for tool, args, wrote in run.retried)
    return None if replayed else "no_retry"


def problem(found: dict | None) -> str | None:
    """A failed run, for the builder's fix round: what failed and what to do about it. None unless it failed (an
    unverified run is not the builder's to fix)."""
    if not isinstance(found, dict) or found.get("result") != FAILED:
        return None
    reason = found.get("reason")
    return (f"Dom's acceptance run, which holds the page to what the owner asked for and uses it as several viewers, "
            f"failed: {projects.ACCEPTANCE_REASONS.get(reason, 'a step failed')}. {FIXES.get(reason, '')}").strip()


def passes(found: object) -> bool:
    """Whether a receipt's acceptance record lets the plugin be called ready: passed, or a page the owner asked to keep
    no state. Unverified is never a pass."""
    return isinstance(found, dict) and found.get("result") in (PASSED, SKIPPED)
