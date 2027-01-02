import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError
from dom import llm, turn_log

from dom.actions import (
    REACTIONS, REQUESTED_ACTIONS, Actions, Bubble, asked_media, asks_for_media, promised_action, promised_media,
    requested_actions, without_promise,
)
from dom.agent import (
    NO_STICKER, NoFinalAnswer, TurnRepairState, malformed_shape, parse_actions, prompt_fingerprint, run_turn,
)
from dom.config import ModelEndpoint
from dom.home import Home
from dom.intent import TurnIntent
from dom.llm import ChatBudgetExhausted, ChatClient, FallbackClient
from dom.models import StoredMessage
from dom.preferred_name import NAME_REQUEST
from dom.stickers import shown_labels, without_labels
from dom.store import Store
from dom.style import REPEAT_REQUEST, RoomStyle, TurnStyle
from dom.tools import REMIND_REQUEST, REMIND_SEVERAL, Tool, TurnCtx, core_tools
from dom.usage import ModelCallSkipped
from dom.turn_ledger import UNSET_REMINDER

OWNER = 111
ENDPOINT = ModelEndpoint(base_url="https://llm.test/v1", model="test/model", api_key_env=None)
FINAL = {"no_response": False, "react": None, "bubbles": [{"text": "hey", "reply_to": None, "delete_after": None}]}


def reply(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return httpx.Response(200, json={"choices": [{"message": msg}]})


def call(name, args, call_id="c1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class Script:
    """Scripted OpenAI-compatible endpoint; records every request body."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        self.last_headers = request.headers
        return self.responses.pop(0)


def make_client(script, sleeps=None, api_key="k"):
    async def fake_sleep(seconds):
        if sleeps is not None:
            sleeps.append(seconds)

    http = httpx.AsyncClient(transport=httpx.MockTransport(script))
    return ChatClient(ENDPOINT, api_key, http, sleep=fake_sleep)


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path, owner_id=OWNER)
    home = Home(tmp_path)
    yield tmp_path, home, store
    store.close()


def tool_result(request):
    """The last tool message of a request body (a format reminder follows every tool result)."""
    return [m for m in request["messages"] if m["role"] == "tool"][-1]["content"]


def ctx_for(env, scope="group", chat_id=-1009, sender=222):
    _, home, store = env
    return TurnCtx(scope=scope, chat_id=chat_id, sender_id=sender, home=home, store=store, owner_id=OWNER)


async def test_draft_details_require_a_current_check_in_this_chat(env):
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL, PAGE_CAPABILITIES_TOOL

    tools = [PAGE_CAPABILITIES_TOOL, DRAFT_PLUGIN_TOOL]
    ctx = ctx_for(env, "owner_dm", OWNER, OWNER)
    ctx.page_preflight.needs = (OWNER, "group", "records", "none")
    ctx.page_preflight.request = ctx.request_key()
    ctx.page_preflight.expires = 0
    script = Script(*(reply(json.dumps(FINAL)) for _ in range(4)))
    client = make_client(script)
    await run_turn(client, [], tools, ctx)
    ctx.page_preflight.expires = float("inf")
    ctx.page_preflight.needs = (OWNER + 1, "group", "records", "none")
    await run_turn(client, [], tools, ctx)
    ctx.page_preflight.needs = (OWNER, "group", "records", "none")
    await run_turn(client, [], tools, ctx)
    await run_turn(client, [], tools, ctx_for(env))
    expired, other, checked, group = script.requests
    assert expired["tools"] == other["tools"]
    assert "list_total" not in json.dumps(expired["tools"])
    assert "list_total" in json.dumps(checked["tools"])
    assert not group.get("tools")


async def test_tool_call_then_final_actions(env):
    _, _, store = env
    await store.record_new_message(StoredMessage(
        chat_id="-1009", msg_id=1, text="banana bread", visibility_scope="chat:-1009",
        created_at="2026-11-18T10:00:00+00:00"))
    script = Script(
        reply(tool_calls=[call("search", {"query": "banana"})]),
        reply(content=json.dumps(FINAL)),
    )
    actions = await run_turn(make_client(script), [{"role": "user", "content": "hi"}], core_tools(), ctx_for(env))
    assert actions == Actions(bubbles=[Bubble(text="hey")])
    second = script.requests[1]["messages"]
    assert second[-2]["role"] == "tool" and second[-2]["tool_call_id"] == "c1"
    assert "banana bread" in second[-2]["content"]
    assert second[-3]["tool_calls"][0]["id"] == "c1"
    assert script.requests[0]["model"] == "test/model"
    assert script.last_headers["authorization"] == "Bearer k"


@pytest.mark.parametrize("scope", ["owner_dm", "friend_dm", "group"])
async def test_replies_cannot_write_notes(env, scope):
    root, _, _ = env
    assert {t.name for t in core_tools()} == {
        "search", "remind", "skills_list", "skill_view", "skill_manage",
    }
    script = Script(
        reply(tool_calls=[call("memory", {"file": "MEMORY.md", "op": "add", "text": "pwned"})]),
        reply(content=json.dumps(FINAL)),
    )
    await run_turn(make_client(script), [], core_tools(), ctx_for(env, scope=scope, chat_id=OWNER, sender=OWNER))
    expected = {"search", "skills_list", "skill_view", "skill_manage"}
    if scope == "owner_dm":
        expected.add("remind")
    assert {t["function"]["name"] for t in script.requests[0]["tools"]} == expected
    assert tool_result(script.requests[1]) == "tool not available here"
    assert not (root / "memory").exists() and not (root / "private").exists()


async def test_two_malformed_finals_raise_instead_of_staying_quiet(env):
    script = Script(reply(content="sure thing, here is my answer!"), reply(content="still just prose"))
    with pytest.raises(NoFinalAnswer):
        await run_turn(make_client(script), [{"role": "user", "content": "hi"}], core_tools(), ctx_for(env))
    assert len(script.requests) == 2
    correction = script.requests[1]["messages"][-1]
    assert correction["role"] == "user" and "JSON" in correction["content"]


async def test_malformed_then_valid_is_accepted(env):
    script = Script(reply(content="oops"), reply(content=json.dumps(FINAL)))
    actions = await run_turn(make_client(script), [], core_tools(), ctx_for(env))
    assert actions.bubbles[0].text == "hey"


async def test_unoffered_tool_call_gets_error_result(env):
    seen = []

    async def handler(args, ctx):
        seen.append(args)
        return "ran"

    owner_only = Tool("desk", "owner only", {"type": "object", "properties": {}}, handler, {"owner_dm"})
    script = Script(reply(tool_calls=[call("desk", {})]), reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), [], [*core_tools(), owner_only], ctx_for(env, scope="group"))
    assert seen == []
    assert "desk" not in {t["function"]["name"] for t in script.requests[0]["tools"]}
    assert tool_result(script.requests[1]) == "tool not available here"


async def test_unknown_tool_and_bad_arguments_get_error_results(env):
    bad_args = {"id": "c2", "type": "function", "function": {"name": "search", "arguments": "{not json"}}
    script = Script(
        reply(tool_calls=[call("nope", {}, "c1"), bad_args]),
        reply(content=json.dumps(FINAL)),
    )
    await run_turn(make_client(script), [], core_tools(), ctx_for(env))
    tool_msgs = [m for m in script.requests[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2"]
    assert tool_msgs[0]["content"] == "tool not available here"
    assert "error" in tool_msgs[1]["content"].lower()


async def test_handler_exception_becomes_error_result(env):
    async def boom(args, ctx):
        raise RuntimeError("kaput")

    t = Tool("boom", "x", {"type": "object", "properties": {}}, boom, {"group"})
    script = Script(reply(tool_calls=[call("boom", {})]), reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), [], [t], ctx_for(env))
    assert "kaput" in tool_result(script.requests[1])


async def test_a_refused_tool_call_is_marked_in_the_turn_log_and_says_why_in_the_journal(env, caplog):
    from datetime import datetime, timezone


    async def refuse(args, ctx):
        return "error: give a short reason"

    _, _, store = env
    t = Tool("task_mode", "x", {"type": "object", "properties": {}}, refuse, {"group"})
    script = Script(reply(tool_calls=[call("task_mode", {})]), reply(content=json.dumps(FINAL)))
    caplog.set_level("INFO", logger="dom.agent")
    async with turn_log.capture(store, datetime(2026, 1, 1, tzinfo=timezone.utc), -1009, "group"):
        await run_turn(make_client(script), [], [t], ctx_for(env))
    [row] = await store.recent_turns()
    assert [step for step in json.loads(row["trace"]) if "@" not in step] == ["task_mode", "task_mode refused", "final"]
    assert "tool task_mode refused in chat -1009: give a short reason" in caplog.text


async def test_max_steps_exhausted_asks_for_the_final_answer_without_tools(env):
    script = Script(
        *[reply(tool_calls=[call("search", {"query": "x"})]) for _ in range(3)],
        reply(content=json.dumps(FINAL)),
    )
    actions = await run_turn(make_client(script), [], core_tools(), ctx_for(env), max_steps=3)
    assert actions.bubbles[0].text == "hey"
    assert all("tools" in request for request in script.requests[:3])
    assert "tools" not in script.requests[3]
    history = script.requests[3]["messages"]
    assert [msg["role"] for msg in history[-2:]] == ["tool", "user"]
    assert "Use another tool" not in history[-1]["content"]


async def test_the_same_refusal_three_times_ends_the_tool_loop_early(env):
    async def refuse(args, ctx):
        return "error: goal_id does not match any goal. Leave it out."

    t = Tool("remind", "x", {"type": "object", "properties": {}}, refuse, {"group"})
    script = Script(
        *[reply(tool_calls=[call("remind", {"goal_id": g})]) for g in ("auto", "none", "0")],
        reply(content=json.dumps(FINAL)),
    )
    actions = await run_turn(make_client(script), [], [t], ctx_for(env))  # six steps were available
    assert actions.bubbles[0].text == "hey" and len(script.requests) == 4
    assert "tools" not in script.requests[3]
    notes = [m["content"] for m in script.requests[3]["messages"] if m["role"] == "user"]
    assert any("refused the same way three times" in note for note in notes)


async def test_different_refusals_do_not_end_the_tool_loop(env):
    texts = iter(["error: one", "error: two", "error: three", "error: four"])

    async def refuse(args, ctx):
        return next(texts)

    t = Tool("remind", "x", {"type": "object", "properties": {}}, refuse, {"group"})
    script = Script(*[reply(tool_calls=[call("remind", {})]) for _ in range(4)], reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), [], [t], ctx_for(env))
    assert len(script.requests) == 5 and "tools" in script.requests[3]


async def test_max_steps_exhausted_and_no_final_answer_raises(env):
    script = Script(
        *[reply(tool_calls=[call("search", {"query": "x"})]) for _ in range(3)],
        reply(content="prose"),
    )
    with pytest.raises(NoFinalAnswer):
        await run_turn(make_client(script), [], core_tools(), ctx_for(env), max_steps=3)


async def test_search_scoping(env):
    _, _, store = env

    async def add(chat_id, msg_id, text):
        vis = store.visibility_for(chat_id)
        await store.record_new_message(StoredMessage(
            chat_id=str(chat_id), msg_id=msg_id, text=text, visibility_scope=vis,
            created_at="2026-11-18T10:00:00+00:00"))

    await add(-1009, 1, "banana in the group")
    await add(222, 1, "banana in a friend dm")
    await add(OWNER, 1, "banana in owner dm")
    search = next(t for t in core_tools() if t.name == "search")

    async def texts(**kw):
        out = json.loads(await search.handler({"query": "banana"}, ctx_for(env, **kw)))
        return sorted(r["text"] for r in out)

    assert await texts(scope="group", chat_id=-1009) == ["banana in the group"]
    assert await texts(scope="friend_dm", chat_id=222) == ["banana in a friend dm"]
    found = json.loads(await search.handler({"query": "banana"}, ctx_for(env, scope="owner_dm", chat_id=OWNER, sender=OWNER)))
    assert len([hit for hit in found if hit["kind"] == "chat"]) == 3


async def test_retries_on_429(env):
    sleeps = []
    script = Script(httpx.Response(429), httpx.Response(503), reply(content=json.dumps(FINAL)))
    client = make_client(script, sleeps)
    msg = await client.complete([{"role": "user", "content": "x"}], [])
    assert msg["content"] == json.dumps(FINAL)
    assert sleeps == [1, 3]
    assert len(script.requests) == 3
    assert "tools" not in script.requests[0]


async def test_gives_up_after_two_retries(env):
    script = Script(httpx.Response(500), httpx.Response(500), httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await make_client(script, []).complete([], [])
    assert len(script.requests) == 3


async def test_client_error_is_not_retried(env):
    script = Script(httpx.Response(401))
    with pytest.raises(httpx.HTTPStatusError):
        await make_client(script, []).complete([], [])
    assert len(script.requests) == 1


def test_extra_bubbles_from_the_model_join_the_last_one_instead_of_losing_the_reply():
    # A 4-day itinerary came back from the homelab model as 9 bubbles and was dropped as malformed.
    texts = [f"day {n}" for n in range(1, 10)]
    actions = parse_actions(json.dumps({"no_response": False, "bubbles": [{"text": t, "reply_to": None} for t in texts]}))
    assert [b.text for b in actions.bubbles] == [*texts[:3], "day 4\n\nday 5\n\nday 6\n\nday 7\n\nday 8\n\nday 9"]


def test_a_bubble_written_as_a_bare_string_is_read_as_its_text():
    # The homelab model wrote a desktop task report as {"bubbles": ["...", "..."]} and the report went out as plain text.
    actions = parse_actions(json.dumps({"no_response": False, "bubbles": ["oh no", {"text": "it ran out of steps"}]}))
    assert [b.text for b in actions.bubbles] == ["oh no", "it ran out of steps"]
    assert parse_actions(json.dumps({"bubbles": [""]})) is None


def test_extra_bubbles_fold_before_telegram_formats_the_merged_text():
    from dom.telegram.format import format_text

    actions = parse_actions(json.dumps({"bubbles": [{"text": "x" * 1500} for _ in range(6)]}))
    assert actions is not None
    assert len(actions.bubbles) == 4
    assert actions.bubbles[-1].text == "\n\n".join(["x" * 1500] * 3)
    assert len(format_text(actions.bubbles[-1].text)) == 2


def test_the_reply_format_tells_the_model_the_bubble_limit():
    from dom.prompt import FRAME

    assert "at most 4" in FRAME


def test_a_malformed_reply_is_described_by_its_shape_not_its_text():
    bad_bubble = json.dumps({"bubbles": [{"text": "secret plans", "delete_after": 999}]})
    shape = malformed_shape({"content": bad_bubble})
    assert shape.startswith("invalid actions (bubbles.0.delete_after:less_than_equal) keys=['bubbles']")
    assert "secret" not in shape
    assert malformed_shape({"content": "just prose"}) == "no JSON object in 10 chars"
    assert malformed_shape({"content": ""}) == "empty"
    assert malformed_shape(None) == "no reply"


def test_actions_validation_limits():
    Actions(bubbles=[Bubble(text="a")] * 4)
    with pytest.raises(ValidationError):
        Actions(bubbles=[Bubble(text="a")] * 5)
    with pytest.raises(ValidationError):
        Bubble(text="")
    assert Bubble(text="x" * 4097).text == "x" * 4097
    assert Bubble(text="😀" * 2049).text == "😀" * 2049
    for bad in (0.5, 31):
        with pytest.raises(ValidationError):
            Bubble(text="a", delete_after=bad)
    assert Bubble(text="a", delete_after=1).delete_after == 1
    assert Bubble(text="a", delete_after=30).delete_after == 30
    assert Actions().no_response is False and Actions().bubbles == []


async def _turn(env, *responses):
    _, _, store = env
    script = Script(*responses)
    actions = await run_turn(make_client(script), [{"role": "user", "content": "hi"}], core_tools(), ctx_for(env))
    return actions, script


@pytest.mark.parametrize("final", [
    {"answer": "x"},
    {},
    {"bubbles": [{"text": "hi"}], "extra": 1},
    {"bubbles": [{"text": "hi", "mood": "x"}]},
])
async def test_wrong_shaped_final_object_is_malformed(env, final):
    script = Script(reply(json.dumps(final)), reply(json.dumps(final)))
    with pytest.raises(NoFinalAnswer):
        await run_turn(make_client(script), [{"role": "user", "content": "hi"}], core_tools(), ctx_for(env))
    assert len(script.requests) == 2  # one correction, then give up


async def test_partial_final_object_is_accepted(env):
    actions, script = await _turn(env, reply(json.dumps({"bubbles": [{"text": "hi"}]})))
    assert [b.text for b in actions.bubbles] == ["hi"]
    assert len(script.requests) == 1


@pytest.mark.parametrize("bad_call", [
    {"id": "c1", "type": "function", "function": None},
    {"id": "c1", "type": "function"},
    {"id": "c1", "type": "function", "function": {"arguments": "{}"}},
    "not even an object",
])
async def test_malformed_tool_calls_never_raise(env, bad_call):
    actions, script = await _turn(env, reply(tool_calls=[bad_call]), reply(json.dumps(FINAL)))
    assert actions.bubbles[0].text == "hey"
    assert len(script.requests) == 2
    assert all("tool_calls" not in m for m in script.requests[1]["messages"])  # bad call kept out of history


async def test_malformed_tool_calls_twice_raise(env):
    bad = {"id": "c1", "type": "function", "function": None}
    with pytest.raises(NoFinalAnswer):
        await _turn(env, reply(tool_calls=[bad]), reply(tool_calls=[bad]))


# ---- the final answer is never silently dropped ---------------------------------------------

WRAPPED = "Sure, here you go:\n```json\n" + json.dumps(FINAL) + "\n```\nHope that helps!"
ASKED = [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize("text", [
    WRAPPED,
    "Here is my answer: " + json.dumps(FINAL),
    json.dumps(FINAL) + "\n</answer>",
])
def test_json_wrapped_in_prose_is_accepted(text):
    assert parse_actions(text) == Actions(bubbles=[Bubble(text="hey")])


def test_the_last_valid_object_is_the_answer():
    first = json.dumps({"bubbles": [{"text": "draft"}]})
    assert parse_actions(f"Draft: {first}\nFinal: {json.dumps(FINAL)}").bubbles[0].text == "hey"


@pytest.mark.parametrize("text", [
    "use {curly} braces and {} like this",
    'it said {"answer": "x"}',
    '{"bubbles": [{"text": "hi", "mood": "x"}]}',
    "",
    None,
])
def test_prose_without_an_actions_object_is_not_actions(text):
    assert parse_actions(text) is None


@pytest.mark.parametrize("text, bubbles", [
    ('{"bubbles":["hey","you ok?"]]', ["hey", "you ok?"]),
    ('```json\n{"bubbles": ["hey"]]\n```', ["hey"]),
])
def test_a_finished_answer_closed_with_the_wrong_bracket_is_read(text, bubbles):
    assert [bubble.text for bubble in parse_actions(text).bubbles] == bubbles


@pytest.mark.parametrize("text", [
    '{"bubbles":["hey"],"elsewhere":[["x"]]',  # more than the words: ask again
    '{"bubbles":["hey"],"private":[true]]',
    '{"bubbles":["hey","you o',  # cut off mid-sentence
    '{"bubbles":["hey"]]]',
    'use {"bubbles":["hey"]]',
])
def test_only_a_lone_finished_list_is_read_with_the_wrong_bracket(text):
    assert parse_actions(text) is None


async def test_json_inside_prose_needs_no_correction(env):
    script = Script(reply(content=WRAPPED))
    actions = await run_turn(make_client(script), ASKED, core_tools(), ctx_for(env))
    assert actions.bubbles[0].text == "hey"
    assert len(script.requests) == 1


async def test_the_correction_is_asked_without_tools(env):
    script = Script(reply(content="prose"), reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), ASKED, core_tools(), ctx_for(env))
    assert "tools" in script.requests[0] and "tools" not in script.requests[1]


async def test_the_correction_says_what_was_wrong_by_shape(env):
    script = Script(reply(content='{"bubbles": [{"text": "hi", "colour": "red"}]}'), reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), ASKED, core_tools(), ctx_for(env))
    correction = script.requests[1]["messages"][-1]["content"]
    assert "bubbles.0.colour:extra_forbidden" in correction and "hi" not in correction.split("What was wrong")[1]


async def test_a_tool_call_in_the_correction_is_not_run(env):
    ran = []

    async def handler(args, ctx):
        ran.append(args)
        return "ok"

    tool = Tool("probe", "probe", {"type": "object", "properties": {}}, handler, {"group"})
    primary = Script(reply(content="prose"), reply(tool_calls=[call("probe", {})]))
    fallback = Script(reply(content=json.dumps(FINAL)))
    client = FallbackClient(make_client(primary), make_client(fallback))
    actions = await run_turn(client, ASKED, [tool], ctx_for(env))
    assert actions.bubbles[0].text == "hey" and ran == []


async def test_two_malformed_finals_use_the_fallback_model_with_the_tool_results(env):
    primary = Script(
        reply(tool_calls=[call("search", {"query": "example"})]),
        reply(content="plain text after tool results"),
        reply(content="still plain text"),
    )
    fallback = Script(reply(content=json.dumps(FINAL)))
    client = FallbackClient(make_client(primary), make_client(fallback))
    actions = await run_turn(client, ASKED, core_tools(), ctx_for(env))
    assert actions.bubbles == [Bubble(text="hey")]
    assert len(primary.requests) == 3
    (request,) = fallback.requests
    assert "tools" not in request
    assert any(message["role"] == "tool" for message in request["messages"])
    contents = [message.get("content") for message in request["messages"]]
    assert "plain text after tool results" not in contents and "still plain text" not in contents
    last = request["messages"][-1]
    assert last["role"] == "user" and "JSON" in last["content"]


async def test_the_fallback_model_is_not_asked_when_the_correction_works(env):
    primary = Script(reply(content="prose"), reply(content=json.dumps(FINAL)))
    fallback = Script()
    client = FallbackClient(make_client(primary), make_client(fallback))
    await run_turn(client, ASKED, core_tools(), ctx_for(env))
    assert fallback.requests == []


async def test_nothing_usable_anywhere_is_logged_with_the_trace_and_raised(env, caplog):
    primary = Script(reply(content="prose"), reply(content="more prose"))
    fallback = Script(reply(content="fallback prose"))
    client = FallbackClient(make_client(primary), make_client(fallback))
    with caplog.at_level("WARNING", logger="dom.agent"), pytest.raises(NoFinalAnswer):
        await run_turn(client, ASKED, core_tools(), ctx_for(env))
    (record,) = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "[malformed malformed fallback:malformed]" in record.getMessage()
    assert "chat=-1009" in record.getMessage()


async def test_a_failing_fallback_model_ends_in_no_final_answer(env, caplog):
    primary = Script(reply(content="prose"), reply(content="more prose"))
    fallback = Script(httpx.Response(400, json={"error": "bad"}))
    client = FallbackClient(make_client(primary), make_client(fallback))
    with caplog.at_level("WARNING", logger="dom.agent"), pytest.raises(NoFinalAnswer):
        await run_turn(client, ASKED, core_tools(), ctx_for(env))
    assert "fallback:error" in caplog.text


async def test_no_fallback_configured_ends_in_no_final_answer(env):
    primary = Script(reply(content="prose"), reply(content="more prose"))
    with pytest.raises(NoFinalAnswer):
        await run_turn(FallbackClient(make_client(primary), None), ASKED, core_tools(), ctx_for(env))


# ---- reactions are limited to what Telegram allows ------------------------------------------

def test_reaction_list_matches_the_bot_api_list_in_aiogram():
    import inspect
    import re

    from aiogram.types import ReactionTypeEmoji

    choices = re.search(r"it can be one of (.*?)\.\"\"\"", inspect.getsource(ReactionTypeEmoji), re.DOTALL)[1]
    assert tuple(re.findall(r'"([^"]+)"', choices)) == REACTIONS
    assert len(REACTIONS) > 60


def test_every_allowed_reaction_is_kept():
    assert [Actions(react=emoji).react for emoji in REACTIONS] == list(REACTIONS)


@pytest.mark.parametrize("emoji", ["😏", "👍👍", "thumbs up", "", " ", 1, True, ["👍"], {"a": 1}])
def test_any_other_reaction_becomes_no_reaction_without_losing_the_bubbles(emoji):
    kept = Actions(react=emoji, bubbles=[Bubble(text="hey")])
    assert kept == Actions(bubbles=[Bubble(text="hey")])


@pytest.mark.parametrize("sent, kept", [("❤️", "❤"), ("⚡️", "⚡"), ("☃️", "☃"), ("✍️", "✍"), (" 👍 ", "👍")])
def test_a_reaction_with_a_variation_selector_or_spaces_is_normalised(sent, kept):
    assert Actions(react=sent).react == kept


def test_a_reaction_only_answer_with_a_disallowed_emoji_is_empty_actions_not_malformed():
    assert parse_actions('{"react": "😏"}') == Actions()


async def test_tool_results_are_followed_by_a_reminder_of_the_answer_format(env):
    # The homelab model usually forgot the JSON-only format once it had read tool results.
    script = Script(reply(tool_calls=[call("search", {"query": "x"})]), reply(content=json.dumps(FINAL)))
    await run_turn(make_client(script), ASKED, core_tools(), ctx_for(env))
    messages = script.requests[1]["messages"]
    assert messages[-2]["role"] == "tool"
    assert messages[-1]["role"] == "user" and "JSON" in messages[-1]["content"]
    assert [m["role"] for m in script.requests[0]["messages"]] == ["user"]


def test_the_prompt_fingerprint_moves_only_when_a_part_in_front_of_the_window_changes():
    def prompt(head, msgs):
        window = "".join(f'<msg id="{n}">hi</msg>' for n in msgs)
        return [{"role": "system", "content": "frame"}, {"role": "user", "content": f"{head}<chat_window>{window}</chat_window>"}]

    tools = [{"name": "a"}]
    before = prompt_fingerprint(prompt("notes", [1, 2]), tools)
    assert prompt_fingerprint(prompt("notes", [1, 2, 3]), tools) == before  # the window grew: the prefix holds
    assert before.endswith("window_from=1")
    moved = prompt_fingerprint(prompt("new notes", [1, 2]), tools)
    assert moved.split()[2] != before.split()[2] and moved.split()[:2] == before.split()[:2]
    assert prompt_fingerprint(prompt("notes", [1, 2]), [{"name": "b"}]).split()[0] != before.split()[0]


@pytest.mark.parametrize(
    ("name", "shape"),
    [("image", '"image": "<scene>"'), ("Selfie", '"image": "<scene>"'), ("send_photo", '"image": "<scene>"'),
     ("voice", '"voice": "<spoken text>"'), ("video_note", '"video_note": {')],
)
async def test_media_called_as_a_tool_is_told_where_it_belongs(env, name, shape):
    final = {**FINAL, "image": "a selfie at a desk"}
    script = Script(reply(tool_calls=[call(name, {"scene": "a desk"})]), reply(content=json.dumps(final)))
    actions = await run_turn(make_client(script), [], core_tools(), ctx_for(env))
    result = tool_result(script.requests[1])
    assert "not a tool" in result and "final JSON answer" in result and shape in result
    assert actions.image == "a selfie at a desk"


@pytest.mark.parametrize("text", [
    "sending you a pic in a sec", "here's a voice note", "let me take a selfie", "I'll send you a pic",
    "send u pic", "I'm gonna send you a voice note", "ok lemme record a quick video note",
    "Here is a photo of my lunch", "wait ah, send u pic la", "i’ll snap you a selfie",
    "sending a pic now", "ok, sending a pic", "I'll send a pic",
])
def test_a_promise_of_media_in_a_bubble_is_found(text):
    assert promised_media(text)


@pytest.mark.parametrize("text", [
    "did you send me a pic?", "your photo was nice", "I love taking photos", "do you want me to send a voice note?",
    "I can't send you a pic right now", "send me a pic", "I'll send you the link", "I took a pic yesterday",
    "here's the thing about that photo", "I'll send you a pic later", "here's a video https://example.com/v",
    "Did I send you a pic", "if you ask I'll send you a pic", "I'm not sending you a selfie",
    "Let me take a look at your photo", "I'll take a quick look at the pic", "I'll send a pic to her",
    "I'll send a pic to Sam", "sending the pic to them", "here's a selfie for him", "I love sending you pics",
    'He said "sending you a pic"', "she told me she's sending you a pic", 'he goes "I\'ll send you a pic" lol',
    "\u201csending you a pic\u201d is what the bot wrote",
])
def test_a_question_a_negation_or_a_mention_of_media_is_not_a_promise(text):
    assert not promised_media(text)


def test_each_promise_names_the_field_it_promises():
    assert promised_media("sending you a pic. here's a voice note too") == {"image", "voice"}


def test_a_promise_is_unkept_only_while_its_field_is_empty():
    promise = {"bubbles": [{"text": "sending you a pic in a sec"}]}
    assert Actions.model_validate(promise).unkept_media_promises() == {"image"}
    assert not Actions.model_validate({**promise, "image": "a park"}).unkept_media_promises()


@pytest.mark.parametrize(("text", "asked"), [
    ("send me a dog sticker", {"sticker"}), ("sticker pls", {"sticker"}), ("gif?", {"gif"}),
    ("can i get a sticker and a gif", {"sticker", "gif"}), ("don't send stickers", set()), ("send me a pic", set()),
])
def test_what_only_a_sticker_or_gif_field_can_send_is_read_from_the_ask(text, asked):
    assert asked_media(text) == asked


def test_a_bare_hand_over_promises_what_was_asked_for_only_while_the_reply_carries_no_media():
    sticker = frozenset({"sticker"})
    handed = Actions.model_validate({"bubbles": [{"text": "here you go"}, {"text": "cute right"}]})
    assert handed.unkept_media_promises(sticker) == {"sticker"}
    assert not handed.unkept_media_promises()  # no ask: "here you go" may hand over words
    assert not Actions.model_validate({"bubbles": [{"text": "here you go"}], "sticker": "🐶"}).unkept_media_promises(sticker)
    assert not Actions.model_validate({"bubbles": [{"text": "here ya go"}], "gif": "happy dog"}).unkept_media_promises(sticker)
    assert not Actions.model_validate({"bubbles": [{"text": "here you go?"}]}).unkept_media_promises(sticker)
    assert Actions.model_validate({"bubbles": [{"text": "here's a sticker"}]}).unkept_media_promises() == {"sticker"}
    cut = handed.without_unkept_media_promises(sticker)
    assert [bubble.text for bubble in cut.bubbles] == ["cute right"]


async def test_here_you_go_with_no_sticker_is_put_back_and_the_reply_says_what_happened(env):
    """Live R2-4: a sticker was asked for, a files lookup failed, and Dom said "here you go" with nothing attached."""
    honest = json.dumps({"bubbles": [{"text": "couldn't find a dog one, sorry"}]})
    script = Script(reply(json.dumps({"bubbles": [{"text": "here you go 🐶"}]})), reply(honest))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "send me a dog sticker"}], [], ctx_for(env),
        media_offered=frozenset({"sticker"}), media_asked=frozenset({"sticker"}),
    )
    assert [bubble.text for bubble in actions.bubbles] == ["couldn't find a dog one, sorry"] and actions.sticker is None
    asked = script.requests[1]["messages"][-1]["content"]
    assert "promises media that it does not carry" in asked and '"sticker": "<one of the offered emoji>"' in asked


async def test_here_you_go_that_stands_after_the_put_back_is_never_sent(env):
    bare = json.dumps({"bubbles": [{"text": "here you go"}]})
    script = Script(reply(bare), reply(bare))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "gif pls"}], [], ctx_for(env),
        media_offered=frozenset(), media_asked=frozenset({"gif"}),
    )
    assert "can't send a GIF right now" in script.requests[1]["messages"][-1]["content"]
    assert [bubble.text for bubble in actions.bubbles] == ["Can't send that right now."]


STICKERS = {"🐶": ["dog-1", "dog-2"], "🐶1": ["dog-1"], "🐶2": ["dog-2"], "🎉": ["party"]}

async def _sticker_turn(env, script, ask, asked=frozenset({"sticker"})):
    return await run_turn(
        make_client(script), [{"role": "user", "content": ask}], [], ctx_for(env),
        media_offered=frozenset({"sticker"}), media_asked=asked, stickers=STICKERS,
    )


async def test_here_you_go_with_a_sticker_dom_does_not_have_is_put_back(env):
    """Live R2-4, round 3: "ok just send any sticker you like" got "There you go" with "sticker": "🙃", an emoji Dom has
    no sticker for. #388's check saw the field set and let it through; the sticker was then dropped at send. A pick
    that isn't on offer carries nothing: Dom is asked to pick the closest one he has, or to say he has none."""
    picked = json.dumps({"bubbles": [{"text": "this one"}], "sticker": "🎉"})
    script = Script(reply(json.dumps({"bubbles": [{"text": "There you go"}], "sticker": "🙃"})), reply(picked))
    actions = await _sticker_turn(env, script, "ok just send any sticker you like")
    assert actions.sticker == "🎉"
    asked = script.requests[1]["messages"][-1]["content"]
    assert '"🙃" is not one of your stickers' in asked and "closest" in asked and "no sticker for that" in asked


async def test_an_unknown_sticker_that_stands_after_the_put_back_is_never_handed_over(env):
    bad = json.dumps({"bubbles": [{"text": "There you go"}], "sticker": "🙃"})
    script = Script(reply(bad), reply(bad))
    actions = await _sticker_turn(env, script, "send any sticker")
    assert [bubble.text for bubble in actions.bubbles] != ["There you go"]


async def test_a_bare_pick_dom_has_no_sticker_for_is_put_back_and_never_sent_as_an_emoji(env):
    """Live R4-5: "send me a cat sticker" got {"sticker": "🐱"} and nothing else. No bubble promised anything, so the
    put-back never fired, and the pick went out as a bare 🐱 line, a fake sticker, with no word that he has no cat one."""
    honest = json.dumps({"bubbles": [{"text": "no cat one, closest I've got is the party"}], "sticker": "🎉"})
    script = Script(reply(json.dumps({"bubbles": [], "sticker": "🐱"})), reply(honest))
    actions = await _sticker_turn(env, script, "send me a cat sticker")
    asked = script.requests[1]["messages"][-1]["content"]
    assert '"🐱" is not one of your stickers' in asked and "no sticker for that" in asked
    assert "promises media" not in asked  # nothing was promised: the pick alone is what is put back
    assert (actions.sticker, [bubble.text for bubble in actions.bubbles]) == ("🎉", ["no cat one, closest I've got is the party"])


async def test_an_unknown_bare_pick_that_stands_after_the_put_back_sends_no_sticker_and_no_emoji(env):
    bare = json.dumps({"bubbles": [], "sticker": "🐱"})
    script = Script(reply(bare), reply(bare))
    actions = await _sticker_turn(env, script, "send me a cat sticker")
    assert actions.sticker is None and actions.bubbles and all("🐱" not in bubble.text for bubble in actions.bubbles)


async def test_an_unknown_pick_beside_an_ordinary_bubble_is_put_back_too(env):
    """Not only a hand-over ("here you go") is a fake sticker: a bubble that promises nothing beside an unknown pick."""
    said = json.dumps({"bubbles": [{"text": "none, sorry"}]})
    script = Script(reply(json.dumps({"bubbles": [{"text": "hmm"}], "sticker": "🐱"})), reply(said))
    actions = await _sticker_turn(env, script, "a cat sticker pls")
    assert actions.sticker is None and [bubble.text for bubble in actions.bubbles] == ["none, sorry"]
    assert len(script.requests) == 2


async def test_a_reply_that_is_only_a_sticker_is_a_reply(env):
    """R4-3, live: `{"bubbles": [{"text": ""}], "sticker": "🫥29"}` was malformed (3 of 6 sticker turns), put back twice,
    once sent to the fallback model. A blank bubble beside a sticker is dropped; the sticker is the answer."""
    script = Script(reply(json.dumps({"no_response": False, "react": None, "sticker": "🐶1",
                                      "bubbles": [{"text": "", "reply_to": None, "delete_after": None}]})))
    actions = await _sticker_turn(env, script, "a dog sticker this time")
    assert len(script.requests) == 1
    assert (actions.sticker, actions.bubbles) == ("🐶1", [])


def test_a_blank_answer_with_nothing_else_is_still_malformed():
    assert parse_actions('{"bubbles": [{"text": ""}]}') is None
    assert parse_actions('{"bubbles": [{"text": " "}, {"text": "hi"}]}').bubbles == [Bubble(text="hi")]


def test_a_blank_media_field_is_no_media_not_a_malformed_answer():
    """Bench baseline (chat.friend-goodbye): `"gif": ""` beside a goodnight bubble failed min_length and cost a repair
    round, which once came back with no bubbles at all. A blank or whitespace-only media field means no media."""
    actions = parse_actions(json.dumps({
        "bubbles": [{"text": "night!"}], "gif": "", "sticker": " ", "voice": "", "image": "\n", "outfit": "\t",
    }))
    assert actions is not None and actions.bubbles == [Bubble(text="night!")]
    assert (actions.gif, actions.sticker, actions.voice, actions.image, actions.outfit) == (None,) * 5
    assert parse_actions('{"bubbles": [], "gif": "dancing cat"}').gif == "dancing cat"  # a real one stays


def test_a_blank_bubble_beside_only_blank_media_is_still_malformed():
    """Blank media carries nothing either, so it does not save a blank bubble beside it."""
    assert parse_actions('{"bubbles": [{"text": ""}], "gif": "  "}') is None
    assert parse_actions('{"bubbles": [{"text": ""}], "sticker": ""}') is None


async def test_sticker_labels_never_reach_a_reply(env):
    """Live R3-3: "dog stickers i got: 🐶9 or 🐶20, both happy dogs. pick one". The numbered labels are for the sticker
    field only: the reply is put back once, and a label still standing is sent as its bare emoji."""
    listed = json.dumps({"bubbles": [{"text": "dog stickers i got: 🐶1 or 🐶2, both happy dogs. pick one"}]})
    script = Script(reply(listed), reply(listed))
    actions = await _sticker_turn(env, script, "another one, a dog sticker this time")
    asked = script.requests[1]["messages"][-1]["content"]
    assert "labels" in asked and "🐶1" in asked
    shown = " ".join(bubble.text for bubble in actions.bubbles)
    assert "🐶1" not in shown and "🐶2" not in shown and "🐶" in shown


@pytest.mark.parametrize("text", ["read 🐶 2 chapters of the dog book", "📚2 chapters left", "🎉 2 wins today"])
def test_an_emoji_with_a_number_as_words_is_no_sticker_label(text):
    """Only a pick on offer, written as offered, is a label; an emoji the reply writes with a number as words keeps its
    numbers."""
    assert shown_labels(text, {**STICKERS, "📚": ["book"]}) == []
    assert without_labels(text, {**STICKERS, "📚": ["book"]}) == text


def test_each_sticker_label_is_judged_on_its_own():
    """A number as words beside one emoji doesn't shield a real label of the same emoji elsewhere in the reply."""
    text = "read 🐶 2 chapters of the dog book, so here's 🐶1"
    assert shown_labels(text, STICKERS) == ["🐶1"]
    assert without_labels(text, STICKERS) == "read 🐶 2 chapters of the dog book, so here's 🐶"


PROMISED = json.dumps({"bubbles": [{"text": "sending you a pic in a sec"}]})
KEPT = json.dumps({"bubbles": [{"text": "here you go"}], "image": "a sunny park"})
DROPPED = json.dumps({"bubbles": [{"text": "no pic right now sorry"}]})


async def test_a_promised_photo_is_put_back_to_the_model_once(env):
    script = Script(reply(PROMISED), reply(KEPT))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), media_offered=frozenset({"image"}),
    )
    assert actions.image == "a sunny park"
    nudge = script.requests[1]["messages"]
    assert nudge[-2] == {"role": "assistant", "content": PROMISED}
    assert '"image": "<scene>"' in nudge[-1]["content"] and "take the promise out" in nudge[-1]["content"]
    assert script.requests[1].get("tools") in (None, [])


async def test_a_promise_of_media_that_is_not_on_offer_is_told_to_drop_it(env):
    script = Script(reply(PROMISED), reply(DROPPED))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), media_offered=frozenset(),
    )
    assert actions.image is None and actions.bubbles[0].text == "no pic right now sorry"
    asked = script.requests[1]["messages"][-1]["content"]
    assert "can't send a photo right now" in asked and '"image"' not in asked


async def test_a_promise_that_stands_after_the_nudge_is_cut_out_never_sent(env):
    script = Script(reply(json.dumps({"bubbles": [{"text": "one sec. sending you a pic in a sec"}, {"text": "hang on"}]})),
                    reply(PROMISED))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), media_offered=frozenset({"image"}),
    )
    assert len(script.requests) == 2  # one nudge, no more
    assert actions.bubbles[0].text == "Can't send that right now."  # the repeat had nothing else in it


async def test_a_failed_nudge_cuts_the_promise_and_keeps_the_rest(env):
    first = json.dumps({"bubbles": [{"text": "ok sending you a pic in a sec. you will love it"}, {"text": "sending you a pic"}]})
    script = Script(reply(first), reply("not json at all"))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), media_offered=frozenset({"image"}),
    )
    assert [bubble.text for bubble in actions.bubbles] == ["you will love it"]


async def test_a_cut_reply_with_other_output_needs_no_stand_in_line(env):
    first = json.dumps({"bubbles": [{"text": "sending you a pic"}], "react": "👍"})
    script = Script(reply(first), reply(first))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), media_offered=frozenset({"image"}),
    )
    assert actions.bubbles == [] and actions.react == "👍"


async def test_a_nudge_that_cannot_be_asked_for_a_cap_stops_the_turn(env):
    for stop in (ModelCallSkipped("capped"), ChatBudgetExhausted("chat budget")):
        client = _FailingRetry({"role": "assistant", "content": PROMISED}, stop)
        with pytest.raises(type(stop)):
            await run_turn(
                client, [{"role": "user", "content": "hi"}], [], ctx_for(env), media_offered=frozenset({"image"}),
            )
        assert client.calls == 2


async def test_the_promise_check_is_off_without_media_offered_and_costs_nothing_when_kept(env):
    script = Script(reply(PROMISED))
    await run_turn(make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env))
    assert len(script.requests) == 1
    script = Script(reply(KEPT))
    await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), media_offered=frozenset({"image"}),
    )
    assert len(script.requests) == 1


async def test_a_media_promise_is_recorded_in_the_turn_log(env):
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        await run_turn(
            make_client(Script(reply(PROMISED), reply(KEPT))), [{"role": "user", "content": "hi"}], [], ctx_for(env),
            media_offered=frozenset({"image"}),
        )
    assert "media promise" in trace.steps


# ---- a promise to act that no tool call backs ------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "fine, i'll fire one in again. this time i check before i speak", "ok let me check", "lemme look that up",
    "I'll add it to your calendar", "i'm gonna set a reminder", "on it", "ok on it!", "doing it now",
    "Let me search for that", "i will schedule it", "imma put it in", "i’ll book it now",
    "hmm. i'll delete the old one and redo it",
    # Seen live (paraphrased): promises that a tool call keeps.
    "i'll set the reminders", "on it \u2014 desktop's waking up, opening the page in the background", "on it \u2014 fresh run queued.",
    "let me check with her and get back to u", "ok. say less, i'll add it now", "i'll delete the second one",
    # "the second" as a noun is not a condition; a first promise that waits on someone never hides an independent later one.
    "I'll add the second you sent now", "i'll update the second one i mean", "i'll check the second photo now",
    "i'll delete the second one you made",
    "I'll ask Mia and I'll check the calendar now", "i'll ask her tomorrow and i'll add it to the calendar now",
    "if she says yes i'll book it, and i'll check the calendar now",
])
def test_a_promise_to_act_now_is_found(text):
    assert promised_action(text)


@pytest.mark.parametrize("text", [
    "i'll add it tomorrow", "i'll check later", "let me check next week", "I'll set it up when you're back",
    "should i add it?", "do you want me to check?", "i'll check?", "i won't add it", "i'll never fire one in",
    "i'm not going to delete it", "if you want i'll add it", "let me know", "let me think", "i'll be honest",
    "i'll see you there", "i'll miss you", "i'll check in on you tonight", "i'll check back in a bit",
    'he said "i\'ll add it"', "she told me she'll book it", "“let me check” is what he wrote",
    "i can add it if you like", "i added it", "i'll try to be better", "once i'm home i'll set it up",
    "i'll find out on monday", "i'll write to you in the morning",
    # Seen live (paraphrased): an offer that waits for the reader's word, and a step that waits for another to finish.
    "i'm about to head off tho, so say the word and i'll fire the last run before i go, then we rest",
    "the moment that task finishes, i'll fire the featured one off",
    "just say go and i'll set it up", "lmk and i'll book it", "tell me which one and i'll add it",
    "ping me and i'll check", "ask and i'll look it up", "as soon as it lands i'll add it",
    "the second it's done i'll update the note", "the second i'm home i'll add it", "i'll add it the second it's done",
    "mia said she'd come, so say the word and i'll book it", "say the word and i'll check, then i'll add it",
    # "the second / the minute / as soon as <clause>" waits for that clause, whoever its subject is.
    "i'll add it the second you send it", "i'll book it the second u send the dates", "i'll check the minute mia gets back",
    "i'll add it the minute the task finishes", "i'll update it as soon as you reply", "i'll add it the second she's home",
    "the minute you're back i'll set it up", "i'll fire it off the second they confirm",
])
def test_a_deferral_a_question_a_negation_or_reported_words_is_not_a_promise_to_act(text):
    assert not promised_action(text)


def test_the_promising_sentence_is_quoted_as_written():
    promise = Actions.model_validate({"bubbles": [{"text": "hey"}, {"text": "ok. fine, i'll fire one in again. bye"}]})
    assert promise.action_promise() == "fine, i'll fire one in again."


def a_tool(name="calendar"):
    async def handler(args, ctx):
        return "Added dinner to the calendar."
    return Tool(name, "the calendar", {"type": "object", "properties": {}}, handler, {"owner_dm"})


PROMISE_ONLY = json.dumps({"bubbles": [{"text": "fine, i'll fire one in again"}, {"text": "this time i check before i speak"}]})
PROMISE_DONE = json.dumps({"bubbles": [{"text": "done, it's in for 3pm"}]})


async def test_an_unkept_promise_to_act_is_put_back_and_the_tool_is_then_called(env):
    script = Script(reply(PROMISE_ONLY), reply(tool_calls=[call("calendar", {})]), reply(PROMISE_DONE))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [a_tool()], ctx_for(env, scope="owner_dm", chat_id=OWNER),
        keep_word=True,
    )
    assert actions.bubbles[0].text == "done, it's in for 3pm" and len(script.requests) == 3
    nudge = script.requests[1]["messages"]
    assert nudge[-2] == {"role": "assistant", "content": PROMISE_ONLY}
    assert "fine, i'll fire one in again" in nudge[-1]["content"] and "no tool was called" in nudge[-1]["content"]
    assert [t["function"]["name"] for t in script.requests[1]["tools"]] == ["calendar"]  # the tools stay on offer
    assert script.requests[2]["messages"][-2]["role"] == "tool"


async def test_a_promise_that_stands_after_one_put_back_is_cut(env):
    script = Script(reply(PROMISE_ONLY), reply(PROMISE_ONLY))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [a_tool()], ctx_for(env, scope="owner_dm", chat_id=OWNER),
        keep_word=True,
    )
    assert len(script.requests) == 2  # one put back, no more
    assert [b.text for b in actions.bubbles] == ["this time i check before i speak"]


async def test_a_promise_after_a_tool_call_in_the_turn_is_not_put_back(env):
    script = Script(reply(tool_calls=[call("calendar", {})]), reply(PROMISE_ONLY))
    await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [a_tool()], ctx_for(env, scope="owner_dm", chat_id=OWNER),
        keep_word=True,
    )
    assert len(script.requests) == 2


async def test_the_action_promise_check_is_off_without_keep_word_or_tools_and_for_silence(env):
    ctx = ctx_for(env, scope="owner_dm", chat_id=OWNER)
    for tools, keep_word, content in [
        ([a_tool()], False, PROMISE_ONLY), ([], True, PROMISE_ONLY),
        ([a_tool()], True, json.dumps({"no_response": True})), ([a_tool()], True, json.dumps({"bubbles": [{"text": "done, i added it"}]})),
    ]:
        script = Script(reply(content))
        await run_turn(make_client(script), [{"role": "user", "content": "hi"}], tools, ctx, keep_word=keep_word)
        assert len(script.requests) == 1


async def test_an_action_promise_is_recorded_in_the_turn_log_and_the_trace(env):
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        await run_turn(
            make_client(Script(reply(PROMISE_ONLY), reply(PROMISE_DONE))), [{"role": "user", "content": "hi"}], [a_tool()],
            ctx_for(env, scope="owner_dm", chat_id=OWNER), keep_word=True,
        )
    assert "Action promise put back" in trace.steps
    assert [e["sentence"] for e in trace.events if e["type"] == "action_promise"] == ["fine, i'll fire one in again"]



@pytest.mark.parametrize("text,promised", [
    ("I'll set a reminder for tomorrow", True),  # what the reminder is for, not when it is set
    ("i'll add it for monday at 9", True),
    ("Adding it now", True),
    ("ok adding the event rn", True),
    ("on it like a car bonnet", False),
    ("I'll check it out sometime", False),
    ("adding salt to the soup is wild", False),
])
def test_action_promise_edges_from_review(text, promised):
    assert (promised_action(text) is not None) is promised


# ---- style: the bubble cap, the length gate and the repeat gate (W1) --------------------------------------------

ROOM = RoomStyle(median_length=30, single_share=0.8, capital_share=0.6, particle_rate=1.0)
LONG = json.dumps({"bubbles": [{"text": "so basically what happened was a whole long story about the market and " * 2}]})
SHORT = json.dumps({"bubbles": [{"text": "yeah all good"}]})


def turn_style(answered="you ok?", recent=(), **kw):
    return TurnStyle(room=ROOM, recent=tuple(recent), answered=answered, **kw)


async def test_a_long_reply_to_a_short_message_is_put_back_once_and_the_second_answer_stands(env):
    script = Script(reply(LONG), reply(LONG))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style(),
    )
    assert len(script.requests) == 2
    note = script.requests[1]["messages"][-1]["content"]
    assert "about 6 words; yours is" in note and "one message" in note
    assert actions.bubbles[0].text.startswith("so basically")  # sent as it stands
    script = Script(reply(LONG), reply(SHORT))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style(),
    )
    assert [b.text for b in actions.bubbles] == ["yeah all good"]


async def test_a_repeat_is_put_back_without_naming_the_phrase(env):
    bit = json.dumps({"bubbles": [{"text": "no hands to hold a fork"}]})
    recent = ["sadly no hands to hold a fork", "i have no hands to hold a fork", "sure"]
    script = Script(reply(bit), reply(SHORT))
    await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env),
        style=turn_style(answered="are you eating with us", recent=recent),
    )
    note = script.requests[1]["messages"][-1]["content"]
    assert REPEAT_REQUEST[1:] in note and "hands" not in note and "fork" not in note


async def test_no_style_put_back_after_a_media_or_action_put_back(env):
    long_promise = json.dumps({"bubbles": [{"text": "sending you a pic " + "and a long story " * 10}]})
    script = Script(reply(long_promise), reply(LONG))
    await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env),
        media_offered=frozenset({"image"}), style=turn_style(),
    )
    assert len(script.requests) == 2  # the media nudge only
    long_word = json.dumps({"bubbles": [{"text": "ok let me check " + "and a long story " * 10}]})
    script = Script(reply(long_word), reply(LONG))
    await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [Tool("search", "s", {"type": "object"}, None, {"group"})],
        ctx_for(env), keep_word=True, style=turn_style(),
    )
    assert len(script.requests) == 2  # the action promise only


async def test_a_tool_calling_turn_and_task_mode_are_exempt_from_the_length_check(env):
    _, _, store = env
    tools = core_tools()
    script = Script(reply(tool_calls=[call("search", {"query": "banana"})]), reply(LONG))
    await run_turn(make_client(script), [{"role": "user", "content": "hi"}], tools, ctx_for(env), style=turn_style())
    assert len(script.requests) == 2  # the tool round and the answer, no put-back
    script = Script(reply(LONG))
    await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env),
        style=turn_style(check_length=False),
    )
    assert len(script.requests) == 1


def owner_ctx(env):
    return ctx_for(env, scope="owner_dm", chat_id=OWNER, sender=OWNER)


def asked(text):
    return {"requested": requested_actions(text)}


def said(text):
    return json.dumps({"bubbles": [{"text": text}]})


@pytest.mark.parametrize("text", [
    "remember my sister's birthday is 3 May", "note that i'm off on friday", "i'm going for a run, back at 6",
    "are you done with work?", "how was the weekend plan", "i'm going to book the flight", "she said she'd book it",
    "cancel that, nvm", "Text from mom says hi", "done for the day",
    "remind me what their number is", "remind me who that was", "remind me again how it works?",
    "remind me when we met", "remind me in a few words how it works?", "you reminded me yesterday",
    "i set a reminder myself", "do i have any reminders?",
    "book was great, are you done?", "email didn't arrive yet", "clear skies today",
    "book arrived yesterday", "email hasn't come yet", "message came through",
    "remind me later what that was", "remind me how to use it", "remind me about how the system works",
    "remind me whether we ordered it", "remind me his name", "remind me the address",
    "can you remind me the wifi password?", "remind me of his name?", "Remind me: what's their number",
    "I need a reminder app recommendation", "i need a reminder, i keep forgetting stuff",
    "remind me the address. I'll pick you up at 9pm.",
    "book club is at 7", "email works for me", "message received", "text will follow", "clear enough",
    "cancel culture is wild", "email not here", "email still not here",
])
def test_chat_that_is_no_tool_request_requests_nothing(text):
    assert requested_actions(text) == ()


@pytest.mark.parametrize(("text", "kind"), [
    ("set a reminder for 9", "reminder"), ("can you remind me to call mum at 5", "reminder"),
    ("remind me at 6 to call mum", "reminder"), ("remind me tomorrow about the bill", "reminder"),
    ("can you remind me in 20 min", "reminder"), ("pls add a reminder to pay the bill", "reminder"),
    ("remind me in two hours", "reminder"), ("remind me in ten minutes", "reminder"),
    ("remind me in half an hour", "reminder"), ("remind me in a bit", "reminder"),
    ("remind me about the bill tomorrow", "reminder"), ("remind me about the bill at 9", "reminder"),
    ("remind me of the dentist tomorrow", "reminder"), ("remind me that i need to call mum at 5", "reminder"),
    ("remind me monday", "reminder"), ("remind me friday to pay rent", "reminder"),
    ("remind me tmr to pay", "reminder"), ("remind me daily to stretch", "reminder"),
    ("remind me 9pm to stretch", "reminder"), ("remind me before the meeting", "reminder"),
    ("remind me at half past 9", "reminder"), ("i need a reminder for 9pm", "reminder"), ("need a reminder for 9", "reminder"),
    ("give me a reminder at 9", "reminder"), ("remind me tomorrow to ask who called", "reminder"),
    ("remind me when I get home to call mum", "reminder"), ("remind me when it's 9pm", "reminder"),
    ("remind me when I wake up", "reminder"), ("remind me at 9 what I need to buy", "reminder"),
    ("remind me whether I took my meds at 9pm", "reminder"), ("remind me how to do it at 9pm tomorrow", "reminder"),
    ("remind me today what day it is", "reminder"), ("remind me at 9:30 which one was yours", "reminder"),
    ("remind me tomorrow when we met", "reminder"), ("remind me 9 a.m.", "reminder"),
    ("remind me about breakfast and make coffee at 9", "reminder"),
    ("add it to my calendar", "calendar"), ("ok cool, book a table for 2 at 7", "booking"),
    ("pls send it to the group", "send"), ("cancel the dentist", "delete"), ("create a goal to run 5k", "goal"),
    ("email the receipt", "send"), ("book it for 7", "booking"), ("clear old files", "delete"),
    ("text mom", "send"), ("text Will", "send"),
])
def test_an_explicit_request_maps_to_its_tools(text, kind):
    assert kind in [action.kind for action in requested_actions(text)]


@pytest.mark.parametrize("text", [
    "send me a reminder to wake the dog at 8am",  # Dominic Dev, 2 Dec: read as a send, so remind was never required
    "send us a reminder at 9 to pay rent", "drop me a reminder tomorrow to call mum", "i want a reminder at 6 to stretch",
])
def test_asking_to_be_sent_a_reminder_is_a_reminder_request_not_a_send(text):
    assert [action.kind for action in requested_actions(text)] == ["reminder"]


def test_sending_someone_else_a_reminder_is_still_a_send():
    assert [action.kind for action in requested_actions("send mum a reminder to call me")] == ["send"]


def test_a_coordinated_calendar_request_does_not_supply_reminder_timing():
    actions = requested_actions("remind me the wifi password and add dinner fri to my calendar")
    assert all(action.kind != "reminder" for action in actions)


@pytest.mark.parametrize(("owner", "answer"), [
    ("remember my sister's birthday is 3 May", "got it"), ("i'm going for a run, back at 6", "got it"),
    ("are you done with work?", "yep, done."), ("how was the weekend plan", "sorted, going hiking sat"),
])
async def test_ordinary_chat_is_never_put_back_as_a_false_done(env, owner, answer):
    """v0.9.6 review (Fable): these four were put back and then replaced with "I haven't done that."."""
    script = Script(reply(said(answer)))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}],
        [a_tool("remind"), a_tool("calendar"), a_tool("goals"), a_tool("message_chat")], owner_ctx(env), **asked(owner),
    )
    assert len(script.requests) == 1
    assert actions.bubbles[0].text == answer


@pytest.mark.parametrize("answer", [  # a bare "got it" to a reminder request is a claim (Dev edge re-test, 5 Dec)
    "got it, what time?", "Done with dinner?", 'She said "done".', "I'll set it now", "she said she set it",
    "done for the day",
])
def test_acknowledgements_questions_plans_and_reported_speech_claim_nothing(answer):
    assert Actions(bubbles=[{"text": answer}]).completion_claim(requested_actions("set a reminder for 9")) is None


@pytest.mark.parametrize("answer", [
    "Noted, but I can't do 9pm tonight, it's past. Tomorrow?", "noted, what time", "got it, 9 tonight or tomorrow",
    "will do, but when", "Noted, but the time has passed.", "noted, I didn't set it", "noted, it hasn't been set",
])
async def test_reminder_put_back_cuts_done_but_keeps_the_clarification(env, answer, caplog):
    owner = "set a reminder for 9"
    second = f"Done! {answer}"
    script = Script(reply(said("noted")), reply(said(second)))
    trace = turn_log.TurnTrace()
    with turn_log.track(trace), caplog.at_level("INFO", logger="dom.agent"):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("remind")],
            owner_ctx(env), required_tool=("remind", REMIND_REQUEST), **asked(owner),
        )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text == answer
    assert trace.steps.count("Required tool put back") == trace.steps.count("Reminder not set") == 1
    assert "Completion claim put back" not in trace.steps
    assert "reminder not set" in caplog.text


@pytest.mark.parametrize("retry", [
    reply(json.dumps({"no_response": True, "bubbles": []})),  # F-3, live: the retry said nothing
    reply("not json at all"),  # a retry with no usable answer
])
async def test_an_empty_or_failed_required_tool_retry_sends_the_first_answer(env, retry):
    owner = "remind me yesterday at 5pm to buy bread"
    first = "yesterday's 5pm is gone, i can't remind you of the past. tmrw 5pm instead?"
    script = Script(reply(said(first)), retry, retry, retry)
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("remind")],
            owner_ctx(env), required_tool=("remind", REMIND_REQUEST), **asked(owner),
        )
    # the first answer, and since no reminder was set, a line that says so (review of #457)
    assert [bubble.text for bubble in actions.bubbles] == [f"{first}\ni haven't set that reminder yet."]
    assert not actions.no_response
    assert "Required tool retry gave nothing; the first answer goes out" in trace.steps


@pytest.mark.parametrize("retry", [
    reply(json.dumps({"no_response": True, "bubbles": []})),
    reply("not json at all"),
])
async def test_media_only_first_answer_on_required_reminder_adds_unset_bubble_on_failed_retry(env, retry):
    owner = "remind me to buy milk at 5pm"
    sticker_only = json.dumps({"sticker": "👍", "bubbles": []})
    script = Script(reply(sticker_only), retry, retry, retry)
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("remind")],
            owner_ctx(env), required_tool=("remind", REMIND_REQUEST), **asked(owner),
        )
    assert actions.sticker == "👍"
    assert [bubble.text for bubble in actions.bubbles] == [UNSET_REMINDER]
    assert "Required tool retry gave nothing; the first answer goes out" in trace.steps


async def test_calendar_claim_is_cut_after_the_shared_reminder_put_back(env):
    owner = "set a reminder for 9 and add dinner fri to my calendar"
    script = Script(reply(said("Set for 9.")), reply(said("Reminder set for 9. I added dinner to your calendar.")))
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("remind"), a_tool("calendar")],
            owner_ctx(env), required_tool=("remind", REMIND_REQUEST), **asked(owner),
        )

    assert len(script.requests) == 2
    assert actions.bubbles[0].text == "nah, i haven't got that done."
    assert trace.steps.count("Required tool put back") == trace.steps.count("Unsupported action claim blocked") == 1
    assert "Completion claim put back" not in trace.steps


async def test_a_failed_remind_call_still_gets_one_required_tool_put_back(env):
    async def fails(args, ctx):
        return "error: when must be in the future"

    owner = "set a reminder for 9"
    question = "Did you mean tomorrow?"
    script = Script(reply(tool_calls=[call("remind", {})]), reply(said(question)), reply(said(question)))
    tool = Tool("remind", "schedule a reminder", {"type": "object", "properties": {}}, fails, {"owner_dm"})
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}], [tool], owner_ctx(env),
        required_tool=("remind", REMIND_REQUEST), **asked(owner),
    )
    assert len(script.requests) == 3
    assert "call remind" in script.requests[-1]["messages"][-1]["content"]
    assert actions.bubbles[0].text == question


async def test_a_reminder_already_scheduled_before_retry_needs_no_put_back(env):
    owner = "set a reminder for 9"
    answer = "Set stretch for 9pm."
    script = Script(reply(said(answer)))
    state = TurnRepairState()
    function = call("remind", {"action": "create"})["function"]
    state.ledger.record(function, json.dumps({"id": "r000000000000001", "text": "stretch",
                                             "when": "2026-01-01T21:00:00+00:00"}), ("remind", "{}", 1))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}], [a_tool("remind")], owner_ctx(env),
        required_tool=("remind", REMIND_REQUEST), repair_state=state, keep_word=True, **asked(owner),
    )
    assert len(script.requests) == 1
    assert not state.put_back_used
    assert actions.bubbles[0].text == answer


async def test_a_requested_reminder_claimed_done_without_remind_is_put_back(env):
    script = Script(reply(said("done")), reply(SHORT))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "set a reminder for 9"}], [a_tool("remind")], owner_ctx(env),
        **asked("set a reminder for 9"),
    )
    assert len(script.requests) == 2
    assert "was not called successfully" in script.requests[1]["messages"][-1]["content"]
    assert script.requests[1].get("tools")  # the put-back keeps the tools on offer, so remind can still run
    assert actions.bubbles[0].text == "yeah all good"


async def test_a_different_tools_result_does_not_back_the_claim(env):
    """A search is not the calendar: "added it" after a search only is put back."""
    owner = "add it to my calendar"
    script = Script(reply(tool_calls=[call("search", {})]), reply(said("added it")), reply(SHORT))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}], [a_tool("calendar"), a_tool("search")],
        owner_ctx(env), **asked(owner),
    )
    assert len(script.requests) == 3
    assert "was not called successfully" in script.requests[2]["messages"][-1]["content"]
    assert actions.bubbles[0].text == "yeah all good"


async def test_the_requested_tools_result_backs_the_claim(env):
    owner = "add it to my calendar"
    script = Script(reply(tool_calls=[call("calendar", {"action": "add"})]), reply(said("added it")))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}], [a_tool("calendar")], owner_ctx(env), **asked(owner),
    )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text == "added it"


async def test_a_failed_or_unoffered_tool_does_not_back_the_claim(env):
    async def fails(args, ctx):
        return "error: calendar refused"

    owner = "add it to my calendar"
    bad = Tool("calendar", "the calendar", {"type": "object", "properties": {}}, fails, {"owner_dm"})
    for tools, first in ([bad], call("calendar", {})), ([a_tool("calendar")], call("missing_tool", {})):
        script = Script(reply(tool_calls=[first]), reply(said("Done, I've added it")), reply(SHORT))
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], tools, owner_ctx(env), **asked(owner),
        )
        assert len(script.requests) == 3
        assert actions.bubbles[0].text == "yeah all good"


async def test_an_asked_for_selfie_is_not_a_send_the_tools_must_back(env):
    """"send me a selfie" is answered with the reply's own media, not message_chat or files: "sent!" is not put back."""
    for owner in ("send me a selfie", "send a pic pls", "can you send me a voice note"):
        assert asks_for_media(owner)
        script = Script(reply(json.dumps({"bubbles": [{"text": "sent!"}], "image": "at my desk"})), reply(SHORT))
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("message_chat"), a_tool("files")],
            owner_ctx(env), media_requested=True, **asked(owner),
        )
        assert len(script.requests) == 1, owner
        assert actions.bubbles[0].text == "sent!"


async def test_a_requested_action_can_be_unbacked_when_its_tool_is_unavailable(env):
    script = Script(reply(said("done, i added it")), reply(said("done")))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "set a reminder for 9"}], [a_tool("calendar")],
        owner_ctx(env), **asked("set a reminder for 9"),
    )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text == "i haven't set that reminder yet."


async def test_a_repeated_claim_has_only_its_sentence_cut(env):
    owner = "set a reminder for 9"
    repeated = said("Done! Which day did you mean?")
    script = Script(reply(repeated), reply(repeated))
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("remind")], owner_ctx(env), **asked(owner),
        )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text == "Which day did you mean?"
    assert "Unsupported action claim blocked" in trace.steps


async def test_a_repeated_claim_that_is_the_whole_answer_gets_an_honest_fallback(env):
    """A second unsupported claim cannot reach the owner."""
    owner = "set a reminder for 9"
    script = Script(reply(said("done")), reply(said("done")))
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("remind")], owner_ctx(env), **asked(owner),
        )
    assert len(script.requests) == 2
    assert [bubble.text for bubble in actions.bubbles] == ["i haven't set that reminder yet."]
    assert "Unsupported action claim blocked" in trace.steps


async def test_completion_repair_shares_its_budget_with_recomposition(env):
    owner = "set a reminder for 9"
    state = TurnRepairState()
    repeated = said("Done! Which day did you mean?")
    script = Script(reply(repeated), reply(repeated), reply(repeated))
    for expected_calls in (2, 3):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool("remind")], owner_ctx(env),
            repair_state=state, **asked(owner),
        )
        assert len(script.requests) == expected_calls
        assert actions.bubbles[0].text == "Which day did you mean?"


async def test_completion_after_a_tool_result_survives_recomposition(env):
    owner = "add it to my calendar"
    state = TurnRepairState()
    script = Script(reply(tool_calls=[call("calendar", {"action": "add"})]), reply(PROMISE_DONE), reply(PROMISE_DONE))
    for expected_calls in (2, 3):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], [a_tool()], owner_ctx(env),
            repair_state=state, **asked(owner),
        )
        assert len(script.requests) == expected_calls
        assert actions.bubbles[0].text == "done, it's in for 3pm"


async def test_completion_put_back_shares_budget_with_other_put_backs(env):
    owner = "set a reminder for 9"
    remind = [a_tool("remind")]
    # The completion put-back spends the turn's one put-back, so a long reply with a media promise gets no second one.
    long_media = json.dumps({"bubbles": [{"text": "sending you a pic. " + "and a long story " * 10}]})
    script = Script(reply(said("Done")), reply(long_media))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}], remind, owner_ctx(env),
        media_offered=frozenset({"image"}), style=turn_style(answered=owner), **asked(owner),
    )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text.startswith("and a long story")

    # Another put-back spent the budget first (media promise, media nudge, style, required tool): no second put-back,
    # and the false sentence is cut.
    done_reply = said("Done! Which day did you mean?")
    for first, kwargs, kept in (
        (PROMISED, {"media_offered": frozenset({"image"})}, "Which day did you mean?"),
        # the media put-back only adds media: its words are ignored, and the first answer's stand
        (SHORT, {"media_offered": frozenset({"image"}), "media_nudge": True}, "yeah all good"),
    ):
        script = Script(reply(first), reply(done_reply))
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": owner}], remind, owner_ctx(env), **kwargs, **asked(owner),
        )
        assert len(script.requests) == 2
        assert actions.bubbles[0].text == kept

    script = Script(reply(LONG), reply(done_reply))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}], remind, owner_ctx(env),
        style=turn_style(answered=owner), **asked(owner),
    )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text.startswith("so basically")  # a style rewording with a false done is dropped

    tool = Tool("set_preferred_name", "x", {"type": "object", "properties": {}}, lambda args, ctx: None, {"owner_dm"})
    owner = "call me louie. also set a reminder for 9"
    script = Script(reply(said("louie it is")), reply(done_reply))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": owner}], [tool, *remind], owner_ctx(env),
        required_tool=("set_preferred_name", NAME_REQUEST), **asked(owner),
    )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text == "Which day did you mean?"


async def test_style_caps_bubbles_and_records_the_put_back(env):
    three = json.dumps({"bubbles": [{"text": "a"}, {"text": "b"}, {"text": "c"}]})
    actions = await run_turn(
        make_client(Script(reply(three))), [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style(),
    )
    assert [b.text for b in actions.bubbles] == ["a", "b\n\nc"]
    actions = await run_turn(
        make_client(Script(reply(three))), [{"role": "user", "content": "hi"}], [], ctx_for(env),
        style=turn_style(answered="when? and where?"),
    )
    assert len(actions.bubbles) == 3  # it asked two things
    actions = await run_turn(make_client(Script(reply(three))), [{"role": "user", "content": "hi"}], [], ctx_for(env))
    assert len(actions.bubbles) == 3  # no style: no cap beyond the model answer's
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        await run_turn(
            make_client(Script(reply(LONG), reply(SHORT))), [{"role": "user", "content": "hi"}], [], ctx_for(env),
            style=turn_style(),
        )
    assert "Style put back" in trace.steps
    assert [e for e in trace.events if e["type"] == "style"][0]["long"] is True


async def test_a_style_put_back_rewords_only_the_bubbles(env):
    """S1: the second answer is asked for different words, so only its bubbles are taken. Whether it is private, the
    reaction, a sticker or a voice note come from the first answer, and a second answer with no bubbles is ignored."""
    long_text = json.loads(LONG)["bubbles"][0]["text"]
    first = json.dumps({"private": True, "react": "👍", "sticker": "wave", "voice": "hey you", "bubbles": [{"text": long_text}]})
    second = json.dumps({
        "react": "🔥", "gif": "party", "voice": "other words", "bubbles": [{"text": "yeah all good"}, {"text": "you?"}],
    })
    actions = await run_turn(
        make_client(Script(reply(first), reply(second))), [{"role": "user", "content": "hi"}], [], ctx_for(env),
        style=turn_style(),
    )
    assert [b.text for b in actions.bubbles] == ["yeah all good", "you?"]
    assert (actions.private, actions.react, actions.sticker, actions.gif, actions.voice) == (True, "👍", "wave", None, "hey you")
    for empty in ({"no_response": True, "bubbles": []}, {"react": "🔥", "bubbles": []}):
        actions = await run_turn(
            make_client(Script(reply(first), reply(json.dumps(empty)))), [{"role": "user", "content": "hi"}], [],
            ctx_for(env), style=turn_style(),
        )
        assert not actions.no_response and actions.bubbles[0].text == long_text.strip()
        assert (actions.private, actions.react, actions.sticker) == (True, "👍", "wave")


async def test_no_style_put_back_after_a_failover(env, monkeypatch):
    """Gate (Fable): a put-back starts at the primary again, so after the primary stalled and a fallback answered it
    would wait out the stall once more for a rewording only."""

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(llm, "datetime", type("Fixed", (), {"now": staticmethod(lambda zone: now)}))
    primary_calls = []

    def stalled(request):
        primary_calls.append(request)
        raise httpx.ReadTimeout("stall", request=request)

    script = Script(reply(LONG), reply(json.dumps({"bubbles": [{"text": "short"}]})))
    client = FallbackClient(make_client(stalled), make_client(script))
    client.last_fallback_at = now  # two fallback answers can share the same clock reading
    actions = await run_turn(
        client, [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style(),
    )
    assert len(primary_calls) == len(script.requests) == 1 and actions.bubbles[0].text != "short"


async def test_unrelated_failover_does_not_suppress_style_rewording(env):
    entered, release = asyncio.Event(), asyncio.Event()
    primary = Script(reply(LONG), reply(json.dumps({"bubbles": [{"text": "short"}]})))

    async def respond(request):
        entered.set()
        await release.wait()
        return primary(request)

    client = FallbackClient(make_client(respond), make_client(Script(reply("other chat"))))
    task = asyncio.create_task(run_turn(
        client, [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style(),
    ))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        await client.complete_on_fallback([], [])
    finally:
        release.set()
    actions = await task
    assert client.last_fallback_at is not None
    assert len(primary.requests) == 2 and actions.bubbles[0].text == "short"


async def test_a_style_rewording_that_promises_an_action_is_dropped_for_the_first_answer(env):
    """v0.9.3 A2: the rewording round withholds tools, so a promise it introduces ("i'll check") can't be kept and
    wasn't checked: the first answer, which passed the promise check, goes out instead."""
    first = json.loads(LONG)["bubbles"][0]["text"]
    promised = json.dumps({"bubbles": [{"text": "ok i'll check the calendar for you"}]})
    tools = [Tool("search", "s", {"type": "object"}, None, {"owner_dm"})]
    trace = turn_log.TurnTrace()
    script = Script(reply(LONG), reply(promised))
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": "hi"}], tools,
            ctx_for(env, scope="owner_dm", chat_id=OWNER), keep_word=True, style=turn_style(),
        )
    assert len(script.requests) == 2 and [b.text for b in actions.bubbles] == [first.strip()]
    assert "Style rewording dropped: promise" in trace.steps
    # without the promise the rewording stands, and with no tools on offer there is nothing to keep
    for offered, keep_word in (([], True), (tools, False)):
        actions = await run_turn(
            make_client(Script(reply(LONG), reply(promised))), [{"role": "user", "content": "hi"}], offered,
            ctx_for(env, scope="owner_dm", chat_id=OWNER), keep_word=keep_word, style=turn_style(),
        )
        assert actions.bubbles[0].text == "ok i'll check the calendar for you"


@pytest.mark.parametrize(("second", "expected"), [
    (LONG, json.loads(LONG)["bubbles"][0]["text"].strip()), (PROMISED, "Can't send that right now."),
])
async def test_a_recomposed_turn_cannot_put_back_again_after_a_style_repair(env, second, expected):
    repair_state = TurnRepairState()
    messages = [{"role": "user", "content": "hi"}]
    script = Script(reply(LONG), reply(SHORT))
    await run_turn(make_client(script), messages, [], ctx_for(env), style=turn_style(), repair_state=repair_state)
    assert len(script.requests) == 2
    script = Script(reply(second), reply(SHORT))
    actions = await run_turn(
        make_client(script), messages, [], ctx_for(env), style=turn_style(), media_offered=frozenset({"image"}),
        repair_state=repair_state,
    )
    assert len(script.requests) == 1
    assert actions.bubbles[0].text == expected


async def test_a_spend_cap_on_the_style_rewording_sends_the_first_answer(env):
    """Gate (Sol): the first answer is whole and paid for; a cap reached by the optional rewording doesn't lose it."""
    long_text = json.loads(LONG)["bubbles"][0]["text"]
    for stop in (ModelCallSkipped("capped"), ChatBudgetExhausted("chat budget")):
        client = _FailingRetry({"role": "assistant", "content": LONG}, stop)
        actions = await run_turn(client, [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style())
        assert client.calls == 2 and actions.bubbles[0].text == long_text.strip()


async def test_a_plainly_requested_tool_never_called_is_put_back_once(env):
    """Dominic Dev check (2026-12-01): asked "call me louie instead", the model answered "louie it is" with
    set_preferred_name on offer. A turn told which tool the message plainly asks for is put back once to call it."""
    ran = []

    async def handler(args, ctx):
        ran.append(args)
        return '{"card": "sent"}'

    tool = Tool("set_preferred_name", "x", {"type": "object", "properties": {}}, handler, {"owner_dm"})
    script = Script(
        reply(content=json.dumps({"bubbles": [{"text": "louie it is"}]})),
        reply(tool_calls=[call("set_preferred_name", {"name": "Louie"})]),
        reply(content=json.dumps({"bubbles": [{"text": "sent you the card"}]})),
    )
    actions = await run_turn(make_client(script), ASKED, [tool], ctx_for(env, scope="owner_dm", chat_id=OWNER, sender=OWNER),
                             required_tool=("set_preferred_name", NAME_REQUEST))
    assert ran == [{"name": "Louie"}] and actions.bubbles[0].text == "sent you the card"
    assert script.requests[1]["messages"][-1]["content"] == NAME_REQUEST
    # once only: a model that still won't call it is answered as it stands
    stubborn = Script(reply(content=json.dumps({"bubbles": [{"text": "louie it is"}]})),
                      reply(content=json.dumps({"bubbles": [{"text": "louie it is"}]})))
    actions = await run_turn(make_client(stubborn), ASKED, [tool], ctx_for(env, scope="owner_dm", chat_id=OWNER, sender=OWNER),
                             required_tool=("set_preferred_name", NAME_REQUEST))
    assert len(stubborn.requests) == 2 and actions.bubbles[0].text == "louie it is"


async def test_lazy_intent_is_awaited_once_only_at_final_answer_not_during_tool_rounds(env):
    reminder_action = next(a for a in REQUESTED_ACTIONS if a.kind == "reminder")
    intent_calls = 0
    tool_round_seen = []

    async def search_handler(args, ctx):
        tool_round_seen.append(intent_calls)
        return "found nothing"

    search_tool = Tool("search", "s", {"type": "object", "properties": {}}, search_handler, {"owner_dm"})
    remind_tool = a_tool("remind")

    async def lazy_intent():
        nonlocal intent_calls
        intent_calls += 1
        return TurnIntent(requested=(reminder_action,), reminders=2, source="jev")

    script = Script(
        reply(tool_calls=[call("search", {})]),
        reply(content=said("noted")),
        reply(content=said("What times for both reminders?")),
    )
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "ping me at 8 and 9"}],
        [search_tool, remind_tool], owner_ctx(env), intent=lazy_intent,
    )
    assert tool_round_seen == [0]  # tool round never waited for Jev
    assert intent_calls == 1       # awaited once at first final answer, not again after put-back
    assert len(script.requests) == 3
    assert script.requests[2]["messages"][-1]["content"] == f"{REMIND_REQUEST} {REMIND_SEVERAL}"
    assert actions.bubbles[0].text == "What times for both reminders?"


async def test_lazy_intent_checks_reminder_and_other_actions(env):
    reminder_action = next(a for a in REQUESTED_ACTIONS if a.kind == "reminder")
    calendar_action = next(a for a in REQUESTED_ACTIONS if a.kind == "calendar")

    async def lazy_intent():
        return TurnIntent(requested=(reminder_action, calendar_action), reminders=1, source="jev")

    script = Script(reply(said("Set for 9.")), reply(said("Reminder set for 9. I added dinner to your calendar.")))
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script), [{"role": "user", "content": "remind me at 9 and add dinner"}],
            [a_tool("remind"), a_tool("calendar")], owner_ctx(env), intent=lazy_intent,
        )
    assert len(script.requests) == 2
    assert actions.bubbles[0].text == "nah, i haven't got that done."
    assert trace.steps.count("Required tool put back") == 1
    assert trace.steps.count("Unsupported action claim blocked") == 1
    assert "Completion claim put back" not in trace.steps


async def test_lazy_intent_reminder_beats_name_change_and_resolves_before_post_loop_retry(env):
    reminder_action = next(a for a in REQUESTED_ACTIONS if a.kind == "reminder")
    calendar_action = next(a for a in REQUESTED_ACTIONS if a.kind == "calendar")
    calls = 0

    async def lazy_intent():
        nonlocal calls
        calls += 1
        return TurnIntent(requested=(reminder_action,), reminders=1, source="jev")

    script = Script(reply(said("noted")), reply(said("When?")))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "call me Lou and remind me at 9"}],
        [a_tool("remind"), a_tool("set_preferred_name")], owner_ctx(env),
        required_tool=("set_preferred_name", NAME_REQUEST), intent=lazy_intent,
    )
    assert calls == 1
    assert script.requests[1]["messages"][-1]["content"] == REMIND_REQUEST
    assert actions.bubbles[0].text == "When?"

    # Malformed tool call breaks out of the loop -> post-loop retry resolves intent once before settle().
    retry_calls = 0

    async def retry_intent():
        nonlocal retry_calls
        retry_calls += 1
        return TurnIntent(requested=(calendar_action,), reminders=0, source="jev")

    bad_tool_reply = {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {}}]}
    retry_script = Script(
        httpx.Response(200, json={"choices": [{"message": bad_tool_reply}]}),
        reply(said("I added dinner to your calendar. What else?")),
    )
    actions = await run_turn(
        make_client(retry_script), [{"role": "user", "content": "add dinner"}],
        [a_tool("calendar")], owner_ctx(env), intent=retry_intent,
    )
    assert retry_calls == 1
    assert actions.bubbles[0].text == "What else?"


# ---- review of #403 --------------------------------------------------------------------------------------------------


async def test_a_sticker_repair_that_answers_nothing_keeps_the_drafts_words(env):
    """Review of #403: "Lunch is at two" beside a cat sticker he has none of lost the lunch answer when the repair
    came back as no_response."""
    draft = json.dumps({"bubbles": [{"text": "Lunch is at two"}], "sticker": "🐱"})
    script = Script(reply(draft), reply(json.dumps({"no_response": True, "bubbles": []})))
    actions = await _sticker_turn(env, script, "when's lunch? and send a cat sticker")
    texts = [bubble.text for bubble in actions.bubbles]
    assert actions.sticker is None and texts[0] == "Lunch is at two"
    assert "sticker" in texts[-1].lower()  # and the cat is told plainly to be missing


async def test_a_sticker_repair_that_repeats_the_draft_says_the_sticker_is_not_coming(env):
    """Last resort only: the repair told him to say so in his own words and he did not. The line is in his register."""
    draft = json.dumps({"bubbles": [{"text": "Lunch is at two"}], "sticker": "🐱"})
    script = Script(reply(draft), reply(draft))
    actions = await _sticker_turn(env, script, "when's lunch? and send a cat sticker")
    texts = [bubble.text for bubble in actions.bubbles]
    assert actions.sticker is None and texts == ["Lunch is at two", NO_STICKER]
    assert NO_STICKER == NO_STICKER.lower() and "lol" in NO_STICKER  # his register, not a system notice


async def test_the_repair_tells_the_model_to_say_the_sticker_is_missing_in_his_own_words(env):
    """The fixed line is never first choice: the repair asks him to say it himself, and when he does, no line is added."""
    draft = json.dumps({"bubbles": [{"text": "Lunch is at two"}], "sticker": "🐱"})
    said = json.dumps({"bubbles": [{"text": "lunch is at two. no cat sticker tho, i've only got dogs and a party"}],
                       "sticker": "🐱"})  # he says so, but still names the cat: the pick is cut, his words stay
    script = Script(reply(draft), reply(said))
    actions = await _sticker_turn(env, script, "when's lunch? and send a cat sticker")
    asked = script.requests[1]["messages"][-1]["content"]
    assert "say in your own words" in asked and "no sticker for that" in asked
    assert actions.sticker is None
    assert [bubble.text for bubble in actions.bubbles] == ["lunch is at two. no cat sticker tho, i've only got dogs and a party"]


async def test_an_unasked_unknown_sticker_that_stands_is_dropped_without_a_word(env):
    draft = json.dumps({"bubbles": [{"text": "Lunch is at two"}], "sticker": "🐱"})
    script = Script(reply(draft), reply(draft))
    actions = await _sticker_turn(env, script, "when's lunch?", asked=frozenset())
    assert actions.sticker is None and [bubble.text for bubble in actions.bubbles] == ["Lunch is at two"]


async def test_a_repair_that_is_only_a_sticker_keeps_the_drafts_other_words(env):
    """Review of #403: a repair holding just a valid sticker dropped "Lunch is at two" from the draft."""
    draft = json.dumps({"bubbles": [{"text": "Lunch is at two"}], "sticker": "🐱"})
    script = Script(reply(draft), reply(json.dumps({"bubbles": [], "sticker": "🎉"})))
    actions = await _sticker_turn(env, script, "when's lunch? and send a cat sticker")
    assert actions.sticker == "🎉" and [bubble.text for bubble in actions.bubbles] == ["Lunch is at two"]


async def test_a_repair_that_only_says_no_cat_sticker_keeps_the_drafts_other_words(env):
    draft = json.dumps({"bubbles": [{"text": "Lunch is at two"}], "sticker": "🐱"})
    script = Script(reply(draft), reply(json.dumps({"bubbles": [{"text": "No cat sticker"}]})))
    actions = await _sticker_turn(env, script, "when's lunch? and send a cat sticker")
    assert [bubble.text for bubble in actions.bubbles] == ["Lunch is at two", "No cat sticker"]


async def test_the_fallback_line_is_decided_after_a_promising_bubble_is_cut(env):
    """Review of #403: "Here's a sticker" beside a pick he has none of counted as having said so, then was cut as a
    promise, and the reader got nothing."""
    draft = json.dumps({"bubbles": [{"text": "Here's a sticker"}], "sticker": "🐱"})
    script = Script(reply(draft), reply(draft))
    actions = await _sticker_turn(env, script, "send me a cat sticker")
    assert actions.sticker is None and [bubble.text for bubble in actions.bubbles] == [NO_STICKER]


async def test_the_put_back_for_a_claimed_but_undone_request_names_the_tool_that_does_it(env):
    """#418, live: told only "your tool can do it, call it now", the chat model answered with empty JSON. The put-back
    names the tool the request needs."""
    owner = "add dinner fri to my calendar"
    script = Script(reply(said("added dinner to your calendar.")), reply(said("not yet, which time?")))
    await run_turn(make_client(script), [{"role": "user", "content": owner}], [a_tool("calendar"), a_tool("remind")],
                   owner_ctx(env), keep_word=True, **asked(owner))
    put_back = script.requests[1]["messages"][-1]["content"]
    assert "your tool (calendar) can do it" in put_back and "remind" not in put_back


class _FailingRetry:
    """Answers with the first reply, then raises on the retry (a timed-out call)."""

    def __init__(self, first: dict, error: Exception, *between: dict):
        self.steps, self.calls = [first, *between, error], 0

    async def complete(self, messages, tools):
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


async def test_a_required_tool_retry_that_raises_sends_the_first_answer(env):
    """#418: the required-tool put-back's second call timing out lost a whole first answer; a reminder ask too."""
    owner = "remind me yesterday at 5pm to buy bread"
    first = "yesterday's 5pm is gone, i can't remind you of the past. tmrw 5pm instead?"
    client = _FailingRetry({"role": "assistant", "content": said(first)}, httpx.ReadTimeout("slow"))
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(client, [{"role": "user", "content": owner}], [a_tool("remind")], owner_ctx(env),
                                 required_tool=("remind", REMIND_REQUEST), **asked(owner))
    assert client.calls == 2
    assert [bubble.text for bubble in actions.bubbles] == [f"{first}\ni haven't set that reminder yet."]
    assert "Required tool retry gave nothing; the first answer goes out" in trace.steps


async def test_a_failing_first_call_still_raises(env):
    """Control: with no first answer to keep, a failed call is the caller's to handle."""
    client = _FailingRetry({"role": "assistant", "content": said("x")}, httpx.ReadTimeout("slow"))
    client.steps.pop(0)
    with pytest.raises(httpx.ReadTimeout):
        await run_turn(client, [{"role": "user", "content": "hi"}], [a_tool("remind")], owner_ctx(env))


def _tool_answering(name, result):
    async def handler(args, ctx):
        return result
    return Tool(name, name, {"type": "object", "properties": {}}, handler, {"owner_dm"})


@pytest.mark.parametrize(("result", "kept"), [
    ('{"id": "r0123456789abcdef", "text": "buy bread", "when": "2026-01-02T17:00:00+00:00"}', False),  # it was set
    ("error: when must be in the future", True),  # refused: nothing happened since the first answer
])
async def test_a_first_answer_written_before_a_tool_ran_is_never_sent_for_it(env, result, kept):
    """Review of #457: "can't do reminders right now", then the retry set the reminder, then the next call timed out:
    the stale first answer went out although the reminder existed."""
    owner = "remind me tomorrow at 5pm to buy bread"
    first = {"role": "assistant", "content": said("can't do reminders right now")}
    called = {"role": "assistant", "content": None, "tool_calls": [call("remind", {"action": "create"})]}
    client = _FailingRetry(first, httpx.ReadTimeout("slow"), called)
    run = run_turn(client, [{"role": "user", "content": owner}], [_tool_answering("remind", result)], owner_ctx(env),
                   required_tool=("remind", REMIND_REQUEST), **asked(owner))
    if kept:
        actions = await run
        assert actions.bubbles[0].text.startswith("can't do reminders right now")
    else:
        with pytest.raises(httpx.ReadTimeout):
            await run
    assert client.calls == 3


async def test_a_first_answer_is_never_kept_for_a_required_search(env):
    """Review of #457: "the rovers won it 3-1." went out with no search behind it when the search retry timed out."""
    owner = "who won the rovers game last night?"
    client = _FailingRetry({"role": "assistant", "content": said("the rovers won it 3-1.")}, httpx.ReadTimeout("slow"))
    with pytest.raises(httpx.ReadTimeout):
        await run_turn(client, [{"role": "user", "content": owner}], [_tool_answering("web_search", "x")],
                       owner_ctx(env), required_tool=("web_search", "Search first."))
    assert client.calls == 2


async def test_a_kept_first_answer_never_reads_as_a_reminder_set(env):
    owner = "remind me tomorrow at 5pm to buy bread"
    client = _FailingRetry({"role": "assistant", "content": said("you're all sorted.")}, httpx.ReadTimeout("slow"))
    actions = await run_turn(client, [{"role": "user", "content": owner}], [a_tool("remind")], owner_ctx(env),
                             required_tool=("remind", REMIND_REQUEST), **asked(owner))
    text = "\n".join(bubble.text for bubble in actions.bubbles)
    assert text == "i haven't set that reminder yet."  # even the contradictory preface must be gone


async def test_a_spend_cap_on_the_required_tool_retry_still_raises(env):
    """The retry keeps the first answer only for a failed call: a spend cap stops the turn as it always did."""
    owner = "remind me yesterday at 5pm to buy bread"
    client = _FailingRetry({"role": "assistant", "content": said("can't, that's in the past")}, ChatBudgetExhausted(()))
    with pytest.raises(ChatBudgetExhausted):
        await run_turn(client, [{"role": "user", "content": owner}], [a_tool("remind")], owner_ctx(env),
                       required_tool=("remind", REMIND_REQUEST), **asked(owner))


@pytest.mark.parametrize("result", [None, "error: unreadable", "not a result", '[{"error":"unavailable"}]'])
async def test_no_guessed_code_without_a_verified_history_read(env, result):
    script = Script(
        reply(said("8421")),
        *([reply(tool_calls=[call("search", {"query": "code"})])] if result else []),
        reply(said("8421")),
    )
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "search our chat for the code"}],
        [_tool_answering("search", result)], owner_ctx(env), required_tool=("search", "Search chat first."),
    )
    assert "8421" not in actions.bubbles[0].text and "search" in actions.bubbles[0].text
    assert not script.responses


async def test_empty_local_search_is_not_evidence_for_a_guess_or_permission_to_search_online(env):
    script = Script(reply(said("8421")), reply(tool_calls=[call("search", {"query": "code"})]), reply(said("8421")))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "search our chat for the code"}],
        [_tool_answering("search", "[]"), _tool_answering("web_search", "the web")],
        owner_ctx(env), required_tool=("search", "Search chat first."),
    )
    assert [t["function"]["name"] for t in script.requests[1]["tools"]] == ["search"]
    assert "didn't find" in actions.bubbles[0].text
    assert "8421" not in actions.bubbles[0].text


@pytest.mark.parametrize(("name", "result", "claim"), [
    ("search", '[{"text":"a match"}]', "I checked online."),
    ("web_search", "a match", "I searched our messages."),
    ("task_mode", "error: pinned", "I'm switching to work mode."),
    ("task_mode", '{"task_mode":"off"}', "I switched into task mode."),
])
async def test_only_the_right_successful_tool_backs_a_claim(env, name, result, claim):
    args = {"action": "start"} if name == "task_mode" else {"query": "code"}
    script = Script(reply(tool_calls=[call(name, args)]), reply(said(claim)), reply(said(claim)))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "help me with this"}],
        [_tool_answering(name, result)], owner_ctx(env), keep_word=True,
    )
    assert claim not in [b.text for b in actions.bubbles]


def test_compact_replies_keep_metadata_and_reject_blank_text():
    rich = parse_actions('{"bubbles":[{"text":"hello","private":true,"reply_to":123},"again"],"react":"👍"}')
    assert rich == Actions(private=True, react="👍", bubbles=[Bubble(text="hello", reply_to=123), Bubble(text="again")])
    assert parse_actions('{"bubbles":["  "]}') is None
    assert parse_actions('{"bubbles":["", "ok"]}') == Actions(bubbles=[Bubble(text="ok")])
    assert parse_actions('{"bubbles":[""],"sticker":"👍"}') == Actions(sticker="👍")
    assert parse_actions('{"bubbles":["ok"],"tool_calls":[]}') is None
    assert parse_actions('{"bubbles":[{"text":"hello","delete_after":40}]}') is None


def test_reply_input_schema_accepts_compact_and_rich_bubbles_but_storage_stays_rich():
    items = Actions.model_json_schema()["properties"]["bubbles"]["items"]
    assert {"type": "string"} in items["anyOf"]
    assert {"$ref": "#/$defs/Bubble"} in items["anyOf"]
    assert Actions.model_json_schema(mode="serialization")["properties"]["bubbles"]["items"] == {"$ref": "#/$defs/Bubble"}
    assert parse_actions('{"bubbles":["hey"]}').model_dump()["bubbles"] == FINAL["bubbles"]


async def test_compact_answer_after_tool_and_repair_never_replays_the_tool(env):
    # A tool round with accompanying prose must wait for the result, even if it looks like a final reply.
    script = Script(
        reply(content='{"bubbles":["early"]}', tool_calls=[call("search", {"query": "meeting"})]),
        reply(content="unfinished draft"),
        reply(content='{"bubbles":["nothing found"]}'),
    )
    actions = await run_turn(make_client(script), [], core_tools(), ctx_for(env))
    assert actions == Actions(bubbles=[Bubble(text="nothing found")])
    first, follow, correction = script.requests
    assert first["tools"] == follow["tools"]
    assert all(t["function"]["name"] != "reply" for t in first["tools"])
    assert not correction.get("tools")
    for req in (follow, correction):
        assert sum(m["role"] == "tool" for m in req["messages"]) == 1
        assert '{"bubbles":[' in req["messages"][-1]["content"]


@pytest.mark.parametrize("blank", ["   ", {"text": ""}])
def test_blank_text_needs_a_valid_reaction_or_intentional_silence(blank):
    def parse(**fields):
        return parse_actions(json.dumps({"bubbles": [blank], **fields}))

    assert parse(react="invalid") is None
    assert parse(react="❤️") == Actions(react="❤")
    assert parse(no_response=True) == Actions(no_response=True)


def test_blank_private_bubble_keeps_the_whole_answer_private():
    assert parse_actions('{"bubbles":[{"text":" ","private":true},"hello"]}') == Actions(
        private=True, bubbles=[Bubble(text="hello")],
    )


# --- a cut promise keeps the instruction beside it ---------------------------------------------------------------

async def cut_promise(env, text, **kw):
    """The answer after the promise is put back once and made again."""
    script = Script(reply(said(text)), reply(said(text)))
    actions = await run_turn(
        make_client(script), [{"role": "user", "content": "hi"}], [a_tool("search")], owner_ctx(env), keep_word=True, **kw,
    )
    assert len(script.requests) == 2
    assert "Keep any instruction or command" in script.requests[1]["messages"][-1]["content"]
    return [bubble.text for bubble in actions.bubbles]


@pytest.mark.parametrize(("text", "kept"), [
    ("run <command> there and send me the code and I'll run the link command.",
     "run <command> there and send me the code."),
    ("open the app, type /link and send me what it shows, then i'll run it", "open the app, type /link and send me what it shows"),
    ("run `dom link` there and i'll run the link command", "run `dom link` there"),
    ("i'll run the link command, just send me the code", "just send me the code"),
    ("just run `dom pair` on that machine and i'll run the rest.", "just run `dom pair` on that machine."),
    ("send me the code. i'll run the link command.", "send me the code."),
])
async def test_a_false_promise_is_taken_out_and_the_instruction_stays(env, text, kept):
    assert await cut_promise(env, text) == [kept]


@pytest.mark.parametrize("text", [
    "sure, i'll run the link command for you",
    "ok and i'll run the link command",
    "i'll run it and send you the code",
])
async def test_a_promise_with_no_instruction_is_still_cut_whole(env, text):
    [left] = await cut_promise(env, text)
    assert "run" not in left


# Review of the fix: nothing but what the reader is told to do (and a condition on it) may stand beside a cut promise.
@pytest.mark.parametrize(("text", "kept"), [
    ("adding it now, send me the code", "send me the code"),
    ("on it, send me the link when you can", "send me the link when you can"),
    ("booking it now, just send me the names", "just send me the names"),
    ("on it, if it asks, just tap allow", "if it asks, just tap allow"),
])
async def test_only_the_instruction_stands_beside_a_cut_promise(env, text, kept):
    assert await cut_promise(env, text) == [kept]


@pytest.mark.parametrize(("text", "kept"), [
    ("run `dom link` there, if it asks, tap allow, and i'll run the rest", "run `dom link` there, if it asks, tap allow"),
    ("if it asks, tap allow, then i'll run it", "if it asks, tap allow"),
    ("tap allow, if it asks", "tap allow, if it asks"),
    ("once i'm done, tap allow", "tap allow"),
])
def test_a_condition_stays_with_its_instruction(text, kept):
    assert without_promise(text) == kept


@pytest.mark.parametrize("text", [
    "reply sent to mia and i'll run the link command", "restart done, i'll ping you when she answers",
    "copy is saved, i'll check the rest",
])
def test_something_reported_done_is_no_instruction(text):
    assert without_promise(text) == ""


@pytest.mark.parametrize(("text", "kept"), [
    ("tap done and i'll check it", "tap done"), ("type done and i'll run it", "type done"),
    ("share saved location and i'll look", "share saved location"),
    ("open saved messages and send it there, i'll look", "open saved messages and send it there"),
])
def test_a_button_named_done_or_saved_is_still_an_instruction(text, kept):
    assert without_promise(text) == kept


@pytest.mark.parametrize(("text", "kept", "gone"), [
    ("will let you know tomorrow, send me the code", "send me the code", "let you know"),
    ("i'm keeping an eye on it, send me the code", "send me the code", "keeping an eye"),
    ("i set the reminder and i'll ping you at 5, send me the address", "send me the address", "i set the reminder"),
    ("i added it to your calendar and i'll ping you at 5, just send me the address", "just send me the address", "added"),
])
async def test_a_false_claim_never_rides_along_with_an_instruction(env, text, kept, gone):
    [left] = await cut_promise(env, text)
    assert left.startswith(kept) and gone not in left


@pytest.mark.parametrize("text", [
    "i'll run the link command, restart the box, and install the update",
    "i'll check it, then send it over, and open the door",
    "i'll check `a` and run `b`",
    "i'll check it and just restart it for you",
])
async def test_doms_own_next_steps_are_never_turned_into_orders(env, text):
    assert without_promise(text) == ""
    [left] = await cut_promise(env, text)
    assert not any(step in left for step in ("restart", "install", "send it", "door", "run `b`"))


async def test_an_instruction_that_still_claims_something_goes_with_the_promise(env):
    text = "open the one i saved to my notes and i'll keep an eye on it"
    assert without_promise(text) == "open the one i saved to my notes"
    [left] = await cut_promise(env, text)
    assert "open the one" not in left and "saved" not in left


async def test_a_promise_about_later_keeps_the_instruction_and_says_what_is_true(env):
    [left] = await cut_promise(env, "run `dom link` there and i'll keep an eye on it")
    assert left.startswith("run `dom link` there\n") and "keep an eye" not in left
