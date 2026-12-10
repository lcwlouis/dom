"""Adaptive reasoning effort, phase 1 (docs/superpowers/specs/2026-12-08-adaptive-effort.md): Jev picks an abstract
level (off, light, deep) in the triage call, the turn settles it once, and each route maps it to its own model's wire
levels."""

import json

import httpx
import pytest

from dom import adapters, anthropic_api, effort, model_lists, turn_log
from dom.adapters import ListedModel, adapter_for, map_level
from dom.config import ModelEndpoint, ProviderEndpoint
from dom.jev import JevClient
from dom.llm import ChatClient, FallbackClient, routed_client, turn_effort
from dom.triage import Triage, triage_online

OK = {"choices": [{"message": {"role": "assistant", "content": "hi"}}], "usage": {
    "prompt_tokens": 10, "completion_tokens": 30, "completion_tokens_details": {"reasoning_tokens": 20},
}}
ANTHROPIC_OK = {"type": "message", "content": [{"type": "text", "text": "hi"}], "usage": {"input_tokens": 1, "output_tokens": 1}}

OPENROUTER = "https://openrouter.ai/api/v1"
ANTHROPIC = "https://api.anthropic.com/v1"
DEEPSEEK = "https://api.deepseek.com"
OPENAI = "https://api.openai.com/v1"
HOME = "http://192.0.2.20:8000/v1"


def listed(model="m", reasoning=True, efforts=("low", "medium", "high"), mandatory=False):  # a list read now says
    return ListedModel(model, model, reasoning, tuple(efforts), mandatory=mandatory)


# --- the per-model mapping (§2.1) -------------------------------------------------------------------------------


@pytest.mark.parametrize(("efforts", "off", "expected"), [
    (("none", "low", "high", "xhigh"), True, ("none", "low", "high")),
    (("xhigh", "max"), False, ("xhigh", "xhigh", "max")),
    (("low", "medium", "high"), False, ("low", "low", "high")),
    (("none", "low"), True, ("none", "low", "low")),  # a binary on/off home model
    (("low", "medium"), False, ("low", "low", "medium")),
    (("high",), False, ("high", "high", "high")),
    (("minimal", "low", "medium", "high"), True, ("none", "minimal", "high")),
])
def test_abstract_levels_map_to_what_the_model_supports(efforts, off, expected):
    assert tuple(map_level(level, efforts, off) for level in ("off", "light", "deep")) == expected


# --- each adapter's wire body (§2.4) -----------------------------------------------------------------------------


def _body(base_url, model, level, entry=None):
    adapter = adapter_for(base_url)
    wire = adapter.turn_effort(level, entry, model)
    request = adapter.request(base_url, model, wire, [{"role": "user", "content": "hi"}], [], "k", None)
    return wire, request.body


@pytest.mark.parametrize(("level", "sent"), [("off", "none"), ("light", "low"), ("deep", "high")])
def test_openrouter_sends_the_mapped_level(level, sent):
    entry = listed("vendor/thinker", efforts=("none", "low", "high", "xhigh"))
    wire, body = _body(OPENROUTER, "vendor/thinker", level, entry)
    assert body["reasoning"] == {"effort": sent}


def test_openrouter_mandatory_thinking_maps_off_to_light():
    entry = listed("anthropic/claude-opus-5.5", efforts=("xhigh", "max"), mandatory=True)
    assert _body(OPENROUTER, "anthropic/claude-opus-5.5", "off", entry)[1]["reasoning"] == {"effort": "xhigh"}
    assert _body(OPENROUTER, "anthropic/claude-opus-5.5", "deep", entry)[1]["reasoning"] == {"effort": "max"}


def test_an_openrouter_entry_cached_before_mandatory_was_read_never_gets_none():
    entry = listed("vendor/thinker", efforts=("none", "low", "high"), mandatory=None)
    assert _body(OPENROUTER, "vendor/thinker", "off", entry)[1]["reasoning"] == {"effort": "low"}


async def test_a_list_cached_before_mandatory_was_read_reads_it_as_unknown(tmp_path):
    from dom.store import Store
    store = Store(tmp_path, owner_id=1)
    try:
        old = {"fetched_at": 0, "models": [{"id": "a/b", "name": "B", "reasoning": True, "efforts": ["low"]}]}
        await store.kv_set(model_lists.cache_key(OPENROUTER, None), json.dumps(old))
        found = await model_lists.lookup(store, ProviderEndpoint(base_url=OPENROUTER, model="a/b"))
        assert found is not None and found.mandatory is None
    finally:
        store.close()


def test_openrouter_model_that_does_not_reason_gets_nothing():
    entry = listed("vendor/plain", reasoning=False, efforts=())
    for level in ("off", "light", "deep"):
        wire, body = _body(OPENROUTER, "vendor/plain", level, entry)
        assert wire is None and "reasoning" not in body


def test_openrouter_mandatory_flag_is_read_from_the_list():
    entry = {"id": "x/y", "supported_parameters": ["reasoning"],
             "reasoning": {"supported_efforts": ["xhigh", "max"], "mandatory": True}}
    model = adapters._OPENROUTER.listed(entry, "x/y", "Y")
    assert model.mandatory and model.efforts == ("xhigh", "max")


def test_an_openrouter_entry_without_a_reasoning_object_leaves_mandatory_unknown():
    entry = adapters._OPENROUTER.listed({"supported_parameters": ["include_reasoning", "reasoning"]}, "x/y", "Y")
    assert entry.reasoning and entry.mandatory is None
    assert _body(OPENROUTER, "x/y", "off", entry)[1]["reasoning"] == {"effort": "low"}


def test_openrouter_sends_none_only_when_the_model_lists_it():
    entry = {"id": "x/y", "supported_parameters": ["reasoning"],
             "reasoning": {"supported_efforts": ["low", "medium", "high"], "mandatory": False}}
    model = adapters._OPENROUTER.listed(entry, "x/y", "Y")
    assert model.mandatory is False
    assert _body(OPENROUTER, "x/y", "off", model)[1]["reasoning"] == {"effort": "low"}


def test_a_model_that_reasons_with_unlisted_levels_never_gets_none():
    entry = listed("vendor/thinker", efforts=())
    wire, _ = _body(HOME, "vendor/thinker", "off", entry)
    assert wire == "low"
    assert _body(HOME, "vendor/thinker", "deep", entry)[0] == "high"


def test_a_completely_unknown_model_omits_the_parameter():
    for level in ("off", "light", "deep"):
        wire, body = _body(HOME, "mystery", level, None)
        assert wire is None and "reasoning_effort" not in body
    unknown = listed("mystery", reasoning=None, efforts=())
    assert _body(OPENROUTER, "mystery", "deep", unknown)[0] is None


def test_a_probed_home_model_maps_through_its_measured_levels():
    probed = listed("home-model", efforts=("none", "low", "high"))
    assert [_body(HOME, "home-model", level, probed)[1].get("reasoning_effort") for level in ("off", "light", "deep")] == [
        "none", "low", "high",
    ]


@pytest.mark.parametrize(("level", "thinking", "effort_sent"), [
    ("off", {"type": "disabled"}, None), ("light", {"type": "enabled"}, "low"), ("deep", {"type": "enabled"}, "high"),
])
def test_deepseek_direct(level, thinking, effort_sent):
    wire, body = _body(DEEPSEEK, "deepseek-chat", level)
    assert body["thinking"] == thinking
    assert body.get("reasoning_effort") == effort_sent


@pytest.mark.parametrize(("level", "thinking", "effort_sent"), [
    ("off", {"type": "disabled"}, None), ("light", {"type": "adaptive"}, "low"), ("deep", {"type": "adaptive"}, "high"),
])
def test_anthropic_adaptive_model(level, thinking, effort_sent):
    wire, body = _body(ANTHROPIC, "claude-sonnet-5", level)
    assert body["thinking"] == thinking
    assert body.get("output_config", {}).get("effort") == effort_sent


def test_anthropic_sonnet_5_5_turns_thinking_off_with_between_tools():
    """Sonnet 5.5 refuses `disabled`; `between_tools` is its thinking-off setting, with no other field and no effort."""
    wire, body = _body(ANTHROPIC, "claude-sonnet-5-5", "off")
    assert wire == "none" and body["thinking"] == {"type": "between_tools"} and "output_config" not in body
    assert _body(ANTHROPIC, "claude-sonnet-5-5", "light")[1]["thinking"] == {"type": "adaptive"}


@pytest.mark.parametrize("model", [
    "claude-opus-5-5", "claude-fable-5", "claude-fable-5-1", "claude-fable-5-2", "claude-mythos-5-1", "claude-mythos-5-2",
])
def test_anthropic_models_that_always_think_map_off_to_light(model):
    wire, body = _body(ANTHROPIC, model, "off")
    assert wire == "low" and body["thinking"] == {"type": "adaptive"}
    # a fixed "none" on one keeps sending no thinking field rather than a refused `disabled`
    fixed = anthropic_api.build_request(model, [{"role": "user", "content": "hi"}], [], reasoning_effort="none")
    assert "thinking" not in fixed


def test_anthropic_none_disables_thinking_on_models_that_take_it():
    for model in ("claude-opus-4-8", "claude-sonnet-5", "claude-opus-5", "claude-haiku-5-5"):
        body = anthropic_api.build_request(model, [{"role": "user", "content": "hi"}], [], reasoning_effort="none")
        assert body["thinking"] == {"type": "disabled"}
        assert "output_config" not in body


def _anthropic_entry(disabled, between_tools):
    types = {"adaptive": {"supported": True}, "enabled": {"supported": False}}
    if disabled is not None:
        types["disabled"] = {"supported": disabled}
    if between_tools is not None:
        types["between_tools"] = {"supported": between_tools}
    return {"id": "x", "capabilities": {
        "effort": {"supported": True, "low": {"supported": True}, "high": {"supported": True}},
        "thinking": {"supported": True, "types": types},
    }}


@pytest.mark.parametrize(("model", "disabled", "between_tools", "mandatory"), [
    ("claude-opus-5-5", False, False, True),
    ("claude-opus-4-8", True, False, False),
    ("claude-sonnet-5-5", False, True, False),  # thinking goes off through between_tools
    ("claude-new-model", False, True, True),  # Dom only sends between_tools to the models it knows take it
    ("claude-opus-4-8", None, None, None),  # a list that doesn't say
])
def test_anthropic_mandatory_is_read_from_the_model_capabilities(model, disabled, between_tools, mandatory):
    entry = adapters._ANTHROPIC.listed(_anthropic_entry(disabled, between_tools), model, "M")
    assert entry.reasoning and entry.mandatory is mandatory
    if mandatory:
        assert adapters._ANTHROPIC.turn_effort("off", entry, model) == "low"


def test_anthropic_budget_model():
    assert "thinking" not in _body(ANTHROPIC, "claude-3-7-sonnet-latest", "off")[1]
    assert _body(ANTHROPIC, "claude-3-7-sonnet-latest", "light")[1]["thinking"]["budget_tokens"] == anthropic_api.THINKING_BUDGETS["minimal"]
    assert _body(ANTHROPIC, "claude-3-7-sonnet-latest", "deep")[1]["thinking"]["budget_tokens"] == anthropic_api.THINKING_BUDGETS["high"]


def test_anthropic_history_with_thinking_blocks_sent_at_off():
    """A reply from an earlier deep turn keeps its signed thinking blocks; a later turn at off disables thinking."""
    earlier = {
        "role": "assistant", "content": "sure",
        anthropic_api.CONTENT_KEY: {"model": "claude-sonnet-5-5", "blocks": [
            {"type": "thinking", "thinking": "hmm", "signature": "sig"}, {"type": "text", "text": "sure"},
        ]},
    }
    wire = [{"role": "user", "content": "hi"}, earlier, {"role": "user", "content": "ok"}]
    body = anthropic_api.build_request("claude-sonnet-5-5", wire, [], reasoning_effort="none")
    assert body["thinking"] == {"type": "between_tools"}
    assert body["messages"][1]["content"][0]["type"] == "thinking"


def test_openai_reasoning_family_never_gets_none():
    assert [_body(OPENAI, "gpt-5.2", level)[1].get("reasoning_effort") for level in ("off", "light", "deep")] == [
        "low", "low", "high",
    ]
    assert _body(OPENAI, "gpt-4.1", "deep")[0] is None


# --- triage (§3.1) -----------------------------------------------------------------------------------------------


def _jev_with(answers, seen):
    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"answers": answers})
    return respond


BASE = {"action": {"type": "choice", "choice": "reply", "confidence": 0.9}}


@pytest.mark.parametrize(("answer", "level"), [
    ({"choice": "off", "confidence": 0.70}, "off"),
    ({"choice": "off", "confidence": 0.69}, "light"),
    ({"choice": "deep", "confidence": 0.55}, "deep"),
    ({"choice": "deep", "confidence": 0.54}, "light"),
    # Jev's probabilities rule when it gives them: live hard questions put deep at 0.65-0.84, confidence 0.53-0.79.
    ({"choice": "deep", "confidence": 0.53, "probabilities": {"off": 0.01, "light": 0.07, "deep": 0.65}}, "deep"),
    ({"choice": "deep", "confidence": 0.25, "probabilities": {"off": 0.01, "light": 0.43, "deep": 0.44}}, "light"),
    ({"choice": "off", "confidence": 0.33, "probabilities": {"off": 0.5, "light": 0.46, "deep": 0.04}}, "light"),
    ({"choice": "off", "confidence": 0.66, "probabilities": {"off": 0.72, "light": 0.28, "deep": 0}}, "off"),
    ({"choice": "light", "confidence": 0.2}, "light"),
    ({"choice": "think hard", "confidence": 0.99}, None),
    ({"confidence": 0.99}, None),
    (None, None),
])
async def test_triage_asks_the_effort_question_in_the_same_call(answer, level):
    seen = []
    answers = {**BASE, **({"effort": {"type": "choice", **answer}} if answer is not None else {})}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_jev_with(answers, seen))) as http:
        verdict = await triage_online(JevClient(http, "k", "~typesafe/jev-latest"), "card", "<w/>")
    assert len(seen) == 1
    assert set(seen[0]["questions"]["effort"]["criteria"]) == {"off", "light", "deep"}
    assert verdict.effort_level == level


# --- the turn's level (§3.2) -------------------------------------------------------------------------------------


def _verdict(choice, confidence=0.95, **extra):
    return Triage("reply", None, None, True, 0.9, effort=choice, effort_confidence=confidence, **extra)


def test_jev_choice_is_the_turn_level():
    turn = effort.settle(_verdict("off"), group=False)
    assert (turn.level, turn.source, turn.floor) == ("off", "jev", None)
    assert effort.settle(_verdict("deep"), group=False).level == "deep"


def test_unjudged_or_failed_turns_get_light():
    turn = effort.settle(None, group=False)
    assert (turn.level, turn.source) == ("light", "default")
    assert effort.settle(_verdict(None, None), group=False).level == "light"


def test_groups_are_capped_at_light():
    turn = effort.settle(_verdict("deep"), group=True)
    assert (turn.level, turn.floor) == ("light", "group_cap")
    assert effort.settle(_verdict("off"), group=True).level == "off"


@pytest.mark.parametrize("reason", ["skill", "long"])
def test_floors_known_from_triage_lift_off_to_light(reason):
    verdict = _verdict("off", skill="calendar" if reason == "skill" else None, likely_long=reason == "long")
    turn = effort.settle(verdict, group=False)
    assert (turn.level, turn.floor) == ("light", reason)


@pytest.mark.parametrize("reason", ["tool", "media"])
def test_floors_found_while_composing_lift_off_to_light(reason):
    turn = effort.settle(_verdict("off"), group=False)
    turn.floor_at_light(reason)
    assert (turn.level, turn.floor) == ("light", reason)
    deep = effort.settle(_verdict("deep"), group=False)
    deep.floor_at_light(reason)
    assert (deep.level, deep.floor) == ("deep", None)


def test_the_effort_event_and_step_are_logged_once():
    trace = turn_log.TurnTrace()
    turn = effort.settle(_verdict("off", 0.82), group=False)
    with turn_log.track(trace):
        turn.log()
        turn.log()
    events = [event for event in trace.events if event["type"] == "effort"]
    assert len(events) == 1
    assert {key: events[0][key] for key in ("level", "source", "floor", "phase")} == {
        "level": "off", "source": "jev", "floor": None, "phase": 1,
    }
    assert "effort=off (jev 0.82)" in trace.steps
    fixed, fixed_trace = effort.settle(None, group=False), turn_log.TurnTrace()
    fixed.source = "fixed"
    with turn_log.track(fixed_trace):
        fixed.log()
    assert [event["source"] for event in fixed_trace.events] == ["fixed"] and not fixed_trace.steps


# --- one level per turn, mapped per route (§3.3) -----------------------------------------------------------------


def _chat(http, base_url, model, entry=None, effort_value="auto"):
    client = ChatClient(ModelEndpoint(base_url=base_url, model=model, reasoning_effort=effort_value), "k", http)
    client.listed = entry
    return client


async def test_every_call_of_a_turn_sends_the_same_level_through_its_own_route():
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append((request.url.host, json.dumps(body.get("reasoning")), body.get("reasoning_effort")))
        if request.url.host == "192.0.2.20":
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json=OK)

    trace = turn_log.TurnTrace()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        home = _chat(http, HOME, "home-model", listed("home-model", efforts=("none", "low", "high")))
        cloud = _chat(http, OPENROUTER, "x/thinker", listed("x/thinker", efforts=("xhigh", "max"), mandatory=True))
        client = FallbackClient(home, cloud)
        with turn_log.track(trace), turn_effort(effort.settle(_verdict("off"), group=False)):
            await client.complete([], [])
            await client.complete([], [], once=True)
    assert set(sent) == {("192.0.2.20", "null", "none"), ("openrouter.ai", '{"effort": "xhigh"}', None)}
    calls = [(call.level, call.effort) for call in trace.model_calls if call.status == 200]
    assert calls == [("off", "xhigh"), ("off", "xhigh")]
    assert all(call.reasoning_tokens == 20 for call in trace.model_calls if call.status == 200)


async def test_outside_a_turn_auto_sends_no_effort_and_fixed_levels_are_kept():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content).get("reasoning"))
        return httpx.Response(200, json=OK)

    entry = listed("x/thinker", efforts=("none", "low", "high"))
    trace = turn_log.TurnTrace()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with turn_log.track(trace):
            await _chat(http, OPENROUTER, "x/thinker", entry).complete([], [])
            with turn_effort(effort.settle(_verdict("off"), group=False)):
                await _chat(http, OPENROUTER, "x/thinker", entry, effort_value="high").complete([], [])
    assert sent == [None, {"effort": "high"}]  # background work keeps the server's own default, as before auto
    assert [(call.level, call.effort) for call in trace.model_calls] == [(None, None), (None, "high")]


def _refusing(field_word, sent, status=400):
    """A server that refuses every request carrying a reasoning field, with an error naming `field_word`."""
    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if "reasoning" in body or "thinking" in body:
            return httpx.Response(status, json={"error": {"message": f"Unsupported value for {field_word}: none"}})
        return httpx.Response(200, json=OK)
    return handler


@pytest.mark.parametrize("word", ["reasoning.effort", "reasoning_effort", "thinking.type"])
async def test_a_refused_effort_at_auto_is_retried_once_without_it(word, caplog):
    sent = []
    entry = listed("x/thinker", efforts=("none", "low", "high"))
    trace = turn_log.TurnTrace()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_refusing(word, sent))) as http:
        client = _chat(http, OPENROUTER, "x/thinker", entry)
        with turn_log.track(trace), turn_effort(effort.settle(_verdict("off"), group=False)):
            with caplog.at_level("WARNING", logger="dom.llm"):
                assert (await client.complete([], []))["content"] == "hi"
                sent.clear()
                await client.complete([], [])  # a later call sends no effort, so it is not refused or logged again
    assert len(sent) == 1 and "reasoning" not in sent[-1]
    assert len([record for record in caplog.records if "refused" in record.getMessage()]) == 1


async def test_a_refused_effort_is_remembered_and_not_sent_again():
    sent = []
    entry = listed("x/thinker", efforts=("none", "low", "high"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_refusing("reasoning.effort", sent))) as http:
        with turn_effort(effort.settle(_verdict("off"), group=False)):
            await _chat(http, OPENROUTER, "x/thinker", entry).complete([], [])
            assert ["reasoning" in body for body in sent] == [True, False]
            sent.clear()
            # a later call, even through a rebuilt client (a settings save), sends no effort and makes one request
            assert (await _chat(http, OPENROUTER, "x/thinker", entry).complete([], []))["content"] == "hi"
    assert len(sent) == 1 and "reasoning" not in sent[0]


async def test_a_refusal_is_remembered_only_for_its_model_and_value():
    sent = []
    entry = listed("x/thinker", efforts=("none", "low", "high"))
    other = listed("x/other", efforts=("none", "low", "high"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_refusing("reasoning.effort", sent))) as http:
        with turn_effort(effort.settle(_verdict("off"), group=False)):
            await _chat(http, OPENROUTER, "x/thinker", entry).complete([], [])
            sent.clear()
            await _chat(http, OPENROUTER, "x/other", other).complete([], [])  # another model is still tried
            assert ["reasoning" in body for body in sent] == [True, False]
            sent.clear()
        with turn_effort(effort.settle(_verdict("deep"), group=False)):
            await _chat(http, OPENROUTER, "x/thinker", entry).complete([], [])  # another value is still tried
    assert ["reasoning" in body for body in sent] == [True, False]


async def test_a_refused_fixed_effort_or_an_unrelated_400_is_not_retried():
    for effort_value, word in (("high", "reasoning.effort"), ("auto", "messages.0.content")):
        sent = []
        entry = listed("x/thinker", efforts=("none", "low", "high"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(_refusing(word, sent))) as http:
            client = _chat(http, OPENROUTER, "x/thinker", entry, effort_value=effort_value)
            with turn_effort(effort.settle(_verdict("off"), group=False)), pytest.raises(httpx.HTTPStatusError):
                await client.complete([], [])
        assert len(sent) == 1


# --- config and routing (§3.4) -----------------------------------------------------------------------------------


def test_auto_is_accepted_on_chat_and_its_fallbacks(tmp_path):
    from dom.config import Config
    config = Config.model_validate({"home": tmp_path, "models": {"chat": {
        "base_url": OPENROUTER, "model": "a/b", "reasoning_effort": "auto",
        "fallbacks": [{"base_url": DEEPSEEK, "model": "deepseek-chat", "reasoning_effort": "auto"}],
    }}})
    assert [item.reasoning_effort for item in config.providers("chat")] == ["auto", "auto"]


@pytest.mark.parametrize("role", ["drafting", "escalation", "media"])
def test_auto_is_refused_on_other_roles(role, tmp_path):
    from dom.config import Config
    with pytest.raises(ValueError, match="for models.chat and its fallbacks only"):
        Config.model_validate({"home": tmp_path, "models": {role: {"base_url": OPENROUTER, "model": "a/b", "reasoning_effort": "auto"}}})


def test_a_chat_route_without_a_fixed_level_runs_at_auto_and_a_fixed_level_is_kept(tmp_path):
    from dom.config import Config
    config = Config.model_validate({"home": tmp_path, "models": {
        "chat": {"base_url": OPENROUTER, "model": "a/b", "fallbacks": [
            {"base_url": OPENROUTER, "model": "c/d", "reasoning_effort": "high"},
        ]},
        "drafting": {"base_url": OPENROUTER, "model": "e/f"},
    }})
    http = httpx.AsyncClient()
    chat = routed_client(config, "chat", http)
    assert [provider.endpoint.reasoning_effort for provider in chat.providers] == ["auto", "high"]
    drafting = routed_client(config, "drafting", http)
    assert [provider.endpoint.reasoning_effort for provider in drafting.providers] == [None, None, "high"]


def test_the_effort_check_accepts_auto():
    entry = model_lists.ModelList((listed("a/b", reasoning=False, efforts=()),), 0)
    assert model_lists.effort_error(entry, "a/b", "auto") is None


async def test_the_listed_entry_is_found_from_the_list_or_a_probe(tmp_path):
    from dom.store import Store
    store = Store(tmp_path, owner_id=1)
    try:
        await model_lists.remember(store, OPENROUTER, "OPENROUTER_API_KEY", (listed("a/b", mandatory=True),))
        found = await model_lists.lookup(store, ProviderEndpoint(
            base_url=OPENROUTER, model="a/b", api_key_env="OPENROUTER_API_KEY"))
        assert found is not None and found.mandatory
        assert await model_lists.lookup(store, ProviderEndpoint(base_url=HOME, model="home")) is None
        await model_lists.remember_probe(store, HOME, "home", ("none", "low", "high"))
        probed = await model_lists.lookup(store, ProviderEndpoint(base_url=HOME, model="home"))
        assert probed is not None and probed.reasoning and probed.efforts == ("none", "low", "high")
    finally:
        store.close()


async def test_measuring_a_home_route_keeps_the_levels_it_accepts():
    def handler(request):
        level = json.loads(request.content).get("reasoning_effort")
        if level in ("minimal", "xhigh", "max"):
            return httpx.Response(400, json={"error": "bad effort"})
        thinking = 0 if level == "none" else 12
        message = {"role": "assistant", "content": "OK", **({"reasoning_content": "hmm"} if thinking else {})}
        return httpx.Response(200, json={"choices": [{"message": message}], "usage": {
            "completion_tokens": 13, "completion_tokens_details": {"reasoning_tokens": thinking}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        levels = await effort.measure(http, ProviderEndpoint(base_url=HOME, model="home"), None)
    assert levels == ("none", "low", "medium", "high")


async def test_a_home_route_that_still_thinks_at_none_cannot_turn_off():
    def handler(request):
        message = {"role": "assistant", "content": "OK", "reasoning_content": "hmm"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        levels = await effort.measure(http, ProviderEndpoint(base_url=HOME, model="home"), None)
    assert "none" not in levels and levels[0] == "minimal"


# --- a dispatched turn ---------------------------------------------------------------------------------------------


class EffortJev:
    def __init__(self, effort_answer):
        self.effort_answer = effort_answer

    async def decide(self, state, questions):
        if "action" not in questions:
            return dict.fromkeys(questions)
        return {
            "action": {"type": "choice", "choice": "reply", "confidence": 1},
            "emoji": {"type": "choice", "choice": "👍"},
            "done": {"type": "choice", "choice": "yes", "confidence": 1},
            "effort": self.effort_answer,
        }


OFF = {"type": "choice", "choice": "off", "confidence": 0.9}


@pytest.mark.parametrize(("chat", "answer", "sent", "floor"), [
    ("owner", OFF, "none", None),
    ("photo", OFF, "low", "media"),
    ("owner", {"type": "choice", "choice": "deep", "confidence": 0.9}, "high", None),
    ("owner", None, "low", None),
    ("group", {"type": "choice", "choice": "deep", "confidence": 0.95}, "low", "group_cap"),
])
async def test_a_dispatched_turn_runs_at_the_level_jev_picked(make_app, chat, answer, sent, floor):
    from dom.dispatch import Dispatcher
    from dom.presence import Presence, parse_habits
    from dom.telegram.handlers import handle_message
    from tghelpers import GROUP, OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg, turn_requests

    from aiogram.types import PhotoSize

    chat_id = GROUP if chat == "group" else OWNER
    app = make_app()
    app.client.endpoint = app.client.endpoint.model_copy(update={"reasoning_effort": "auto"})
    await model_lists.remember_probe(app.store, "https://llm.test/v1", "m", ("none", "low", "high"))
    clock = Clock()
    presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
    app.dispatch = Dispatcher(app, presence, EffortJev(answer), no_sleep, clock)
    await app.store.set_chat_auth_status(chat_id, "approved")
    await app.dispatch.presence.go_online(chat_id, parse_habits(""))
    traces = []
    turn_log.set_sink(traces.append)
    try:
        extra = {"text": None, "photo": [PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)]} if chat == "photo" else {}
        await handle_message(app, tg(msg_id=1, chat_id=chat_id, **({} if chat == "group" else {"sender": OWNER}), **extra))
        await drain_dispatch(app.dispatch)
    finally:
        turn_log.set_sink(None)
    requests = turn_requests(app)
    assert requests and {request.get("reasoning_effort") for request in requests} == {sent}
    events = [event for trace in traces for event in trace.events if event["type"] == "effort"]
    assert len(events) == 1 and events[0]["floor"] == floor
    calls = [call for trace in traces for call in trace.model_calls if call.kind == "chat"]
    assert calls and all(call.effort == sent and call.level == events[0]["level"] for call in calls)


async def _dispatch_owner_turn(make_app, probe=True):
    from dom.dispatch import Dispatcher
    from dom.presence import Presence, parse_habits
    from dom.telegram.handlers import handle_message
    from tghelpers import OWNER, Clock, FixedRandom, drain_dispatch, no_sleep, tg, turn_requests

    app = make_app()
    app.client.endpoint = app.client.endpoint.model_copy(update={"reasoning_effort": "auto"})
    if probe:
        await model_lists.remember_probe(app.store, "https://llm.test/v1", "m", ("none", "low", "high"))
    clock = Clock()
    presence = Presence(app.store, app.dispatch.presence.tz, FixedRandom(), clock)
    app.dispatch = Dispatcher(app, presence, EffortJev(OFF), no_sleep, clock)
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))
    traces = []
    turn_log.set_sink(traces.append)
    try:
        await handle_message(app, tg(msg_id=1, chat_id=OWNER, sender=OWNER))
        await drain_dispatch(app.dispatch)
    finally:
        turn_log.set_sink(None)
    events = [event for trace in traces for event in trace.events if event["type"] == "effort"]
    return turn_requests(app), events


async def test_a_turn_on_an_unknown_model_logs_unknown_model_and_sends_nothing(make_app):
    requests, events = await _dispatch_owner_turn(make_app, probe=False)
    assert requests and all("reasoning_effort" not in request for request in requests)
    assert [event["source"] for event in events] == ["unknown_model"]


async def test_a_failed_model_list_read_does_not_fail_the_turn(make_app, monkeypatch, caplog):
    from dom import dispatch

    async def broken(store, client):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(dispatch, "attach_listed", broken)
    with caplog.at_level("WARNING"):
        requests, events = await _dispatch_owner_turn(make_app)
    assert requests and all("reasoning_effort" not in request for request in requests)
    assert [event["source"] for event in events] == ["unknown_model"]
    assert any("database is locked" in record.getMessage() or record.exc_info for record in caplog.records)


async def test_attach_says_whether_any_auto_model_is_known(tmp_path):
    from dom.store import Store
    store = Store(tmp_path, owner_id=1)
    try:
        async with httpx.AsyncClient() as http:
            fixed = _chat(http, HOME, "home", effort_value="high")
            unknown = _chat(http, HOME, "home")
            assert await model_lists.attach(store, fixed) == "fixed"
            assert await model_lists.attach(store, unknown) == "unknown"
            assert await model_lists.attach(store, FallbackClient(unknown, _chat(http, ANTHROPIC, "claude-sonnet-5"))) == "known"
            await model_lists.remember_probe(store, HOME, "home", ("none", "low"))
            assert await model_lists.attach(store, unknown) == "known"
    finally:
        store.close()


# --- the dashboard -------------------------------------------------------------------------------------------------

from test_web_model_settings import API, ORIGIN_HEADER, PRIMARY, _save, dashboard  # noqa: E402, F401  (the fixture)


async def test_the_dashboard_saves_auto_on_chat_only(dashboard):
    app, path, browser = dashboard

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        refused = await _save(client, "drafting", dict(PRIMARY, reasoning_effort="auto"))
        assert refused.status_code == 422 and "models.chat" in refused.text
        saved = await _save(client, "chat", dict(PRIMARY, reasoning_effort="auto"))
        assert saved.status_code == 200, saved.text
        assert 'reasoning_effort = "auto"' in path.read_text()


async def test_testing_a_home_chat_route_measures_its_levels(dashboard):
    app, path, browser = dashboard
    sent = []

    def handler(request):
        level = json.loads(request.content).get("reasoning_effort")
        sent.append(level)
        if level in ("minimal", "xhigh", "max"):
            return httpx.Response(400, json={"error": "no"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http, browser() as client:
        app.client = ChatClient(app.config.models["chat"], None, http)
        revision = (await client.get(API)).json()["revision"]
        result = (await client.post(API + "/test", headers=ORIGIN_HEADER, json={
            "revision": revision, "role": "chat", "index": 0,
        })).json()
        first, sent[:] = list(sent), []
        await client.post(API + "/test", headers=ORIGIN_HEADER, json={"revision": revision, "role": "chat", "index": 0})
    assert result["ok"] is True
    assert first[0] is None  # the probe itself: auto, with nothing known yet, sends no effort
    assert sent[0] == "low"  # once measured, the test sends what a turn at light would
    found = await model_lists.lookup(app.store, ProviderEndpoint(**PRIMARY))
    assert found is not None and found.efforts == ("none", "low", "medium", "high")
