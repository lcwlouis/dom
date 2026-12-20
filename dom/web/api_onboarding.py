"""The running dashboard's half of onboarding: the setup checklist (Settings → Setup), the wizard's steps for one module
and where first-run setup stands once Dom has started. The steps are the ones the terminal and setup mode run
(dom/onboarding); a step the browser may not run (the bot token) answers with the command to run on the host."""

from __future__ import annotations

import asyncio
import json
import os

from fastapi import APIRouter, HTTPException, Request

from dom.onboarding import status as setup_status, web as steps_web
from dom.onboarding.engine import SetupError
from dom.onboarding.steps.jobs import TEMPLATES, template_rows
from dom.web.login_page import read_body
from dom.web.model_settings import _CONFIG_WRITE

router = APIRouter()
STEPS, FIELDS, TEST, APPLY, STATE = (f"/api/onboarding/{name}" for name in ("steps", "fields", "test", "apply", "state"))
SETUP, SETUP_TEST, JOBS, JOBS_DRAFT = "/api/setup", "/api/setup/test", "/api/setup/jobs", "/api/setup/jobs/draft"
GUARDED_GETS = {STATE, STEPS, SETUP, JOBS}
JSON_POSTS = {FIELDS, TEST, APPLY, SETUP_TEST, JOBS_DRAFT}
MAX_BODY = 16384


def _ctx(request: Request):
    return steps_web.context(request.app.state.dom.config.home, "web", lambda _home: os.getpid())


async def _body(request: Request) -> dict:
    raw = await read_body(request, MAX_BODY)
    try:
        data = None if raw is None else ({} if not raw else json.loads(raw))
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(400, "Send a JSON object.")
    return data


def _refused(error: SetupError) -> HTTPException:
    if isinstance(error, steps_web.ProbeLimited):
        return HTTPException(429, str(error), headers={"Retry-After": str(error.wait)})
    return HTTPException(400, str(error))


@router.get(STATE)
async def state(request: Request) -> dict:
    """The bot's name and whether it is claimed. The claim line is shown only to a dashboard on this machine
    (a token-only one), never behind Access."""
    dom, auth = request.app.state.dom, request.app.state.auth
    return steps_web.claim_state(dom.config.home, dom.owner_id is not None, bot=dom.bot_username, show_code=auth.token_only)


@router.get(SETUP)
async def setup(request: Request, quick: bool = False) -> dict:
    return await asyncio.to_thread(setup_status.rows, _ctx(request), quick=quick)


@router.post(SETUP_TEST)
async def setup_test(request: Request) -> dict:
    module = (await _body(request)).get("module")
    try:
        return {"checks": await asyncio.to_thread(setup_status.online, _ctx(request), module if isinstance(module, str) else "")}
    except KeyError:
        raise HTTPException(404, "Unknown setup module.") from None


@router.get(STEPS)
async def steps(request: Request, module: str | None = None) -> dict:
    try:
        return steps_web.steps_json(_ctx(request), module)
    except SetupError as error:
        raise _refused(error) from None


@router.post(FIELDS)
async def fields(request: Request) -> dict:
    data = await _body(request)
    try:
        # off the loop: a newly typed place is looked up on the network, once
        return await asyncio.to_thread(steps_web.fields_json, _ctx(request), data.get("step"), data.get("values", {}))
    except SetupError as error:
        raise _refused(error) from None


@router.post(TEST)
async def test(request: Request) -> dict:
    data = await _body(request)
    try:
        return await steps_web.run_test(
            _ctx(request), data.get("step"), data.get("values", {}), offline=data.get("offline") is True, limit=steps_web.PROBES,
        )
    except SetupError as error:
        raise _refused(error) from None


@router.post(APPLY)
async def apply(request: Request) -> dict:
    """Test, then save. A change is on disk at once; most of it takes effect at the next start, so the answer says to
    restart (the dashboard's own Restart does it)."""
    data = await _body(request)
    try:
        async with _CONFIG_WRITE:
            result = await steps_web.run_apply(
                _ctx(request), data.get("step"), data.get("values", {}), confirmed=data.get("confirmed") is True,
                offline=data.get("offline") is True, threaded=True, limit=steps_web.PROBES,
            )
    except SetupError as error:
        raise _refused(error) from None
    if result["changed"]:
        setup_status.forget()
    return result | {"restart_needed": result["changed"] and data.get("step") not in steps_web.TAKES_EFFECT_AT_ONCE}


@router.get(JOBS)
async def jobs_start(request: Request) -> dict:
    """The starting points offered after Scheduled jobs is set up, and whether jobs are on."""
    return {"enabled": _ctx(request).config.jobs.enabled, "templates": template_rows()}


@router.post(JOBS_DRAFT)
async def jobs_draft(request: Request) -> dict:
    """File one starting point as a pending job card. Nothing runs until the owner previews and approves it in
    Waiting for you; this never creates a job."""
    dom = request.app.state.dom
    template = (await _body(request)).get("template")
    spec = TEMPLATES.get(template) if isinstance(template, str) else None
    if spec is None:
        raise HTTPException(404, "Unknown job template.")
    if not _ctx(request).config.jobs.enabled:  # the file, so a switch just saved counts before the restart
        raise HTTPException(409, "Turn on scheduled jobs first (Settings → Setup → Scheduled jobs).")
    try:
        proposal_id = await dom.proposals.create("job", spec.title, spec.model_dump(), "setup", notify=False)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    return {"id": await dom.store.public_id("p", proposal_id), "title": spec.title, "href": "/app/waiting"}
