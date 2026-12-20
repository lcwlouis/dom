"""Portability and fairness metadata captured from a run without extra remote calls.

Tracks what `dom.bench.coverage` intentionally aliases (notably `draft_plugin`'s streamed string wire format vs its
nested object schema), along with allowlisted serving, template, reasoning, and sampling metadata already present in
`/models` responses, captured requests, and response envelopes. Never stores prompts, message content, tool arguments,
full tool schemas, raw chat templates, filesystem paths, URLs, or secrets.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any

from dom.bench.coverage import schema_hash

SAFE_SERVER = re.compile(r"[A-Za-z][A-Za-z0-9._+-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9._+-]{0,31})?")
SAFE_TOKEN = re.compile(r"[A-Za-z0-9._:+\-/]{1,80}")
HEX_DIGEST = re.compile(r"[0-9a-fA-F]{1,64}")
WINDOWS_DRIVE = re.compile(r"[A-Za-z]:/")
URL_SCHEME_PREFIXES = ("http:", "https:", "file:", "ftp:", "ws:", "wss:")
SAMPLING_SCALARS = (
    "temperature", "top_p", "top_k", "min_p", "presence_penalty", "frequency_penalty", "repetition_penalty",
    "seed", "parallel_tool_calls", "stream",
)
DEFAULT_SENSITIVE = ("temperature", "top_p", "top_k", "seed")
TEMPLATE_KWARGS = ("enable_thinking", "thinking", "clear_thinking", "add_generation_prompt")
META_KEYS = ("vocab_type", "n_vocab", "n_ctx_train", "n_params", "size", "ftype")
REASONING_FIELDS = ("supported_efforts", "default_effort", "default_enabled", "mandatory")
ARCH_FIELDS = ("modality", "input_modalities", "output_modalities", "tokenizer")
LISTING_REASONING_KEYS = ("reasoning", "efforts", "default_effort", "mandatory", "input")
SERVING_SCALARS = ("owned_by", "quantization", "dtype")
SERVING_INTS = ("max_model_len", "context_length")
SERVING_LISTS = ("supported_parameters", "response_models", "system_fingerprints", "service_tiers")
SERVING_DICTS = (
    ("reasoning", REASONING_FIELDS),
    ("architecture", ARCH_FIELDS),
    ("meta", META_KEYS),
)
SERVING_HASHES = ("parent_hash", "chat_template_sha256")
REASONING_KEYS = ("reasoning", "reasoning_content")
NONE_SENTINEL = "<default>"
REDACTED_SENTINEL = "<redacted>"


# ---- listing metadata -----------------------------------------------------------------------------------------------


def extract_listing_metadata(entry: dict, headers: Mapping[str, str] | None = None) -> dict:
    """Allowlisted serving, template, and reasoning metadata from one `/models` entry and optional HTTP headers."""
    meta = _clean_serving(entry)
    meta.pop("server", None)  # only trust the HTTP `server` header, never an entry field
    if headers is not None and (server := _clean_server(headers.get("server"))) is not None:
        meta["server"] = server
    parent = entry.get("parent")
    if isinstance(parent, str) and parent:
        meta["parent_hash"] = _sha256(parent)
    template = entry.get("chat_template")
    if isinstance(template, str) and template:
        meta["chat_template_sha256"] = _sha256(template)
    return meta


# ---- draft_plugin wire format ---------------------------------------------------------------------------------------


def _draft_reference_hashes() -> dict[str, str]:
    from dom.plugins.draft_stream import streamable
    from dom.plugins.tools import DRAFT_PLUGIN_TOOL, draft_before_page_check

    formats = {}
    for suffix, tool in (("", DRAFT_PLUGIN_TOOL.openai_schema()), ("_preview", draft_before_page_check())):
        formats[schema_hash(tool["function"]["parameters"])] = "object" + suffix
        formats[schema_hash(streamable(tool)["function"]["parameters"])] = "streamed_string" + suffix
    return formats


def draft_plugin_wire(found: dict) -> dict:
    """Actual offered `draft_plugin` wire formats in `found["calls"]`, without schema-hash aliasing."""
    reference = _draft_reference_hashes()
    buckets: dict[tuple, dict[str, Any]] = {}
    by_case: dict[str, set[tuple[str, str | None, str, bool, bool]]] = {}
    for case_id, by_sample in sorted((found.get("calls") or {}).items()):
        for _, calls in sorted(by_sample.items()):
            for call in calls:
                request = call.get("request")
                if not isinstance(request, dict):
                    continue
                is_stream = bool(request.get("stream"))
                for tool in request.get("tools") or ():
                    fn = tool.get("function") if isinstance(tool, dict) else None
                    if not isinstance(fn, dict) or fn.get("name") != "draft_plugin":
                        continue
                    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
                    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
                    page = props.get("page") if isinstance(props.get("page"), dict) else {}
                    page_type = _safe_token(page.get("type"))
                    wire_hash = schema_hash(params)
                    fallback = f"{page_type}_other" if page_type in ("string", "object") else page_type or "unknown"
                    fmt = reference.get(wire_hash, fallback)
                    is_streamed = wire_hash in reference and page_type == "string"
                    is_object = wire_hash in reference and page_type == "object"
                    key = (fmt, page_type, wire_hash, is_streamed, is_object)
                    bucket = buckets.setdefault(key, {
                        "format": fmt,
                        "page_type": page_type,
                        "schema_hash": wire_hash,
                        "streamed": is_streamed,
                        "exact_object": is_object,
                        "stream_requests": set(),
                        "cases": set(),
                        "calls": 0,
                    })
                    bucket["stream_requests"].add(is_stream)
                    bucket["cases"].add(case_id)
                    bucket["calls"] += 1
                    by_case.setdefault(case_id, set()).add(key)
    formats = [
        {
            **bucket,
            "stream_requests": sorted(bucket["stream_requests"]),
            "cases": sorted(bucket["cases"]),
        }
        for _, bucket in sorted(buckets.items())
    ]
    cases = {
        case_id: [
            {"format": fmt, "page_type": page_type, "schema_hash": wire_hash,
             "streamed": is_streamed, "exact_object": is_object}
            for fmt, page_type, wire_hash, is_streamed, is_object in sorted(items)
        ]
        for case_id, items in sorted(by_case.items())
    }
    return {"formats": formats, "cases": cases}


# ---- run metadata extraction ----------------------------------------------------------------------------------------


def extract_run_metadata(found: dict) -> dict:
    """Capture all available portability/fairness metadata from a run folder dict (`rundir.read_run`)."""
    manifest = found.get("manifest") or {}
    raw_serving = manifest.get("serving")
    serving = _clean_serving(raw_serving, from_manifest=True) if isinstance(raw_serving, Mapping) else {}
    response_models: set[str] = set()
    system_fingerprints: set[str] = set()
    service_tiers: set[str] = set()
    reasoning_keys: set[str] = set()
    sent_efforts: set[str] = set()
    by_kind_level: dict[tuple[str, str], set[str]] = {}
    sampling_params: dict[str, set[str]] = {}
    template_kwargs: dict[str, set[str]] = {}
    max_tokens_by_kind: dict[str, set[int]] = {}
    stop_present = False
    saw_request = False
    catalogues: set[tuple[int, int]] = set()

    for _, by_sample in sorted((found.get("calls") or {}).items()):
        for _, calls in sorted(by_sample.items()):
            for call in calls:
                request = call.get("request")
                trace = call.get("trace") or {}
                kind = _safe_token(trace.get("kind") or call.get("kind")) or ""
                if isinstance(request, dict):
                    saw_request = True
                    tools = request.get("tools")
                    if isinstance(tools, list) and tools:
                        # Compare the captured, scrubbed schemas. Never export their contents.
                        encoded = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
                        catalogues.add((len(tools), len(encoded.encode("utf-8", errors="replace"))))
                    effort = request.get("reasoning_effort")
                    effort_key = (_safe_token(effort) or REDACTED_SENTINEL) if isinstance(effort, str) else NONE_SENTINEL
                    sent_efforts.add(effort_key)
                    level = trace.get("level")
                    level_key = (_safe_token(level) or REDACTED_SENTINEL) if isinstance(level, str) else NONE_SENTINEL
                    if kind:
                        by_kind_level.setdefault((kind, level_key), set()).add(effort_key)
                    for key in SAMPLING_SCALARS:
                        if key in request and request[key] is not None:
                            value = _safe_scalar(request[key])
                            if value is not None:
                                sampling_params.setdefault(key, set()).add(json.dumps(value, sort_keys=True))
                    if "tool_choice" in request and request["tool_choice"] is not None:
                        choice = _safe_tool_choice(request["tool_choice"])
                        if choice is not None:
                            sampling_params.setdefault("tool_choice", set()).add(json.dumps(choice, sort_keys=True))
                    if isinstance(request.get("response_format"), dict):
                        fmt_type = _safe_scalar(request["response_format"].get("type"))
                        if fmt_type is not None:
                            sampling_params.setdefault("response_format", set()).add(json.dumps(fmt_type))
                    if "stop" in request and request["stop"]:
                        stop_present = True
                    for cap_key in ("max_tokens", "max_completion_tokens"):
                        cap = request.get(cap_key)
                        if isinstance(cap, int) and not isinstance(cap, bool) and kind:
                            max_tokens_by_kind.setdefault(kind, set()).add(cap)
                    if isinstance(request.get("chat_template_kwargs"), dict):
                        for tk_key, tk_val in _extract_template_kwargs(request["chat_template_kwargs"]).items():
                            template_kwargs.setdefault(tk_key, set()).add(json.dumps(tk_val, sort_keys=True))
                env = _envelope_metadata(call)
                response_models.update(env["models"])
                system_fingerprints.update(env["system_fingerprints"])
                service_tiers.update(env["service_tiers"])
                reasoning_keys.update(env["reasoning_keys"])

    if response_models:
        serving["response_models"] = sorted(response_models)
    if system_fingerprints:
        serving["system_fingerprints"] = sorted(system_fingerprints)
    if service_tiers:
        serving["service_tiers"] = sorted(service_tiers)

    listing_entry = _listing_entry(manifest)
    raw_efforts = manifest.get("efforts")
    measured = (
        [safe for item in raw_efforts if (safe := _safe_scalar(item)) is not None]
        if isinstance(raw_efforts, list) else None
    )
    parsed_params = {key: [json.loads(item) for item in sorted(values)] for key, values in sorted(sampling_params.items())}
    server_defaults = [key for key in DEFAULT_SENSITIVE if key not in parsed_params] if saw_request else []
    template: dict[str, Any] = {}
    if serving.get("chat_template_sha256"):
        template["chat_template_sha256"] = serving["chat_template_sha256"]
    merged_kwargs: dict[str, Any] = {}
    if isinstance(serving.get("chat_template_kwargs"), dict):
        merged_kwargs.update({k: [v] for k, v in serving["chat_template_kwargs"].items()})
    for tk_key, values in sorted(template_kwargs.items()):
        merged_kwargs[tk_key] = [json.loads(item) for item in sorted(values)]
    if merged_kwargs:
        template["chat_template_kwargs"] = merged_kwargs

    return {
        "draft_plugin": draft_plugin_wire(found),
        "catalogue": {
            "tools": [min(n for n, _ in catalogues), max(n for n, _ in catalogues)],
            "bytes": [min(size for _, size in catalogues), max(size for _, size in catalogues)],
        } if catalogues else {},
        "serving": serving,
        "reasoning": {
            "efforts_measured": measured,
            "listing_reasoning": listing_entry,
            "sent_efforts": sorted(sent_efforts),
            "by_kind_level": [
                {"kind": kind, "level": level, "efforts": sorted(efforts)}
                for (kind, level), efforts in sorted(by_kind_level.items())
            ],
            "reasoning_keys": sorted(reasoning_keys),
        },
        "sampling": {
            "params": parsed_params,
            "stop_present": stop_present,
            "max_tokens_by_kind": {kind: sorted(values) for kind, values in sorted(max_tokens_by_kind.items())},
            "server_defaults": server_defaults,
        },
        "template": template,
    }


def _envelope_metadata(call: dict) -> dict[str, set[str]]:
    """Safe envelope fields from raw JSON or SSE response chunks (no text, reasoning, or tool args)."""
    models: set[str] = set()
    fps: set[str] = set()
    tiers: set[str] = set()
    rkeys: set[str] = set()
    data = "".join(piece for _, piece in call.get("chunks") or ())
    if not data:
        return {"models": models, "system_fingerprints": fps, "service_tiers": tiers, "reasoning_keys": rkeys}
    payloads: list[dict] = []
    if call.get("content_type") == "text/event-stream":
        for line in data.splitlines():
            raw = line[5:].strip() if line.startswith("data:") else ""
            if raw and raw != "[DONE]":
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    payloads.append(event)
    else:
        try:
            body = json.loads(data)
        except ValueError:
            body = None
        if isinstance(body, dict):
            payloads.append(body)
    for payload in payloads:
        if (model := _safe_token(payload.get("model"))) is not None:
            models.add(model)
        if (fp := _safe_token(payload.get("system_fingerprint"))) is not None:
            fps.add(fp)
        if (tier := _safe_token(payload.get("service_tier"))) is not None:
            tiers.add(tier)
        for choice in payload.get("choices") or ():
            if not isinstance(choice, dict):
                continue
            for holder_name in ("delta", "message"):
                holder = choice.get(holder_name)
                if isinstance(holder, dict):
                    for key in REASONING_KEYS:
                        if holder.get(key):
                            rkeys.add(key)
    return {"models": models, "system_fingerprints": fps, "service_tiers": tiers, "reasoning_keys": rkeys}


# ---- comparison -----------------------------------------------------------------------------------------------------


def compare_portability(base_meta: dict | None, cand_meta: dict | None) -> dict:
    """Compare two runs' `portability` metadata. Returns `{}` if either side lacks it (old scores)."""
    if not base_meta or not cand_meta:
        return {}
    draft = _compare_draft_plugin(base_meta.get("draft_plugin") or {}, cand_meta.get("draft_plugin") or {})
    serving = _compare_section(base_meta.get("serving") or {}, cand_meta.get("serving") or {})
    reasoning = _compare_section(base_meta.get("reasoning") or {}, cand_meta.get("reasoning") or {})
    base_sampling = base_meta.get("sampling") or {}
    cand_sampling = cand_meta.get("sampling") or {}
    sampling = _compare_section(
        {k: v for k, v in base_sampling.items() if k != "server_defaults"},
        {k: v for k, v in cand_sampling.items() if k != "server_defaults"},
    )
    sampling["server_defaults"] = sorted(
        set(base_sampling.get("server_defaults") or ()) | set(cand_sampling.get("server_defaults") or ())
    )
    template = _compare_section(base_meta.get("template") or {}, cand_meta.get("template") or {})
    sections = {"draft_plugin": draft, "serving": serving, "reasoning": reasoning, "sampling": sampling, "template": template}
    if "catalogue" in base_meta and "catalogue" in cand_meta:
        sections["catalogue"] = _compare_section(base_meta["catalogue"], cand_meta["catalogue"])
    has_differences = any(each["status"] in ("different", "only_baseline", "only_candidate") for each in sections.values())
    warnings = _warnings(draft, serving, reasoning, sampling, template)
    if sections.get("catalogue", {}).get("status") == "different":
        warnings.append("Tool catalogue size differs across captured requests.")
    return {**sections, "has_differences": has_differences, "warnings": warnings}


def _compare_draft_plugin(base: dict, cand: dict) -> dict:
    def sig(entry: dict) -> tuple:
        return (entry.get("format"), entry.get("page_type"), entry.get("schema_hash"))

    base_formats = list(base.get("formats") or ())
    cand_formats = list(cand.get("formats") or ())
    base_sigs = {sig(each) for each in base_formats}
    cand_sigs = {sig(each) for each in cand_formats}
    if not base_sigs and not cand_sigs:
        return {"status": "not_offered", "baseline": [], "candidate": [], "differences": [], "differing_cases": []}
    if base_sigs and not cand_sigs:
        status = "only_baseline"
    elif cand_sigs and not base_sigs:
        status = "only_candidate"
    elif base_sigs == cand_sigs:
        status = "same"
    else:
        status = "different"
    base_cases = base.get("cases") or {}
    cand_cases = cand.get("cases") or {}
    differing_cases = sorted(
        case_id for case_id in set(base_cases) | set(cand_cases)
        if {sig(e) for e in base_cases.get(case_id, ())} != {sig(e) for e in cand_cases.get(case_id, ())}
    )
    differences = []
    if status != "same":
        differences.append({
            "field": "wire_format",
            "baseline": [{"format": e.get("format"), "page_type": e.get("page_type"),
                          "schema_hash": (e.get("schema_hash") or "")[:12]} for e in base_formats],
            "candidate": [{"format": e.get("format"), "page_type": e.get("page_type"),
                           "schema_hash": (e.get("schema_hash") or "")[:12]} for e in cand_formats],
        })
    return {
        "status": status,
        "baseline": base_formats,
        "candidate": cand_formats,
        "differences": differences,
        "differing_cases": differing_cases,
    }


def _compare_section(base: dict, cand: dict) -> dict:
    differences = [
        {"field": key, "baseline": base.get(key), "candidate": cand.get(key)}
        for key in sorted(set(base) | set(cand))
        if base.get(key) != cand.get(key)
    ]
    return {"status": "different" if differences else "same", "differences": differences}


def _warnings(draft: dict, serving: dict, reasoning: dict, sampling: dict, template: dict) -> list[str]:
    warnings = []
    if draft["status"] == "different":
        b = ", ".join(sorted({f"{e.get('format')}:{e.get('page_type')}" for e in draft["baseline"]}))
        c = ", ".join(sorted({f"{e.get('format')}:{e.get('page_type')}" for e in draft["candidate"]}))
        where = f" ({', '.join(draft['differing_cases'])})" if draft["differing_cases"] else ""
        warnings.append(f"draft_plugin wire format differs: baseline [{b}] vs candidate [{c}]{where}")
    elif draft["status"] in ("only_baseline", "only_candidate"):
        warnings.append(f"draft_plugin offered {draft['status'].replace('_', ' ')}")
    for name, section in (("serving", serving), ("template", template), ("reasoning", reasoning), ("sampling", sampling)):
        if section["status"] == "different":
            fields = ", ".join(diff["field"] for diff in section["differences"])
            warnings.append(f"{name} metadata differs: {fields}")
    return warnings


# ---- helpers --------------------------------------------------------------------------------------------------------


def _listing_entry(manifest: dict) -> dict | None:
    model = manifest.get("model")
    for entry in manifest.get("listing") or ():
        if isinstance(entry, dict) and entry.get("id") == model:
            cleaned = _extract_dict(entry, LISTING_REASONING_KEYS)
            if isinstance(entry.get("reasoning"), dict):
                if (nested := _extract_dict(entry["reasoning"], REASONING_FIELDS)):
                    cleaned["reasoning"] = nested
            return cleaned
    return None


def _clean_serving(raw: Mapping[str, Any], *, from_manifest: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if (server := _clean_server(raw.get("server"))) is not None:
        out["server"] = server
    for key in SERVING_SCALARS:
        if (value := _safe_scalar(raw.get(key))) is not None:
            out[key] = value
    for key in SERVING_INTS:
        if (value := _safe_int(raw.get(key))) is not None:
            out[key] = value
    for key in SERVING_LISTS:
        if from_manifest or key == "supported_parameters":
            if (items := _safe_token_list(raw.get(key))):
                out[key] = items
    for key, fields in SERVING_DICTS:
        if isinstance(raw.get(key), dict):
            if (cleaned := _extract_dict(raw[key], fields)):
                out[key] = cleaned
    if isinstance(raw.get("chat_template_kwargs"), dict):
        if (kwargs := _extract_template_kwargs(raw["chat_template_kwargs"])):
            out["chat_template_kwargs"] = kwargs
    if from_manifest:
        for key in SERVING_HASHES:
            if (digest := _hex_digest(raw.get(key))) is not None:
                out[key] = digest
    return out


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _hex_digest(value: Any) -> str | None:
    return value if isinstance(value, str) and HEX_DIGEST.fullmatch(value) else None


def _safe_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _clean_server(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip(" \t")
    if not cleaned or len(cleaned) > 80 or ".." in cleaned or not SAFE_SERVER.fullmatch(cleaned):
        return None
    return cleaned


def _safe_token(value: Any) -> str | None:
    if not isinstance(value, str) or not SAFE_TOKEN.fullmatch(value):
        return None
    if "://" in value or value.lower().startswith(URL_SCHEME_PREFIXES):
        return None
    if value.startswith("/") or value.endswith("/") or value.count("/") > 1 or WINDOWS_DRIVE.match(value):
        return None
    if any(part in (".", "..") for part in value.split("/")):
        return None
    return value


def _safe_token_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted({token for item in value if (token := _safe_token(item)) is not None})


def _safe_scalar(value: Any) -> str | int | float | bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return _safe_token(value)


def _safe_tool_choice(value: Any) -> Any:
    if (choice := _safe_token(value)) is not None:
        return choice
    if isinstance(value, dict) and (choice_type := _safe_token(value.get("type"))) is not None:
        return {"type": choice_type}
    return None


def _extract_dict(raw: dict, keys: tuple[str, ...]) -> dict:
    out: dict[str, Any] = {}
    for key in keys:
        if key not in raw or raw[key] is None:
            continue
        value = raw[key]
        if isinstance(value, list):
            safe_list = [safe for item in value if (safe := _safe_scalar(item)) is not None]
            if safe_list:
                out[key] = safe_list
        elif (scalar := _safe_scalar(value)) is not None:
            out[key] = scalar
    return out


def _extract_template_kwargs(raw: dict) -> dict:
    return {key: scalar for key in TEMPLATE_KWARGS if key in raw and (scalar := _safe_scalar(raw[key])) is not None}
