"""In groups the prompt leaves out Dom's older messages, behind a cut that moves only when the window trims or starts
fresh, so the cached prompt prefix holds still between."""

from datetime import timedelta

from test_cache_window import BASE, BUDGET, KEEP, measured, small
from tghelpers import FINAL, FRIEND, GROUP, OWNER, drain_dispatch, turn_requests

from dom import context_view
from dom import window as chat_window
from dom.models import StoredMessage
from dom.presence import parse_habits
from dom.window import estimate_tokens


def line(n, who="user", size=20, chat_id=GROUP, **more):
    dom = who == "dom"
    return StoredMessage(
        chat_id=str(chat_id), msg_id=n, sender_user_id=None if dom else FRIEND, sender_name="Dom" if dom else "Fran",
        role="assistant" if dom else "user", is_bot=dom, visibility_scope=f"chat:{chat_id}",
        text=more.pop("text", f"m{n} " + "x" * size), created_at=(BASE + timedelta(minutes=n)).isoformat(), **more,
    )


async def talk(app, first, last, size=20, chat_id=GROUP):
    """Messages `first` to `last`, a friend on the odd ids and Dom on the even ones."""
    for n in range(first, last + 1):
        await app.store.record_new_message(line(n, "dom" if n % 2 == 0 else "user", size, chat_id))


async def load(app, chat_id=GROUP):
    return await chat_window.load(app.store, chat_id, app.config)


def shown(window):
    return [m.msg_id for m in window.rows if not m.prompt_hidden]


def render(app, window, chat_id=GROUP):
    return app.store.render_chat_window(chat_id, window.rows)


async def test_a_group_prompt_keeps_everyone_else_and_only_doms_last_four(make_app):
    app = make_app()
    await talk(app, 1, 20)
    window = await load(app)
    assert shown(window) == [1, 3, 5, 7, 9, 11, 13, 14, 15, 16, 17, 18, 19, 20]
    assert [m.msg_id for m in window.rows] == list(range(1, 21))  # nothing leaves the window itself
    xml = render(app, window).xml
    assert 'id="12"' not in xml and "m12 " not in xml and 'id="14"' in xml and 'id="11"' in xml
    assert window.tokens == 6000 + sum(estimate_tokens(m) for m in window.rows if not m.prompt_hidden)


async def test_direct_messages_are_unchanged(make_app):
    app = make_app()
    for chat_id in (OWNER, FRIEND):
        await talk(app, 1, 20, chat_id=chat_id)
        window = await load(app, chat_id)
        assert shown(window) == list(range(1, 21))
        assert await app.store.kv_get(f"window:{chat_id}") is None  # no cut is kept for a DM


async def test_the_cut_holds_between_trims_so_the_prompt_prefix_does_not_move(make_app):
    app = make_app()
    await talk(app, 1, 20)
    first = render(app, await load(app))
    for last in range(21, 38):  # up to 12 of his messages visible: under the re-cut point
        await talk(app, last, last)
        window = await load(app)
        assert window.trim_seq == 0
        assert shown(window) == [1, 3, 5, 7, 9, 11, *range(13, last + 1)]  # what he says after the cut stays
        later = render(app, window)
        assert later.xml.startswith(first.xml[: first.cuts[-1]])  # every earlier line, byte for byte
        assert later.cuts[: len(first.cuts)] == first.cuts


async def test_too_many_of_his_own_lines_move_the_cut_without_dropping_anything(make_app):
    app = make_app()
    await talk(app, 1, 20)
    await load(app)
    await talk(app, 21, 38)  # his 13th visible message since the cut: past 3 x 4
    window = await load(app)
    assert window.trim_seq == 1  # counted as a trim, so the notes renew with the moved prefix
    assert [m.msg_id for m in window.rows] == list(range(1, 39))  # nothing dropped
    assert [m for m in shown(window) if m % 2 == 0] == [32, 34, 36, 38]
    await talk(app, 39, 39)
    assert (await load(app)).trim_seq == 1  # and it holds again


async def test_a_trim_moves_the_cut_up_to_doms_last_four_again(make_app):
    app = make_app()
    small(app)
    await measured(app)
    previous, trims = None, 0
    for n in range(1, 161):
        await talk(app, n, n, size=200)
        await app.store.advance_memory_cursor(GROUP, n)
        window = await load(app)
        hidden = {m.msg_id for m in window.rows if m.prompt_hidden}
        assert all(msg_id % 2 == 0 for msg_id in hidden)  # only ever his own
        assert window.tokens < BUDGET
        if previous is not None and window.trim_seq != previous.trim_seq:
            trims += 1
            own = [msg_id for msg_id in shown(window) if msg_id % 2 == 0]
            assert len(own) == 4
            if window.rows[0].msg_id != previous.rows[0].msg_id:  # a real trim; a re-cut alone drops nothing
                assert window.tokens <= KEEP
        elif previous is not None:
            assert hidden == {m.msg_id for m in previous.rows if m.prompt_hidden}
        previous = window
    assert trims >= 3


async def test_a_trim_that_only_needs_the_cut_to_move_drops_nothing(make_app):
    app = make_app()
    small(app)
    await measured(app)
    await talk(app, 1, 1)
    await load(app)
    for n in range(2, 16):  # Dom alone, long messages: past the budget once they are all counted
        await app.store.record_new_message(line(n, "dom", size=700))
    await app.store.advance_memory_cursor(GROUP, 15)
    window = await load(app)
    assert window.trim_seq == 1 and window.rows[0].msg_id == 1 and shown(window) == [1, 12, 13, 14, 15]
    assert window.tokens <= KEEP
    again = await load(app)
    assert again.trim_seq == 1 and shown(again) == shown(window)


async def test_a_blocked_trim_leaves_the_cut_where_it_was(make_app):
    app = make_app()
    small(app)
    await measured(app)
    await talk(app, 1, 10)
    before = shown(await load(app))
    await talk(app, 11, 80, size=200)
    window = await load(app)  # a trim is due, and the memory pass has read nothing
    assert window.blocked and window.trim_seq == 0 and shown(window) == [*before, *range(11, 81)]


async def test_a_fresh_start_resets_the_cut_and_its_undo_picks_it_again(make_app):
    app = make_app()
    await talk(app, 1, 20)
    assert 12 not in shown(await load(app))
    first_id = await app.store.record_chat_event(GROUP, "started fresh")
    await chat_window.start_fresh(app.store, GROUP, first_id, BASE.isoformat())
    window = await load(app)
    assert [m.role for m in window.rows] == ["event"] and not any(m.prompt_hidden for m in window.rows)
    await talk(app, 21, 34)
    window = await load(app)
    assert not any(m.prompt_hidden for m in window.rows)  # nothing hidden until the next trim
    assert await chat_window.undo_fresh(app.store, GROUP)
    window = await load(app)
    assert [msg_id for msg_id in shown(window) if msg_id and msg_id % 2 == 0] == [28, 30, 32, 34]


async def test_a_fresh_start_and_undo_reach_a_forum_topics_cut(make_app):
    app = make_app()
    for n in range(1, 21):
        await app.store.record_new_message(line(n, "dom" if n % 2 == 0 else "user", thread_id=7))

    async def topic():
        return await chat_window.load(app.store, GROUP, app.config, thread_id=7)

    before = shown(await topic())
    first_id = await app.store.record_chat_event(GROUP, "started fresh")
    await chat_window.start_fresh(app.store, GROUP, first_id, BASE.isoformat())
    assert not any(m.prompt_hidden for m in (await topic()).rows)
    await chat_window.undo_fresh(app.store, GROUP)
    assert [m for m in shown(await topic()) if m is not None] == before


async def test_a_reply_to_a_hidden_message_quotes_its_start(make_app):
    app = make_app()
    long = "the <ferry> theory\nagain " + "and again " * 20
    await app.store.record_new_message(line(1, "dom", text=long))
    await app.store.record_new_message(line(2, "dom", text="", media_json='{"kind": "sticker"}'))
    await talk(app, 3, 12)
    await app.store.record_new_message(line(13, reply_to_msg_id=1, text="what theory"))
    await app.store.record_new_message(line(14, reply_to_msg_id=2, text="ha"))
    await app.store.record_new_message(line(15, reply_to_msg_id=12, text="and this"))
    xml = render(app, await load(app)).xml
    quote = xml.split('<replying_to by="you">')[1].split("</replying_to>")[0]
    assert quote.startswith("the &lt;ferry&gt; theory again and again") and quote.endswith("…") and len(quote) < 100
    assert '<replying_to by="you">[sticker]</replying_to>ha</msg>' in xml
    assert 'reply_to="1"' in xml and 'id="1"' not in xml
    assert xml.count("<replying_to") == 2  # a reply to a message still shown needs no quote
    assert render(app, await load(app)).xml == xml


async def test_hidden_messages_are_still_searched_and_read_by_other_readers(make_app):
    app = make_app()
    await app.store.record_new_message(line(1, "dom", text="the lighthouse plan"))
    await talk(app, 2, 21)
    window = await load(app)
    assert 1 not in shown(window)
    assert [row["msg_id"] for row in await app.store.search_chat_history("lighthouse", str(GROUP))] == [1]
    assert "the lighthouse plan" in app.store.format_chat_window_xml(GROUP, window.rows)  # triage reads them all
    stored = await app.store.get_recent_chat_window(GROUP, 50)
    assert stored[0].msg_id == 1 and not any(m.prompt_hidden for m in stored)


async def test_zero_or_less_shows_everything_and_a_new_number_picks_a_new_cut(make_app):
    app = make_app()
    await talk(app, 1, 20)
    for off in (0, -1):
        app.config = app.config.model_copy(update={"group_own_history": off})
        assert shown(await load(app)) == list(range(1, 21))
    app.config = app.config.model_copy(update={"group_own_history": 2})
    assert [m for m in shown(await load(app)) if m % 2 == 0] == [18, 20]
    app.config = app.config.model_copy(update={"group_own_history": 6})
    assert [m for m in shown(await load(app)) if m % 2 == 0] == [10, 12, 14, 16, 18, 20]


async def test_measuring_and_the_dashboard_count_only_what_the_prompt_carries(make_app):
    app = make_app()
    await talk(app, 1, 20)
    peeked, _ = await chat_window.peek(app.store, GROUP, app.config)
    assert await app.store.kv_get(f"window:{GROUP}") is None  # a look saves no cut
    window = await load(app)
    assert shown(peeked) == shown(window) and peeked.tokens == window.tokens
    carried = sum(estimate_tokens(m) for m in window.rows if not m.prompt_hidden)
    await chat_window.measure(app.store, GROUP, window.rows, carried + 500)
    after, fixed = await chat_window.peek(app.store, GROUP, app.config)
    assert fixed == 500 and shown(after) == shown(window)  # measuring keeps the cut
    assert (await context_view._window(app, GROUP, None, None))["messages"] == len(shown(window))


async def test_a_group_turn_sends_the_model_only_doms_latest(make_app):
    app = make_app(contents=(FINAL,))
    await app.store.set_chat_auth_status(GROUP, "approved", title="The Group")
    await talk(app, 1, 21)
    await app.dispatch.presence.wake(GROUP, parse_habits(""))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    prompt = turn_requests(app)[0]["messages"][-1]["content"]
    window = prompt.split("<chat_window", 1)[1].split("</chat_window>", 1)[0]
    assert "m12 " not in window and "m14 " in window and "m1 " in window and "m21 " in window
