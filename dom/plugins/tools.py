"""Expose approved plugin tools and the owner-only tool that starts a plugin build."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from dom.desktop.revisions import effective_brief
from dom.desktop.tools import untrusted
from dom import guard, projects
from dom.guard import check_local_private_text, check_url_private_text
from dom.models import Scope
from dom.plugins import draft_stream, secrets as plugin_secrets, template
from dom.plugins.manifest import Plugin, ToolManifest
from dom.plugins.runner import MAX_OUTPUT, PluginBusy, PluginError, PluginsUnavailable, storage_partition
from dom.tools import Tool, TurnCtx, _start_desktop_task
from dom.turn_ledger import HELD_PLUGIN_RESULT, HELD_TASK_RESULT
from dom.usage import ModelCallSkipped, check_model_allowed, model_request

log = logging.getLogger(__name__)
MAX_ARGUMENT_BYTES = 4 * 1024
WRAPPED_OUTPUT_LIMIT = 5 * MAX_OUTPUT + 64

if TYPE_CHECKING:
    from dom.desktop.fleet import DesktopFleet
    from dom.telegram.handlers import App


BRIEF_LIMIT = 1800  # with "Make the plugin <name>. " it stays within a desktop task's 2,000 characters


def _builds_off(app: App, desktop: DesktopFleet | None) -> bool:
    return not app.config.desktop.builds.enabled or desktop is None


def draft_plugin_unavailable(app: App) -> str | None:
    desktop = app.desktop_worker
    if _builds_off(app, desktop):
        return "builds are off here"
    return desktop.owner_task_unavailable(build=True)


def _record_error(reason: str, records: object) -> projects.ProjectError:
    """Report the next example error alongside the page refusal, without repairing or accepting it."""
    reason += ". Omit value_label, start and buttons"
    try:
        projects.check_records(records)
    except projects.ProjectError as error:
        reason += f". {error}"
    return projects.ProjectError(reason)


def _page_object(text: str, *, checked: bool = False) -> dict:
    """Accept one double-encoded page from a tool call, never a saved contract or a no-page sentinel."""
    try:
        return draft_stream.decode_page(text, checked=checked)
    except draft_stream.TrailingRecordData as error:
        raise _record_error("page must contain one complete JSON object. Extra data follows the records page",
                            error.records) from None
    except (ValueError, RecursionError):
        shape = "of checked details" if checked else "with scope and shared_state"
        raise projects.ProjectError(
            f"page must contain one complete JSON object {shape}. Check closing braces "
            "and duplicate keys. For records omit counter fields (value_label, start, buttons)") from None


def _money_examples(fields: list[str], total: str) -> dict:
    """Synthetic acceptance data for a new trusted money list, never live records."""
    position = fields.index(total)

    def example(prefix: str, cents: int) -> dict:
        inputs = [f"{prefix}{i + 1}" for i in range(len(fields))]
        inputs[position] = f"{cents // 100}.{cents % 100:02d}"
        values = inputs.copy()
        values[position] = str(cents)
        # The common template formatter below writes the final labelled row.
        return {"input": inputs, "values": values, "row": " ".join(inputs)}

    create = example("A", 240)
    cases = {"create": create, "edit": example("A", 265), "other": example("B", 180)}
    if len(fields) > 1:
        blank = next(i for i in range(len(fields)) if i != position)
        invalid = create["input"].copy()
        invalid[blank] = ""
        cases["reject"] = [{"values": invalid, "message": template.field_warning(fields[blank], empty=True)}]
    return cases


# A bare dollar sign does not choose a country. Only simplify the generated
# shorthand on a new page, before creating examples. Never rename stored fields.
_DOLLAR_NAMES = {
    "usd": (r"(?-i:US)|u\.s\.|american|united states", "US"),
    "sgd": ("singapore|singaporean|sg", "S|SG"),
    "cad": ("canadian|canada|ca", "C|CA"), "aud": ("australian|australia|au", "A|AU"),
    "nzd": ("new zealand|nz", "NZ"), "hkd": ("hong kong|hk", "HK"),
    "twd": ("taiwan|new taiwan", "NT"), "bnd": ("brunei", "B"),
}


def _neutral_total(name: str, owner_text: str, *, summed: bool) -> str:
    """Keep a new field's name separate from its units. Never guess the currency."""
    if not owner_text:
        return name  # existing manifest or replay
    if summed and name.endswith("_dollars"):
        # "Unit price in dollars" names the field and then its unit. A literal key wins.
        label = name.removesuffix("_dollars")
        words = re.escape(label.replace("_", " "))
        if (re.search(rf"\b{words}\s+in\s+dollars\b", owner_text, re.I)
                and not re.search(rf"\b{re.escape(name)}\b", owner_text, re.I)):
            return label
    for code, (country, symbol) in _DOLLAR_NAMES.items():
        if not (name.endswith("_" + code) or name.startswith(code + "_")):
            continue
        # Don't read "us $40" as US dollars or match S$ inside US$.
        if re.search(rf"\b(?:{re.escape(name)}|{code})\b|\b(?:{country})[ -]+dollars?\b"
                     rf"|\b(?:{symbol})\$|\b(?:{country})\s*\$", owner_text, re.I):
            return name
        return name.removesuffix("_" + code).removeprefix(code + "_")
    return name


def draft_page_spec(value: object, *, owner_text: str = "") -> dict | None:
    """Compile fixed template copy before approval. Never rewrite a saved contract during acceptance."""
    if isinstance(value, str):
        value = _page_object(value)
    # Some models mirror the records wrapper for counters. Reject mixed shapes
    # rather than choosing which fields to keep. Normal validation still runs.
    if (isinstance(value, dict) and set(value) == {"scope", "shared_state", "counter"}
            and value["shared_state"] is True and isinstance(value["counter"], dict)
            and set(value["counter"]) == {"value_label", "start", "buttons"}):
        value = {"scope": value["scope"], "shared_state": True, **value["counter"]}
    # Only a fresh money proposal has a single field reference and fixed template
    # copy. Never infer the field to sum or fill gaps in model-supplied examples.
    records = value.get("records") if isinstance(value, dict) else None
    if isinstance(records, dict) and isinstance(records.get("list_total"), str):
        fields = records.get("fields")
        total = records["list_total"]
        if (isinstance(fields, list) and total.isascii() and total in fields
                and all(isinstance(key, str) and key.isascii() for key in fields)):
            proposed = {**records, "fields": [key.lower() for key in fields], "list_total": total.lower()}
            if set(records) == {"fields", "list_total"} and len(fields) <= 12:
                position = proposed["fields"].index(proposed["list_total"])
                fields = [_neutral_total(key, owner_text, summed=key == proposed["list_total"])
                          for key in proposed["fields"]]
                if len(set(fields)) < len(set(proposed["fields"])):
                    raise projects.ProjectError("Use a distinct money field without guessing the currency")
                proposed["fields"] = fields
                proposed["list_total"] = fields[position]
                proposed.update(_money_examples(proposed["fields"], proposed["list_total"]))
            reject = records.get("reject")
            if isinstance(reject, dict):
                proposed["reject"] = [reject]
            value = {**value, "records": proposed}
    try:
        spec = projects.check_page_spec(value)
    except projects.ProjectError as error:
        if isinstance(value, dict) and "records" in value and value.keys() & {"value_label", "start", "buttons"}:
            raise _record_error(str(error), value["records"]) from None
        raise
    records = (spec or {}).get("records")
    if not records or not (total := records.get("list_total")):
        return spec
    fields = records["fields"]
    position = fields.index(total)
    for key in ("create", "edit", "other"):
        case = records[key]
        whole, _, fraction = case["input"][position].partition(".")
        if int(whole) * 100 + int(fraction.ljust(2, "0")) != int(case["values"][position]):
            raise projects.ProjectError("the list amount input must match its whole-cent value")
        parts = []
        for name, entry, stored in zip(fields, case["input"], case["values"]):
            if name == total:
                units, cents = divmod(int(stored), 100)
                stored = f"{units}.{cents:02d} units"
            elif entry != stored:
                # A second formatted field needs its own explicit display contract.
                break
            parts.append(f"{name}: {stored}")
        else:
            case["row"] = " ".join(parts)
    for invalid in records["reject"]:
        for name, entry in zip(fields, invalid["values"]):
            empty = not entry.strip()
            if empty or (name == total and not re.fullmatch(projects.DECIMAL_ENTRY, entry)):
                invalid["message"] = template.field_warning(name, empty=empty)
                break
    return projects.check_page_spec(spec)


def _checked_page(details: dict, scope: str, state: str, image: str) -> dict:
    """Bind previously checked fields. Older clients may still repeat them, but cannot override them."""
    fixed = {"scope": scope, "shared_state": state != "none"}
    if image != "none":
        # In a legacy complete contract, omitting image_intake means no picker. Never silently add one.
        if ("scope" in details or "shared_state" in details) and "image_intake" not in details:
            raise ValueError("the full page does not include the checked image_intake")
        fixed["image_intake"] = image
    for key, value in fixed.items():
        if key in details and (type(details[key]) is not type(value) or details[key] != value):
            raise ValueError(f"{key} conflicts with the checked page")
    if image == "none" and "image_intake" in details:
        raise ValueError("image_intake conflicts with the checked page")
    if state == "none" and set(details) - fixed.keys():
        raise ValueError("Give an empty page object for the checked stateless page")
    return {**fixed, **details}


def _require_total(page: object) -> None:
    records = page.get("records") if isinstance(page, dict) else None
    if not isinstance(records, dict) or not records.get("list_total"):
        raise ValueError("The checked money total is missing. Give the requested field as records.list_total")


async def _draft(args: dict, ctx: TurnCtx) -> str:
    """Make a plugin the one way there is (plugins-as-builds spec §3, decision 1): a build in its plugin project, whose
    receipt, when done, files the card the owner reviews. Held on a start card after outside content, as any build."""
    app = ctx.app
    if app is None or not ctx.is_owner_dm():
        return "error: plugins can only be made in the owner's DM"
    if _builds_off(app, ctx.desktop):
        return ("error: Not started: plugins are made by builds on the desktop, and builds are off here, so you can't "
                "make one now. Tell the owner.")
    preflight, expires = ctx.page_preflight.needs, ctx.page_preflight.expires
    checked = ctx.page_preflight.matches(ctx, time.monotonic())
    money_total = ctx.page_preflight.money_total
    ctx.page_preflight.needs = None
    ctx.page_preflight.request = None
    ctx.page_preflight.money_total = False
    if preflight and not checked:
        return "error: Not started: page check expired or belongs to a different request. Call page_capabilities again."
    name, brief, why = args.get("name"), args.get("brief"), args.get("why")
    requested_page = args.get("page")
    try:
        project = projects.plugin_project(projects.check_plugin(name))
        if not isinstance(brief, str) or not brief.strip() or len(brief) > BRIEF_LIMIT:
            raise ValueError(f"brief must be 1 to {BRIEF_LIMIT} characters")
        if why is not None and not isinstance(why, str):
            raise ValueError("why must be text")
        urls = projects.check_samples(args.get("sample_urls"))
        if isinstance(requested_page, str):
            requested_page = _page_object(requested_page, checked=checked)
        if money_total and preflight:
            # A stateless replacement also conflicts with shared_state. Explain the missing owner requirement first.
            _require_total(requested_page)
        if preflight and isinstance(requested_page, dict) and "none" not in requested_page:
            requested_page = _checked_page(requested_page, *preflight[1:])
        existing = await asyncio.to_thread(projects.read_manifest, app.home.root, projects.OWNER, project)
        spec = draft_page_spec(requested_page, owner_text="\n".join(ctx.owner_texts or ()) if existing is None else "")
        page = spec or {}
        if money_total and preflight:
            _require_total(page)
        labels = [str(page.get("value_label") or ""),
                  *(str(button.get("label") or "") for button in page.get("buttons") or [] if isinstance(button, dict))]
        if records := page.get("records"):
            labels.extend(records["fields"])
            for choice in records.get("choices", []):
                labels.extend(choice["options"])
            for case in [records["create"], records["edit"], records["other"], *records["reject"]]:
                labels.extend([*case["values"], *case.get("input", []), case.get("row") or case["message"]])
        await asyncio.to_thread(check_local_private_text, app.config, app.home, [name, brief, why or "", *labels])
        if urls:
            await asyncio.to_thread(check_url_private_text, app.config, app.home, urls)
    except OSError:
        return "error: Not started: the privacy check is unavailable. Try again later."
    except (ValueError, projects.ProjectError) as error:
        page_requested = args.get("page") not in (None, False, projects.NO_PAGE)
        retry = " Before retrying this page, call page_capabilities again." if page_requested else ""
        if page_requested and preflight and preflight[1:] == ("group", "records", "none"):
            attempted = requested_page.get("records") if isinstance(requested_page, dict) else None
            if money_total or (isinstance(attempted, dict) and "list_total" in attempted):
                retry += " For a money sum check with money_total=true, then send only fields and list_total in records."
            else:
                retry += " Include distinct synthetic create, edit and other examples with values and row."
        return f"error: Not started: {error}.{retry}"
    if spec is None:  # no page stated: never the last build's page reused unseen, and never a page left unchecked
        rows = [] if existing is None else await app.store.project_builds(projects.rel(projects.OWNER, project), 20)
        stored = projects.stored_page_spec(rows)
        if stored is not None and stored.get("unstated"):
            return (f"error: Not started: the last build of {name} recorded its page in a form Dom can't read. Give "
                    "page on this build, from the owner's request, or {\"none\": true} for no page.")
        if stored is not None and not stored.get("none"):
            return (f"error: Not started: the last build of {name} was held to this page: "
                    f"{projects.page_spec_words(stored)}. Give page again on this build: the same, changed, or "
                    '{"none": true} if it should have no page now.')
        if stored is None and existing is not None and await projects.plugin_has_page(app.store, name):
            return (f"error: Not started: {name} has a page, and no build said what the owner asked it to do. Give "
                    "page on this build, from the owner's request.")
        spec = dict(projects.NO_PAGE)
    if why_not := projects.page_unverifiable(spec):  # before any build budget is spent on it
        return f"error: Not started: {why_not}. Tell the owner and keep the requested capabilities."
    if preflight and spec.get("none"):
        return ('error: Not started. The page check conflicts with a no-page draft and has been cleared. '
                'If the owner wants no page, retry draft_plugin directly with page={"none":true} '
                'without another page_capabilities call. For a requested page, check again and include its fields.')
    if not spec.get("none"):
        state = "records" if spec.get("records") else "counter" if spec.get("shared_state") else "none"
        needs = (ctx.chat_id, spec.get("scope"), state, spec.get("image_intake", "none"))
        if preflight and ctx.artifact_request is not None and not await ctx.owner_request_stands():
            return "error: Not started: the request changed. Confirm what the owner wants and check the page again."
        if not preflight or preflight != needs or time.monotonic() >= expires:
            return ("error: Not started: call page_capabilities in this owner turn before drafting a page. "
                    "Use the requested scope, state and image intake unchanged. A check is valid for one draft "
                    "within five minutes. If requirements changed, check them again.")
    task = {"brief": f"Make the plugin {name}. {brief.strip()}", "plugin": name}
    if args.get("sample_urls"):
        task["sample_urls"] = args["sample_urls"]  # checked with the build spec: public https:// only
    task["page"] = spec  # what the owner asked of the page, or that he asked for none: stated on every build
    if existing is None:  # a new plugin project: its one-line why, written to dom-project.toml
        task["why"] = " ".join((why or brief).split())[:projects.WHY_LIMIT]
    result = await _start_desktop_task(task, ctx)
    if result == HELD_TASK_RESULT:  # the start card, which is not the plugin's card: say which card exists
        return HELD_PLUGIN_RESULT
    try:
        started = json.loads(result)
    except ValueError:
        return result
    if isinstance(started, dict) and "id" in started:
        started["note"] = " ".join(filter(None, [QUEUED_NOTE, started.get("note")]))
        return json.dumps(started)
    return result


TRY_AGAIN = "Try again"  # the button under a plugin build that made no card (dom.desktop.reports)
NEWER_BUILD = "A newer build of this plugin was started since."
NEWER_BRIEF = "A newer brief for this plugin is waiting on its start card."
OLD_WARNING = "The built-in form cannot show the warning in this old check. Ask me for a fresh draft."
# What a Try again answers when its button no longer applies: the button is settled, never left to refuse again.
TRY_AGAIN_GONE = ("already handled", NEWER_BUILD, NEWER_BRIEF, OLD_WARNING)


def may_try_again(row: dict) -> bool:
    """Whether an ended task is a plugin build that made no card, which the owner may start once more with one tap."""
    receipt = projects.receipt_of(row)
    return (row.get("status") in ("done", "failed") and receipt is not None
            and receipt.get("checks") == projects.PLUGIN_CHECKS and not projects.plugin_made(receipt))


async def try_again(app: App, task_id: int) -> tuple[bool, str]:
    """The owner's Try again under a plugin build that made no card: the same build, with the same brief and samples,
    started once more. The tap is the owner's go-ahead, as a start card's Approve is. Only the project's latest build
    can be tried again, so an old button never starts a second one. (started, what to say)."""
    row = await app.store.get_desktop_task(app.owner_id, task_id)
    if row is None or not may_try_again(row) or not row.get("build_json"):
        return False, "already handled"
    latest = await app.store.project_builds(row["project"], limit=1)
    if not latest or latest[0]["id"] != task_id:
        return False, NEWER_BUILD
    if await app.proposals.start_card_waiting(row["project"]):
        return False, NEWER_BRIEF
    if app.desktop_worker is None or not app.config.desktop.builds.enabled:
        return False, "Builds are off here, so it can't start."
    try:
        snapshot = projects.build_snapshot(row) or {}
        plugin = snapshot["manifest"]["plugin"]
        task = {"plugin": plugin, "sample_urls": snapshot.get("samples") or None,
                "page": await projects.retried_page_spec(app.store, plugin, snapshot)}  # this build's own page
        # A retry must preserve the approved checks. Only a new draft may correct old form copy.
        if (records := (task["page"] or {}).get("records")) and records.get("list_total"):
            if draft_page_spec(task["page"])["records"]["reject"] != records["reject"]:
                return False, OLD_WARNING
        build = projects.build_spec(task)
        task_id = await app.desktop_worker.enqueue(app.owner_id, effective_brief(row), row.get("container"), build=build)
    except (ValueError, KeyError, TypeError) as error:  # ProjectError too; a full or busy desktop says why
        return False, f"Not started: {str(error)[:150]}"
    ref = await app.store.public_id("d", task_id)
    await app.store.record_owner_event(f"Started plugin build #{ref} again, from Try again")
    await app.proposals.close_start_cards(row["project"])
    return True, f"Started again as #{ref}"


QUEUED_NOTE = ("A build was queued; it has not run yet. No plugin card exists: one appears only if the build ends done, "
               "with a plugin that loads and passes your checks. Don't tell the owner a card is waiting; say it is queued, "
               "not running, and that you'll tell him how it went.")


async def _page_capabilities(args: dict, ctx: TurnCtx) -> str:
    """No draft, project or start card. The caller classifies the request before the matching schema is shown."""
    if not ctx.is_owner_dm():
        return "error: only available in the owner's DM"
    ctx.page_preflight.needs = None
    ctx.page_preflight.request = None
    ctx.page_preflight.money_total = False
    scope, state, image = (args.get(key) for key in ("scope", "state", "image_intake"))
    if scope not in projects.PAGE_SPEC_SCOPES or state not in STATE_TYPES or image not in IMAGE_TYPES:
        return "Give scope, state and image_intake from the request."
    money_total = args.get("money_total", False)
    if not isinstance(money_total, bool) or money_total and (scope, state, image) != ("group", "records", "none"):
        return "error: money_total=true needs group scope, records and no image intake."
    ctx.page_preflight.money_total = money_total
    ctx.page_preflight.needs = (ctx.chat_id, scope, state, image)
    ctx.page_preflight.request = ctx.request_key()
    ctx.page_preflight.expires = time.monotonic() + 300
    lines = [f"Shared state: {'required' if state != 'none' else 'not requested'}. "
             "Dom supplies scope, shared state and image intake for the next draft. Give only the page details."]
    if state == "none":
        lines.append("Give page={} for this stateless page.")
    if state == "records":
        lines.append("Keep amount names neutral unless the owner names a currency. Dollars alone do not imply USD.")
    if money_total:
        lines.append("Give page.records with just fields (lowercase, in order) "
                     "and list_total (the requested money field). Dom generates all examples.")
    elif state == "records":
        lines.append("Editable records require group scope." if scope != "group" else
                     "Editable group records supported. Give page.records. "
                     "Omit value_label, start and buttons. For a requested money sum send only fields and list_total, e.g. "
                     '{"fields":["item","price"],"list_total":"price"}. Keep all requested fields in order, lowercase. '
                     "Dom generates the money examples. For other lists supply distinct synthetic create, edit and other "
                     "examples. Optional records.reject is an array, even for one example. "
                     "Each rejection needs a message and values with one string per field. Use an empty string "
                     "in the blank field position, never an empty array. Saved examples need row instead of message.")
        if scope == "group" and image == "none":
            lines.append("Use page.records.choices for fixed alternatives such as Read and Unread. "
                         "Leave open-ended fields as text. Only set show_first if the owner asks for that order.")
    elif state == "other":
        lines.append(projects.page_unverifiable({"shared_state": True}))
    elif state == "counter":
        lines.append("Counter supported with value_label, start and buttons.")
    if image != "none":
        lines.append("Dom's local image picker supports JPEG, PNG and WebP. Manual entry only, no OCR. "
                     "The image stays on-device. Dom renders the whole page from a trusted template. "
                     "No custom HTML, JavaScript or file sending. Only confirmed fields reach the plugin.")
    if state == "counter" and image == "picker":
        lines.append(projects.PICKER_COUNTER_LIMIT)
    if image == "parse":
        lines.append(projects.IMAGE_LIMIT)
    if not ctx.app.config.desktop.builds.enabled or ctx.desktop is None:
        lines.append("Enable desktop builds to build here.")
    if not getattr(getattr(ctx.app, "pages", None), "mini_app", False) and scope == "group":
        lines.append("Enable Mini App sharing to open the page in a group.")
    return " ".join(lines)


STATE_TYPES = ["none", "counter", "records", "other"]
IMAGE_TYPES = ["none", "picker", "parse"]
PAGE_CAPABILITIES_TOOL = Tool(
    name="page_capabilities",
    description=(
        "Mini Apps only. Skip for plugins without a page. records=editable shared rows, "
        "picker=local preview/manual entry, parse=image extraction. "
        "Keep state. Report gaps separately."
    ),
    schema={"type": "object", "properties": {
        "scope": {"type": "string", "enum": list(projects.PAGE_SPEC_SCOPES)},
        "state": {"type": "string", "enum": STATE_TYPES},
        "image_intake": {"type": "string", "enum": IMAGE_TYPES},
        "money_total": {"type": "boolean", "description": "Set true for group records with a requested money sum."}},
        "required": ["scope", "state", "image_intake"]},
    handler=_page_capabilities,
    scopes={"owner_dm"},
)


def _example_schema(key: str) -> dict:
    strings = {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 12}
    properties = {"values": strings, key: {"type": "string", "maxLength": 240}}
    if key == "row":
        properties["input"] = {**strings, "description": "Only for list_total. Omit input entirely on other pages."}
    return {"type": "object", "properties": properties, "required": ["values", key]}


RECORD_SCHEMA = {
    "type": "object",
    "description": (
        "Group only, shared_state=true. Lowercase fields. For money totals send ONLY fields and list_total. "
        "Dom generates the examples. Otherwise require distinct synthetic create/edit/other (2nd group), "
        "one string/field in order, exact row with calculations. No uploads as examples. "
        "Required-field reject needs UI values and exact message only."
    ),
    "properties": {
        "fields": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
        "choices": {
            "type": "array", "minItems": 1, "maxItems": 4,
            "description": "Dropdowns (Unread, Read). Exact options in examples. Omit for uploads/money.",
            "items": {"type": "object", "properties": {
                "field": {"type": "string"},
                "options": {"type": "array", "minItems": 2, "maxItems": 8,
                            "items": {"type": "string", "minLength": 1, "maxLength": 40}}},
                "required": ["field", "options"], "additionalProperties": False},
        },
        "show_first": {
            "type": "object",
            "description": "Explicit priority only. Matching and nonmatching examples. Omit for uploads/money.",
            "properties": {"field": {"type": "string"}, "value": {"type": "string", "maxLength": 64}},
            "required": ["field", "value"], "additionalProperties": False,
        },
        "list_total": {"type": "string", "description": "One money field. Only if asked to sum it."},
        **{key: _example_schema("row") for key in ("create", "edit", "other")},
        "reject": {"type": "array", "items": _example_schema("message"), "maxItems": 5}},
    "required": ["fields"],
}


DRAFT_PLUGIN_TOOL = Tool(
    name="draft_plugin",
    description=(
        "No page? Call directly. Only for Mini Apps call page_capabilities first this turn. Offline Python build+tests. "
        "Give behavior, tools, commands, panels, per-chat storage, owner-only network needs. "
        "New plugin needs one-line why. Up to 3 public HTTPS sample_urls. "
        "Public only. No private notes/history/memory/credentials. Secret names only. "
        "No card on start. Claim done/card only per receipt after load+checks pass. "
        "Live only after owner approval."
    ),
    schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "pattern": "^[a-z][a-z0-9_]{1,31}$"},
            "brief": {"type": "string", "maxLength": BRIEF_LIMIT},
            "why": {"type": "string", "maxLength": projects.WHY_LIMIT},
            "sample_urls": {"type": "array", "items": {"type": "string", "maxLength": 500}, "maxItems": projects.SAMPLES},
            "page": {
                "type": "object",
                "description": (
                    draft_stream.OBJECT_GUIDANCE + 'Omit or {"none":true} if no page. '
                    "Use requested scope/behavior, never guess. shared_state=true for persistent shared data, "
                    'false if stateless. Counter needs value_label before number ("Count"), start, exact button labels/changes.'
                ),
                "properties": {
                    "none": {"type": "boolean", "description": "true: no page (no other keys)"},
                    "scope": {"type": "string", "enum": list(projects.PAGE_SPEC_SCOPES)},
                    "shared_state": {"type": "boolean"},
                    "records": RECORD_SCHEMA,
                    "image_intake": {"type": "string", "enum": ["picker", "parse"],
                                     "description": "Omit if none. picker: local manual entry only; parse unavailable."},
                    "value_label": {"type": "string", "maxLength": projects.PAGE_LABEL},
                    "start": {"type": "integer"},
                    "buttons": {"type": "array", "maxItems": projects.PAGE_BUTTONS, "items": {
                        "type": "object", "properties": {
                            "label": {"type": "string", "maxLength": projects.PAGE_LABEL},
                            "change": {"type": "integer"}},
                        "required": ["label", "change"]}},
                },
            },
        },
        "required": ["name", "brief"],
    },
    handler=_draft,
    scopes={"owner_dm"},
    live=True,
)


def checked_draft_schema(scope: str, state: str, image: str, *, money_total: bool = False) -> dict:
    """Offer the checked page shape for this call only, leaving the full tool immutable."""
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    props = DRAFT_PLUGIN_TOOL.schema["properties"]
    page = props["page"]
    keys = set()
    if state == "records":
        keys.add("records")
    elif state == "counter":
        keys.update(("value_label", "start", "buttons"))
    fields = {k: v for k, v in page["properties"].items() if k in keys}
    if money_total:
        required = ["fields", "list_total"]
        fields["records"] = {
            "type": "object", "required": required, "additionalProperties": False,
            "properties": {key: RECORD_SCHEMA["properties"][key] for key in required},
        }
    description = draft_stream.OBJECT_GUIDANCE + f"Checked {scope} page ({state}, image intake {image})."
    if state == "counter":
        description += " Give value_label, start and buttons directly in page."
    elif state == "none":
        description += " Give {} for the stateless page."
    shape = {**page, "description": description, "properties": fields, "additionalProperties": False}
    if fields:
        shape["required"] = list(fields)
    draft["function"]["parameters"] = {**DRAFT_PLUGIN_TOOL.schema, "properties": {**props, "page": shape},
                                       "required": [*DRAFT_PLUGIN_TOOL.schema["required"], "page"]}
    return draft


def draft_before_page_check() -> dict:
    """Keep non-page builds and explicit page removal callable without the Mini App contract."""
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    props = draft["function"]["parameters"]["properties"]
    page = props["page"]
    preview = {
        "type": "object",
        "description": draft_stream.OBJECT_GUIDANCE + (
            'No page: omit or use {"none":true} directly. Mini App: page_capabilities loads its fields.'
        ),
        "properties": {"none": page["properties"]["none"]},
    }
    draft["function"]["parameters"] = {**DRAFT_PLUGIN_TOOL.schema, "properties": {**props, "page": preview}}
    return draft


async def _pitches(args: dict, ctx: TurnCtx) -> str:
    """Turn plugin pitches on or off, in config.toml and the running config (the Settings switch "Pitch plugins")."""
    from dom import plugin_pitches

    app = ctx.app
    if app is None or not ctx.is_owner_dm():
        return "error: only the owner can change this, in his DM"
    on = args.get("on")
    if not isinstance(on, bool):
        return "error: on must be true or false"
    try:
        await plugin_pitches.set_switch(app, on)
    except Exception as error:  # the file could not be read or written: say so, never "done"
        log.warning("could not save the plugin pitches switch: %s", type(error).__name__)
        return "error: Not saved: config.toml could not be changed. Tell the owner to use Settings → Pitch plugins."
    if on and not plugin_pitches.enabled(app):
        return "Saved: plugin pitches are on, but none will come while builds are off here. Tell the owner."
    return "Saved: plugin pitches are on." if on else "Saved: plugin pitches are off. No more plugin pitches until he turns them back on."


PLUGIN_PITCHES_TOOL = Tool(
    name="plugin_pitches",
    description=(
        "Owner request only. Toggle nightly recurring plugin pitches. Confirm only after Saved."
    ),
    schema={"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]},
    handler=_pitches,
    scopes={"owner_dm"},
)


async def _share_page(args: dict, ctx: TurnCtx) -> str:
    """Post a button that opens an approved plugin's page, as a Telegram Mini App, in this chat (spec §7)."""
    from aiogram.types import InlineKeyboardButton

    from dom import notice

    app = ctx.app
    pages = getattr(app, "pages", None)
    if app is None or pages is None or not pages.mini_app:
        return "error: Not shared: plugin pages can't be shared here. Tell the owner."
    name = args.get("plugin")
    if not isinstance(name, str):
        return "error: plugin must be a plugin's name"
    try:
        link, share, new = await pages.share(name, ctx.chat_id, ctx.scope,
                                             "owner" if ctx.sender_id == app.owner_id else "dom")
    except ValueError as error:
        return f"error: Not shared: {error}"
    plugin = next((plugin for plugin in await app.plugins.approved() if plugin.manifest.name == name), None)
    try:
        if plugin is None or plugin.manifest.page is None:
            raise ValueError("the plugin was turned off meanwhile")
        title = notice.shorten(plugin.manifest.page.title, 40)
        await notice.send_notice(
            app, ctx.chat_id, title, ["Opens in Telegram for anyone in this chat. It works for 7 days."],
            buttons=[InlineKeyboardButton(text=f"Open {title}", url=link)],
        )
    except Exception as error:  # no button went out: no share is left behind without one
        log.warning("could not post a plugin page button: %s", type(error).__name__)
        if new:  # a share that was already live keeps its earlier button
            await pages.stop_share(share)
        return "error: Not shared: the button could not be posted."
    return f"Shared: a button that opens {title} is in the chat now. Don't post the link yourself."


SHARE_PAGE_TOOL = Tool(
    name="share_plugin_page",
    description=(
        "On request post approved Telegram page button for all if offered here. "
        "Confirm only after Shared."
    ),
    schema={"type": "object", "properties": {"plugin": {"type": "string", "maxLength": 64}}, "required": ["plugin"]},
    handler=_share_page,
    scopes={"owner_dm", "friend_dm", "group"}, speaks_here=True,
)


def _argument_texts(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for item in value for text in _argument_texts(item)]
    if isinstance(value, dict):
        return [*value.keys(), *(text for item in value.values() for text in _argument_texts(item))]
    return []


HELD = "arguments held back because they looked like private information"
CHECK_UNAVAILABLE = "the privacy check is unavailable right now, so the call was not made; try again later"


@dataclass(repr=False)
class _LeakReview:
    """Local to one call. Never reuse the verdict if the notes change before dispatch."""

    private: str | None = None
    score: float | None = None

    def current(self, config, home, texts: list[str], network: bool) -> bool:
        check_local_private_text(config, home, texts)
        cutoff = config.leak_cutoff if network else None
        if cutoff is None:
            return True
        return self.score is not None and self.score < cutoff and self.private == guard.private_note_lines(home)


async def _held_by_leak_check(
    app: App, ctx: TurnCtx, plugin: Plugin, args: dict, *, review: _LeakReview | None = None,
) -> str | None:
    """Arguments to an online plugin leave the machine, so they get the check outgoing messages get: why the call is
    held, or None when it may run. With no answer from Jev it is held too (owner decision, 11 Dec 2026), with an
    error saying to try again later; an install with no Jev endpoint is held the same way."""
    if not plugin.manifest.network or app.config.leak_cutoff is None:
        return None
    if app.jev is None:
        log.warning("leak check unavailable for plugin %s: no Jev endpoint; held", plugin.manifest.name)
        return CHECK_UNAVAILABLE
    text = "\n".join(_argument_texts(args))

    async def allowed() -> bool:
        return ctx.model_allowed is None or await ctx.model_allowed()

    with model_request("guard", ctx.chat_id, allowed):
        # No chat hears these: nothing is public to an online service, so only the private notes go with them.
        try:
            private = await asyncio.to_thread(guard.private_note_lines, app.home)
            await check_model_allowed()
            score = await guard.leak_score(app.jev, private, text, to_service=True)
        except guard.PrivateUnreadable:  # unreadable, or only partly checked (CheckIncomplete): never run on part
            log.warning("leak check unchecked for plugin %s: the private notes couldn't all be checked; held", plugin.manifest.name)
            await guard.notify_held(app, f"Held back a call to plugin {plugin.manifest.name}: {guard.UNREADABLE}\n\n{text}")
            return HELD
    if score is None:
        log.warning("leak check unavailable for plugin %s; held, to try again later", plugin.manifest.name)
        return CHECK_UNAVAILABLE
    cutoff = app.config.leak_cutoff
    if cutoff is None or score < cutoff:
        if review is not None:
            review.private, review.score = private, score
        return None
    await guard.notify_held(
        app, f"Held back a call to plugin {plugin.manifest.name} that looked like it leaked private info\n\n{text}",
    )
    return HELD


async def run_tool(app: App, plugin: Plugin, tool: ToolManifest, args: dict, ctx: TurnCtx) -> tuple[str, str]:
    """One call of an approved plugin's tool, with every check a call gets: scope, size, private notes, the leak
    check, and exactly the approved bytes. ("ok", the plugin's text), ("plugin", the error it raised) or ("dom", why
    Dom refused or could not run it). Used by Dom's turns (`_tool`) and by plugin pages (dom.web.plugin_pages)."""
    if ctx.scope not in tool.scopes:
        return "dom", "tool not available here"
    if not isinstance(args, dict):
        return "dom", "plugin arguments must be a JSON object"
    try:
        encoded = json.dumps(args, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_ARGUMENT_BYTES:
            return "dom", "plugin arguments are limited to 4 KB"
        # Bind review and execution to the same bounded JSON, even if the caller
        # changes a nested value while the privacy model is answering.
        args = json.loads(encoded)
        texts = _argument_texts(args)
    except (TypeError, ValueError, RecursionError):
        return "dom", "plugin arguments must be JSON"
    # Before the leak check's model call; plugin_secrets.options checks again at the hand-over. The manifest allows
    # owner_dm only, and an allowance is never used by a reply outside content may steer.
    if (refused := plugin_secrets.refusal(plugin, owner=ctx.is_owner_dm(), outside=ctx.tainted)) is not None:
        return "dom", str(refused)
    try:
        review = _LeakReview()
        if plugin.manifest.network or plugin.manifest.secrets:
            await asyncio.to_thread(check_local_private_text, app.config, app.home, texts)
        try:
            if why := await _held_by_leak_check(app, ctx, plugin, args, review=review):
                return "dom", why
        except ModelCallSkipped:  # the spend rules kept the check from Jev: held, as when Jev is down
            log.warning("leak check skipped by the spend rules for plugin %s; held, to try again later", plugin.manifest.name)
            return "dom", CHECK_UNAVAILABLE
        # The registry lock covers only the approval check. The runner pins the hash again and refuses
        # to queue behind another plugin, so a slow plugin never stalls approvals or scans.
        with app.plugin_runner.active(plugin.manifest.name):
            folder = await app.plugins.approved_folder(plugin)
            if folder is None:
                return "dom", "plugin changed or is no longer approved"
            partition = storage_partition(ctx.scope, ctx.chat_id)
            config, home = app.config, app.home
            if not await asyncio.to_thread(review.current, config, home, texts, plugin.manifest.network):
                return "dom", CHECK_UNAVAILABLE
            options = await plugin_secrets.options(app, plugin, owner=ctx.is_owner_dm(), outside=ctx.tainted)
            if config is not app.config or home is not app.home:
                return "dom", CHECK_UNAVAILABLE
            result = await asyncio.to_thread(
                app.plugin_runner.run, folder, tool.name, args, plugin.manifest, approved_hash=plugin.hash,
                chat=partition, **options,
            )
    except plugin_secrets.Refused as error:
        return "dom", str(error)
    except PluginBusy as error:
        return "busy", str(error)
    except PluginsUnavailable as error:
        # Why can name this host's LAN addresses: the owner's DM and the log only (stage 5 safety spec §4.6).
        log.warning("plugin %s is unavailable: %s", plugin.manifest.name, error)
        if ctx.scope == "owner_dm":
            return "dom", str(error)
        return "dom", ("network plugins are unavailable right now" if plugin.manifest.network
                       else "plugins are unavailable right now")
    except PluginError as error:
        return "plugin", str(error)
    except (OSError, ValueError, RuntimeError):
        return "dom", "plugin could not run with these arguments"
    return "ok", result


def _tool(app: App, plugin: Plugin, tool: ToolManifest) -> Tool:
    async def call(args: dict, ctx: TurnCtx) -> str:
        kind, text = await run_tool(app, plugin, tool, args, ctx)
        if kind == "ok":
            return untrusted(text, limit=WRAPPED_OUTPUT_LIMIT)
        if kind in ("plugin", "busy"):  # the plugin's own words (busy: as PluginError said it before)
            return untrusted(f"error: {text}", limit=WRAPPED_OUTPUT_LIMIT)
        return f"error: {text}"

    return Tool(plugin.tool_name(tool), tool.description, tool.parameters, call, set(tool.scopes), live=True)


async def offered(app: App, scope: Scope) -> list[Tool]:
    try:
        entries = await app.plugins.entries(scope)
        if not entries or not await asyncio.to_thread(app.plugin_runner.self_test):
            return []
        return [_tool(app, plugin, tool) for plugin, tool in entries]
    except Exception:
        # Plugins are optional; a failed scan or probe must not break the turn.
        log.exception("could not offer plugin tools")
        return []
