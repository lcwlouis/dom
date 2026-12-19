"""Present long plugin page contracts as streamable text on local chat servers."""

import json

OBJECT_GUIDANCE = "Use a nested object, never quoted JSON, including on rebuilds. "

# Show the whole page so the model can see exactly where records and page each close.
_EXAMPLE = (
    'Keep the requested fields in order. Records exclude counter keys (value_label, start, buttons). '
    'Only when asked to sum money, use decimal input and whole cents in saved values. '
    'Complete money page example: {"scope":"group","shared_state":true,"records":{'
    '"fields":["item","amount"],"list_total":"amount",'
    '"create":{"input":["Soap","2.40"],"values":["Soap","240"],"row":"Soap 2.40"},'
    '"edit":{"input":["Soap","2.60"],"values":["Soap","260"],"row":"Soap 2.60"},'
    '"other":{"input":["Ink","1.80"],"values":["Ink","180"],"row":"Ink 1.80"},'
    '"reject":[{"values":["","2.40"],"message":"Item is required"}]}}'
)


def prepare(body: dict) -> bool:
    """Replace the offered draft schema on this wire request only. The original may be reused on fallback."""
    tools = body.get("tools") or []
    for index, tool in enumerate(tools):
        streamed = streamable(tool)
        if streamed is not tool:
            body["tools"] = [*tools[:index], streamed, *tools[index + 1:]]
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
    # The string description travels on every local turn offering drafts. Describe the
    # identical example shape once, without modifying the reusable provider schema.
    keys = dict(page["properties"])
    records = keys.get("records", {})
    examples = dict(records.get("properties", {}))
    if examples.get("create") and examples["create"] == examples.get("edit") == examples.get("other"):
        for name in ("edit", "other"):
            examples[name] = {"type": "object", "description": "Same schema as create, different data."}
        keys["records"] = {**records, "properties": examples}
    encoded = json.dumps(keys, separators=(",", ":"))
    text = {"type": "string", "description": (
        f"One JSON object as text, no markdown. {description} Available keys and their schemas: {encoded} {_EXAMPLE}")}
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


def decode_page(text: str, *, wire: bool = False) -> dict:
    """Decode one page contract. Only the explicit string wire format can declare no page."""
    text = text.strip()
    if len(text) <= 65536:
        page, end = json.JSONDecoder(object_pairs_hook=_unique_keys).raw_decode(text)
        tail = text[end:].strip()
        if isinstance(page, dict):
            if wire and not tail and len(page) == 1 and page.get("none") is True:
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
