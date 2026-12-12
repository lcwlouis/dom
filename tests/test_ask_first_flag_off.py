"""With the rollout flag off, `[ask_first]` changes nothing (K2 design §9.2).

The same opener run, with every `[ask_first]` key set but the flag off, does exactly what it does with no table at
all: the same model calls, the same sends, the same throttles, and no card.
"""

from __future__ import annotations

import pytest

from dom.config import AskFirstConfig, OpenersConfig
from test_openers import Draw, group_permissions, ready_chat
from tghelpers import FRIEND, GROUP, OWNER

ALL_KEYS = AskFirstConfig(enabled=False, openers_groups=True, openers_friends=True)


async def run_openers(make_app, home, monkeypatch, switches: dict, ask_first: AskFirstConfig | None) -> dict:
    app = make_app(home=home)
    update = {"openers": OpenersConfig(**switches)}
    if ask_first is not None:
        update["ask_first"] = ask_first
    app.config = app.config.model_copy(update=update)
    openers = app.dispatch.openers
    openers.rng = Draw(0)
    group_permissions(app, monkeypatch)
    await ready_chat(app, GROUP)
    await ready_chat(app, FRIEND)
    now = app.dispatch.now
    for _ in range(3):
        await openers.maybe(now())
        now.advance(hours=3)
    keys = [f"{key}:{chat}" for key in ("opener:last_attempt", "opener:last_msg_id", "opener:sent") for chat in (GROUP, FRIEND)]
    return {
        "requests": len(app.script.requests),
        "sends": {chat: [call[2] for call in app.bot.of("send", chat)] for chat in (GROUP, FRIEND, OWNER)},
        "kv": {key: await app.store.kv_get(key) for key in [*keys, "between_chats:started"]},
        "cards": await app.store.cross_chat_items(),
        "proposals": await app.store.pending_proposals(),
    }


@pytest.mark.parametrize("switches", [
    {}, {"groups": True}, {"friends": True}, {"groups": True, "friends": True}, {"enabled": True, "groups": True},
])
async def test_ask_first_keys_with_the_flag_off_change_nothing(make_app, tmp_path, monkeypatch, switches):
    without = await run_openers(make_app, tmp_path / "without", monkeypatch, switches, None)
    with_keys = await run_openers(make_app, tmp_path / "with", monkeypatch, switches, ALL_KEYS)
    assert with_keys == without
    assert with_keys["cards"] == [] and with_keys["proposals"] == []
    for switch, chat in (("groups", GROUP), ("friends", FRIEND)):  # the run really opens where a switch is on
        assert bool(without["sends"][chat]) is bool(switches.get(switch))
