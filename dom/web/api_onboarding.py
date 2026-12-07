"""The running dashboard's half of onboarding: where setup stands once Dom has started (PR 3 adds the step routes)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from dom.onboarding.web import claim_state

router = APIRouter()
STATE = "/api/onboarding/state"
GUARDED_GETS = {STATE}


@router.get(STATE)
async def state(request: Request) -> dict:
    """The bot's name and whether it is claimed. The claim line is shown only to a dashboard on this machine
    (a token-only one), never behind Access."""
    dom, auth = request.app.state.dom, request.app.state.auth
    return claim_state(dom.config.home, dom.owner_id is not None, bot=dom.bot_username, show_code=auth.token_only)
