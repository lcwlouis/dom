import json

import httpx
import pytest

from dom.config import load_config
from dom.home import Home
from dom.jev import JevClient, JevUnavailable
from dom.triage import Triage, for_owner_question, persona_card, triage_offline, triage_online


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


def _action(choice, confidence, **probabilities):
    answer = {"type": "choice", "choice": choice, "confidence": confidence}
    return {**answer, "probabilities": probabilities} if probabilities else answer


@pytest.mark.parametrize(("answer", "owner_dm", "confident"), [
    # The live miss (LD4): a direct question in the owner's DM, ignore 0.59 / reply 0.40 at confidence 0.38.
    (_action("ignore", 0.38, reply=0.40, react=0.01, ignore=0.59), True, False),
    (_action("ignore", 0.38, reply=0.40, react=0.01, ignore=0.59), False, False),
    # Real sign-offs in the owner's DM ("ok thanks", "night!") come back at 0.87-0.90.
    (_action("ignore", 0.82, reply=0.04, react=0.08, ignore=0.88), True, True),
    (_action("ignore", 0.72, reply=0.12, react=0.08, ignore=0.80), True, False),
    # Two friends talking between themselves in a group: 0.72-0.81.
    (_action("ignore", 0.58, reply=0.25, react=0.03, ignore=0.72), False, True),
    # Without probabilities the confidence stands in for the probability.
    (_action("ignore", 0.90), True, True),
    (_action("ignore", 0.80), True, False),
    (_action("ignore", 0.70), False, True),
])
async def test_ignore_needs_a_real_probability_and_more_in_the_owner_dm(jev, answer, owner_dm, confident):
    def respond(request):
        return httpx.Response(200, json={"answers": {"action": answer}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        verdict = await triage_online(jev(http), "card", "<chat_window/>", owner_dm=owner_dm, min_confidence=0.35)
    assert (verdict.action, verdict.confident) == ("ignore", confident)


async def test_the_confidence_setting_still_floors_ignore(jev):
    answer = _action("ignore", 0.5, reply=0.05, react=0.05, ignore=0.9)

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"answers": {"action": answer}}),
    )) as http:
        verdict = await triage_online(jev(http), "card", "<chat_window/>", min_confidence=0.6)
    assert not verdict.confident


@pytest.mark.parametrize(("answer", "choice", "expected"), [
    ({"type": "choice", "choice": "reply", "confidence": 0.4, "probabilities": {"reply": 0.4, "ignore": 0.59}},
     "ignore", 0.59),
    ({"type": "choice", "choice": "ignore", "confidence": 0.8}, "ignore", 0.8),  # no probabilities: the confidence
    ({"type": "choice", "choice": "reply", "confidence": 0.8}, "ignore", 0.0),
    ({"type": "choice", "choice": "ignore", "probabilities": {"ignore": 1.5}, "confidence": 0.7}, "ignore", 0.7),
    ({"type": "choice", "choice": "ignore"}, "ignore", None),
    ({"type": "score", "score": 2}, "ignore", None),
    (None, "ignore", None),
])
def test_probability_reads_jevs_probabilities_and_falls_back_to_its_confidence(answer, choice, expected):
    from dom.jev import probability
    assert probability(answer, choice) == expected


def test_asking_dom_to_check_with_the_owner_is_asking_for_him():
    # LS-9: "can u check if kian saw my text" came back no (0.46) and "does kian want me to keep a bowl for him" asking
    # (0.38) while the criteria named neither; named, live Jev said asking at 0.91 and 0.66-0.70, and the rhetorical
    # "where is kian when you need someone" and talk about him stayed no.
    question = for_owner_question("Captain")
    said = question["instructions"] + question["criteria"]["asking"]
    assert "check with him" in said and "pass something on to him" in said and "what he wants" in said
    assert "Talking about him" in question["criteria"]["no"]
