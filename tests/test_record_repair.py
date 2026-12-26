"""A rejected group-list draft can report outer and example errors in one round."""

import json

import pytest

from dom.plugins import draft_stream
from dom.plugins.tools import DRAFT_PLUGIN_TOOL, PAGE_CAPABILITIES_TOOL
from dom.tools import TurnCtx
from test_desktop_worker import worker_for
from tghelpers import OWNER


@pytest.mark.parametrize("mistake", ["tail", "counter", "encoded_counter"])
async def test_record_draft_reports_both_fixes_before_one_fresh_retry(make_app, mistake):
    app = make_app()
    await worker_for(app)
    starts = []

    async def enqueue(chat_id, brief, container=None, *, build):
        starts.append(build)
        return 7

    app.desktop_worker.enqueue = enqueue
    turn = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    needs = {"scope": "group", "state": "records", "image_intake": "none"}
    check = PAGE_CAPABILITIES_TOOL.handler
    draft = DRAFT_PLUGIN_TOOL.handler
    args = {"name": "crafts", "brief": "Track craft supplies and total cost."}
    records = {
        "fields": ["item", "cost"], "list_total": "cost",
        "create": {"input": ["Clay", "1.20"], "values": ["Clay", "120"], "row": "Clay 1.20"},
        "edit": {"input": ["Clay", "1.30"], "values": ["Clay", "130"], "row": "Clay 1.30"},
        "other": {"input": ["Cord", "0.50"], "values": ["Cord", "50"], "row": "Cord 0.50"},
        "reject": [{"input": ["", "1.25"], "message": "Item required"}],
    }
    page = {"scope": "group", "shared_state": True, "records": records}
    bad = {**page, "value_label": "Untrusted label", "start": 0, "buttons": []}
    if mistake == "tail":
        bad = json.dumps(page) + ',"value_label":"Untrusted label"}'
        fn = {"name": "draft_plugin", "arguments": json.dumps({**args, "page": bad})}
        draft_stream.restore_pages({"tool_calls": [{"function": fn}]})
        assert json.loads(fn["arguments"])["page"] == bad
    elif mistake == "encoded_counter":
        bad = json.dumps(bad)

    await check(needs, turn)
    error = await draft({**args, "page": bad}, turn)
    assert error.startswith("error: Not started") and "Untrusted label" not in error
    assert "records.reject[0]" in error and "values" in error and "keep input" in error
    assert all(key in error for key in ("value_label", "start", "buttons"))
    assert "call page_capabilities again" in error
    assert turn.page_preflight.needs is None and not starts

    # Even if the model retries too soon, it still needs the next step alongside the error.
    early = await draft({**args, "page": page}, turn)
    assert "records.reject[0]" in early and "page_capabilities" in early
    fixed = {**page, "records": {**records, "reject": [{"values": ["", "1.25"], "message": "Item required"}]}}
    corrected = {**args, "page": fixed}
    assert "page_capabilities" in await draft(corrected, turn)
    assert not starts and not await app.proposals.pending()
    await check(needs, turn)
    assert json.loads(await draft(corrected, turn))["status"] == "pending"
    assert "page_capabilities" in await draft(corrected, turn)
    build, = starts
    assert build["page"]["records"]["edit"]["input"] == ["Clay", "1.30"]
    assert build["page"]["records"]["reject"][0]["values"] == ["", "1.25"]


async def test_retry_hint_only_for_pages(make_app):
    app = make_app()
    await worker_for(app)
    turn = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    draft = DRAFT_PLUGIN_TOOL.handler
    args = {"name": "crafts", "brief": ""}
    for extra in ({}, {"page": {"none": True}}, {"page": {"scope": "group", "shared_state": False}}):
        error = await draft({**args, **extra}, turn)
        assert "brief must be" in error
        assert ("page_capabilities" in error) == ("scope" in extra.get("page", {}))


@pytest.mark.parametrize(("bad", "hint"), [
    ({"fields": ["Item", "Price"]}, "lowercase"),
    ({"fields": ["item", "price"], "reject": {"values": [], "message": "Missing"}}, "array"),
])
async def test_capabilities_explain_records_shape_before_a_malformed_draft(make_app, bad, hint):
    app = make_app()
    await worker_for(app)
    turn = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    needs = {"scope": "group", "state": "records", "image_intake": "none"}
    guidance = await PAGE_CAPABILITIES_TOOL.handler(needs, turn)
    page = {"scope": "group", "shared_state": True, "records": bad}
    args = {"name": "crafts", "brief": "Track supplies", "page": page}
    error = await DRAFT_PLUGIN_TOOL.handler(args, turn)
    assert error.startswith("error: Not started") and "call page_capabilities again" in error
    assert turn.page_preflight.needs is None and await app.store.desktop_tasks(OWNER) == []
    assert hint in guidance and hint in error
    assert "one string per field" in guidance


def test_only_proposed_money_lists_normalise_field_case_and_complete_single_rejection():
    from dom import projects
    from dom.plugins.tools import draft_page_spec

    def case(label, units):
        return {"input": [label, units], "values": [label, units.replace(".", "")], "row": label + units}

    records = {
        "fields": ["Item", "Cost"], "list_total": "Cost",
        "create": case("Tea", "2.30"), "edit": case("Tea", "2.50"), "other": case("Milk", "1.30"),
        "reject": {"values": ["", "2.30"], "message": "Name required"},
    }
    page = {"scope": "group", "shared_state": True, "records": records}
    with pytest.raises(projects.ProjectError):
        projects.check_page_spec(page)
    for raw in (page, json.dumps(page)):
        result = draft_page_spec(raw)
        fixed = result["records"]
        assert fixed["fields"] == ["item", "cost"] and fixed["list_total"] == "cost"
        assert fixed["reject"][0]["values"] == ["", "2.30"]
        assert fixed["create"]["values"] == ["Tea", "230"]
        assert result == projects.check_page_spec(result)
    assert records["fields"][0] == "Item" and isinstance(records["reject"], dict)
    for change in ({"fields": ["Cost", "cost"]}, {"fields": ["İtem", "Cost"]}, {"list_total": "COSTS"},
                   {"reject": {"values": [], "message": "Empty"}}, {"reject": {"values": ["Tea", "2.30"]}}):
        with pytest.raises(projects.ProjectError):
            draft_page_spec({**page, "records": {**records, **change}})


async def test_command_after_stray_page_check_gets_direct_retry(make_app):
    app = make_app()
    await worker_for(app)
    turn = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    check = PAGE_CAPABILITIES_TOOL.handler
    draft = DRAFT_PLUGIN_TOOL.handler
    args = {"name": "dice", "brief": "A roll command.", "page": {"none": True}}
    await check({"scope": "owner_dm", "state": "none", "image_intake": "none"}, turn)
    refused = await draft(args, turn)
    assert "without another page_capabilities" in refused
    assert turn.page_preflight.needs is None and not await app.store.desktop_tasks(OWNER)
    assert json.loads(await draft(args, turn))["status"] == "pending"
    assert len(await app.store.desktop_tasks(OWNER)) == 1


@pytest.mark.parametrize("fields", [["cost", "note"], ["person", "cost", "item"], ["cost"]])
def test_money_draft_generates_distinct_examples_only_when_all_are_omitted(fields):
    from dom import projects
    from dom.plugins.tools import draft_page_spec

    records = {"fields": fields, "list_total": "cost"}
    page = {"scope": "group", "shared_state": True, "records": records}
    with pytest.raises(projects.ProjectError):
        projects.check_page_spec(page)
    spec = draft_page_spec(page)
    assert spec == draft_page_spec(json.dumps(page)) == projects.check_page_spec(spec)
    assert set(records) == {"fields", "list_total"}
    result = spec["records"]
    position = fields.index("cost")
    for key in ("create", "edit", "other"):
        item = result[key]
        assert item["input"][position].replace(".", "") == item["values"][position]
        assert item["input"][position] + " units" in item["row"]
    assert len({result[key]["row"] for key in ("create", "edit", "other")}) == 3
    for bad in ({"fields": fields}, {**records, "list_total": "absent"}, {**records, "create": result["create"]},
                {**records, "other": None}, {**records, "choices": []}, {**records, "fields": ["cost", "cost"]},
                {**result, "other": result["edit"]}):
        with pytest.raises(projects.ProjectError):
            draft_page_spec({**page, "records": bad})


@pytest.mark.parametrize("request_text,field,expected", [
    ("List a payer, an item and an amount in dollars, with a total.", "amount_dollars", "amount"),
    ("Track unit price in DOLLARS and a part number.", "unit_price_dollars", "unit_price"),
    ("Total the price in dollars. Keep price_dollars as the key.", "price_dollars", "price_dollars"),
    ("Record cost in dollars.", "toll_dollars", "toll_dollars"),
    ("Use price dollars as the field name.", "price_dollars", "price_dollars"),
    ("", "price_dollars", "price_dollars"),
])
def test_money_draft_keeps_the_field_separate_from_its_unit(request_text, field, expected):
    from dom.plugins.tools import draft_page_spec

    page = {"scope": "group", "shared_state": True,
            "records": {"fields": ["item", field], "list_total": field}}
    spec = draft_page_spec(page, owner_text=request_text)
    records = spec["records"]
    assert records["fields"] == ["item", expected]
    assert records["list_total"] == expected
    assert records["create"]["row"].endswith(f"{expected}: 2.40 units")
    assert records["create"]["values"][1] == "240"
    assert draft_page_spec(spec, owner_text="Use a price in dollars.") == spec


def test_money_draft_does_not_collapse_two_distinct_fields():
    from dom import projects
    from dom.plugins.tools import draft_page_spec

    page = {"scope": "group", "shared_state": True,
            "records": {"fields": ["cost", "cost_dollars"], "list_total": "cost_dollars"}}
    with pytest.raises(projects.ProjectError, match="distinct money field"):
        draft_page_spec(page, owner_text="Group log with cost in dollars.")


def test_counter_draft_only_unwraps_an_unambiguous_counter():
    from dom import projects
    from dom.plugins.tools import draft_page_spec

    counter = {"value_label": "Score", "start": 0, "buttons": [{"label": "Point", "change": 1}]}
    page = {"scope": "group", "shared_state": True, "counter": counter}
    with pytest.raises(projects.ProjectError):
        projects.check_page_spec(page)
    for raw in (page, json.dumps(page)):
        assert draft_page_spec(raw) == {"scope": "group", "shared_state": True, **counter}
    for bad in ({"start": 9}, {"shared_state": False}, {"records": {}},
                {"counter": {**counter, "scope": "owner_dm"}}, {"counter": {"start": 1}},
                {"counter": {**counter, "buttons": [{"label": "Point", "change": 0}]}}):
        with pytest.raises(projects.ProjectError):
            draft_page_spec({**page, **bad})


@pytest.mark.parametrize("checked,declared", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("encoded", [False, True])
async def test_record_retry_keeps_the_requested_list_kind(make_app, checked, declared, encoded):
    app = make_app()
    await worker_for(app)
    turn = TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, desktop=app.desktop_worker, app=app)
    await PAGE_CAPABILITIES_TOOL.handler({"scope": "group", "state": "records", "image_intake": "none", "money_total": checked}, turn)
    records = {"fields": ["item", "amount" if checked or declared else "status"]}
    if declared:
        records["list_total"] = "missing"
    page = {"scope": "group", "shared_state": True, "records": records}
    error = await DRAFT_PLUGIN_TOOL.handler({
        "name": "supplies", "brief": "Track supplies", "page": json.dumps(page) if encoded else page,
    }, turn)
    assert error.startswith("error: Not started") and "call page_capabilities again" in error
    assert turn.page_preflight.needs is None
    if checked or declared:
        assert "money_total=true" in error
    else:
        assert "money_total" not in error and "create, edit and other" in error
