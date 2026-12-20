"""dom.judge_client: the shared offline judge (fake transport only; nothing reaches the API)."""

import json
import logging

import httpx
import pytest

from dom import judge_client
from dom.judge_client import JudgeClient, JudgeError, JudgeRefused, SpendCapReached

KEY = "fake-key"


def transport(seen=None, *, status=200, usage=None, text="ok"):
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        body = {"content": [{"type": "text", "text": text}],
                "usage": usage or {"input_tokens": 1000, "output_tokens": 100}}
        return httpx.Response(status, json=body if status == 200 else {"error": {"message": f"bad key {KEY}"}})

    return httpx.MockTransport(handle)


def test_it_needs_a_key_from_the_environment(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(JudgeRefused, match="ANTHROPIC_API_KEY"):
        JudgeClient(transport=transport())
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    seen = []
    with JudgeClient(transport=transport(seen)) as client:
        assert client.ask("claude-haiku-5-5", "sys", "hi") == "ok"
    assert seen[0].headers["x-api-key"] == KEY
    assert json.loads(seen[0].content)["model"] == "claude-haiku-5-5"


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-fable-5-2", "claude-mythos-5-2", "anthropic/claude-opus-5",
                                   "gpt-5", "claude-haiku-4-5"])
def test_it_refuses_every_model_but_sonnet_and_haiku_5_5(model):
    seen = []
    with JudgeClient(api_key=KEY, transport=transport(seen)) as client:
        with pytest.raises(JudgeRefused):
            client.ask(model, "sys", "hi")
    assert not seen


def test_dated_and_latest_names_of_allowed_models_pass():
    assert judge_client.check_model("claude-sonnet-5-5-latest") == "claude-sonnet-5-5"


def test_it_stops_at_the_cap_before_the_call_that_could_pass_it():
    seen = []
    # Sonnet 5.5: 1,000 in and 100 out cost $0.003 a call.
    with JudgeClient(api_key=KEY, cap_usd=0.01, transport=transport(seen)) as client:
        with pytest.raises(SpendCapReached):
            for _ in range(10):
                client.ask("claude-sonnet-5-5", "sys", "x" * 300, max_tokens=100)
        assert client.spent <= 0.01
        calls = client.calls
    assert len(seen) == calls and 1 <= calls < 10


def test_the_key_never_shows_in_repr_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    client = JudgeClient(api_key=KEY, transport=transport(status=401))
    assert KEY not in repr(client)
    with pytest.raises(JudgeError) as caught:
        client.ask("claude-haiku-5-5", "sys", "hi")
    assert KEY not in str(caught.value) and KEY not in caplog.text
    client.close()


def test_a_transport_failure_is_a_judge_error():
    def boom(request):
        raise httpx.ConnectError("down", request=request)

    with JudgeClient(api_key=KEY, transport=httpx.MockTransport(boom)) as client:
        with pytest.raises(JudgeError, match="no answer"):
            client.ask("claude-haiku-5-5", "sys", "hi")


def test_a_billed_call_counts_even_when_its_answer_is_unreadable():
    def handle(request):
        return httpx.Response(200, json={"content": "not a list", "usage": {"input_tokens": 1000, "output_tokens": 100}})

    with JudgeClient(api_key=KEY, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(JudgeError):
            client.ask("claude-haiku-5-5", "sys", "hi")
        assert client.spent > 0


def test_a_transport_error_keeps_no_trace_of_the_request():
    def boom(request):
        raise httpx.ConnectError("down", request=request)

    with JudgeClient(api_key=KEY, transport=httpx.MockTransport(boom)) as client:
        with pytest.raises(JudgeError) as caught:
            client.ask("claude-haiku-5-5", "sys", "hi")
    assert caught.value.__context__ is None and caught.value.__cause__ is None


def test_a_schema_asks_for_structured_output_and_none_leaves_the_body_plain():
    seen = []
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"], "additionalProperties": False}
    with JudgeClient(api_key=KEY, transport=transport(seen)) as client:
        client.ask("claude-haiku-5-5", "sys", "hi", schema=schema)
        client.ask("claude-haiku-5-5", "sys", "hi")
    with_schema, plain = (json.loads(request.content) for request in seen)
    assert with_schema["output_config"] == {"format": {"type": "json_schema", "schema": schema}}
    assert "output_config" not in plain


@pytest.mark.parametrize("model, thinking", [("claude-haiku-5-5", {"type": "disabled"}),
                                             ("claude-sonnet-5-5", {"type": "between_tools"})])
def test_thinking_is_off_so_the_answer_gets_the_whole_budget(model, thinking):
    # Haiku 5.5 thinks by default; on a hard moment it spent all 400 tokens thinking and answered nothing
    seen = []
    with JudgeClient(api_key=KEY, transport=transport(seen)) as client:
        client.ask(model, "sys", "hi")
    assert json.loads(seen[0].content)["thinking"] == thinking


SCHEMA = {"type": "object", "properties": {"better": {"type": "string", "enum": ["A", "B", "tie"]}},
          "required": ["better"], "additionalProperties": False}


def test_the_worst_case_counts_the_schema_at_one_character_a_token():
    canonical = json.dumps(SCHEMA, sort_keys=True, separators=(",", ":"))
    with JudgeClient(api_key=KEY, transport=transport()) as client:
        plain = client.worst_case("claude-sonnet-5-5", "sys", "hi", 400)
        with_schema = client.worst_case("claude-sonnet-5-5", "sys", "hi", 400, schema=SCHEMA)
        as_prompt = client.worst_case("claude-sonnet-5-5", "sys", "hi" + "x" * len(canonical), 400)
    assert with_schema > plain
    assert with_schema == pytest.approx(as_prompt)


def test_ask_checks_the_cap_with_the_schema_counted():
    seen = []
    probe = JudgeClient(api_key=KEY, transport=transport())
    plain = probe.worst_case("claude-sonnet-5-5", "sys", "hi", 400)
    with_schema = probe.worst_case("claude-sonnet-5-5", "sys", "hi", 400, schema=SCHEMA)
    probe.close()
    with JudgeClient(api_key=KEY, cap_usd=(plain + with_schema) / 2, transport=transport(seen)) as client:
        with pytest.raises(SpendCapReached):
            client.ask("claude-sonnet-5-5", "sys", "hi", schema=SCHEMA)
        assert not seen
        client.ask("claude-sonnet-5-5", "sys", "hi")
    assert len(seen) == 1


def test_mask_lives_here_and_keeps_names():
    masked = judge_client.mask("ask Maple at maple@example.com or +65 9123 4567, see www.example.com, cc @pip")
    assert "Maple" in masked
    for gone in ("maple@example.com", "9123", "www.example.com", "@pip"):
        assert gone not in masked
    assert "[email]" in masked and "[phone]" in masked and "[link]" in masked and "[handle]" in masked
