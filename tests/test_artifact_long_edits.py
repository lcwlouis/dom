"""A long private draft: one exact passage changes, the rest stays byte for byte, and an edit that can't fit says so early.

A turn has six tool rounds and a read returns 6,000 characters. All text is fictional."""
import json

import pytest

from dom import artifact_tool, artifacts, tracer, turn_log
from dom.agent import run_turn
from dom.artifact_tool import ARTIFACT_TOOL, NO_SAVE_LEFT, PASSAGE_READY, READ_LIMIT, REVISION_READY, REWRITE_LIMIT
from dom.tools import ArtifactRead
from test_agent import FINAL, Script, call, make_client, reply, tool_result
from test_artifact_journey import CREATE, capability, offered_tools, request_turn
from tghelpers import BOT_USER, FRIEND, OWNER, tg

DONE = reply(content=json.dumps(FINAL))
EDITOR = "Library → Artifacts"
OLD, NEW = "Day 40: ramen", "Day 40: 蕎麦 🍜"


def plan(length, *, at=None, passage=OLD):
    """Numbered lines cut to `length` characters, with one passage at `at` (default: well past the first part)."""
    text = "".join(f"line {n}: tea & toast <plain>\r\n" for n in range(length // 20))[:length]
    at = length // 2 if at is None else at
    return text[:at] + passage + text[at + len(passage):]


def read(offset=None, call_id="read"):
    return call("artifact", {"action": "read", **({} if offset is None else {"offset": offset})}, call_id)


def change(old, new, call_id="edit"):
    return call("revise_artifact", {"old_text": old, "new_text": new}, call_id)


def note(request):
    return request["messages"][-1]["content"]


def page(result):
    return json.loads(result.split("\n", 1)[1].rsplit("\n", 1)[0])


async def saved(app, key):
    current = (await artifacts.get(app.store, OWNER, key))["current_version"]
    return [(await artifacts.get(app.store, OWNER, key, n))["body"] for n in range(1, current + 1)]


@pytest.fixture
async def desk(make_app):
    """The app, the tool's handler, and a function that saves a draft and returns its ID and the next turn."""
    app = make_app()
    handler = await capability(app)

    async def draft(body, *, text="Change my draft", select=False):
        made = json.loads(await handler({**CREATE, "body": body}, await request_turn(app, 1)))
        assert made["saved"], made
        card = await artifacts.card_message(app.store, OWNER, made["id"], 1)
        return made["id"], await request_turn(app, 2, reply=card if select else None, text=text)

    return app, handler, draft


async def play(ctx, *responses):
    script = Script(*responses)
    await run_turn(make_client(script), [], [ARTIFACT_TOOL], ctx)
    assert not script.responses
    return script.requests


# ---- the reported failure -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("length", [30_001, 60_000])
async def test_one_passage_of_a_draft_too_long_to_read_through_is_saved(desk, length):
    app, _, draft = desk
    body = plan(length)
    assert len(body) == length and body.count(OLD) == 1
    key, ctx = await draft(body, select=True)
    at = body.index(OLD)
    first, second, third, last = await play(
        ctx, reply(tool_calls=[read()]), reply(tool_calls=[read(at)]), reply(tool_calls=[change(OLD, NEW)]), DONE)

    assert "revise_artifact" not in offered_tools(first)
    for request in (second, third):  # offered from the first part on, so no round goes to reading the rest
        tools = offered_tools(request)
        assert tools["revise_artifact"]["required"] == ["old_text", "new_text"] == list(tools["revise_artifact"]["properties"])
        assert "offset" in tools["artifact"]["properties"]
        assert PASSAGE_READY in note(request) and REVISION_READY not in note(request)
    assert page(tool_result(second))["length"] == length
    receipt = json.loads(tool_result(last))
    assert receipt["saved"] and receipt["version"] == 2 and receipt["card_confirmed"]
    assert "revise_artifact" not in offered_tools(last)  # one save per request
    assert await saved(app, key) == [body, body[:at] + NEW + body[at + len(OLD):]]


@pytest.mark.parametrize("length", [30_001, 60_000])
async def test_a_model_that_only_reads_on_is_told_early_and_ends_with_the_editor(desk, length):
    app, _, draft = desk
    key, ctx = await draft(body := plan(length))
    requests = await play(ctx, *[reply(tool_calls=[read(n * READ_LIMIT)]) for n in range(6)], DONE)
    assert len(requests) == 7 and "tools" not in requests[6]  # the step limit is the same
    assert all(EDITOR in note(request) and "stop reading" in note(request) for request in requests[1:6])
    assert NO_SAVE_LEFT in note(requests[6]) and "call revise_artifact" not in note(requests[6])
    assert await saved(app, key) == [body]


async def test_reading_every_part_of_a_very_long_draft_at_once_never_asks_for_its_whole_text(desk):
    app, _, draft = desk
    key, ctx = await draft(body := plan(60_000))
    rest = [read(n * READ_LIMIT, f"r{n}") for n in range(1, 10)]
    requests = await play(ctx, reply(tool_calls=[read()]), reply(tool_calls=rest), reply(tool_calls=[change(OLD, NEW)]), DONE)
    assert list(offered_tools(requests[2])["revise_artifact"]["properties"]) == ["old_text", "new_text"]
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]


async def test_the_longest_draft_that_fits_still_takes_a_full_replacement(desk):
    app, _, draft = desk
    key, ctx = await draft(body := plan(REWRITE_LIMIT))
    revised = body.replace(OLD, NEW)
    requests = await play(ctx, *[reply(tool_calls=[read(n * READ_LIMIT)]) for n in range(5)],
                          reply(tool_calls=[call("revise_artifact", {"body": revised})]), DONE)
    assert all("revise_artifact" not in offered_tools(request) for request in requests[:5])
    assert list(offered_tools(requests[5])["revise_artifact"]["properties"]) == ["body"]
    assert REVISION_READY in note(requests[5])
    assert await saved(app, key) == [body, revised]


async def test_rounds_already_spent_count_against_a_full_replacement(desk):
    """Listing first leaves 25,000 characters one round short."""
    app, _, draft = desk
    key, ctx = await draft(body := plan(25_000, at=10))
    requests = await play(ctx, reply(tool_calls=[call("artifact", {"action": "list"})]), reply(tool_calls=[read()]),
                          reply(tool_calls=[change(OLD, NEW)]), DONE)
    assert "old_text" in offered_tools(requests[2])["revise_artifact"]["properties"]
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]


async def test_a_full_read_in_the_last_round_does_not_invite_a_save_that_cannot_run(desk):
    app, _, draft = desk
    key, ctx = await draft(body := plan(REWRITE_LIMIT))
    requests = await play(ctx, reply(tool_calls=[call("artifact", {"action": "list"})]),
                          *[reply(tool_calls=[read(n * READ_LIMIT)]) for n in range(5)], DONE)
    assert "tools" not in requests[6] and NO_SAVE_LEFT in note(requests[6]) and REVISION_READY not in note(requests[6])
    assert await saved(app, key) == [body]


# ---- exact text ------------------------------------------------------------------------------------------------------

FAMILY, ACCENT = "👩‍👩‍👧", "cafe\u0301"  # one emoji of five characters, and an accent stored on its own


@pytest.mark.parametrize("new", ["蕎麦 & <tea>\r\n\t", "", FAMILY * 3])
async def test_everything_outside_the_passage_keeps_its_bytes(desk, new):
    app, handler, draft = desk
    old = f"{ACCENT} {FAMILY}\r\n  夕食: \\u003cramen\\u003e & \"tea\"\t"
    filler = f"雨☔ {FAMILY} caf\u00e9 \u00a0&amp; <b>  \r\n\n"
    whole = filler * (45_000 // len(filler))
    before, after = "\ufeff" + whole[:READ_LIMIT - 10], whole[READ_LIMIT - 10:] + "end \n\n"
    key, ctx = await draft(before + old + after)  # the passage starts in the first part and ends in the second
    edit = {"action": "revise", "base_version": 1, "old_text": old, "new_text": new}
    assert f"offset {len(before)}" in await handler({"action": "read"}, ctx) + await handler(edit, ctx)
    second = page(await handler({"action": "read", "offset": READ_LIMIT}, ctx))
    assert (before + old + after)[READ_LIMIT:].startswith(second["body"])
    for _ in range(2):  # the same call again returns the same save
        assert json.loads(await handler(edit, ctx))["version"] == 2
    original, changed = await saved(app, key)
    assert original.encode() == (before + old + after).encode()
    assert changed.encode() == before.encode() + new.encode() + after.encode()


async def test_text_that_only_looks_the_same_is_refused(desk):
    app, handler, draft = desk
    body = plan(40_000, at=100, passage=f"{ACCENT}  open\r\n")
    key, ctx = await draft(body)
    await handler({"action": "read"}, ctx)
    for near in ("caf\u00e9  open", f"{ACCENT} open", f"{ACCENT}  open\n", f"{ACCENT}  Open"):
        refused = await handler({"action": "revise", "base_version": 1, "old_text": near, "new_text": "shut"}, ctx)
        assert "not in this version" in refused and EDITOR in refused and "open" not in refused.casefold()
    assert await saved(app, key) == [body]


async def test_ambiguous_text_is_refused_until_it_names_one_place(desk):
    app, handler, draft = desk
    # The other copy is in a part this turn never read, so the model can't know of it.
    body = plan(60_000, at=100, passage="Dinner: ramen")
    body = body[:50_000] + "Dinner: ramen" + body[50_013:]
    key, ctx = await draft(body)
    around = body[90:113]
    requests = await play(ctx, reply(tool_calls=[read()]), reply(tool_calls=[change("Dinner: ramen", "Dinner: soba", "a")]),
                          reply(tool_calls=[change(around, around.replace("ramen", "soba"), "b")]), DONE)
    refused = tool_result(requests[2])
    assert "more than once" in refused and EDITOR in refused and "Dinner" not in refused
    assert await saved(app, key) == [body, body.replace("ramen", "soba", 1)]

    overlap = await request_turn(app, 3)
    other = json.loads(await handler({**CREATE, "title": "Overlap", "body": "x" * 40_000 + "aaa"}, overlap))
    ctx = await request_turn(app, 4, text="Change Overlap")
    await handler({"action": "read", "offset": 40_000}, ctx)
    edit = {"action": "revise", "base_version": 1, "old_text": "aa", "new_text": "b"}
    assert "more than once" in await handler(edit, ctx)  # the two copies share a letter
    assert len(await saved(app, other["id"])) == 1


async def test_repeating_an_ambiguous_change_stops_with_the_editor(desk):
    app, _, draft = desk
    key, ctx = await draft(body := plan(60_000))
    requests = await play(ctx, reply(tool_calls=[read()]),
                          *[reply(tool_calls=[change("tea & toast", f"try {n}", str(n))]) for n in range(3)], DONE)
    assert len(requests) == 5 and "tools" not in requests[4]
    assert NO_SAVE_LEFT in note(requests[4])
    assert await saved(app, key) == [body]


# ---- what a turn may change ------------------------------------------------------------------------------------------


async def test_a_passage_must_be_in_a_part_read_this_turn(desk):
    app, _, draft = desk
    key, ctx = await draft(body := plan(60_000, at=41_000))
    requests = await play(ctx, reply(tool_calls=[read()]), reply(tool_calls=[change(OLD, NEW, "guess")]),
                          reply(tool_calls=[read(41_000)]), reply(tool_calls=[change(OLD, NEW)]), DONE)
    assert "Read from offset 41000 first" in tool_result(requests[2]) and OLD not in tool_result(requests[2])
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]

    # A later request starts with nothing read, and nothing is offered until it reads.
    handler = ARTIFACT_TOOL.handler
    later = await request_turn(app, 3)
    edit = {"action": "revise", "base_version": 2, "old_text": NEW, "new_text": OLD}
    assert await artifact_tool.revision_target(later, 6) is None
    assert "not read this turn" in await handler(edit, later)
    assert len(await saved(app, key)) == 2


async def test_a_partial_read_never_allows_a_full_replacement(desk):
    app, handler, draft = desk
    key, ctx = await draft(body := plan(60_000))
    requests = await play(ctx, reply(tool_calls=[read()]), reply(tool_calls=[read(54_000)]),
                          reply(tool_calls=[call("revise_artifact", {"body": "short"})]), DONE)
    assert tool_result(requests[3]).endswith("exactly two fields, old_text and new_text.")
    direct = {"action": "revise", "base_version": 1, "body": "short"}
    refused = await handler(direct, ctx)
    assert "too long to rewrite" in refused and "old_text and new_text" in refused and EDITOR in refused
    for part in range(10):
        await handler({"action": "read", "offset": part * READ_LIMIT}, ctx)
    assert await handler(direct, ctx) == refused  # a passage is all that was offered, however much is read
    assert await saved(app, key) == [body]


@pytest.mark.parametrize("name", ["revise_artifact", "artifact"])
@pytest.mark.parametrize("length", [3_000, 10_000, 25_000, 60_000])
async def test_a_replacement_written_before_its_reads_came_back_is_refused(desk, name, length):
    """One response reads everything left and replaces the whole draft, so its text can only be a guess."""
    app, _, draft = desk
    key, ctx = await draft(body := plan(length))
    guess = {"body": "guess"} if name == "revise_artifact" else {"action": "revise", "base_version": 1, "body": "guess"}
    listed, started = reply(tool_calls=[call("artifact", {"action": "list"})]), reply(tool_calls=[read()])
    for lead in ([], [started], [listed, started]):  # at 25,000 the last one leaves only a passage on offer
        if lead and length <= READ_LIMIT:
            continue  # the first read already is the whole draft
        ctx.artifact_reads.clear()
        rest = [read(at, f"r{at}") for at in range(0, length, READ_LIMIT)]
        requests = await play(ctx, *lead, reply(tool_calls=[*rest, call(name, guess, "guess")]), DONE)
        result = next(m["content"] for m in requests[-1]["messages"] if m.get("tool_call_id") == "guess")
        assert result.startswith(("error:", "tool not available")), (len(lead), result)
        assert "guess" not in result
        assert await saved(app, key) == [body]

    # The reads did count. Now that the model has them, the same kind of call is its own decision.
    ctx.artifact_reads.clear()
    edit = change(OLD, NEW) if length > REWRITE_LIMIT else call("revise_artifact", {"body": body.replace(OLD, NEW)})
    await play(ctx, reply(tool_calls=rest), reply(tool_calls=[edit]), DONE)
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]


@pytest.mark.parametrize("name", ["revise_artifact", "artifact"])
async def test_a_passage_read_in_the_same_response_is_still_unseen(desk, name):
    app, _, draft = desk
    key, ctx = await draft(body := plan(60_000))
    args = {"old_text": OLD, "new_text": NEW}
    if name == "artifact":
        args.update(action="revise", base_version=1)
    requests = await play(ctx, reply(tool_calls=[read()]),
                          reply(tool_calls=[read(30_000, "later"), call(name, args, "guess")]), DONE)
    assert "not read this turn" in tool_result(requests[2])
    assert await saved(app, key) == [body]
    # Once the model has seen the result, the exact same change is safe.
    await play(ctx, reply(tool_calls=[call(name, args, "seen")]), DONE)
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]


async def test_a_replacement_must_name_the_version_that_was_read_before_it(desk):
    """The dashboard saves v2. One response reads it and replaces it, with text written from v1."""
    app, _, draft = desk
    key, ctx = await draft(body := plan(3_000))
    script = Script(reply(tool_calls=[read()]), reply(tool_calls=[
        read(call_id="again"), call("artifact", {"action": "revise", "base_version": 2, "body": "from v1"}, "late")]), DONE)
    client = make_client(script)
    complete = client.complete

    async def edited_meanwhile(messages, tools, **kwargs):
        if len(script.requests) == 1:
            await artifacts.revise(app.store, OWNER, key, 1, "from the dashboard", "dashboard", "owner")
        return await complete(messages, tools, **kwargs)

    client.complete = edited_meanwhile
    await run_turn(client, [], [ARTIFACT_TOOL], ctx)
    assert "not fully read before" in tool_result(script.requests[2])
    assert await saved(app, key) == [body, "from the dashboard"]


async def test_parts_read_in_any_order_join_for_a_passage(desk):
    """A full replacement still counts only what was read in turn from the start."""
    app, handler, draft = desk
    at = 2 * READ_LIMIT - 5  # across the second and third parts
    key, ctx = await draft(body := plan(40_000, at=at))
    pair, edit = (key, 1), {"action": "revise", "base_version": 1, "old_text": OLD, "new_text": NEW}
    await handler({"action": "read", "offset": 2 * READ_LIMIT}, ctx)
    assert f"offset {at}" in await handler(edit, ctx)
    await handler({"action": "read", "offset": 5 * READ_LIMIT}, ctx)
    await handler({"action": "read", "offset": READ_LIMIT}, ctx)
    assert ctx.artifact_reads == {pair: ArtifactRead(0, ((READ_LIMIT, 3 * READ_LIMIT), (5 * READ_LIMIT, 6 * READ_LIMIT)))}
    await handler({"action": "read"}, ctx)
    assert ctx.artifact_reads[pair].prefix == READ_LIMIT and ctx.artifact_reads[pair].ranges[0] == (0, 3 * READ_LIMIT)
    assert json.loads(await handler(edit, ctx))["version"] == 2
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]


async def test_a_version_that_moved_is_never_overwritten(desk):
    app, handler, draft = desk
    key, ctx = await draft(body := plan(40_000, at=50), select=True)
    script = Script(reply(tool_calls=[read()]), reply(tool_calls=[change(OLD, NEW)]), DONE)
    client = make_client(script)
    complete = client.complete
    dashboard = body.replace("line 1:", "line one:", 1)  # the passage itself is still there

    async def edited_meanwhile(messages, tools, **kwargs):
        if len(script.requests) == 1:
            await artifacts.revise(app.store, OWNER, key, 1, dashboard, "dashboard", "owner")
        return await complete(messages, tools, **kwargs)

    client.complete = edited_meanwhile
    await run_turn(client, [], [ARTIFACT_TOOL], ctx)
    assert "revise_artifact" in offered_tools(script.requests[1])
    assert "newer version" in tool_result(script.requests[2])
    assert "revise_artifact" not in offered_tools(script.requests[2])
    assert await saved(app, key) == [body, dashboard]

    # The v1 card is stale from the start, so its text can be read but not changed.
    stale = await request_turn(app, 3, reply=await artifacts.card_message(app.store, OWNER, key, 1))
    await handler({"action": "read"}, stale)
    assert await artifact_tool.revision_target(stale, 5) is None
    assert "newer version" in await handler({"action": "revise", "base_version": 1, "old_text": OLD, "new_text": NEW}, stale)
    assert await saved(app, key) == [body, dashboard]


async def test_only_the_owner_in_the_drafts_own_thread_can_change_it(desk):
    from dataclasses import replace

    app, handler, draft = desk
    key, ctx = await draft(body := plan(40_000, at=50))
    await handler({"action": "read"}, ctx)
    edit = {"action": "revise", "id": key, "base_version": 1, "old_text": OLD, "new_text": NEW}
    elsewhere = await request_turn(app, 3, thread=75)
    elsewhere.artifact_reads.update(ctx.artifact_reads)
    for bad in (elsewhere, replace(ctx, sender_id=FRIEND), replace(ctx, scope="friend_dm"), replace(ctx, scheduled_job=True),
                replace(ctx, owner_texts_unread=False), replace(ctx, reply_turn=False)):
        assert await artifact_tool.revision_target(bad, 5) is None
        assert (await handler(edit, bad)).startswith("error:")
    assert await saved(app, key) == [body]


async def test_two_passages_in_one_response_save_once(desk):
    app, _, draft = desk
    key, ctx = await draft(body := plan(40_000, at=50))
    requests = await play(ctx, reply(tool_calls=[read()]),
                          reply(tool_calls=[change(OLD, NEW, "one"), change("line 0:", "line zero:", "two")]),
                          reply(tool_calls=[read(call_id="again")]), DONE)
    results = {m["tool_call_id"]: m["content"] for m in requests[2]["messages"] if m["role"] == "tool"}
    assert json.loads(results["one"])["version"] == 2 and results["two"].startswith("error:")
    assert page(tool_result(requests[3]))["version"] == 2
    assert all("revise_artifact" not in offered_tools(request) for request in requests[2:])  # not even once v2 is read
    another = {"action": "revise", "base_version": 2, "old_text": "line 0:", "new_text": "line zero:"}
    assert (await ARTIFACT_TOOL.handler(another, ctx)).startswith("error:")
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]
    assert len(app.bot.of("send")) == 2  # one card for each version


async def test_no_other_field_comes_with_a_passage(desk):
    app, handler, draft = desk
    key, ctx = await draft(body := plan(40_000, at=50))
    await handler({"action": "read"}, ctx)
    target = await artifact_tool.revision_target(ctx, 5)
    wrong = [{"old_text": OLD}, {"new_text": NEW}, {"offset": 0}, {},
             *({"old_text": OLD, "new_text": NEW, **extra} for extra in (
                 {"body": "Private words"}, {"id": key}, {"base_version": 1}, {"title": "Private words"}, {"Private words": 1}))]
    for args in wrong:
        pinned = target.pinned(call("revise_artifact", args))["function"]
        assert pinned["name"] == "artifact" and "Private words" not in pinned["arguments"]
        refused = await handler(json.loads(pinned["arguments"]), ctx)
        assert refused.startswith(artifact_tool.ARGUMENT_ERROR)
        assert refused.endswith("exactly two fields, old_text and new_text.") and "Private words" not in refused
    edit = {"action": "revise", "base_version": 1, "old_text": OLD, "new_text": NEW}
    for args, why in (({"new_text": OLD}, "nothing to save"), ({"old_text": " \n"}, "copied from the draft"),
                      ({"old_text": 7}, "copied from the draft"), ({"new_text": None}, "copied from the draft"),
                      ({"body": "x"}, "Remove or correct: body."), ({"refused": "Private words"}, "This call saved nothing."),
                      ({"refused": ["Private words"]}, "This call saved nothing.")):
        refused = await handler({**edit, **args}, ctx)
        assert refused.startswith("error:") and why in refused and "Private words" not in refused
    assert await saved(app, key) == [body]


async def test_the_whole_result_is_checked_for_credentials_and_size(desk):
    app, handler, draft = desk
    # Neither the saved text nor the new text is a credential. Only the two together are.
    key, ctx = await draft(body := plan(40_000, at=50, passage="https://HERE@example.org "))
    await handler({"action": "read"}, ctx)
    edit = {"action": "revise", "base_version": 1, "old_text": "HERE", "new_text": "user:fictional"}
    assert "credentials" in await handler(edit, ctx)
    # Under the limit in characters, over it in bytes.
    assert "131072 bytes" in await handler({**edit, "new_text": "雨" * 31_000}, ctx)
    assert await saved(app, key) == [body]


# ---- privacy and the whole path --------------------------------------------------------------------------------------


async def test_neither_traces_nor_logs_keep_a_passage(desk, caplog):
    _, _, draft = desk
    secret = "Aunt Marisol's surprise"
    _, ctx = await draft(plan(40_000, at=50, passage=secret))
    trace = turn_log.TurnTrace()
    token = turn_log._current.set(trace)
    try:
        with caplog.at_level("DEBUG", logger="dom"):
            await play(ctx, reply(tool_calls=[read()]), reply(tool_calls=[change("Marisol", "Marisol", "same")]),
                       reply(tool_calls=[change(f"{secret}!", "Marisol", "missing")]),
                       reply(tool_calls=[change(secret, "Marisol's day", "good")]), DONE)
    finally:
        turn_log._current.reset(token)
    assert {event["name"] for event in trace.events if event["type"] == "tool"} == {"artifact"}  # no new name to protect
    assert "Marisol" not in json.dumps(tracer.encode(trace, tracer.Secrets()))
    assert "tool artifact refused" in caplog.text and "Marisol" not in caplog.text


async def test_a_card_reply_changes_a_long_draft_and_confirms_it(desk):
    from dom.presence import parse_habits
    from test_dispatch import deliver

    app, _, draft = desk
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    key, _ = await draft(body := plan(60_000, at=45_000))
    card = await artifacts.card_message(app.store, OWNER, key, 1)
    script = Script(reply(tool_calls=[read()]), reply(tool_calls=[read(42_000)]), reply(tool_calls=[change(OLD, NEW)]),
                    reply('{"bubbles":[{"text":"Updated the artifact. Day 40 is soba now."}]}'))
    app.client = make_client(script)
    message = tg(chat_id=OWNER, sender=app.bot_id, msg_id=card, text="Rain walk · v1")
    await deliver(app, 13, chat_id=OWNER, sender=OWNER, text="Make the Day 40 dinner soba.",
                  reply_to=message.model_copy(update={"from_user": BOT_USER}))
    assert not script.responses
    assert await saved(app, key) == [body, body.replace(OLD, NEW)]
    assert await artifacts.card_message(app.store, OWNER, key, 2)
    assert app.bot.of("send")[-1][2] == "Updated the artifact. Day 40 is soba now."


async def test_a_long_draft_that_needs_a_wider_change_gets_the_editor_after_one_read(desk):
    from dom.presence import parse_habits
    from test_dispatch import deliver

    app, _, draft = desk
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    key, _ = await draft(body := plan(60_000))
    answer = "Nothing was saved. It is too long for me to rewrite here, but you can edit it in Library → Artifacts."
    script = Script(reply(tool_calls=[read()]), reply(json.dumps({"bubbles": [{"text": answer}]})))
    app.client = make_client(script)
    await deliver(app, 13, chat_id=OWNER, sender=OWNER, text="Translate my whole draft into French.")
    assert not script.responses and PASSAGE_READY in note(script.requests[1])
    assert app.bot.of("send")[-1][2] == answer
    assert await saved(app, key) == [body]
