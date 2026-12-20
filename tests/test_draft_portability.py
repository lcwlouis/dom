"""Portability of draft_plugin page wire encoding across local Qwen, aliased, non-Qwen and mixed multi-step routes."""

import copy
import json
import tomllib
from types import SimpleNamespace

import httpx
import pytest

from dom import anthropic_api
from dom.adapters import ListedModel
from dom.config import ModelEndpoint, load_config, validate_config
from dom.llm import ChatClient, FallbackClient
from dom.plugins import draft_stream
from dom.plugins.tools import DRAFT_PLUGIN_TOOL, draft_page_spec


def _chunk(delta=None, finish=None):
    return {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}


def _sse(*events):
    return [*(f"data: {json.dumps(event)}\n\n" for event in events), "data: [DONE]\n\n"]


class _Stream(httpx.AsyncByteStream):
    def __init__(self, pieces):
        self.pieces = pieces

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece.encode()


def _streaming(pieces, status=200):
    return httpx.Response(status, headers={"content-type": "text/event-stream"}, stream=_Stream(pieces))


async def _nosleep(_):
    return None


def _client(
    handler,
    *,
    base_url="http://home/v1",
    model="home",
    kind="chat",
    stream_draft_page=None,
    listed=None,
    endpoint=None,
):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ep = endpoint or ModelEndpoint(base_url=base_url, model=model, api_key_env=None)
    chat = ChatClient(ep, None, http, sleep=_nosleep, kind=kind, stream_draft_page=stream_draft_page)
    if listed is not None:
        chat.listed = listed
    return chat


SAMPLE_PAGE = {
    "scope": "group",
    "shared_state": True,
    "records": {
        "fields": ["item", "amount"],
        "list_total": "amount",
        "create": {"input": ["Soap", "2.40"], "values": ["Soap", "240"], "row": "Soap 2.40"},
        "edit": {"input": ["Soap", "2.60"], "values": ["Soap", "260"], "row": "Soap 2.60"},
        "other": {"input": ["Ink", "1.80"], "values": ["Ink", "180"], "row": "Ink 1.80"},
        "reject": [{"values": ["", "2.40"], "message": "Item is required"}],
    },
}


# --- Model selection and explicit capability/config opt-in -----------------------------------------------------------


@pytest.mark.parametrize("model, base_url", [
    ("home", "http://home/v1"),
    ("default", "http://home:8000/v1"),
    ("bench-candidate", "http://vllm:8000/v1"),
    ("muse-glimmer-1.5", "http://vllm:8000/v1"),
    ("meta-llama/Llama-3.3-70B-Instruct", "http://127.0.0.1:8000/v1"),
    ("mistral-small-24b", "https://localmodel/v1"),
    ("gemma-3-27b-it", "http://localhost:8080/v1"),
    ("deepseek-r1-distill-llama-70b", "http://home/v1"),
])
async def test_non_qwen_local_models_default_to_standard_object_schema(model, base_url):
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        args = json.dumps({"name": "ledger", "brief": "Track items", "page": SAMPLE_PAGE})
        return _streaming(_sse(
            _chunk({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "draft_plugin", "arguments": args}}]}),
            _chunk(finish="tool_calls"),
        ))

    chat = _client(handler, base_url=base_url, model=model)
    assert chat.streams is True
    assert chat.streams_draft_page is False
    reply = await chat.complete([{"role": "user", "content": "make a ledger"}], [draft])

    wire_page = seen[0]["tools"][0]["function"]["parameters"]["properties"]["page"]
    assert wire_page["type"] == "object"
    assert draft_stream.OBJECT_GUIDANCE in wire_page["description"]
    assert seen[0]["stream"] is True
    parsed = json.loads(reply["tool_calls"][0]["function"]["arguments"])
    assert parsed["page"] == SAMPLE_PAGE
    assert draft_page_spec(parsed["page"])["records"]["list_total"] == "amount"


@pytest.mark.parametrize("model", [
    "Qwen/Qwen2.5-32B-Instruct",
    "qwen3-32b",
    "qwen3.5-27b-awq",
    "qwen4-35b-a3b-fp8",
    "local-qwen",
    "vllm_qwen_alias",
])
async def test_qwen_local_models_stream_string_page_and_restore(model):
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        args = json.dumps({"name": "ledger", "brief": "Track items", "page": json.dumps(SAMPLE_PAGE)})
        return _streaming(_sse(
            _chunk({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "draft_plugin", "arguments": args}}]}),
            _chunk(finish="tool_calls"),
        ))

    chat = _client(handler, base_url="http://home:8000/v1", model=model)
    assert chat.streams_draft_page is True
    reply = await chat.complete([{"role": "user", "content": "make a ledger"}], [draft])

    wire_page = seen[0]["tools"][0]["function"]["parameters"]["properties"]["page"]
    assert wire_page["type"] == "string"
    assert draft_stream.OBJECT_GUIDANCE not in wire_page["description"]
    parsed = json.loads(reply["tool_calls"][0]["function"]["arguments"])
    assert parsed["page"] == SAMPLE_PAGE


@pytest.mark.parametrize("base_url, kind, override", [
    ("https://openrouter.ai/api/v1", "chat", None),
    ("https://api.groq.com/openai/v1", "chat", True),
    ("https://api.openai.com/v1", "chat", True),
    ("https://model.example.com/v1", "chat", True),
    ("http://home/v1", "media", True),
    ("http://home/v1", "escalation", True),
])
def test_hosted_and_non_chat_routes_never_use_string_page_even_for_qwen_or_opt_in(base_url, kind, override):
    chat = _client(
        lambda request: httpx.Response(200, json={}),
        base_url=base_url,
        model="Qwen/Qwen3-32B",
        kind=kind,
        stream_draft_page=override,
    )
    assert chat.streams_draft_page is False


async def test_aliased_local_model_supports_explicit_client_endpoint_and_listed_opt_in():
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        args = json.dumps({"name": "ledger", "brief": "Track items", "page": json.dumps({"none": True})})
        return _streaming(_sse(
            _chunk({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "draft_plugin", "arguments": args}}]}),
            _chunk(finish="tool_calls"),
        ))

    # 1. Opaque alias without opt-in or Qwen listing stays standard object schema.
    default_chat = _client(handler, model="default")
    assert default_chat.streams_draft_page is False

    # 2. Explicit ChatClient opt-in enables string page for an opaque alias.
    opted_in = _client(handler, model="default", stream_draft_page=True)
    assert opted_in.streams_draft_page is True
    reply = await opted_in.complete([], [draft])
    assert seen[-1]["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "string"
    assert json.loads(reply["tool_calls"][0]["function"]["arguments"])["page"] == {"none": True}

    # 3. Matching ListedModel display name reveals Qwen behind an opaque alias.
    named_alias = _client(
        handler,
        model="default",
        listed=ListedModel("default", "Qwen4-35B-A3B-FP8", True, ("low", "high")),
    )
    assert named_alias.streams_draft_page is True

    # 4. Matching listed weights root or capability flag opts in; mismatched/stale listing is ignored.
    rooted = SimpleNamespace(id="default", name="default", root="/srv/weights/qwen4-35b-a3b-fp8")
    assert _client(handler, model="default", listed=rooted).streams_draft_page is True

    cap_listed = SimpleNamespace(id="default", name="default", stream_draft_page=True)
    assert _client(handler, model="default", listed=cap_listed).streams_draft_page is True

    stale_listed = ListedModel("qwen3-32b", "Qwen3-32B", True, ("low", "high"))
    assert _client(handler, model="default", listed=stale_listed).streams_draft_page is False

    # 5. Endpoint-level ProviderEndpoint config flag opts in/out with precedence.
    ep_opt_in = ModelEndpoint(
        base_url="http://home/v1", model="default", api_key_env=None,
        stream_draft_page=True,
    )
    assert _client(handler, endpoint=ep_opt_in).streams_draft_page is True

    # Explicit False overrides Qwen model name and listed opt-in.
    ep_opt_out = ModelEndpoint(
        base_url="http://home/v1", model="Qwen/Qwen3-32B", api_key_env=None,
        stream_draft_page=False,
    )
    assert _client(handler, endpoint=ep_opt_out, listed=cap_listed).streams_draft_page is False
    assert _client(handler, model="Qwen/Qwen3-32B", stream_draft_page=False).streams_draft_page is False
    assert _client(handler, endpoint=ep_opt_out, stream_draft_page=True).streams_draft_page is True


def test_should_stream_page_capability_precedence_and_non_bool_guards():
    endpoint = ModelEndpoint(base_url="http://home/v1", model="default", api_key_env=None)
    listed = SimpleNamespace(id="default", name="Qwen4-35B", stream_draft_page=False)
    caps_on = SimpleNamespace(stream_draft_page=True)
    caps_bad = SimpleNamespace(stream_draft_page="yes")

    # Explicit False on matching listed entry beats both Qwen name and adapter capability.
    assert draft_stream.should_stream_page(endpoint, listed, capabilities=caps_on) is False
    # Adapter capability works when neither client, endpoint nor listed overrides it.
    assert draft_stream.should_stream_page(endpoint, None, capabilities=caps_on) is True
    # Non-boolean attributes are ignored safely.
    assert draft_stream.should_stream_page(endpoint, None, capabilities=caps_bad) is False


# --- Follow-up wire history, immutability, metadata and mixed multi-step turns ---------------------------------------


async def test_qwen_followup_rewrites_previous_draft_tool_calls_on_wire_without_mutating_internal_history():
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    other_tool = {"type": "function", "function": {"name": "page_capabilities", "parameters": {"type": "object"}}}
    tools = [draft, other_tool]
    tools_before = copy.deepcopy(tools)

    rejected_page = {**SAMPLE_PAGE, "value_label": "Untrusted", "start": 0, "buttons": []}
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            args = json.dumps({"name": "ledger", "brief": "Track items", "page": json.dumps(rejected_page)})
            return _streaming(_sse(
                _chunk({"reasoning": "First attempt."}),
                _chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                        "function": {"name": "draft_plugin", "arguments": args}}]}),
                _chunk(finish="tool_calls"),
            ))
        args = json.dumps({"name": "ledger", "brief": "Track items", "page": json.dumps(SAMPLE_PAGE)})
        return _streaming(_sse(
            _chunk({"reasoning": "Fixed attempt."}),
            _chunk({"tool_calls": [{"index": 0, "id": "c2", "type": "function",
                                    "function": {"name": "draft_plugin", "arguments": args}}]}),
            _chunk(finish="tool_calls"),
        ))

    qwen = _client(handler, model="Qwen/Qwen3-32B")
    messages = [{"role": "user", "content": "Make a shared expense list."}]

    # Step 1: Qwen emits string page; restored to native object internally.
    reply1 = await qwen.complete(messages, tools)
    assert reply1["reasoning_content"] == "First attempt."
    assert json.loads(reply1["tool_calls"][0]["function"]["arguments"])["page"] == rejected_page

    # Enrich reply1 with sibling tool call and extra metadata to ensure nothing is dropped or mutated.
    reply1["custom_msg_meta"] = {"step": 1}
    reply1["tool_calls"][0]["provider_meta"] = "keep-call"
    reply1["tool_calls"][0]["function"]["extra_fn"] = "keep-fn"
    reply1["tool_calls"].append({
        "id": "c1b",
        "type": "function",
        "function": {"name": "page_capabilities", "arguments": json.dumps({"scope": "group", "state": "records"})},
    })
    messages.extend([
        reply1,
        {"role": "tool", "tool_call_id": "c1", "content": "error: omit value_label, start, buttons"},
        {"role": "tool", "tool_call_id": "c1b", "content": "ok"},
        {"role": "user", "content": "Fix the page and retry."},
    ])
    messages_before = copy.deepcopy(messages)

    # Step 2: Follow-up to Qwen must send string page in BOTH tool schema and step-1 assistant tool_calls.
    reply2 = await qwen.complete(messages, tools)

    assert len(seen) == 2
    wire_step2 = seen[1]
    assert wire_step2["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "string"

    wire_assistant = wire_step2["messages"][1]
    assert wire_assistant["reasoning_content"] == "First attempt."
    assert wire_assistant["custom_msg_meta"] == {"step": 1}
    assert wire_assistant["tool_calls"][0]["id"] == "c1"
    assert wire_assistant["tool_calls"][0]["provider_meta"] == "keep-call"
    assert wire_assistant["tool_calls"][0]["function"]["extra_fn"] == "keep-fn"
    wire_args = json.loads(wire_assistant["tool_calls"][0]["function"]["arguments"])
    assert wire_args["name"] == "ledger" and wire_args["brief"] == "Track items"
    assert isinstance(wire_args["page"], str)
    assert json.loads(wire_args["page"]) == rejected_page
    # Sibling tool call is untouched.
    assert wire_assistant["tool_calls"][1] == reply1["tool_calls"][1]

    # Step 2 reply is restored back to a native object.
    assert json.loads(reply2["tool_calls"][0]["function"]["arguments"])["page"] == SAMPLE_PAGE

    # Internal messages and tools remain completely unmutated (native objects and metadata intact).
    assert messages == messages_before
    assert isinstance(json.loads(messages[1]["tool_calls"][0]["function"]["arguments"])["page"], dict)
    assert tools == tools_before


async def test_fallback_after_qwen_followup_keeps_native_object_history_and_private_metadata():
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    tools = [draft]
    tools_before = copy.deepcopy(tools)

    # Prior assistant step produced by Anthropic with native object page + Anthropic private metadata.
    prior_assistant = {
        "role": "assistant",
        "content": None,
        "reasoning_content": "Thinking trace",
        anthropic_api.CONTENT_KEY: [
            {"type": "thinking", "thinking": "Thinking trace", "signature": "sig-1"},
            {"type": "tool_use", "id": "toolu_1", "name": "draft_plugin",
             "input": {"name": "ledger", "brief": "Track items", "page": SAMPLE_PAGE}},
        ],
        anthropic_api.CACHE_PLAN_KEY: {"marker": "keep"},
        "tool_calls": [{
            "id": "toolu_1",
            "type": "function",
            "function": {
                "name": "draft_plugin",
                "arguments": json.dumps({"name": "ledger", "brief": "Track items", "page": SAMPLE_PAGE}),
            },
        }],
    }
    messages = [
        {"role": "user", "content": "Make a shared expense list."},
        prior_assistant,
        {"role": "tool", "tool_call_id": "toolu_1", "content": "error: call page_capabilities first"},
        {"role": "user", "content": "Retry cleanly."},
    ]
    messages_before = copy.deepcopy(messages)

    qwen_requests = []
    fallback_requests = []

    def qwen_handler(request):
        qwen_requests.append(json.loads(request.content))
        return httpx.Response(503, text="overloaded")

    def fallback_handler(request):
        fallback_requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "draft_plugin",
                            "arguments": json.dumps({"name": "ledger", "brief": "Track items", "page": SAMPLE_PAGE}),
                        },
                    }],
                },
            }],
        })

    primary = _client(qwen_handler, base_url="http://home:8000/v1", model="default", stream_draft_page=True)
    fallback = _client(fallback_handler, base_url="https://openrouter.ai/api/v1", model="qwen/qwen3-32b")
    reply = await FallbackClient(primary, fallback).complete(messages, tools, once=True)

    # Local Qwen primary saw string page in both tool schema and prior assistant tool call, without Anthropic keys.
    assert len(qwen_requests) == 1
    assert qwen_requests[0]["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "string"
    qwen_prior_msg = qwen_requests[0]["messages"][1]
    assert anthropic_api.CONTENT_KEY not in qwen_prior_msg
    assert anthropic_api.CACHE_PLAN_KEY not in qwen_prior_msg
    assert qwen_prior_msg["reasoning_content"] == "Thinking trace"
    qwen_prior_args = json.loads(qwen_prior_msg["tool_calls"][0]["function"]["arguments"])
    assert isinstance(qwen_prior_args["page"], str)
    assert json.loads(qwen_prior_args["page"]) == SAMPLE_PAGE

    # Hosted fallback saw standard object schema AND native object page in prior assistant tool call.
    assert len(fallback_requests) == 1
    assert fallback_requests[0]["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "object"
    fb_prior_args = json.loads(fallback_requests[0]["messages"][1]["tool_calls"][0]["function"]["arguments"])
    assert fb_prior_args["page"] == SAMPLE_PAGE

    # Internal history (including Anthropic private metadata) and tools are completely untouched.
    assert messages == messages_before
    assert tools == tools_before
    assert json.loads(reply["tool_calls"][0]["function"]["arguments"])["page"] == SAMPLE_PAGE


async def test_mixed_multi_step_non_qwen_then_qwen_then_non_qwen():
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    tools = [draft]

    non_qwen_seen = []
    qwen_seen = []
    step2_page = {**SAMPLE_PAGE, "scope": "owner_dm"}

    def non_qwen_handler(request):
        body = json.loads(request.content)
        non_qwen_seen.append(body)
        if len(non_qwen_seen) == 1:
            args = json.dumps({"name": "ledger", "brief": "Step 1", "page": SAMPLE_PAGE})
            return _streaming(_sse(
                _chunk({"tool_calls": [{"index": 0, "id": "nq1", "type": "function",
                                        "function": {"name": "draft_plugin", "arguments": args}}]}),
                _chunk(finish="tool_calls"),
            ))
        return _streaming(_sse(_chunk({"content": "All done."}), _chunk(finish="stop")))

    def qwen_handler(request):
        body = json.loads(request.content)
        qwen_seen.append(body)
        args = json.dumps({"name": "ledger", "brief": "Step 2", "page": json.dumps(step2_page)})
        return _streaming(_sse(
            _chunk({"tool_calls": [{"index": 0, "id": "q2", "type": "function",
                                    "function": {"name": "draft_plugin", "arguments": args}}]}),
            _chunk(finish="tool_calls"),
        ))

    non_qwen = _client(non_qwen_handler, base_url="http://vllm:8000/v1", model="muse-glimmer-1.5")
    qwen = _client(qwen_handler, base_url="http://vllm:8000/v1", model="Qwen/Qwen4-35B-A3B-FP8")

    messages = [{"role": "user", "content": "Build a ledger plugin."}]

    # Step 1: non-Qwen local model uses standard object schema and returns native object page.
    reply1 = await non_qwen.complete(messages, tools)
    assert non_qwen_seen[0]["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "object"
    assert json.loads(reply1["tool_calls"][0]["function"]["arguments"])["page"] == SAMPLE_PAGE
    messages.extend([
        reply1,
        {"role": "tool", "tool_call_id": "nq1", "content": "error: switch scope to owner_dm"},
        {"role": "user", "content": "Use owner_dm instead."},
    ])

    # Step 2: Qwen local model sees string schema AND step-1's page encoded as string on wire,
    # then its own string reply is restored to a native object.
    reply2 = await qwen.complete(messages, tools)
    assert qwen_seen[0]["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "string"
    qwen_wire_step1 = json.loads(qwen_seen[0]["messages"][1]["tool_calls"][0]["function"]["arguments"])
    assert isinstance(qwen_wire_step1["page"], str)
    assert json.loads(qwen_wire_step1["page"]) == SAMPLE_PAGE
    assert json.loads(reply2["tool_calls"][0]["function"]["arguments"])["page"] == step2_page
    # Step 1 in internal messages stayed a native object.
    assert json.loads(messages[1]["tool_calls"][0]["function"]["arguments"])["page"] == SAMPLE_PAGE

    messages.extend([
        reply2,
        {"role": "tool", "tool_call_id": "q2", "content": '{"status":"pending"}'},
        {"role": "user", "content": "Wrap up."},
    ])

    # Step 3: Back to non-Qwen local model — sees object schema and BOTH step-1 and step-2 as native objects!
    reply3 = await non_qwen.complete(messages, tools)
    assert reply3["content"] == "All done."
    assert non_qwen_seen[1]["tools"][0]["function"]["parameters"]["properties"]["page"]["type"] == "object"
    assert json.loads(non_qwen_seen[1]["messages"][1]["tool_calls"][0]["function"]["arguments"])["page"] == SAMPLE_PAGE
    assert json.loads(non_qwen_seen[1]["messages"][4]["tool_calls"][0]["function"]["arguments"])["page"] == step2_page


def test_prepare_handles_edge_case_history_without_double_encoding_or_crashing():
    draft = DRAFT_PLUGIN_TOOL.openai_schema()
    malformed_string_page = '{"scope":"group","shared_state":true} trailing'
    messages = [
        {"role": "user", "content": "hi"},
        # Already a string (e.g. malformed string left by restore_pages) -> must NOT double-encode.
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "draft_plugin",
                         "arguments": json.dumps({"name": "a", "brief": "b", "page": malformed_string_page})},
        }]},
        # No page key -> untouched.
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c2", "type": "function",
            "function": {"name": "draft_plugin", "arguments": json.dumps({"name": "a", "brief": "b"})},
        }]},
        # Unparseable JSON arguments -> untouched, no crash.
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c3", "type": "function",
            "function": {"name": "draft_plugin", "arguments": "{not valid json"},
        }]},
        # Native no-page sentinel object -> serialized to string on wire.
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c4", "type": "function",
            "function": {"name": "draft_plugin", "arguments": json.dumps({"name": "a", "brief": "b", "page": {"none": True}})},
        }]},
        # Non-assistant role with tool_calls -> untouched.
        {"role": "tool", "tool_call_id": "c4", "content": "ok", "tool_calls": [{
            "id": "fake", "type": "function",
            "function": {"name": "draft_plugin", "arguments": json.dumps({"page": {"none": True}})},
        }]},
    ]
    before = copy.deepcopy(messages)
    body = {"tools": [draft], "messages": messages}

    assert draft_stream.prepare(body) is True
    assert messages == before  # input untouched

    # Unchanged entries keep exact values.
    assert json.loads(body["messages"][1]["tool_calls"][0]["function"]["arguments"])["page"] == malformed_string_page
    assert body["messages"][2] is messages[2]
    assert body["messages"][3] is messages[3]
    assert body["messages"][5] is messages[5]
    # Native {"none": True} became string '{"none":true}' on wire.
    c4_args = json.loads(body["messages"][4]["tool_calls"][0]["function"]["arguments"])
    assert c4_args["page"] == '{"none":true}'


def test_config_parsing_stream_draft_page_primary_fallback_and_remote_guard(tmp_path):
    toml_text = """
[models.chat]
base_url = "http://home:8000/v1"
model = "default"
stream_draft_page = true

[[models.chat.fallbacks]]
base_url = "http://localhost:8080/v1"
model = "Qwen/Qwen3-32B"
stream_draft_page = false

[[models.chat.fallbacks]]
base_url = "https://openrouter.ai/api/v1"
model = "qwen/qwen3-32b"
api_key_env = "OPENROUTER_API_KEY"
stream_draft_page = true

[models.fallback]
base_url = "http://127.0.0.1:8000/v1"
model = "default"
stream_draft_page = true
"""
    (tmp_path / "config.toml").write_text(toml_text)
    config = load_config(tmp_path)
    primary, qwen_fb, remote_fb, legacy_fb = config.providers("chat")

    assert primary.stream_draft_page is True
    assert qwen_fb.stream_draft_page is False
    assert remote_fb.stream_draft_page is True
    assert legacy_fb.stream_draft_page is True

    noop = lambda request: httpx.Response(200, json={})
    # Local opaque alias opts in via config.toml.
    assert _client(noop, endpoint=primary).streams_draft_page is True
    # Model-named local Qwen opts out via fallback config.
    assert _client(noop, endpoint=qwen_fb).streams_draft_page is False
    # Remote route ignores stream_draft_page = true even when parsed from config.
    assert _client(noop, endpoint=remote_fb).streams_draft_page is False
    # Legacy [models.fallback] folds into chat fallbacks keeping its explicit opt-in.
    assert _client(noop, endpoint=legacy_fb).streams_draft_page is True

    # Omitted stream_draft_page stays None and defaults off for an opaque alias.
    minimal = validate_config(tmp_path, tomllib.loads("""
[models.chat]
base_url = "http://home:8000/v1"
model = "default"
"""))
    assert minimal.models["chat"].stream_draft_page is None
    assert _client(noop, endpoint=minimal.models["chat"]).streams_draft_page is False
