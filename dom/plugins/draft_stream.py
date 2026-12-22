"""Present long plugin page contracts as streamable text on local Qwen/vLLM chat servers."""

import json
import re

OBJECT_GUIDANCE = "Nested object, never quoted JSON, including rebuilds. "
_QWEN_MODEL = re.compile(r"(?<![a-z0-9])qwen", re.IGNORECASE)

# Show the whole page so the model can see exactly where records and page each close.
_EXAMPLE = (
    'Records: fields in order, omit value_label/start/buttons. '
    'For a money sum omit examples. Complete money page example: '
    '{"scope":"group","shared_state":true,"records":{"fields":["item","amount"],"list_total":"amount"}}'
)


def is_qwen_model(value: object) -> bool:
    """Whether a model identifier or weight name refers to Qwen."""
    return isinstance(value, str) and bool(_QWEN_MODEL.search(value))


def _bool_attr(obj: object, name: str) -> bool | None:
    value = getattr(obj, name, None)
    return value if isinstance(value, bool) else None


def should_stream_page(
    endpoint: object,
    listed: object = None,
    *,
    override: bool | None = None,
    capabilities: object = None,
) -> bool:
    """Whether a streamed local chat request should use the Qwen/vLLM string-page workaround.

    Explicit boolean overrides win in order: client override, endpoint config, matching listed-model
    capability, adapter capability. Otherwise only models identified as Qwen (by endpoint model ID or
    matching listed metadata) opt in; all other local models keep the standard nested object schema.
    """
    if isinstance(override, bool):
        return override
    if (flag := _bool_attr(endpoint, "stream_draft_page")) is not None:
        return flag
    model = getattr(endpoint, "model", None)
    listed_id = getattr(listed, "id", None) if listed is not None else None
    listed_matches = listed is not None and (not listed_id or listed_id == model)
    if listed_matches and (flag := _bool_attr(listed, "stream_draft_page")) is not None:
        return flag
    if (flag := _bool_attr(capabilities, "stream_draft_page")) is not None:
        return flag
    if is_qwen_model(model):
        return True
    if listed_matches:
        for attr in ("id", "name", "root"):
            if is_qwen_model(getattr(listed, attr, None)):
                return True
    return False


def _wire_tool_call(call: object) -> object:
    if not isinstance(call, dict):
        return call
    fn = call.get("function")
    if not isinstance(fn, dict) or fn.get("name") != "draft_plugin":
        return call
    raw = fn.get("arguments")
    if not isinstance(raw, str):
        return call
    try:
        args = json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, TypeError, RecursionError):
        return call
    if not isinstance(args, dict):
        return call
    page = args.get("page")
    if not isinstance(page, dict):
        return call
    try:
        encoded_page = json.dumps(page, separators=(",", ":"), allow_nan=False)
        encoded_args = json.dumps({**args, "page": encoded_page}, allow_nan=False)
    except (ValueError, TypeError):
        return call
    return {**call, "function": {**fn, "arguments": encoded_args}}


def _wire_message(message: object) -> object:
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return message
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        return message
    updated = [_wire_tool_call(call) for call in calls]
    if all(new is old for new, old in zip(updated, calls)):
        return message
    return {**message, "tool_calls": updated}


def _wire_messages(messages: object) -> object:
    if not isinstance(messages, list) or not messages:
        return messages
    updated = [_wire_message(message) for message in messages]
    if all(new is old for new, old in zip(updated, messages)):
        return messages
    return updated


def prepare(body: dict) -> bool:
    """Replace the offered draft schema and matching draft history on this wire request only."""
    tools = body.get("tools") or []
    for index, tool in enumerate(tools):
        streamed = streamable(tool)
        if streamed is not tool:
            body["tools"] = [*tools[:index], streamed, *tools[index + 1:]]
            messages = body.get("messages")
            updated = _wire_messages(messages)
            if updated is not messages:
                body["messages"] = updated
            return True
    return False


def streamable(tool: dict) -> dict:
    """vLLM's Qwen parser holds object parameters until the closing tag. Strings stream as generated."""
    fn = tool.get("function") or {}
    if fn.get("name") != "draft_plugin":
        return tool
    parameters = fn.get("parameters") or {}
    props = parameters.get("properties") or {}
    page = props.get("page") or {}
    if page.get("type") != "object" or not page.get("properties"):
        return tool
    description = page.get("description", "").removeprefix(OBJECT_GUIDANCE)
    # Describe identical examples once. Don't reintroduce the full example before the page check.
    keys = dict(page["properties"])
    records = keys.get("records", {})
    examples = dict(records.get("properties", {}))
    if examples.get("create") and examples["create"] == examples.get("edit") == examples.get("other"):
        for name in ("edit", "other"):
            examples[name] = {"type": "object", "description": "Same as create, distinct data."}
        keys["records"] = {**records, "properties": examples}
    encoded = json.dumps(keys, separators=(",", ":"))
    example = f" {_EXAMPLE}" if records else ""
    if "scope" not in keys:
        example = example.replace('"scope":"group","shared_state":true,', "")
    text = {"type": "string", "description": (
        f"One JSON object as text, no markdown. {description} Keys/schemas: {encoded}{example}")}
    schema = {**parameters, "properties": {**props, "page": text}}
    return {**tool, "function": {**fn, "parameters": schema}}


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


class TrailingRecordData(ValueError):
    """Expose only the records for diagnostics. The page itself is invalid."""

    def __init__(self, records: object):
        super().__init__("unexpected data after records page")
        self.records = records


def decode_page(text: str, *, wire: bool = False, checked: bool = False) -> dict:
    """Only a current page check can supply missing fields. Only the wire format can declare no page."""
    text = text.strip()
    if len(text) <= 65536:
        page, end = json.JSONDecoder(object_pairs_hook=_unique_keys).raw_decode(text)
        tail = text[end:].strip()
        if isinstance(page, dict):
            if wire and not tail and len(page) == 1 and page.get("none") is True:
                return page
            if checked and not tail and "none" not in page:
                return page
            # Some tool calls close the nested object twice. Never ignore any other trailing data.
            if "scope" in page and "shared_state" in page:
                if tail in ("", "}"):
                    return page
                if "records" in page:
                    raise TrailingRecordData(page["records"])
    raise ValueError("expected one page object")


def restore_pages(message: dict) -> None:
    """Undo the wire representation only after assembly. Leave malformed input for normal tool errors."""
    for call in message.get("tool_calls") or ():
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict) or fn.get("name") != "draft_plugin":
            continue
        try:
            args = json.loads(fn["arguments"], object_pairs_hook=_unique_keys)
            text = args.get("page") if isinstance(args, dict) else None
            if isinstance(text, str):
                fn["arguments"] = json.dumps({**args, "page": decode_page(text, wire=True)}, allow_nan=False)
        except (KeyError, ValueError, TypeError, RecursionError):
            continue
