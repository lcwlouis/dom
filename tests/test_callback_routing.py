import re
from pathlib import Path

from dom.telegram.handlers import build_router

from test_owner_controls import callback
from tghelpers import OWNER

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
