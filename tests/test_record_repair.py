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
