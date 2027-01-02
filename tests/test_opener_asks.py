"""Openers under Ask first (K2 design §2.2, §3.2, §3.4, §4, §5, §9.1): Dom drafts the opener, the owner gets a card,
and it goes out only on their Approve, within 2 hours and before anyone writes there."""

from __future__ import annotations

import asyncio
import json

import pytest

from dom import guard
from dom.config import AskFirstConfig, OpenersConfig
from dom.models import StoredMessage
from dom.review import CHANGED, SERVER
from dom.telegram.handlers import handle_callback
from test_cross_chat import draft, process_ready
from test_openers import Draw, group_permissions, ready_chat, usual_hour
from test_owner_controls import callback
from tghelpers import FINAL, FRIEND, GROUP, OWNER, ref, rev

TITLE = "Board game night"
TWO = json.dumps({"bubbles": [{"text": "did anyone finish that campaign?"}, {"text": "i need to know"}]})


def levels(app, *, groups: str = "ask", friends: str = "off", flag: bool = True) -> None:
    app.config = app.config.model_copy(update={
        "openers": OpenersConfig(groups=groups == "allow", friends=friends == "allow"),
        "ask_first": AskFirstConfig(enabled=flag, openers_groups=groups == "ask", openers_friends=friends == "ask"),
    })


async def asking(make_app, monkeypatch, *, contents=(FINAL,), groups="ask", friends="off"):
    app = make_app(contents=contents)
    levels(app, groups=groups, friends=friends)
    app.dispatch.openers.rng = Draw(0)
    group_permissions(app, monkeypatch)
    await ready_chat(app, GROUP)
    await app.store.set_chat_auth_status(GROUP, "approved", title=TITLE)
    return app


async def tick(app) -> None:
    await app.dispatch.openers.maybe(app.dispatch.now())


async def say(app, chat_id, msg_id) -> None:
    """Someone writes in `chat_id`."""
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat_id), msg_id=msg_id, role="user", is_bot=False, sender_user_id=FRIEND,
        visibility_scope=app.store.visibility_for(chat_id), text="new here", created_at=app.dispatch.now().isoformat(),
    ))


async def the_card(app) -> dict:
    [card] = [row for row in await app.proposals.pending() if json.loads(row["body_json"]).get("opener")]
    return card


def day(app) -> str:
    return app.dispatch.openers._day(app.dispatch.now())


# ---- filing ----------------------------------------------------------------------------------------------------


async def test_ask_first_files_a_card_and_sends_nothing_to_the_group(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch, contents=(TWO,))
    await tick(app)
    assert app.bot.of("send", GROUP) == []
    card = await the_card(app)
    body = json.loads(card["body_json"])
    assert card["title"] == f'Start a conversation in "{TITLE}"'
    assert body["text"] == "did anyone finish that campaign?\n\ni need to know"  # bubbles joined with blank lines
    assert body["opener"] == {"scope": "group", "anchor_msg_id": 100, "quiet_hours": 3}
    assert body["source_chat_id"] == OWNER and body["target_chat_id"] == GROUP
    [item] = await app.store.cross_chat_items()
    assert item["status"] == "awaiting_approval" and item["text"] == body["text"]

    await process_ready(app)
    [shown] = app.bot.of("send", OWNER)
    assert shown[2] == (
        f'💬 Start a conversation in "{TITLE}"\n\ndid anyone finish that campaign?\n\ni need to know\n\n'
        "Quiet there for 3 h\nLeak check off · Expires in 2 h\nGoes out only if nobody writes there first."
    )
    buttons = [b.callback_data for row in shown[3]["reply_markup"].inline_keyboard for b in row if b.callback_data]
    assert buttons[:2] == [f"prop:{verb}:{card['public_id']}:{card['revision']}" for verb in ("yes", "no")]
    assert app.bot.of("send", GROUP) == []


async def test_media_stickers_and_gifs_are_left_out_of_an_ask(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch, contents=(json.dumps({
        "bubbles": [{"text": "hey"}], "voice": "hello there", "sticker": "👋", "gif": "wave",
    }),))
    app.config = app.config.model_copy(update={"studio": app.config.studio.model_copy(update={"proactive": True})})
    asked = []
    compose = app.dispatch._compose_turn

    async def spy(*args, **kwargs):
        asked.append(kwargs["allow_media"])
        return await compose(*args, **kwargs)

    monkeypatch.setattr(app.dispatch, "_compose_turn", spy)
    await tick(app)
    assert asked == [False]
    assert json.loads((await the_card(app))["body_json"])["text"] == "hey"
    assert app.bot.of("send", GROUP) == [] and app.bot.of("sticker") == [] and app.bot.of("voice") == []


async def test_filing_uses_up_the_opener_and_the_days_budget_whatever_the_answer(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch, contents=(FINAL, FINAL))
    await tick(app)
    assert await app.store.kv_get(f"opener:last_msg_id:{GROUP}") == "100"
    assert await app.store.kv_get(f"opener:sent:{GROUP}") == f"{day(app)}/1"
    assert await app.store.kv_get("between_chats:started") == f"{day(app)}/1"
    card = await the_card(app)
    assert await app.proposals.decide(card["id"], False, revision=card["revision"]) == "Rejected"

    app.dispatch.now.advance(hours=3)
    await tick(app)  # nobody wrote since: no new ask, and the rejection freed nothing
    assert len(app.script.requests) == 1 and await app.proposals.pending() == []
    assert await app.store.kv_get(f"opener:sent:{GROUP}") == f"{day(app)}/1"
    assert await app.store.kv_get("between_chats:started") == f"{day(app)}/1"


async def test_the_throttles_are_written_in_the_cards_own_transaction(make_app, monkeypatch):
    """A refused filing writes no throttle: they are one write with the card."""
    app = await asking(make_app, monkeypatch)

    def full(*args, **kwargs):
        raise ValueError("This content includes private notes.")

    monkeypatch.setattr(guard, "check_local_private_text", full)
    await tick(app)
    assert await app.store.cross_chat_items() == []
    assert await app.store.kv_get(f"opener:sent:{GROUP}") is None
    assert await app.store.kv_get("between_chats:started") is None
    # the attempt still counts
    assert await app.store.kv_get(f"opener:last_attempt:{GROUP}") == app.dispatch.now().isoformat()
    assert app.bot.of("send") == []


async def test_a_card_waits_once_across_chats_and_yields_to_the_owners_drafts(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch, contents=(FINAL, FINAL), friends="ask")
    await ready_chat(app, FRIEND)
    await tick(app)  # the group files its card
    await tick(app)  # the friend's opener is written, but one card already waits
    assert len(app.script.requests) == 2
    assert [json.loads(r["body_json"])["target_chat_id"] for r in await app.proposals.pending()] == [GROUP]
    assert await app.store.kv_get(f"opener:sent:{FRIEND}") is None
    assert await app.store.kv_get(f"opener:last_attempt:{FRIEND}") is not None
    # The opener card takes none of the three places the owner's own drafts have.
    for text in ("one", "two", "three"):
        assert (await draft(app, chat=GROUP, text=text)).startswith("Waiting")
    assert len(await app.proposals.pending()) == 4


async def test_an_opener_yields_when_the_owners_drafts_fill_the_places(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    for text in ("one", "two", "three"):
        assert (await draft(app, chat=GROUP, text=text)).startswith("Waiting")
    await tick(app)
    assert len(app.script.requests) == 1
    assert len(await app.proposals.pending()) == 3
    assert await app.store.kv_get(f"opener:sent:{GROUP}") is None


async def test_a_chat_no_longer_approved_files_nothing(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    compose = app.dispatch._compose_turn

    async def then_left(*args, **kwargs):
        actions = await compose(*args, **kwargs)
        await app.store.set_chat_auth_status(GROUP, "left")
        return actions

    monkeypatch.setattr(app.dispatch, "_compose_turn", then_left)
    await tick(app)
    assert await app.store.cross_chat_items() == [] and app.bot.of("send") == []
    assert await app.store.kv_get(f"opener:last_attempt:{GROUP}") is not None


@pytest.mark.parametrize("scope", ["group", "friend_dm"])
async def test_one_leak_check_per_opener_and_no_second_score(make_app, monkeypatch, scope):
    app = await asking(make_app, monkeypatch, groups="ask" if scope == "group" else "off",
                       friends="ask" if scope == "friend_dm" else "off")
    if scope == "friend_dm":
        await ready_chat(app, FRIEND)
    checks, scores = [], []
    verdict = app.dispatch._leak_verdict

    async def counted(*args, **kwargs):
        checks.append(args[1])
        return await verdict(*args, **kwargs)

    async def scored(*args, **kwargs):
        scores.append(args)
        return 0.0

    monkeypatch.setattr(app.dispatch, "_leak_verdict", counted)
    monkeypatch.setattr(guard, "chat_leak_score", scored)
    await tick(app)
    assert checks == [scope] and scores == []
    assert len(await app.proposals.pending()) == 1


async def test_a_held_leak_check_files_nothing(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)

    async def held(*args, **kwargs):
        return "held"

    monkeypatch.setattr(app.dispatch, "_leak_verdict", held)
    await tick(app)
    assert await app.store.cross_chat_items() == [] and await app.store.kv_get(f"opener:sent:{GROUP}") is None


@pytest.mark.parametrize(("verdict", "line"), [
    ("scored", "Leak check passed"), ("local", "Only the local leak check ran"), ("off", "Leak check off"),
])
async def test_the_card_says_which_leak_check_ran(make_app, monkeypatch, verdict, line):
    app = await asking(make_app, monkeypatch)

    async def checked(*args, **kwargs):
        return verdict

    monkeypatch.setattr(app.dispatch, "_leak_verdict", checked)
    await tick(app)
    await process_ready(app)
    [shown] = app.bot.of("send", OWNER)
    assert f"\n{line} · Expires in 2 h\n" in shown[2]


async def test_with_jev_down_the_card_never_says_the_leak_check_passed(make_app, monkeypatch):
    """Review of K2: with the leak check on but no answer from Jev, only the local backup check ran."""
    app = await asking(make_app, monkeypatch)
    app.config = app.config.model_copy(update={"leak_check": True})
    app.dispatch.jev = None
    await tick(app)
    assert json.loads((await the_card(app))["body_json"])["leak_check"] == "local"
    await process_ready(app)
    [shown] = app.bot.of("send", OWNER)
    assert "Only the local leak check ran" in shown[2] and "passed" not in shown[2]


@pytest.mark.parametrize(("level", "then"), [("ask", "ask"), ("allow", "allow"), ("allow", "ask"), ("allow", "off")])
async def test_no_tool_posts_in_the_chat_before_the_owner_approves(make_app, monkeypatch, level, then):
    """Review of K2: while Dom wrote an Ask first opener, share_plugin_page put a button in the group before any card,
    and it stayed whatever the owner decided. Under Allow the opener goes out anyway, so the button may too. The level
    is read when the tool runs: switched from Allow to Ask first or Off while the opener is written, nothing posts."""
    from dom.agent import ASKING_FIRST_REFUSAL
    from dom.config import PagesConfig
    from test_plugin_pages_serve import ORIGIN, approved
    from test_plugin_pages_share import MINI_APP, state_for

    from test_agent import call

    app = await asking(make_app, monkeypatch, groups=level)
    pages = PagesConfig(enabled=True, origin=ORIGIN, mini_app=MINI_APP)
    app.config = app.config.model_copy(update={"plugins": app.config.plugins.model_copy(update={"pages": pages})})
    await approved(app, monkeypatch)
    app.pages, _ = state_for(app)
    complete, steps = app.client.complete, []

    async def shares_first(*args, **kwargs):  # the opener's first step calls the tool, then it answers as scripted
        steps.append(1)
        if len(steps) == 1:
            levels(app, groups=then)  # the owner's switch, while the opener is written
            return {"role": "assistant", "content": None, "tool_calls": [call("share_plugin_page", {"plugin": "tally"})]}
        return await complete(*args, **kwargs)

    from dataclasses import replace

    from dom.plugins import tools as plugin_tools

    ran, share = [], plugin_tools.SHARE_PAGE_TOOL.handler

    async def counted(args, ctx):
        ran.append(args)
        return await share(args, ctx)

    monkeypatch.setattr(plugin_tools, "SHARE_PAGE_TOOL", replace(plugin_tools.SHARE_PAGE_TOOL, handler=counted))
    monkeypatch.setattr(app.client, "complete", shares_first)
    await tick(app)
    told = [m["content"] for r in app.script.requests[-1:] for m in r["messages"] if m.get("role") == "tool"]
    shares = await app.store.live_plugin_shares("2000-01-01T00:00:00+00:00")
    if then != "allow":
        assert ran == [] and told in ([ASKING_FIRST_REFUSAL], [])  # Off stops the turn before it answers again
        assert app.bot.of("send", GROUP) == [] and shares == []
        assert len(await app.proposals.pending()) == (1 if level == "ask" else 0)  # switched meanwhile: no opener
    else:
        assert told[0].startswith("Shared") and len(shares) == 1
        assert app.bot.of("send", GROUP)  # the button, and the opener


async def test_off_landing_while_the_card_is_written_files_nothing(make_app, monkeypatch):
    """Review of K2: Off between the opener's level check and the card's insert. The level is read again inside the
    card's transaction, so nothing is filed and nothing is used up; back to Ask first, nothing can be approved."""
    app = await asking(make_app, monkeypatch)
    create = app.store.create_cross_chat_card

    async def switched_off(*args, **kwargs):  # after every check the opener makes before filing
        levels(app, groups="off")
        return await create(*args, **kwargs)

    monkeypatch.setattr(app.store, "create_cross_chat_card", switched_off)
    await tick(app)
    assert await app.store.cross_chat_items() == [] and await app.proposals.pending() == []
    assert await app.store.kv_get(f"opener:sent:{GROUP}") is None
    assert await app.store.kv_get("between_chats:started") is None
    assert await app.store.kv_get(f"opener:last_msg_id:{GROUP}") is None


async def test_the_days_budget_is_read_inside_the_cards_transaction(make_app, monkeypatch):
    """Another opener took the day's last place while this one was written: this card is not filed."""
    app = await asking(make_app, monkeypatch)
    budget = app.config.between_chats.daily_budget
    create = app.store.create_cross_chat_card

    async def spent(*args, **kwargs):
        await app.store.kv_set("between_chats:started", f"{day(app)}/{budget}")
        return await create(*args, **kwargs)

    monkeypatch.setattr(app.store, "create_cross_chat_card", spent)
    await tick(app)
    assert await app.store.cross_chat_items() == []
    assert await app.store.kv_get("between_chats:started") == f"{day(app)}/{budget}"
    assert await app.store.kv_get(f"opener:sent:{GROUP}") is None


# ---- deciding and delivering -----------------------------------------------------------------------------------


async def test_approve_delivers_exactly_that_text_once_and_counts_nothing_again(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch, contents=(TWO,))
    await tick(app)
    await process_ready(app)
    card = await the_card(app)
    query = callback(app, OWNER, f"prop:yes:{ref(app, 'p', card['id'])}:{rev(app, card['id'])}")
    await handle_callback(app, query)
    await handle_callback(app, query)
    await process_ready(app)
    [sent] = app.bot.of("send", GROUP)
    assert sent[2] == "did anyone finish that campaign?\n\ni need to know"
    assert (await app.store.cross_chat_items())[0]["status"] == "sent"
    assert await app.store.kv_get(f"opener:sent:{GROUP}") == f"{day(app)}/1"
    assert await app.store.kv_get("between_chats:started") == f"{day(app)}/1"
    [message] = [m for m in await app.store.get_recent_chat_window(GROUP, 20) if m.role == "assistant"]
    # no new opener until someone answers
    assert await app.store.kv_get(f"opener:last_msg_id:{GROUP}") == str(message.msg_id)


async def test_a_stale_revision_changes_nothing(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    assert await app.proposals.decide(card["id"], True, revision="0" * 16) == CHANGED
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["status"] == "awaiting_approval"
    assert app.bot.of("send", GROUP) == []


async def test_reject_drops_it_and_nothing_is_sent(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    await app.proposals.decide(card["id"], False, revision=card["revision"])
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "refused"
    assert app.bot.of("send", GROUP) == []


async def test_a_message_after_the_anchor_drops_it_as_the_chat_moved_on(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    await say(app, GROUP, 101)
    assert await app.proposals.decide(card["id"], True, revision=card["revision"]) == "Approved"
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "the chat moved on"
    assert app.bot.of("send", GROUP) == []


async def test_switching_off_while_the_card_waits_drops_and_settles_it(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    await process_ready(app)
    card = await the_card(app)
    levels(app, groups="off")
    assert await app.dispatch.cross_chat.drop_waiting_openers("group") == 1
    [item] = await app.store.cross_chat_items()
    assert (item["status"], item["drop_reason"]) == ("dropped", "switched off")
    assert [b.text for call in app.bot.of("markup") for row in call[3].inline_keyboard for b in row] == [
        "Cancelled: switched off",
    ]
    assert await app.proposals.decide(card["id"], True, revision=card["revision"]) == "already handled"
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []


async def test_switching_the_other_scope_off_leaves_the_card(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    assert await app.dispatch.cross_chat.drop_waiting_openers("friend_dm") == 0
    assert (await app.store.cross_chat_items())[0]["status"] == "awaiting_approval"


async def test_off_between_approve_and_delivery_is_refused_at_the_send(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    assert await app.proposals.decide(card["id"], True, revision=card["revision"]) == "Approved"
    levels(app, groups="off")  # the level is read again at the send: Off refuses
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "switched off"
    assert app.bot.of("send", GROUP) == []


async def test_off_landing_during_the_last_check_before_the_send_is_refused(make_app, monkeypatch):
    """Review of K2: the level is read after the send's last awaited check, with nothing awaited between it and the
    send, so Off that lands while the chat's latest message is read still stops it."""
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    assert await app.proposals.decide(card["id"], True, revision=card["revision"]) == "Approved"
    latest = app.store.latest_chat_message

    async def switched_off_meanwhile(chat_id):
        found = await latest(chat_id)
        levels(app, groups="off")
        return found

    monkeypatch.setattr(app.store, "latest_chat_message", switched_off_meanwhile)
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "switched off"
    assert app.bot.of("send", GROUP) == []


async def test_turning_the_flag_off_after_approving_is_refused_at_the_send(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    await app.proposals.decide(card["id"], True, revision=card["revision"])
    levels(app, groups="ask", flag=False)
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "switched off"


async def test_ask_first_to_allow_sends_nothing_until_the_tap(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch, contents=(FINAL, FINAL))
    await tick(app)
    levels(app, groups="allow")
    await app.store.kv_set(f"opener:last_attempt:{GROUP}", "2000-01-01T00:00:00+00:00")  # past the spacing
    await tick(app)  # Allow now, but nobody wrote since the card's opener: no new opener either
    assert len(app.script.requests) == 1
    await process_ready(app)
    assert app.bot.of("send", GROUP) == []
    card = await the_card(app)
    await app.proposals.decide(card["id"], True, revision=card["revision"])
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", GROUP)] == ["hey"]


async def test_a_telegram_approval_racing_a_dashboard_approval_sends_once(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    query = callback(app, OWNER, f"prop:yes:{card['public_id']}:{card['revision']}")
    outcomes = await asyncio.gather(
        handle_callback(app, query), app.proposals.decide(card["id"], True, revision=card["revision"]),
    )
    assert outcomes[1] in ("Approved", "already handled")
    await process_ready(app)
    assert len(app.bot.of("send", GROUP)) == 1


# ---- expiry and restart ----------------------------------------------------------------------------------------


async def test_an_unanswered_card_expires_after_two_hours(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    await process_ready(app)
    card = await the_card(app)
    app.dispatch.now.advance(hours=2)
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "expired"
    assert await app.proposals.decide(card["id"], True, revision=card["revision"]) == "already handled"
    assert app.bot.of("send", GROUP) == []


async def test_a_waiting_card_survives_a_restart_and_delivers_after_it(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    await app.dispatch.cross_chat.reconcile()
    card = await the_card(app)
    assert (await app.store.cross_chat_items())[0]["status"] == "awaiting_approval"
    await app.proposals.decide(card["id"], True, revision=card["revision"])
    await process_ready(app)
    assert [call[2] for call in app.bot.of("send", GROUP)] == ["hey"]


async def test_a_send_interrupted_by_a_crash_is_dropped_and_never_sent_again(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    await app.proposals.decide(card["id"], True, revision=card["revision"])
    [item] = await app.store.cross_chat_items()
    at = app.dispatch.now().isoformat()
    assert await app.store.change_cross_chat(item["id"], "queued", "sending", at)  # the crash came mid-send
    await app.dispatch.cross_chat.reconcile()
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "may not have been sent"
    assert app.bot.of("send", GROUP) == []


async def test_a_card_past_its_lifetime_at_a_restart_is_dropped(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    app.dispatch.now.advance(hours=2, minutes=1)
    await app.dispatch.cross_chat.reconcile()
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "expired"


async def test_an_opener_body_can_never_be_filed_already_approved(make_app):
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title=TITLE)
    at = app.dispatch.now().isoformat()
    body = {"source_chat_id": OWNER, "target_chat_id": GROUP, "target_title": TITLE, "text": "hi", "reason": "r",
            "leak_score": None, "opener": {"scope": "group", "anchor_msg_id": 1, "quiet_hours": 3}}
    with pytest.raises(ValueError):
        await app.store.create_cross_chat_card(dict(body), at, at, auto_approved=True)
    with pytest.raises(ValueError):
        await app.store.create_cross_chat_card(dict(body), at, at, undo_seconds=30, auto_approved=True)
    assert await app.store.cross_chat_items() == []


async def test_an_opener_send_leaves_the_owners_daily_ten_alone(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    await app.proposals.decide(card["id"], True, revision=SERVER)
    await process_ready(app)
    start = app.dispatch.cross_chat.day_start(app.dispatch.now())
    assert app.store._cross_chat_send_count(start) == 0
    assert len(app.bot.of("send", GROUP)) == 1


async def test_an_opener_in_a_dead_chat_asks_once_until_someone_writes(make_app, monkeypatch):
    app = await asking(make_app, monkeypatch, contents=(FINAL, FINAL))
    await tick(app)
    card = await the_card(app)
    app.dispatch.now.advance(hours=2, minutes=1)
    await process_ready(app)  # expired unanswered
    app.dispatch.now.advance(days=1)
    await tick(app)
    assert len(app.script.requests) == 1
    await say(app, GROUP, 200)
    await app.store.mark_chat_read(GROUP, 200)
    app.dispatch.now.advance(hours=3)
    await usual_hour(app, GROUP, msg_id=200)  # and it is a natural moment again
    await tick(app)
    assert len(app.script.requests) == 2
    assert [json.loads(r["body_json"])["opener"]["anchor_msg_id"] for r in await app.proposals.pending()] == [200]
    assert card["id"] not in [r["id"] for r in await app.proposals.pending()]


async def test_a_cards_timestamps_are_its_lifetime_for_approval_and_delivery(make_app, monkeypatch):
    """An approval in the last minute whose delivery runs after the two hours is approved, then not sent."""
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    app.dispatch.now.advance(hours=1, minutes=59)
    assert await app.proposals.decide(card["id"], True, revision=card["revision"]) == "Approved"
    app.dispatch.now.advance(minutes=2)
    await process_ready(app)
    assert (await app.store.cross_chat_items())[0]["drop_reason"] == "expired"
    assert app.bot.of("send", GROUP) == []


async def test_the_waiting_page_marks_an_opener_card(make_app, monkeypatch, browser):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    async with browser(app) as client:
        [card] = (await client.get("/api/waiting")).json()["cards"]
    assert card["kind"] == "cross_chat" and card["text"] == "hey"
    assert card["opener"] == {"leak": "Leak check off", "leak_status": "off"}


@pytest.mark.parametrize(("leak_check", "expected_leak", "expected_status"), [
    ("scored", "Leak check passed", "scored"),
    ("local", "Only the local leak check ran", "local"),
    ("off", "Leak check off", "off"),
    (None, "Leak check not run", "unchecked"),
    ("unknown_mode", "Leak check not run", "unchecked"),
])
async def test_the_waiting_api_emits_typed_opener_leak_status(
    make_app, monkeypatch, browser, leak_check, expected_leak, expected_status,
):
    app = await asking(make_app, monkeypatch)
    await tick(app)
    card = await the_card(app)
    body = json.loads(card["body_json"])
    if leak_check is None:
        body.pop("leak_check", None)
    else:
        body["leak_check"] = leak_check
    app.store._conn.execute("UPDATE proposals SET body_json = ? WHERE id = ?", (json.dumps(body), card["id"]))
    async with browser(app) as client:
        [loaded] = (await client.get("/api/waiting")).json()["cards"]
    assert loaded["opener"] == {"leak": expected_leak, "leak_status": expected_status}
