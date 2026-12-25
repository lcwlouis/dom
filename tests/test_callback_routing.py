import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.types import User

from dom.guest_desktop import REVOKE_CALLBACK
from dom.memory_doctor import CALLBACK as DOCTOR_CALLBACK
from dom.started import CALLBACK as STARTED_CALLBACK
from dom.telegram.handlers import build_router, handle_callback

from test_owner_controls import callback
from tghelpers import GROUP, OWNER, tg

DOM = Path(__file__).resolve().parent.parent / "dom"


def callback_prefixes() -> set[str]:
    """Every `prefix:` the code puts into callback_data, so a new button can't be left unrouted."""
    found = set()
    for path in DOM.rglob("*.py"):
        text = path.read_text()
        found |= set(re.findall(r'callback_data=f?"([a-z0-9_]+):', text))
        found |= set(re.findall(r'f"([a-z0-9_]+):\{', text)) & {"preset", "presetset", "plugin", "prop", "rem", "desktop"}
    return found


async def test_every_button_prefix_reaches_the_callback_handler(make_app):
    # The tests call handle_callback directly; this goes through the real router and its filters,
    # which once dropped /preset and plugin buttons silently.
    app = make_app()
    handlers = build_router(app).callback_query.handlers
    prefixes = callback_prefixes()
    assert {"preset", "presetset", "plugin", "prop", "wake", "t3send", "t3cancel"} <= prefixes
    for data in sorted({f"{prefix}:1" for prefix in prefixes} | {"t3reconnect", "preset:all", "presetset:all:", "presetset:all:classic"}):
        query = callback(app, OWNER, data)
        accepted = [ok for handler in handlers for ok, _ in [await handler.check(query)]]
        assert any(accepted), f"no handler accepts {data} buttons"


# Every branch of handle_callback that answers only the owner's own tap in the owner DM. Each value draws an answer
# (a toast, or a call into the T3 bridge) from such a tap, so silence below means the tap was refused.
OWNER_DM_ONLY = [
    "pac:x", "escalation:keep:x", "t3send:1", "t3cancel:1", "t3reconnect:1", "t3update:1", "t3skip:1",
    "dperm:once:999:x", f"{REVOKE_CALLBACK}:revoke:123", "sreq:cancel:999", f"{DOCTOR_CALLBACK}:yes:999",
    f"{STARTED_CALLBACK}:good:999", "undo:cancel:999", "desktop:cancel:999", "notice:do:999", "own:cancel:999",
    "prop:yes:999", "plugin:delno:x", "skill:delno:x", "update:no:x", "rem:cancel:999",
]


@pytest.mark.parametrize("data", OWNER_DM_ONLY)
async def test_owner_dm_buttons_silently_refuse_every_other_tap(make_app, data):
    app = make_app()
    bridged = []

    async def bridge(*args):
        bridged.append(args)

    app.t3 = SimpleNamespace(callback=bridge)
    tap = callback(app, OWNER, data)
    refused = [
        callback(app, OWNER, data, message=tg(chat_id=GROUP, sender=OWNER, msg_id=77)),
        tap.model_copy(update={"from_user": User(id=OWNER, is_bot=True, first_name="X")}),
        tap.model_copy(update={"message": None}),
    ]
    for query in refused:
        await handle_callback(app, query)
        assert app.bot.calls == [] and bridged == []

    await handle_callback(app, tap)
    assert app.bot.of("answer")
