import json

import httpx
import pytest

from dom.config import load_config
from dom.home import Home
from dom.jev import JevClient, JevUnavailable
from dom.triage import Triage, persona_card, triage_offline, triage_online


@pytest.fixture
def jev():
    def make(http):
        return JevClient(http, "fake-key", "~typesafe/jev-latest")
    return make


async def test_decide_parses_choice_and_score(jev):
    questions = {
        "action": {"type": "choice"},
        "kapoh": {"type": "score"},
    }
    answers = {
        "action": {
            "type": "choice", "choice": "reply",
            "probabilities": {"reply": 0.8, "react": 0.1, "ignore": 0.1}, "confidence": 0.8,
        },
        "kapoh": {
            "type": "score", "score": 2.75,
            "probabilities": {"0": 0.0, "1": 0.0, "2": 0.25, "3": 0.75}, "confidence": 0.75,
        },
    }

    def respond(request):
        assert str(request.url) == "https://openrouter.ai/api/alpha/decisions"
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer fake-key"
        assert set(request.extensions["timeout"].values()) == {8}
        assert json.loads(request.content) == {
            "model": "~typesafe/jev-latest", "state": "recent chat", "questions": questions, "provider": {"zdr": True},
        }
        return httpx.Response(200, json={"answers": answers})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert await jev(http).decide("recent chat", questions) == answers


async def test_refusal_and_missing_key_are_none(jev):
    def respond(request):
        return httpx.Response(200, json={"answers": {
            "action": {"type": "refusal"},
            "kapoh": {"type": "unknown"},
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        questions = {key: {} for key in ("action", "emoji", "kapoh")}
        assert await jev(http).decide("state", questions) == dict.fromkeys(questions)


@pytest.mark.parametrize("status", [None, 503])
async def test_jev_timeout_raises_unavailable(jev, status):
    calls = []

    def respond(request):
        calls.append(request)
        if status:
            return httpx.Response(status)
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(JevUnavailable):
            await jev(http).decide("state", {})
    assert len(calls) == 1


async def test_low_confidence_not_confident(jev):
    def respond(request):
        body = json.loads(request.content)
        assert "friendly" in body["state"] and "<chat_window/>" in body["state"]
        action, emoji = (body["questions"][key] for key in ("action", "emoji"))
        assert action["instructions"] == "What should Dom do with the newest messages?"
        assert action["criteria"] == {
            "reply": "Write a reply; he is addressed or has something worth adding.",
            "react": "Just react with an emoji; acknowledgement or a goodbye is enough.",
            "ignore": "Stay silent; nothing for him here, or the conversation is already over.",
        }
        assert list(emoji["criteria"])[:9] == ["🤣", "❤", "💯", "🗿", "🔥", "👍", "🤡", "😭", "👀"]
        assert len(emoji["criteria"]) == 29
        import inspect
        from aiogram.types import reaction_type_emoji
        allowed = inspect.getsource(reaction_type_emoji)
        assert all(f'"{e}"' in allowed for e in emoji["criteria"])
        return httpx.Response(200, json={"answers": {
            "action": {
                "type": "choice", "choice": "react",
                "probabilities": {"reply": 0.45, "react": 0.34, "ignore": 0.21}, "confidence": 0.34,
            },
            "emoji": {"type": "choice", "choice": "👍", "probabilities": {"👍": 1}, "confidence": 1},
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert await triage_online(jev(http), "friendly", "<chat_window/>") == Triage("react", "👍", None, False, 0.34)
        assert await triage_online(jev(http), "friendly", "<chat_window/>", min_confidence=0.30) == Triage(
            "react", "👍", None, True, 0.34,
        )


async def test_offline_asks_only_for_kapoh(jev):
    def respond(request):
        questions = json.loads(request.content)["questions"]
        assert list(questions) == ["kapoh"]
        assert questions["kapoh"]["type"] == "score"
        assert questions["kapoh"]["criteria"] == ["boring", "mildly interesting", "juicy", "must jump in now"]
        return httpx.Response(200, json={"answers": {
            "kapoh": {"type": "score", "score": 2.5, "probabilities": {"2": 0.5, "3": 0.5}, "confidence": 0.5},
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert (await triage_offline(jev(http), "", "<chat_window/>")).kapoh == 2.5


def test_persona_card_capped(tmp_path):
    soul = tmp_path / "SOUL.md"
    intro = "# Dom\nFriendly.\n\n## Voice\nA bit dry."
    soul.write_text(f"---\nname: Dom\n---\n{intro}\n\n## Later\nOther detail.")
    assert persona_card(Home(tmp_path)) == intro
    soul.write_text(intro + "x" * 600)
    assert persona_card(Home(tmp_path)) == (intro + "x" * 600)[:600]


def test_existing_config_gets_phase_two_model_defaults(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "fake-chat"\n'
        '[models.media]\nbase_url = "https://llm.test/v1"\nmodel = "fake-media"\n'
    )
    config = load_config(tmp_path)
    assert config.models["triage"].model == "~typesafe/jev-latest"
    assert config.models["media"].model == "fake-media"


async def test_decisions_url_is_built_from_the_triage_base_url(tmp_path):
    seen = []

    def respond(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"answers": {}})

    (tmp_path / "config.toml").write_text('[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')
    default = load_config(tmp_path).models["triage"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await JevClient(http, "fake-key", default.model, default.base_url).decide("s", {})
        await JevClient(http, "fake-key", "m", "https://jev.test/alpha/").decide("s", {})
        await JevClient(http, "fake-key", "m").decide("s", {})
    assert seen == [
        "https://openrouter.ai/api/alpha/decisions", "https://jev.test/alpha/decisions",
        "https://openrouter.ai/api/alpha/decisions",
    ]


async def test_decisions_on_openrouter_ask_for_zero_data_retention_and_other_hosts_get_no_such_field():
    bodies = {}

    def respond(request):
        bodies[request.url.host] = json.loads(request.content)
        return httpx.Response(200, json={"answers": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await JevClient(http, "fake-key", "m").decide("s", {})
        await JevClient(http, "fake-key", "m", "https://jev.test/alpha").decide("s", {})
    assert bodies["openrouter.ai"]["provider"] == {"zdr": True}
    assert "provider" not in bodies["jev.test"]
    assert bodies["openrouter.ai"]["model"] == "m" and bodies["openrouter.ai"]["state"] == "s"


def test_every_emoji_jev_may_pick_is_an_allowed_reaction():
    from dom.actions import REACTIONS
    from dom.triage import _EMOJI_CRITERIA

    assert set(_EMOJI_CRITERIA) <= set(REACTIONS)


ANSWER = {"answers": {"check": {"type": "choice", "choice": "yes"}}}


def _chain(http, usage=None):
    from dom.jev import JevClient

    backup = JevClient(http, "backup-key", "acme/decider", "https://decide.example.test/alpha", usage=usage, fallback=True)
    return JevClient(http, "fake-key", "~typesafe/jev-latest", usage=usage, backups=[backup])


@pytest.mark.parametrize("failure", [503, 429, 401, 402, "timeout", "junk"])
async def test_a_down_decisions_endpoint_falls_over_to_triage_backup(make_app, failure):
    from test_usage import usage_rows

    app = make_app()
    hosts = []

    def respond(request):
        hosts.append(request.url.host)
        if request.url.host == "decide.example.test":
            assert request.headers["Authorization"].split() == ["Bearer", "backup-key"]
            assert "provider" not in json.loads(request.content)  # ZDR routing is OpenRouter's
            return httpx.Response(200, json=ANSWER)
        if failure == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json={"no": "answers"}) if failure == "junk" else httpx.Response(failure)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        answers = await _chain(http, app.dispatch.usage).decide("state", {"check": {"type": "choice"}})
    assert answers["check"]["choice"] == "yes"
    assert hosts == ["openrouter.ai", "decide.example.test"]
    rows = [(row[0], row[1], row[2], row[-1]) for row in usage_rows(app)]
    if failure != "timeout":  # a transport failure has no response to record
        assert rows[0] == ("triage", "~typesafe/jev-latest", "openrouter.ai", 0)
    assert rows[-1] == ("triage", "acme/decider", "decide.example.test", 1)  # the backup's call is a fallback call


async def test_a_bad_decisions_request_is_not_retried_on_the_backup():
    hosts = []

    def respond(request):
        hosts.append(request.url.host)
        return httpx.Response(400)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(JevUnavailable) as raised:
            await _chain(http).decide("state", {})
    assert hosts == ["openrouter.ai"] and raised.value.status == 400


async def test_every_decisions_endpoint_down_raises_the_last_failure():
    def respond(request):
        return httpx.Response(503 if request.url.host == "openrouter.ai" else 502)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(JevUnavailable) as raised:
            await _chain(http).decide("state", {})
    assert raised.value.status == 502


def test_decisions_client_takes_each_triage_endpoint_with_a_key_value_in_order(tmp_path, monkeypatch):
    from dom.config import Config
    from dom.jev import decisions_client

    monkeypatch.setenv("FIRST_DECIDE", "one")
    monkeypatch.setenv("THIRD_DECIDE", "three")
    monkeypatch.delenv("SECOND_DECIDE", raising=False)
    triage = {"base_url": "https://openrouter.ai/api/alpha", "model": "first", "api_key_env": "FIRST_DECIDE", "fallbacks": [
        {"base_url": "https://two.example.test/alpha", "model": "second", "api_key_env": "SECOND_DECIDE"},
        {"base_url": "https://three.example.test/alpha", "model": "third", "api_key_env": "THIRD_DECIDE"},
    ]}
    config = Config(home=tmp_path, models={"triage": triage})
    client = decisions_client(config, httpx.AsyncClient())
    assert (client.model, client.fallback) == ("first", False)
    assert [(backup.model, backup.fallback) for backup in client.backups] == [("third", True)]
    assert client.keys == ("one", "three")
    monkeypatch.delenv("FIRST_DECIDE")
    alone = decisions_client(config, httpx.AsyncClient())
    assert (alone.model, alone.fallback, alone.backups) == ("third", True, ())  # a backup serving alone is still one
    monkeypatch.delenv("THIRD_DECIDE")
    assert decisions_client(config, httpx.AsyncClient()) is None


async def test_a_hung_primary_hands_over_to_the_backup_and_is_passed_over_while_it_cools(monkeypatch, caplog):
    import asyncio

    from dom import jev as jev_module

    monkeypatch.setattr(jev_module, "ENDPOINT_TIMEOUT", 0.05)
    hosts = []

    async def respond(request):
        hosts.append(request.url.host)
        if request.url.host == "openrouter.ai":
            await asyncio.sleep(30)  # hung: no answer, no error
        return httpx.Response(200, json=ANSWER)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        chain = _chain(http)
        assert (await chain.decide("state", {"check": {"type": "choice"}}))["check"]["choice"] == "yes"
        assert (await chain.decide("state", {"check": {"type": "choice"}}))["check"]["choice"] == "yes"
    assert hosts == ["openrouter.ai", "decide.example.test", "decide.example.test"]  # the second call skips it
    assert "~typesafe/jev-latest on openrouter.ai cools down for 60 s" in caplog.text
    assert "~typesafe/jev-latest on openrouter.ai failed (no usable answer)" in caplog.text  # names the failed one


async def test_a_fully_hung_chain_is_bounded_by_the_deadline_and_fails_open(monkeypatch):
    import asyncio
    from time import monotonic

    from dom import jev as jev_module

    monkeypatch.setattr(jev_module, "DECIDE_DEADLINE", 0.2)
    monkeypatch.setattr(jev_module, "ENDPOINT_TIMEOUT", 0.15)

    async def respond(request):
        await asyncio.sleep(30)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        chain = _chain(http)
        start = monotonic()
        with pytest.raises(JevUnavailable) as raised:
            await chain.decide("state", {})
        assert monotonic() - start < 1
        assert raised.value.transport and raised.value.worth_fallback
        assert chain._cooling() and not chain.backups[0]._cooling()  # the primary timed out; the last is never skipped


async def test_a_cooled_endpoint_is_asked_again_once_its_cooldown_ends(monkeypatch, caplog):
    import logging

    from dom import jev as jev_module

    caplog.set_level(logging.INFO, "dom.jev")
    now = [1000.0]
    monkeypatch.setattr(jev_module, "monotonic", lambda: now[0])
    hosts = []
    primary_status = [503]

    def respond(request):
        hosts.append(request.url.host)
        if request.url.host == "openrouter.ai" and primary_status[0] != 200:
            return httpx.Response(primary_status[0])
        return httpx.Response(200, json=ANSWER)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        chain = _chain(http)
        await chain.decide("state", {})
        now[0] += jev_module.COOLDOWN - 1
        await chain.decide("state", {})
        assert hosts == ["openrouter.ai", "decide.example.test", "decide.example.test"]
        primary_status[0] = 200
        now[0] += 2
        await chain.decide("state", {})
    assert hosts[-1] == "openrouter.ai"
    assert "~typesafe/jev-latest on openrouter.ai is out of cooldown" in caplog.text


@pytest.mark.parametrize("status", [429, 401, "junk"])
async def test_a_refusal_or_bad_answer_falls_over_without_a_cooldown(status):
    hosts = []

    def respond(request):
        hosts.append(request.url.host)
        if request.url.host == "openrouter.ai":
            return httpx.Response(200, json={"no": "answers"}) if status == "junk" else httpx.Response(status)
        return httpx.Response(200, json=ANSWER)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        chain = _chain(http)
        await chain.decide("state", {})
        await chain.decide("state", {})
    assert hosts == ["openrouter.ai", "decide.example.test"] * 2


async def test_a_lone_endpoint_is_always_asked_even_after_it_broke():
    hosts = []

    def respond(request):
        hosts.append(request.url.host)
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        alone = JevClient(http, "fake-key", "~typesafe/jev-latest")
        for _ in range(2):
            with pytest.raises(JevUnavailable):
                await alone.decide("state", {})
    assert hosts == ["openrouter.ai"] * 2
