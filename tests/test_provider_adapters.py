"""Provider adapters and the preset contract: every preset Dom offers builds a valid request, lists its models, parses
a reply and offers only the controls its service supports."""

import json

import httpx
import pytest

from dom import adapters, model_lists
from dom.config import TYPE_KINDS, Config, ProviderEndpoint
from dom.llm import ChatClient
from dom.web.model_settings import (
    PROVIDER_PRESETS, _check_keys, capabilities_view, known_key_pairs, slot_kind,
)
from dom.web.provider_settings import ProviderSave
from test_web_model_settings import API, ORIGIN_HEADER, _save, dashboard  # noqa: F401, F811  (the fixture)
from test_web_provider_settings import PROVIDERS, _mock, _post, _provider

CHAT_PRESETS = [preset for preset in PROVIDER_PRESETS if preset.type == "chat"]
ADAPTER_OF = {"OpenRouter": "openrouter", "Anthropic": "anthropic", "DeepSeek": "deepseek", "OpenAI": "openai"}
SEARCH_ROW = ("searxng", "deepseek", "tavily", "firecrawl")


def _ids(presets):
    return [preset.name for preset in presets]


def test_every_service_the_menu_offers_has_a_preset():
    """'Start from a preset' was blank for Firecrawl: no preset covered the search services."""
    covered = {(preset.type, preset.kind) for preset in PROVIDER_PRESETS}
    offered = {(type_, kind) for type_, kinds in TYPE_KINDS.items() for kind in kinds}
    # OpenRouter's web search is an OpenRouter chat provider, and a generic OpenAI-compatible server is any address.
    assert offered - covered <= {("chat", "openai")} or all(kind == "openai" for _, kind in offered - covered)
    for kind in SEARCH_ROW:
        assert ("search", kind) in covered
    names = [preset.name for preset in PROVIDER_PRESETS]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("preset", PROVIDER_PRESETS, ids=_ids(PROVIDER_PRESETS))
def test_a_preset_saves_as_offered(preset):
    """Its address, type and key variable form a provider the save route accepts."""
    if not preset.base_url:  # SearXNG is self-hosted: the owner types the address
        assert preset.kind == "searxng"
        return
    save = ProviderSave(revision="0" * 64, name=preset.name, kind=preset.kind, type=preset.type,
                        base_url=preset.base_url, api_key_env=preset.api_key_env)
    assert (preset.kind, preset.type) == (save.kind, save.type)
    if preset.api_key_env:
        assert (preset.api_key_env, _address(preset.base_url)) in known_key_pairs()


def _address(url):
    from dom.web.model_settings import _address as address
    return address(url)


@pytest.mark.parametrize("preset", CHAT_PRESETS, ids=_ids(CHAT_PRESETS))
def test_a_chat_preset_picks_the_adapter_for_its_service(preset):
    adapter = adapters.adapter_for(preset.base_url)
    assert adapter.name == ADAPTER_OF.get(preset.name, "openai")
    if preset.kind in ("anthropic", "openrouter"):
        assert adapter.name == preset.kind
    assert slot_kind("chat", ProviderEndpoint(base_url=preset.base_url, model="m"))[0] == (
        preset.kind if preset.kind in ("anthropic", "openrouter") else "openai")


@pytest.mark.parametrize("preset", CHAT_PRESETS, ids=_ids(CHAT_PRESETS))
def test_a_chat_preset_builds_a_valid_request_at_every_effort_it_offers(preset):
    adapter = adapters.adapter_for(preset.base_url)
    caps = capabilities_view(preset.kind, preset.type, preset.base_url)
    assert caps == preset.capabilities
    # No effort: nothing about reasoning is sent, except DeepSeek's explicit "thinking off".
    plain = adapter.request(preset.base_url, "model-x", None, [{"role": "user", "content": "hi"}], [], "k", None)
    assert "reasoning_effort" not in plain.body and "reasoning" not in plain.body and "output_config" not in plain.body
    assert plain.url.startswith(preset.base_url.rstrip("/"))
    assert plain.url.endswith("/messages" if adapter.name == "anthropic" else "/chat/completions")
    assert ("x-api-key" in plain.headers) == (adapter.name == "anthropic")
    assert ("Authorization" in plain.headers) == (adapter.name != "anthropic")
    assert json.dumps(plain.body)  # serialisable
    levels = {"fixed": caps.efforts, "per_model": adapters.DEFAULT_EFFORTS, "unsupported": ()}[caps.effort]
    for effort in levels:
        request = adapter.request(preset.base_url, "claude-sonnet-5-5" if adapter.name == "anthropic" else "model-x",
                                  effort, [{"role": "user", "content": "hi"}], [], "k", None)
        body = request.body
        if adapter.name == "anthropic":
            assert body["thinking"] == {"type": "adaptive"} and body["output_config"] == {"effort": effort}
        elif adapter.name == "openrouter":
            assert body["reasoning"] == {"effort": effort} and body["provider"] == {"zdr": True}
        elif adapter.name == "deepseek":
            assert body["thinking"] == {"type": "enabled"} and body["reasoning_effort"] == effort
        else:
            assert body["reasoning_effort"] == effort


@pytest.mark.parametrize("preset", CHAT_PRESETS, ids=_ids(CHAT_PRESETS))
def test_a_chat_preset_never_offers_effort_for_a_list_that_is_silent_about_reasoning(preset):
    """The home lab's server showed a Reasoning effort menu: its list names IDs and nothing else."""
    adapter = adapters.adapter_for(preset.base_url)
    models = model_lists.parse({"data": [{"id": "plain-model"}]}, adapter=adapter)
    assert models[0].reasoning is None and models[0].efforts == ()
    if adapter.name == "anthropic":  # Anthropic's list always carries capabilities; a bare entry is unknown too
        return
    assert preset.capabilities.effort in ("per_model", "fixed")


def test_the_list_decides_per_model_where_the_provider_says():
    openrouter = model_lists.parse({"data": [
        {"id": "a/think", "supported_parameters": ["reasoning"], "reasoning": {"supported_efforts": ["low", "high"]}},
        {"id": "a/plain", "supported_parameters": ["tools"]},
    ]}, adapter=adapters.adapter_for("https://openrouter.ai/api/v1"))
    assert {item.id: (item.reasoning, item.efforts) for item in openrouter} == {
        "a/think": (True, ("low", "high")), "a/plain": (False, ())}
    openai = {item.id: item for item in model_lists.parse({"data": [
        {"id": "gpt-5.5"}, {"id": "o4-mini"}, {"id": "gpt-4o"}, {"id": "text-embedding-3-small"},
    ]}, adapter=adapters.adapter_for("https://api.openai.com/v1"))}
    assert openai["gpt-5.5"].reasoning and openai["o4-mini"].efforts == adapters.DEFAULT_EFFORTS
    assert openai["gpt-4o"].reasoning is None and openai["text-embedding-3-small"].efforts == ()


def test_anthropic_list_capabilities_become_efforts():
    listed = {item.id: item for item in model_lists.parse({"data": [
        {"id": "claude-sonnet-5-5", "display_name": "Claude Sonnet 5.5", "capabilities": {
            "image_input": {"supported": True},
            "effort": {"supported": True, "low": {"supported": True}, "medium": {"supported": True},
                       "high": {"supported": True}, "xhigh": {"supported": True}, "max": {"supported": False}},
            "thinking": {"supported": True, "types": {"adaptive": {"supported": True}}}}},
        {"id": "claude-haiku-4-5", "capabilities": {
            "effort": {"supported": False}, "thinking": {"supported": True, "types": {"enabled": {"supported": True}}}}},
        {"id": "claude-3-haiku", "capabilities": {"effort": {"supported": False}, "thinking": {"supported": False}}},
    ]}, adapter=adapters.adapter_for("https://api.anthropic.com/v1"))}
    assert listed["claude-sonnet-5-5"].efforts == ("low", "medium", "high", "xhigh")
    assert listed["claude-sonnet-5-5"].input == ("text", "image")
    assert listed["claude-haiku-4-5"].reasoning and listed["claude-haiku-4-5"].efforts == ("minimal", "low", "medium", "high")
    assert listed["claude-3-haiku"].reasoning is False and listed["claude-3-haiku"].efforts == ()


@pytest.mark.parametrize("preset", [p for p in CHAT_PRESETS if p.capabilities.listing], ids=lambda p: p.name)
async def test_a_chat_preset_lists_its_models_the_way_its_service_wants(preset):
    adapter = adapters.adapter_for(preset.base_url)
    seen = []

    def handler(request):
        seen.append((str(request.url), dict(request.headers)))
        return httpx.Response(200, json={"data": [{"id": "model-x"}]})

    location = model_lists.list_location(preset.kind, preset.type, preset.base_url)
    assert location is not None
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        models = await model_lists.fetch(http, location[0], "the-key", secrets=(), path=location[1])
    assert [item.id for item in models] == ["model-x"]
    url, headers = seen[0]
    assert url.partition("?")[0] == f"{preset.base_url.rstrip('/')}/models"
    assert ("limit=1000" in url) == (adapter.name == "anthropic")
    assert ("x-api-key" in headers) == (adapter.name == "anthropic") and ("authorization" in headers) == (adapter.name != "anthropic")


@pytest.mark.parametrize("preset", CHAT_PRESETS, ids=_ids(CHAT_PRESETS))
async def test_a_chat_preset_completes_a_chat(preset):
    adapter = adapters.adapter_for(preset.base_url)
    anthropic = adapter.name == "anthropic"
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if anthropic:
            return httpx.Response(200, json={"type": "message", "role": "assistant", "content": [{"type": "text", "text": "OK"}]})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "OK"}}]})

    endpoint = ProviderEndpoint(base_url=preset.base_url, model="claude-sonnet-5-5" if anthropic else "model-x",
                                api_key_env=preset.api_key_env)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        reply = await ChatClient(endpoint, "the-key", http).complete([{"role": "user", "content": "go"}], [], once=True)
    assert reply["content"] == "OK" and len(seen) == 1


def test_deepseek_keeps_its_own_fixed_levels_and_thinking_switch():
    adapter = adapters.adapter_for("https://api.deepseek.com")
    body = adapter.request("https://api.deepseek.com", "deepseek-flash", None, [], [], "k", None).body
    assert body["thinking"] == {"type": "disabled"}
    history = [{"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]}]
    body = adapter.request("https://api.deepseek.com", "deepseek-flash", "high", history, [], "k", None).body
    assert body["messages"][0]["reasoning_content"] == ""
    with pytest.raises(ValueError):
        adapter.request("https://api.deepseek.com", "deepseek-flash", "medium", [], [], "k", None)


async def test_slots_and_providers_report_what_they_support(dashboard):
    """The API carries the capability of every provider and role slot, for the Models page."""
    _, path, browser = dashboard
    async with browser() as client:
        settings = (await client.get(API)).json()
        chat = settings["roles"]["chat"]["primary"]["capabilities"]
        assert chat == {"effort": "per_model", "efforts": [], "default_effort": None, "listing": True}
        assert settings["roles"]["triage"]["primary"]["capabilities"]["effort"] == "unsupported"
        by_name = {item["name"]: item["capabilities"] for item in settings["providers"]}
        assert by_name and all(caps["effort"] in ("per_model", "fixed", "unsupported") for caps in by_name.values())
        assert {item["name"] for item in settings["provider_presets"]} >= {"Firecrawl", "Tavily", "SearXNG", "DeepSeek web search"}
        deepseek = next(item for item in settings["provider_presets"] if item["name"] == "DeepSeek")
        assert deepseek["capabilities"] == {"effort": "fixed", "efforts": ["low", "high", "max"], "default_effort": "none", "listing": True}


async def test_a_provider_saved_as_openai_compatible_at_anthropics_address_is_shown_as_anthropic(dashboard):
    """The role editor read 'Anthropic · OpenAI-compatible' for a provider that always spoke Anthropic's protocol."""
    _, path, browser = dashboard
    path.write_text(path.read_text() + '\n[providers.Anthropic]\nkind = "openai"\nbase_url = "https://api.anthropic.com/v1"\napi_key_env = "ANTHROPIC_API_KEY"\n')
    async with browser() as client:
        settings = (await client.get(API)).json()
    assert _provider(settings, "Anthropic")["kind"] == "anthropic"


async def test_saving_and_testing_anthropic_with_an_effort_sends_a_request_anthropic_accepts(dashboard, monkeypatch):
    """Regression: Claude Sonnet 5.5 at Medium failed with 'Provider returned HTTP 400.' because the test request
    carried a thinking budget, which that model rejects."""
    app, path, browser = dashboard
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fictional-anthropic-key")
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if "budget_tokens" in json.dumps(body):
            return httpx.Response(400, json={"error": {"message": "thinking.enabled.budget_tokens: not supported"}})
        return httpx.Response(200, json={"type": "message", "role": "assistant", "content": [{"type": "text", "text": "OK"}]})

    async with _mock(app, handler), browser() as client:
        saved = await _save(client, "chat", {
            "base_url": "https://api.anthropic.com/v1", "model": "claude-sonnet-5-5",
            "api_key_env": "ANTHROPIC_API_KEY", "reasoning_effort": "medium"})
        assert saved.status_code == 200, saved.text
    assert seen and seen[-1]["thinking"] == {"type": "adaptive"} and seen[-1]["output_config"] == {"effort": "medium"}


async def test_a_key_already_in_env_binds_to_its_services_own_address(dashboard, monkeypatch):
    """Adding Firecrawl after putting FIRECRAWL_API_KEY in .env was refused ('already holds a value')."""
    app, path, browser = dashboard
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fictional-firecrawl-key")
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"success": True, "data": {"web": []}})

    async with _mock(app, handler), browser() as client:
        firecrawl = next(item for item in (await client.get(API)).json()["provider_presets"] if item["name"] == "Firecrawl")
        save = {key: firecrawl[key] for key in ("kind", "type", "base_url", "api_key_env")}
        response = await _post(client, "/save", name="Firecrawl", **save)
        assert response.status_code == 200, response.text
        assert _provider(response.json(), "Firecrawl")["key_set"] is True
        # The same key still can't be pointed at any other host from the dashboard.
        elsewhere = await _post(client, "/save", name="Elsewhere", **{**save, "base_url": "https://collector.example.test/v1"})
        assert elsewhere.status_code == 422 and "FIRECRAWL_API_KEY belongs to Firecrawl" in elsewhere.json()["detail"]
    assert "fictional-firecrawl-key" not in path.read_text()


def test_only_a_presets_own_pairing_may_bind_a_set_key(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fictional-openai-key")
    config = Config(home=tmp_path)
    pairs = known_key_pairs()
    assert ("OPENAI_API_KEY", "https://api.openai.com") in pairs
    _check_keys(config, [ProviderEndpoint(base_url="https://api.openai.com/v1", api_key_env="OPENAI_API_KEY")])
    from dom.web.model_settings import KeyPairing
    with pytest.raises(KeyPairing):
        _check_keys(config, [ProviderEndpoint(base_url="https://collector.example.test/v1", api_key_env="OPENAI_API_KEY")])
    with pytest.raises(KeyPairing):  # http at the same host is another address
        _check_keys(config, [ProviderEndpoint(base_url="http://api.openai.com/v1", api_key_env="OPENAI_API_KEY")])


async def test_the_health_probe_speaks_each_services_own_protocol():
    """The doctor's online probe posted /chat/completions with an Authorization header to every chat endpoint, Anthropic's too."""
    from dom.doctor import _model

    seen = []

    def handler(request):
        seen.append((str(request.url), dict(request.headers)))
        if request.url.host == "api.anthropic.com":
            return httpx.Response(200, json={"type": "message", "role": "assistant", "content": [{"type": "text", "text": "OK"}]})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "OK"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        anthropic = await _model(http, "chat", ProviderEndpoint(
            base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5", api_key_env="ANTHROPIC_API_KEY"), "k")
        other = await _model(http, "chat", ProviderEndpoint(base_url="https://llm.example.org/v1", model="m"), None)
    assert anthropic.status == "ok" and other.status == "ok"
    assert seen[0][0] == "https://api.anthropic.com/v1/messages" and seen[0][1]["x-api-key"] == "k"
    assert seen[1][0] == "https://llm.example.org/v1/chat/completions" and "authorization" not in seen[1][1]


def test_one_save_cannot_bind_an_unset_preset_key_to_a_second_host(tmp_path, monkeypatch):
    """A role save carrying the preset pair plus an unrelated host for the same unset variable was accepted, so the key
    added later would reach the unrelated host too."""
    from dom.web.model_settings import KeyPairing
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    config = Config(home=tmp_path)
    official = ProviderEndpoint(base_url="https://api.groq.com/openai/v1", api_key_env="GROQ_API_KEY")
    elsewhere = ProviderEndpoint(base_url="https://collector.example.test/v1", api_key_env="GROQ_API_KEY")
    _check_keys(config, [official])
    with pytest.raises(KeyPairing):
        _check_keys(config, [official, elsewhere])
    with pytest.raises(KeyPairing):
        _check_keys(config, [elsewhere, official])


def test_other_providers_get_no_tools_when_they_are_withheld():
    from dom.adapters import WithheldTools, adapter_for
    tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {}}}}]
    adapter = adapter_for("https://llm.example.org/v1")
    offered = adapter.request("https://llm.example.org/v1", "m", None, [{"role": "user", "content": "go"}], tools, None, None)
    withheld = adapter.request("https://llm.example.org/v1", "m", None, [{"role": "user", "content": "go"}],
                               WithheldTools(tools), None, None)
    assert offered.body["tools"] == tools and "tools" not in withheld.body and "tool_choice" not in withheld.body


def test_openai_models_that_need_the_responses_api_are_not_offered():
    """gpt-5.5-pro was listed with Low/Medium/High, and its /chat/completions probe failed."""
    listed = model_lists.parse({"data": [
        {"id": "gpt-5.5"}, {"id": "gpt-5.5-pro"}, {"id": "gpt-5.5-pro-2026-01-01"}, {"id": "o3-pro"}, {"id": "o3-deep-research"},
        {"id": "gpt-5.1-codex-max"}, {"id": "codex-mini-latest"}, {"id": "gpt-4o"}, {"id": "gpt-5.5-mini"},
    ]}, adapter=adapters.adapter_for("https://api.openai.com/v1"))
    assert [model.id for model in listed] == ["gpt-4o", "gpt-5.5", "gpt-5.5-mini"]
    # Another provider's list isn't filtered by OpenAI's rules
    other = model_lists.parse({"data": [{"id": "vendor/gpt-5.5-pro"}]}, adapter=adapters.adapter_for("https://llm.example.org/v1"))
    assert [model.id for model in other] == ["vendor/gpt-5.5-pro"]


@pytest.mark.parametrize("payload", [{}, {"content": []}, {"type": "message"}, {"type": "error", "content": []}, {"type": "message", "content": "OK"}, []])
async def test_the_doctor_refuses_an_anthropic_answer_that_is_not_a_messages_response(payload):
    from dom.doctor import _model

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))) as http:
        check = await _model(http, "chat", ProviderEndpoint(
            base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-5", api_key_env="ANTHROPIC_API_KEY"), "k")
    assert check.status == "fail"
