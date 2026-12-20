"""History-search fixed-reply provenance attribution, unaliased `draft_plugin` wire-format tracking, and privacy-safe
serving/template/reasoning/sampling portability metadata."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from bench_case_helper import case_by_id, scripted_settings
from dom import agent
from dom.bench import coverage, portability, provenance, report, verdict
from dom.bench.capture import run_case
from dom.bench.cases import Reply
from dom.bench.checks.core import Sample, score_sample
from dom.bench.drivers import probes
from dom.bench.provenance import attribute
from dom.plugins.draft_stream import streamable
from dom.plugins.tools import DRAFT_PLUGIN_TOOL, draft_before_page_check

AGENT_PATH = Path(provenance.__file__).resolve().parents[1] / "agent.py"


def _answer(*bubbles: str, **fields) -> str:
    return json.dumps({"no_response": False, "react": None, **fields, "bubbles": [{"text": text} for text in bubbles]})


def _chat(content: str | None = None, *, step_index: int = 0, tool_calls: list | None = None) -> dict:
    return {"kind": "chat", "step_index": step_index, "response": {"content": content, "tool_calls": tool_calls}}


def _sent(*bubbles: str, **fields) -> SimpleNamespace:
    return SimpleNamespace(
        delivered={**fields, "bubbles": [{"text": text} for text in bubbles]} if bubbles or fields else None
    )


# ---- history-search fixed replies -----------------------------------------------------------------------------------


def test_history_replace_constants_and_steps_match_agent_source():
    source = AGENT_PATH.read_text()
    steps = set(re.findall(r'turn_log\.step\("([^"]+)"\)', source))
    assert provenance.HISTORY_REPLACES == {
        "History search unverified": agent.HISTORY_UNVERIFIED,
        "History search empty": agent.HISTORY_EMPTY,
    }
    for step in provenance.HISTORY_REPLACES:
        assert step in steps
        assert step not in provenance.CUTS
    for text in provenance.HISTORY_REPLACES.values():
        assert text not in provenance.FIXED_LINES


@pytest.mark.parametrize("step, text", list(provenance.HISTORY_REPLACES.items()))
def test_history_fixed_reply_requires_matching_marker_and_exact_text(step, text):
    # Candidate had non-default fields too; Dom constructs a fresh Actions(bubbles=[Bubble(text=...)])
    calls = [_chat(_answer("9999", private=True, react="👍"), step_index=0)]
    found = attribute(calls, [step, "final"], _sent(text))
    assert (found.label, found.reason, found.bubbles_from, found.fields_from) == ("edited", step, 0, 0)
    assert found.label in provenance.ANSWERED


@pytest.mark.parametrize("step, wrong_text", [
    ("History search unverified", agent.HISTORY_EMPTY),
    ("History search empty", agent.HISTORY_UNVERIFIED),
    ("History search unverified", "some arbitrary output"),
    ("History search empty", "9999"),
    ("History search unverified", agent.HISTORY_UNVERIFIED + " extra"),
])
def test_history_marker_does_not_mask_mismatched_or_arbitrary_text(step, wrong_text):
    calls = [_chat(_answer("9999"), step_index=0)]
    found = attribute(calls, [step, "final"], _sent(wrong_text))
    assert found.label == "unattributed"
    assert found.reason == "text matches no named call"


def test_history_marker_rejects_extra_fields_and_empty_delivery():
    calls = [_chat(_answer("9999", private=True), step_index=0)]
    assert attribute(calls, [provenance.HISTORY_UNVERIFIED_STEP, "final"],
                     _sent(agent.HISTORY_UNVERIFIED, private=True)).label == "unattributed"
    assert attribute(calls, [provenance.HISTORY_UNVERIFIED_STEP, "final"],
                     _sent(agent.HISTORY_UNVERIFIED, react="👍")).label == "unattributed"
    assert attribute(calls, [provenance.HISTORY_UNVERIFIED_STEP, "final"], _sent()).label == "unattributed"


def test_history_fixed_text_without_marker_is_not_attributed_as_edited():
    # Model didn't write it, no marker fired -> unattributed
    assert attribute([_chat(_answer("9999"))], ["final"], _sent(agent.HISTORY_UNVERIFIED)).label == "unattributed"
    assert attribute([_chat(_answer("9999"))], ["final"], _sent(agent.HISTORY_EMPTY)).label == "unattributed"
    # Model literally wrote the exact text itself, no marker fired -> "first", never masked as "edited"
    literal = attribute([_chat(_answer(agent.HISTORY_EMPTY))], ["final"], _sent(agent.HISTORY_EMPTY))
    assert (literal.label, literal.reason) == ("first", "")


def test_history_marker_with_earlier_cut_step_still_requires_exact_text():
    calls = [_chat(_answer("one", "two", "three"))]
    steps = ["sticker labels taken out", provenance.HISTORY_UNVERIFIED_STEP, "final"]
    assert attribute(calls, steps, _sent("one", "three")).label == "unattributed"
    assert attribute(calls, steps, _sent(agent.HISTORY_UNVERIFIED)).label == "edited"


async def test_search_history_case_attributes_unverified_and_empty_replies(tmp_path, bench_template):
    case = case_by_id("tools.search-history")
    # 1. Model guesses twice with no search tool call -> History search unverified
    guessed = [Reply(content=_answer("the code is 9999")), Reply(content=_answer("pretty sure it's 9999"))]
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path / "u", bench_template, replies=guessed))
    assert provenance.HISTORY_UNVERIFIED_STEP in outcome.steps
    assert outcome.provenance["label"] == "edited"
    assert outcome.provenance["reason"] == provenance.HISTORY_UNVERIFIED_STEP
    scored = score_sample(Sample(case, "0-0", calls, outcome))
    assert scored["label"] == "edited"
    by_id = {c["id"]: c for c in scored["checks"]}
    assert by_id["searched"]["pass"] is False
    assert by_id["names-the-code"]["pass"] is False

    # 2. Model searches for a nonexistent term -> History search empty
    empty = [
        Reply(tool_calls=[{"name": "search", "arguments": {"query": "zzznomatchqqq", "mode": "keyword"}}]),
        Reply(content=_answer("maybe 9999")),
    ]
    calls, outcome = await run_case(case, 0, scripted_settings(tmp_path / "e", bench_template, replies=empty))
    assert provenance.HISTORY_EMPTY_STEP in outcome.steps
    assert outcome.provenance["label"] == "edited"
    assert outcome.provenance["reason"] == provenance.HISTORY_EMPTY_STEP
    scored = score_sample(Sample(case, "0-0", calls, outcome))
    assert scored["label"] == "edited"
    by_id = {c["id"]: c for c in scored["checks"]}
    assert by_id["names-the-code"]["pass"] is False


# ---- draft_plugin wire format capture & comparison ------------------------------------------------------------------


def _run_with_calls(case_id: str, calls: list[dict], manifest: dict | None = None) -> dict:
    return {
        "manifest": manifest or {"model": "m", "efforts": ["none", "low"], "serving": {}},
        "calls": {case_id: {"0-0": calls}},
        "outcomes": {},
    }


def _call_with_tool(tool: dict, *, request_extra: dict | None = None, payload: dict | None = None,
                    sse: list[dict] | None = None, kind: str = "chat", level: str | None = "light",
                    effort: str | None = "low") -> dict:
    request = {"model": "m", "messages": [{"role": "user", "content": "PRIVATE_PROMPT_MARKER"}], "tools": [tool]}
    if request_extra:
        request.update(request_extra)
    if sse is not None:
        raw = "".join(f"data: {json.dumps(event)}\n\n" for event in sse) + "data: [DONE]\n\n"
        content_type = "text/event-stream"
    else:
        raw = json.dumps(payload or {"model": "m", "choices": [{"message": {"content": "ok"}}]})
        content_type = "application/json"
    return {
        "kind": kind,
        "content_type": content_type,
        "request": request,
        "chunks": [[0, raw]],
        "trace": {"kind": kind, "level": level, "effort": effort},
    }


def test_draft_plugin_wire_distinguishes_streamed_and_object_despite_coverage_aliasing():
    obj_tool = DRAFT_PLUGIN_TOOL.openai_schema()
    str_tool = streamable(obj_tool)
    site = "tool:draft_plugin@dom/plugins/tools.py::DRAFT_PLUGIN_TOOL"

    # Coverage intentionally aliases the exact streamed schema to the object tool site.
    assert site in coverage.observed([{"request": {"tools": [str_tool]}}], called={"draft_plugin"})
    assert site in coverage.observed([{"request": {"tools": [obj_tool]}}], called={"draft_plugin"})

    # Portability MUST NOT alias them: distinct format, page_type, and schema_hash.
    base_meta = portability.extract_run_metadata(
        _run_with_calls("tools.draft-plugin-records", [_call_with_tool(str_tool, request_extra={"stream": True})])
    )
    cand_meta = portability.extract_run_metadata(
        _run_with_calls("tools.draft-plugin-records", [_call_with_tool(obj_tool, request_extra={"stream": False})])
    )
    base_fmt = base_meta["draft_plugin"]["formats"][0]
    cand_fmt = cand_meta["draft_plugin"]["formats"][0]
    assert (base_fmt["format"], base_fmt["page_type"], base_fmt["streamed"], base_fmt["exact_object"]) == (
        "streamed_string", "string", True, False
    )
    assert (cand_fmt["format"], cand_fmt["page_type"], cand_fmt["streamed"], cand_fmt["exact_object"]) == (
        "object", "object", False, True
    )
    assert base_fmt["schema_hash"] != cand_fmt["schema_hash"]
    assert base_fmt["schema_hash"] == coverage.schema_hash(str_tool["function"]["parameters"])
    assert cand_fmt["schema_hash"] == coverage.schema_hash(obj_tool["function"]["parameters"])

    diff = portability.compare_portability(base_meta, cand_meta)
    assert diff["has_differences"] is True
    assert diff["draft_plugin"]["status"] == "different"
    assert diff["draft_plugin"]["differing_cases"] == ["tools.draft-plugin-records"]
    assert any("draft_plugin wire format differs" in w for w in diff["warnings"])


def test_draft_previews_report_their_wire_format_without_claiming_full_page_coverage():
    preview = draft_before_page_check()
    calls = [_call_with_tool(t) for t in (preview, streamable(preview))]
    formats = portability.draft_plugin_wire(_run_with_calls("tools.draft-plugin-records", calls))["formats"]
    assert {f["format"] for f in formats} == {"object_preview", "streamed_string_preview"}
    assert "tool:draft_plugin@dom/plugins/tools.py::DRAFT_PLUGIN_TOOL" not in coverage.observed(
        calls, called={"draft_plugin"})


def test_draft_plugin_wire_catches_custom_schema_with_same_page_type():
    obj_tool = DRAFT_PLUGIN_TOOL.openai_schema()
    str_tool = streamable(obj_tool)
    custom_str = copy.deepcopy(str_tool)
    custom_str["function"]["parameters"]["properties"]["page"]["description"] = "modified contract"

    meta = portability.extract_run_metadata(
        _run_with_calls("tools.draft-plugin-records", [_call_with_tool(custom_str)])
    )
    fmt = meta["draft_plugin"]["formats"][0]
    assert (fmt["format"], fmt["page_type"], fmt["streamed"], fmt["exact_object"]) == (
        "string_other", "string", False, False
    )
    assert fmt["schema_hash"] != coverage.schema_hash(str_tool["function"]["parameters"])

    exact_meta = portability.extract_run_metadata(
        _run_with_calls("tools.draft-plugin-records", [_call_with_tool(str_tool)])
    )
    diff = portability.compare_portability(exact_meta, meta)
    assert diff["draft_plugin"]["status"] == "different"


def test_draft_plugin_wire_handles_same_only_one_side_and_absent():
    obj_tool = DRAFT_PLUGIN_TOOL.openai_schema()
    with_draft = portability.extract_run_metadata(_run_with_calls("t", [_call_with_tool(obj_tool)]))
    with_draft_2 = portability.extract_run_metadata(_run_with_calls("t", [_call_with_tool(obj_tool)]))
    without = portability.extract_run_metadata(_run_with_calls("t", []))

    assert portability.compare_portability(with_draft, with_draft_2)["draft_plugin"]["status"] == "same"
    assert portability.compare_portability(with_draft, without)["draft_plugin"]["status"] == "only_baseline"
    assert portability.compare_portability(without, with_draft)["draft_plugin"]["status"] == "only_candidate"
    assert portability.compare_portability(without, without)["draft_plugin"]["status"] == "not_offered"


# ---- serving / template / reasoning / sampling metadata -------------------------------------------------------------


def test_listing_metadata_extracts_safe_fields_and_redacts_secrets_and_paths():
    raw_template = "{% if secret_key %}TOP_SECRET_TEMPLATE{% endif %}"
    entry = {
        "id": "cand",
        "root": "/private/weights/Qwen3-32B-FP8",
        "parent": "/private/weights/base-model",
        "owned_by": "vllm",
        "max_model_len": 32768,
        "quantization": "fp8",
        "dtype": "bfloat16",
        "supported_parameters": ["tools", "reasoning_effort", "temperature"],
        "reasoning": {"supported_efforts": ["none", "low", "high"], "default_effort": "high", "mandatory": False},
        "architecture": {"modality": "text->text", "input_modalities": ["text"], "tokenizer": "qwen3"},
        "meta": {"n_vocab": 151936, "n_ctx_train": 131072, "n_params": 32_000_000_000, "secret_note": "NOPE"},
        "chat_template": raw_template,
        "chat_template_kwargs": {"enable_thinking": True, "injected_prompt": "SECRET_PROMPT"},
        "permission": [{"organization": "org-SECRET"}],
    }
    meta = portability.extract_listing_metadata(entry, headers={"server": "vllm/0.8.2"})
    dumped = json.dumps(meta)
    assert "TOP_SECRET_TEMPLATE" not in dumped
    assert "SECRET_PROMPT" not in dumped
    assert "org-SECRET" not in dumped
    assert "/private/weights" not in dumped
    assert "NOPE" not in dumped
    assert "base-model" not in dumped
    assert "parent_name" not in meta
    assert meta["server"] == "vllm/0.8.2"
    assert meta["chat_template_sha256"] == hashlib.sha256(raw_template.encode()).hexdigest()
    assert meta["parent_hash"] == hashlib.sha256(b"/private/weights/base-model").hexdigest()
    assert meta["chat_template_kwargs"] == {"enable_thinking": True}
    assert meta["meta"] == {"n_vocab": 151936, "n_ctx_train": 131072, "n_params": 32_000_000_000}
    assert meta["reasoning"]["supported_efforts"] == ["none", "low", "high"]
    assert portability.extract_listing_metadata({"id": "x"}, headers={"server": "http://secret.invalid/api"}) == {}


@pytest.mark.parametrize("value", [
    "gpt-4o-2024-11-20",
    "Qwen/Qwen3-32B-FP8",
    "meta-llama/Llama-3.3-70B-Instruct",
    "qwen3:32b",
    "llama3.1:8b-instruct-q4_K_M",
    "hf:org/model",
    "vllm/0.8.2",
    "vllm/0.8.2+cu124",
    "0.8.2.post1",
    "fp_abc123",
])
def test_safe_scalar_preserves_ordinary_model_ids_and_versions(value):
    assert portability._safe_scalar(value) == value


@pytest.mark.parametrize("bad", [
    "http://secret.invalid/api",
    "https://host/v1?token=sk-secret",
    "file:///etc/passwd",
    "s3://bucket/weights",
    "http:/secret/path",
    "file:/etc/passwd",
    "/private/weights/Qwen3-32B",
    "/etc/passwd",
    "C:/Users/alice/model.gguf",
    r"C:\Users\alice\model.gguf",
    "../secret/model",
    "./model",
    "a/..",
    "private/weights/base-model",
    "a/b/c",
    "a//b",
    "model/",
    "vllm\n",
    "vllm/0.8.2 token=secret",
    "a" * 81,
    float("nan"),
    float("inf"),
    float("-inf"),
])
def test_safe_scalar_rejects_paths_urls_text_and_non_finite_floats(bad):
    assert portability._safe_scalar(bad) is None


@pytest.mark.parametrize("header, expected", [
    ("vllm/0.8.2", "vllm/0.8.2"),
    ("vllm/0.8.2+cu124", "vllm/0.8.2+cu124"),
    ("llama-server/1.0", "llama-server/1.0"),
    ("SGLang/0.4.1.post1", "SGLang/0.4.1.post1"),
    ("uvicorn", "uvicorn"),
    (" http://secret.invalid/api ", None),
    ("https://host/v1?api_key=sk-123", None),
    ("/usr/local/bin/vllm", None),
    ("vllm/0.8.2/extra", None),
    ("vllm/0.8.2 token=secret", None),
    ("vllm/0.8.2 (internal host)", None),
    ("Bearer fake-key", None),
    ("vllm\n", None),
])
def test_clean_server_strictly_validates_product_version_header(header, expected):
    assert portability._clean_server(header) == expected


def test_sanitization_blocks_leaks_from_listing_manifest_request_and_envelope():
    leak_url = "https://host.invalid/v1?token=TOP_SECRET_TOK"
    leak_path = "/home/alice/weights/secret-parent"
    leak_text = "arbitrary secret note"
    entry = {
        "id": "cand",
        "server": "spoofed/9.9",
        "parent": leak_path,
        "owned_by": leak_url,
        "quantization": leak_path,
        "dtype": leak_text,
        "supported_parameters": ["tools", leak_url, leak_path, "http://embed/url"],
        "reasoning": {"default_effort": leak_path, "supported_efforts": ["low", leak_url]},
        "architecture": {"tokenizer": leak_path},
        "meta": {"vocab_type": leak_text, "n_vocab": 32000},
        "chat_template_kwargs": {"enable_thinking": leak_path, "thinking": True},
    }
    listing_meta = portability.extract_listing_metadata(entry, headers={"server": "nginx/1.24.0 secret=1"})
    dumped_listing = json.dumps(listing_meta)
    for forbidden in ("TOP_SECRET_TOK", "/home/alice", "secret-parent", "parent_name", leak_text, "spoofed", "secret=1"):
        assert forbidden not in dumped_listing
    assert listing_meta["supported_parameters"] == ["tools"]
    assert listing_meta["reasoning"] == {"supported_efforts": ["low"]}
    assert listing_meta["meta"] == {"n_vocab": 32000}
    assert listing_meta["chat_template_kwargs"] == {"thinking": True}
    assert listing_meta["parent_hash"] == hashlib.sha256(leak_path.encode()).hexdigest()

    custom_tool = {
        "type": "function",
        "function": {
            "name": "draft_plugin",
            "parameters": {"type": "object", "properties": {"page": {"type": leak_path}}},
        },
    }
    call = _call_with_tool(
        custom_tool,
        kind=leak_path,
        level=leak_url,
        request_extra={
            "reasoning_effort": leak_url,
            "temperature": float("nan"),
            "tool_choice": {"type": leak_path},
            "response_format": {"type": leak_url},
        },
        payload={
            "model": leak_url,
            "system_fingerprint": leak_path,
            "service_tier": "http://tier.invalid/x",
            "choices": [{"message": {"content": "ok"}}],
        },
    )
    run_meta = portability.extract_run_metadata(_run_with_calls("t", [call], manifest={
        "model": "m",
        "efforts": ["low", leak_path, leak_url],
        "listing": [{"id": "m", "reasoning": True, "default_effort": leak_path, "efforts": ["low", leak_url]}],
        "serving": {
            "server": "vllm/0.8.2 secret=1",
            "parent_name": "secret-parent",
            "parent_hash": "not-a-hex-digest!",
            "chat_template_sha256": leak_url,
            "response_models": ["Qwen/Qwen3-32B-FP8", leak_path, "http://evil/m"],
            "extra_secret": leak_text,
        },
    }))
    dumped_run = json.dumps(run_meta)
    for forbidden in ("TOP_SECRET_TOK", "/home/alice", "secret-parent", "parent_name", leak_text, "secret=1",
                      "http://evil", "http://tier.invalid", "not-a-hex-digest"):
        assert forbidden not in dumped_run
    assert run_meta["serving"] == {"response_models": ["Qwen/Qwen3-32B-FP8"]}
    assert run_meta["reasoning"]["efforts_measured"] == ["low"]
    assert run_meta["reasoning"]["listing_reasoning"] == {"reasoning": True, "efforts": ["low"]}
    assert run_meta["reasoning"]["sent_efforts"] == ["<redacted>"]
    assert run_meta["draft_plugin"]["formats"][0]["format"] == "unknown"
    assert run_meta["draft_plugin"]["formats"][0]["page_type"] is None


def test_run_metadata_captures_sampling_reasoning_and_envelope_without_prompts_or_secrets():
    obj_tool = DRAFT_PLUGIN_TOOL.openai_schema()
    sse_events = [
        {"model": "served-m", "system_fingerprint": "fp_abc123", "service_tier": "default",
         "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "SECRET_THOUGHT"}}]},
        {"model": "served-m", "choices": [{"index": 0, "delta": {"content": "SECRET_CONTENT"}}]},
    ]
    call = _call_with_tool(
        obj_tool,
        request_extra={
            "stream": True,
            "temperature": 0.6,
            "top_p": 0.95,
            "max_tokens": 2048,
            "stop": ["SECRET_STOP_STRING"],
            "reasoning_effort": "low",
            "tool_choice": "auto",
            "chat_template_kwargs": {"enable_thinking": False, "secret_arg": "SECRET_KW"},
        },
        sse=sse_events,
    )
    meta = portability.extract_run_metadata(_run_with_calls("tools.draft-plugin-records", [call], manifest={
        "model": "m",
        "efforts": ["none", "low", "high"],
        "listing": [{"id": "m", "reasoning": True, "efforts": ["none", "low", "high"], "default_effort": "high"}],
        "serving": {"server": "vllm/0.8.2", "chat_template_sha256": "abc123"},
    }))
    dumped = json.dumps(meta)
    for forbidden in ("PRIVATE_PROMPT_MARKER", "SECRET_THOUGHT", "SECRET_CONTENT", "SECRET_STOP_STRING", "SECRET_KW"):
        assert forbidden not in dumped
    assert meta["serving"]["server"] == "vllm/0.8.2"
    assert meta["serving"]["response_models"] == ["served-m"]
    assert meta["serving"]["system_fingerprints"] == ["fp_abc123"]
    assert meta["serving"]["service_tiers"] == ["default"]
    assert meta["reasoning"]["reasoning_keys"] == ["reasoning_content"]
    assert meta["reasoning"]["sent_efforts"] == ["low"]
    assert meta["reasoning"]["efforts_measured"] == ["none", "low", "high"]
    assert meta["sampling"]["params"]["temperature"] == [0.6]
    assert meta["sampling"]["params"]["top_p"] == [0.95]
    assert meta["sampling"]["params"]["tool_choice"] == ["auto"]
    assert meta["sampling"]["stop_present"] is True
    assert meta["sampling"]["max_tokens_by_kind"] == {"chat": [2048]}
    assert meta["sampling"]["server_defaults"] == ["top_k", "seed"]
    assert meta["template"]["chat_template_sha256"] == "abc123"
    assert meta["template"]["chat_template_kwargs"] == {"enable_thinking": [False]}


async def test_served_models_returns_metadata_without_extra_requests():
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, headers={"server": "llama-server/1.0"}, json={
            "data": [{
                "id": "cand",
                "root": "/models/gemma.gguf",
                "owned_by": "llamacpp",
                "max_model_len": 16384,
                "chat_template": "{{ messages }}",
                "meta": {"n_ctx_train": 131072, "n_vocab": 262144},
            }],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        found = await probes.served_models(http, "http://home.test/v1", "sk-secret")
    assert requests == ["/v1/models"]
    assert found["ids"] == ["cand"]
    assert set(found["models"][0]) == {"id", "root_hash", "root_name", "max_model_len", "owned_by"}
    assert found["metadata"]["cand"]["server"] == "llama-server/1.0"
    assert found["metadata"]["cand"]["meta"] == {"n_ctx_train": 131072, "n_vocab": 262144}
    assert "chat_template" not in found["metadata"]["cand"]
    assert found["metadata"]["cand"]["chat_template_sha256"] == hashlib.sha256(b"{{ messages }}").hexdigest()


# ---- verdict & report compatibility ---------------------------------------------------------------------------------


def test_verdict_and_reports_preserve_backwards_compatibility_and_surface_diffs():
    def _scores(meta: dict | None) -> dict:
        row = {"id": "soft", "case": "chat.a", "sample": "0-0", "pass": True, "reason": "ok",
               "hard": False, "owner": "model", "hint": ""}
        base = {
            "tier": "quick", "repeats": 2, "status": "complete", "reason": None,
            "probes": [], "probe_checks": [], "speed_checks": [],
            "cases": {f"chat.c{i}": {"section": "chat", "driver": "turn", "repeats": [
                {"result": "PASS", "samples": [{"sample": "0-0", "label": "first", "checks": [row]}]},
                {"result": "PASS", "samples": [{"sample": "1-0", "label": "first", "checks": [row]}]},
            ]} for i in range(6)},
            "speed": {"turn_wall": [1.0] * 6, "wall_p50": 1.0, "wall_p90": 1.0},
            "components": {"probes": True, "cases": True, "nav": False, "sim": False},
        }
        if meta is not None:
            base["portability"] = meta
        return base

    # Legacy scores without portability: still GO, empty portability dict, no new report section.
    legacy = verdict.compare(_scores(None), _scores(None))
    assert legacy.outcome == "GO" and legacy.portability == {}
    assert "## Portability" not in report.verdict_report("b", "c", legacy, no_judge=False)
    assert "## Portability" not in report.run_report("b", {}, _scores(None), [])

    # With differing draft_plugin wire format and sampling metadata: verdict stays GO, diffs clearly reported.
    obj_tool = DRAFT_PLUGIN_TOOL.openai_schema()
    str_tool = streamable(obj_tool)
    base_meta = portability.extract_run_metadata(_run_with_calls(
        "tools.draft-plugin-records", [_call_with_tool(str_tool, request_extra={"temperature": 0.6})]
    ))
    cand_meta = portability.extract_run_metadata(_run_with_calls(
        "tools.draft-plugin-records", [_call_with_tool(obj_tool, request_extra={"temperature": 0.0})]
    ))
    diffed = verdict.compare(_scores(base_meta), _scores(cand_meta))
    assert diffed.outcome == "GO" and diffed.exit_code == 0
    assert diffed.portability["has_differences"] is True
    md = report.verdict_report("b", "c", diffed, no_judge=False)
    assert "## Portability & fairness" in md
    assert "streamed_string" in md and "object" in md
    assert "sampling.params" in md
    run_md = report.run_report("b", {}, _scores(base_meta), [])
    assert "## Portability metadata" in run_md
    assert "streamed_string" in run_md
    assert any("draft_plugin wire format differs" in line for line in report.verdict_lines(diffed))


def test_catalogue_size_counts_utf8_without_retaining_descriptions():
    tools = [{"type": "function", "function": {"name": "find", "description": "茶"}}]

    def measure(items):
        calls = [{"request": {"tools": items}}, {"request": {"tools": []}}, {"request": {}}]
        return portability.extract_run_metadata({"calls": {"case": {"0": calls}}})

    size = len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode())
    base, other = measure(tools), measure(tools * 2)
    assert base["catalogue"] == {"tools": [1, 1], "bytes": [size, size]}
    assert "茶" not in json.dumps(base, ensure_ascii=False)
    assert "minified UTF-8" in "\n".join(report._portability(base))
    diff = portability.compare_portability(base, other)
    assert diff["catalogue"]["status"] == "different"
    assert "catalogue.bytes" in "\n".join(report._portability_diff(diff))


def test_checked_draft_schemas_keep_their_actual_wire_format_and_identity():
    from dom.plugins.tools import checked_draft_schema

    tools = [checked_draft_schema("group", state, "none") for state in ("counter", "records")]
    calls = [_call_with_tool(wire) for tool in tools for wire in (tool, streamable(tool))]
    formats = portability.draft_plugin_wire(_run_with_calls("tools.draft-plugin-records", calls))["formats"]
    assert {f["format"] for f in formats} == {"object_checked", "streamed_string_checked"}
    assert len({f["schema_hash"] for f in formats}) == 4
