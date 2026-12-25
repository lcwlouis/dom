"""The scheduled jobs module: its steps, its doctor checks and the draft jobs it files (onboarding PR 4)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from dom import doctor
from dom.config import Config, load_config, set_dotenv_many
from dom.home import init_home
from dom.onboarding.engine import SetupError, edit_config
from dom.onboarding.modules import CLI_MODULES, REGISTRY
from dom.onboarding.steps.jobs import PREREQ, SWITCH, TEMPLATES
from dom.scheduled import JobSpec
from dom.store.store import migrate_database
from dom.web.app import create_app
from dom.web.auth import Auth

from test_onboarding import OR_KEY, clear_secret_env, ctx_for, standard_handler
from test_web_auth import ORIGIN, TOKEN

JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}
FETCH = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    clear_secret_env(monkeypatch)
    target = tmp_path / "jobs-home"
    init_home(target, "UTC")
    migrate_database(target / "state.db")
    set_dotenv_many(target, {"OPENROUTER_API_KEY": OR_KEY}, private=True)
    return target


def jobs_toml(home: Path) -> str:
    text = (home / "config.toml").read_text()
    return text[text.index("[jobs]"):] if "[jobs]" in text else ""


def test_the_jobs_module_is_registered_with_its_own_steps_and_check_ids():
    module = REGISTRY["jobs"]
    assert module.tier == "optional" and module.steps == (PREREQ, SWITCH) and "jobs" in CLI_MODULES
    assert {"jobs.prereq", "jobs.budget"} <= set(module.check_ids)
    every = [check for other in REGISTRY.values() for check in other.check_ids]
    assert len(every) == len(set(every))  # one module owns each check id


def test_prerequisites_name_what_is_missing_and_pass_when_jev_and_search_exist(home):
    assert PREREQ.current(ctx_for(home)).configured is True  # the starter routes use the OpenRouter key
    set_dotenv_many(home, {"OPENROUTER_API_KEY": None}, private=True)
    state = PREREQ.current(ctx_for(home))
    assert state.configured is False and "Jev" in state.detail and "web search" in state.detail and "Models and Search" in state.detail


def test_the_prerequisite_test_fails_without_jev_or_search_and_asks_the_services_when_both_exist(home):
    calls: list[tuple[str, str]] = []

    async def run(offline=False):
        async with httpx.AsyncClient(transport=httpx.MockTransport(standard_handler(calls=calls))) as http:
            return await PREREQ.test(ctx_for(home, http=http), {}, offline=offline)

    ok = asyncio.run(run())
    assert ok.status == "ok" and "Jev" in ok.detail and "Web search" in ok.detail and calls
    asked = len(calls)
    assert asyncio.run(run(offline=True)).checked is False and len(calls) == asked  # offline asks nothing

    edit_config(home, lambda document: document["models"].__delitem__("search"))
    failed = asyncio.run(run())
    assert failed.status == "warn" and "Web search: not set up" in failed.detail and "Jev:" in failed.detail

    set_dotenv_many(home, {"OPENROUTER_API_KEY": None}, private=True)
    keyless = asyncio.run(run())
    assert keyless.status == "warn" and OR_KEY not in keyless.detail  # jobs pause; the switch can still be set


def test_the_switch_writes_the_jobs_table_once_and_a_repeat_changes_no_bytes(home):
    ctx = ctx_for(home)
    assert SWITCH.current(ctx).configured is False and SWITCH.current(ctx).detail == "Off."
    values = {"enabled": "yes", "day_usd": "0.5", "run_usd": "0.2"}
    assert asyncio.run(SWITCH.test(ctx, values)).status == "ok"
    assert SWITCH.apply(ctx, values).changed is True
    jobs = load_config(home).jobs
    assert jobs.enabled is True and jobs.day_usd == 0.5 and jobs.run_usd == 0.2 and jobs.active_limit == 10
    before = (home / "config.toml").read_bytes()
    assert SWITCH.apply(ctx_for(home), values).changed is False and (home / "config.toml").read_bytes() == before
    assert SWITCH.current(ctx_for(home)).detail == "On, $0.50 a day, $0.20 a run."
    SWITCH.apply(ctx_for(home), {"enabled": "yes", "day_usd": "unlimited", "run_usd": "Unlimited"})
    assert load_config(home).jobs.day_usd == "unlimited" and load_config(home).jobs.run_usd == "unlimited"
    SWITCH.apply(ctx_for(home), {"enabled": "no", "day_usd": "0.3", "run_usd": "0.1"})
    assert load_config(home).jobs.enabled is False


@pytest.mark.parametrize("day,run", [
    ("abc", "0.1"), ("-1", "0.1"), ("0.3", "nan"), ("0.3", ""), ("1e999", "0.1"), ("1e300", "0.1"), ("0.3", "1e-9"),
    ("1_000", "0.1"), ("٣", "0.1"), ("100001", "0.1"),
])
def test_budgets_must_be_amounts_or_unlimited_and_a_bad_answer_saves_nothing(home, day, run):
    before = (home / "config.toml").read_bytes()
    values = {"enabled": "yes", "day_usd": day, "run_usd": run}
    assert asyncio.run(SWITCH.test(ctx_for(home), values)).status == "fail"
    with pytest.raises(SetupError):
        SWITCH.apply(ctx_for(home), values)
    assert (home / "config.toml").read_bytes() == before


def test_budget_errors_keep_the_specific_limit_and_field_message(home):
    with pytest.raises(SetupError) as over:
        SWITCH.apply(ctx_for(home), {"enabled": "yes", "day_usd": "200000", "run_usd": "0.1"})
    assert "the daily budget" in str(over.value) and "$100,000" in str(over.value)

    with pytest.raises(SetupError) as bad_num:
        SWITCH.apply(ctx_for(home), {"enabled": "yes", "day_usd": "0.3", "run_usd": "abc"})
    assert "one run" in str(bad_num.value) and "USD" in str(bad_num.value)

    with pytest.raises(SetupError) as negative:
        SWITCH.apply(ctx_for(home), {"enabled": "yes", "day_usd": "-1", "run_usd": "0.1"})
    assert "0 or more" in str(negative.value)


def test_the_switch_needs_an_explicit_on_or_off(home):
    before = (home / "config.toml").read_bytes()
    for enabled in ("", "maybe"):
        with pytest.raises(SetupError):
            SWITCH.apply(ctx_for(home), {"enabled": enabled, "day_usd": "0.3", "run_usd": "0.1"})
    assert (home / "config.toml").read_bytes() == before


def test_the_switch_names_the_sleep_hours_note_once_and_previews_count_toward_the_budget(home):
    assert [notice.id for notice in SWITCH.notices_once] == ["jobs.sleep"]
    fields = {field.name: field for field in SWITCH.fields(ctx_for(home))}
    assert "Previews count" in fields["day_usd"].help and fields["enabled"].kind == "bool"


def test_the_doctor_checks_jobs_only_while_they_are_on(home):
    def jobs_checks():
        return {check.id: check for check in doctor.collect(home, modules={"jobs"})}

    assert not {"jobs.prereq", "jobs.budget"} & jobs_checks().keys()  # off: nothing to say
    edit_config(home, lambda document: document.__setitem__("jobs", {"enabled": True}))
    checks = jobs_checks()
    assert checks["jobs.prereq"].status == "ok" and checks["jobs.budget"].status == "ok"
    edit_config(home, lambda document: document["jobs"].update(day_usd=0))
    assert jobs_checks()["jobs.budget"].status == "warn" and "daily" in jobs_checks()["jobs.budget"].detail
    set_dotenv_many(home, {"OPENROUTER_API_KEY": None}, private=True)
    prereq = jobs_checks()["jobs.prereq"]
    assert prereq.status == "warn" and "Jev" in prereq.detail and "web search" in prereq.detail
    assert {check.module for check in jobs_checks().values()} == {"jobs"}


# --- the draft jobs ----------------------------------------------------------------------------------------------


@pytest.fixture
def dashboard(make_app, tmp_path, monkeypatch):
    clear_secret_env(monkeypatch)
    monkeypatch.setenv("DOM_TEST_TOKEN", TOKEN)
    init_home(tmp_path, "UTC")
    migrate_database(tmp_path / "state.db")
    app = make_app()
    app.config = load_config(tmp_path)
    web = create_app(app, Auth(Config(home=tmp_path, web={"dev_token_env": "DOM_TEST_TOKEN"})))

    def browser():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN, headers={"Authorization": f"Bearer {TOKEN}"})

    return app, tmp_path, browser


def test_every_template_is_a_valid_job_spec_that_a_card_can_hold():
    assert set(TEMPLATES) == {"headlines", "currency", "stretch"}
    for spec in TEMPLATES.values():
        assert JobSpec.model_validate(spec.model_dump()) == spec


async def test_a_template_files_a_pending_card_never_a_job(dashboard):
    app, home, browser = dashboard
    async with browser() as client:
        start = (await client.get("/api/setup/jobs", headers=FETCH)).json()
        assert start["enabled"] is False and [item["id"] for item in start["templates"]] == ["headlines", "currency", "stretch"]
        refused = await client.post("/api/setup/jobs/draft", json={"template": "headlines"}, headers=JSON)
        assert refused.status_code == 409 and "Turn on scheduled jobs" in refused.json()["detail"]
        edit_config(home, lambda document: document.__setitem__("jobs", {"enabled": True}))
        assert (await client.get("/api/setup/jobs", headers=FETCH)).json()["enabled"] is True  # the file, before any restart
        made = await client.post("/api/setup/jobs/draft", json={"template": "headlines"}, headers=JSON)
        assert made.status_code == 200, made.text
        again = await client.post("/api/setup/jobs/draft", json={"template": "headlines"}, headers=JSON)
        assert again.json()["id"] == made.json()["id"]  # the same card, not a second one
        assert made.json()["href"] == "/app/waiting"
    pending = [row for row in await app.store.pending_proposals() if row["kind"] == "job"]
    assert [row["title"] for row in pending] == ["Weekday headlines"] and pending[0]["source"] == "setup"
    assert await app.store.list_jobs() == []  # approving is the owner's step


async def test_the_draft_route_checks_its_input_and_its_origin(dashboard):
    app, home, browser = dashboard
    edit_config(home, lambda document: document.__setitem__("jobs", {"enabled": True}))
    async with browser() as client:
        for template in ("nope", 5, None):
            assert (await client.post("/api/setup/jobs/draft", json={"template": template}, headers=JSON)).status_code == 404
        assert (await client.post("/api/setup/jobs/draft", json={"template": "stretch"})).status_code == 403
        assert (await client.post("/api/setup/jobs/draft", json={"template": "stretch"}, headers={"Origin": "https://evil.example", "Content-Type": "application/json"})).status_code == 403
        anonymous = httpx.AsyncClient(transport=client._transport, base_url=ORIGIN)
        assert (await anonymous.post("/api/setup/jobs/draft", json={"template": "stretch"}, headers=JSON)).status_code == 403
    assert not [row for row in await app.store.pending_proposals() if row["kind"] == "job"]


async def test_the_checklist_lists_the_jobs_row(dashboard):
    app, home, browser = dashboard
    async with browser() as client:
        body = (await client.get("/api/setup", headers=FETCH)).json()
    row = next(item for item in body["rows"] if item["id"] == "jobs")
    assert row["tier"] == "optional" and row["set_up"] == "/app/setup/jobs" and row["status"] == "not_set_up"
    assert json.dumps(body).count(OR_KEY) == 0
