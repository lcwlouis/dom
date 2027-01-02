"""The nightly self-test (dom.selftest): what each check does, the hard rules, and when the owner is told."""

import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from datetime import time as clock_time
from types import SimpleNamespace

import httpx
import pytest
from tghelpers import OWNER

from dom import cli, doctor, selftest, video
from dom.config import (
    Config, JobsConfig, MemoryConfig, ModelEndpoint, SelfTestConfig, SelfWorkConfig, StudioConfig, SttConfig, WebConfig,
    validate_config,
)
from dom.home import init_home
from dom.jobs import MAX_ATTEMPTS, RETRY_AFTER, Deferred, Unfinished
from dom.presence import parse_habits
from dom.selftest import Broken, Canary, Report, Result, Skip

CHECKS = {canary.id: canary for canary in selftest.CANARIES}


@pytest.fixture(autouse=True)
def no_pause_before_a_second_try(monkeypatch):
    monkeypatch.setattr(selftest, "RETRY_PAUSE", 0)


def sleeping(start_hour, end_hour):
    return replace(parse_habits(""), sleep_start=clock_time(start_hour), sleep_end=clock_time(end_hour))


@pytest.fixture(autouse=True)
def dom_sleeps_all_day(monkeypatch):
    """The tests' clocks stand at noon: Dom sleeps then, unless a test sets his hours."""
    monkeypatch.setattr(selftest, "read_habits", lambda home: sleeping(0, 23))


def config_for(home, **settings) -> Config:
    models = {
        "chat": ModelEndpoint(base_url="https://llm.test/v1", model="m", input=("text",)),
        "media": ModelEndpoint(base_url="https://media.test/v1", model="vision"),
        "search": ModelEndpoint(base_url="https://search.test", provider="searxng"),
        "triage": ModelEndpoint(base_url="https://jev.test/v1", model="jev", api_key_env="JEV_API_KEY"),
    }
    return Config(home=home, owner_id=OWNER, timezone="UTC", models=models, **settings)


class Net:
    """The outside world: a host's replies by (host, path), every request kept."""

    def __init__(self, replies=None):
        self.replies = replies or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.get((request.url.host, request.url.path))
        if reply is None:
            return httpx.Response(404, json={})
        return reply(request) if callable(reply) else httpx.Response(200, json=reply)


def say(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def rig(config, home, net, **kw):
    http = httpx.AsyncClient(transport=httpx.MockTransport(net))
    return selftest.Rig(config, home, http, selftest.Tally(None), deadline=time.monotonic() + 60, **kw)


async def check(name, rig):
    [result] = await selftest._execute(rig, CHECKS[name])
    return result


# ---- each check ------------------------------------------------------------------------------------------------


def test_it_is_on_by_default_and_a_config_switch_turns_it_off(tmp_path):
    assert Config(home=tmp_path).selftest.enabled is True
    assert Config(home=tmp_path, selftest=SelfTestConfig(enabled=False)).selftest.enabled is False
    init_home(tmp_path / "h")
    config = validate_config(tmp_path / "h", {"models": {"chat": {"base_url": "https://llm.test/v1", "model": "m"}}, "selftest": {"enabled": False}})
    assert config.selftest.enabled is False
    assert doctor._unknown_config_keys({"selftest": {"enabled": False}}) == []


async def test_a_reminder_is_parsed_scheduled_and_removed_on_a_sealed_copy_never_the_real_store(make_app):
    app = make_app()
    result = await check("reminders", rig(app.config, app.home.root, Net(), app=app))
    assert result.status == "ok", result
    assert await app.store.active_reminders(OWNER) == []
    assert await app.store.list_reminders(OWNER) == [] if hasattr(app.store, "list_reminders") else True
    assert [m for m in await app.store.get_recent_chat_window(OWNER, 20)] == []  # not even an event in the owner's chat


async def test_layered_memory_finds_a_made_up_fact_on_a_sealed_copy_then_forgets_it(make_app):
    app = make_app()
    assert (await check("memory", rig(app.config, app.home.root, Net()))).status == "skip"  # layered memory is off
    on = app.config.model_copy(update={"memory": MemoryConfig(layered=True)})
    result = await check("memory", rig(on, app.home.root, Net()))
    assert result.status == "ok", result
    assert app.store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0] == 0


async def test_a_check_that_cannot_be_sealed_is_skipped(make_app, monkeypatch):
    app = make_app()

    def refuse(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(selftest.tempfile, "TemporaryDirectory", refuse)
    result = await check("reminders", rig(app.config, app.home.root, Net()))
    assert result.status == "skip" and "sealed" in result.detail


async def test_a_picture_is_described_and_the_circle_must_be_seen(tmp_path):
    config = config_for(tmp_path)
    net = Net({("media.test", "/v1/chat/completions"): say("A red circle on a white background.")})
    assert (await check("pictures", rig(config, tmp_path, net))).status == "ok"
    sent = json.loads(net.requests[0].content)
    assert "image_url" in json.dumps(sent)  # a real picture went out, nothing of the owner's

    blind = Net({("media.test", "/v1/chat/completions"): say("I can't see an image.")})
    result = await check("pictures", rig(config, tmp_path, blind))
    assert result.status == "fail" and "red circle" in result.detail

    down = Net({("media.test", "/v1/chat/completions"): lambda request: httpx.Response(500, json={})})
    assert (await check("pictures", rig(config, tmp_path, down))).status == "fail"

    no_route = Config(home=tmp_path, owner_id=OWNER, models={"chat": config.models["chat"]})
    assert (await check("pictures", rig(no_route, tmp_path, Net()))).status == "skip"


async def test_a_bundled_voice_clip_is_transcribed(tmp_path):
    config = config_for(tmp_path, stt=SttConfig(base_url="http://127.0.0.1:8000/v1"))
    net = Net({("127.0.0.1", "/v1/audio/transcriptions"): {"text": "Testing 1, 2, 3."}})
    assert (await check("voice", rig(config, tmp_path, net))).status == "ok"
    assert b"RIFF" in net.requests[0].content  # the bundled clip, sent as a wav file

    wrong = Net({("127.0.0.1", "/v1/audio/transcriptions"): {"text": "Thank you for watching."}})
    assert (await check("voice", rig(config, tmp_path, wrong))).status == "fail"
    silent = Net({("127.0.0.1", "/v1/audio/transcriptions"): {"text": ""}})
    assert (await check("voice", rig(config, tmp_path, silent))).status == "fail"
    assert (await check("voice", rig(config_for(tmp_path), tmp_path, Net()))).status == "skip"


@pytest.mark.skipif(video.ffmpeg() is None, reason="ffmpeg is not installed")
async def test_voice_notes_are_a_warning_while_the_media_model_hears_them(tmp_path):
    """A refused speech-to-text server is a failure only when nothing takes over: Dom is told each turn what is broken."""
    config = config_for(tmp_path, stt=SttConfig(base_url="http://127.0.0.1:8000/v1"))
    refused = lambda request: httpx.Response(503, json={})  # noqa: E731
    local, cloud = ("127.0.0.1", "/v1/audio/transcriptions"), ("media.test", "/v1/chat/completions")

    net = Net({local: refused, cloud: say('A voice says "testing one, two, three".')})
    result = await check("voice", rig(config, tmp_path, net))
    assert result.status == "warn" and "HTTP 503" in result.detail and "media model hears them" in result.detail
    [sent] = [part for part in json.loads(net.requests[-1].content)["messages"][0]["content"] if part["type"] == "input_audio"]
    assert sent["input_audio"]["format"] == "mp3"  # it went the way a real voice note goes

    deaf = await check("voice", rig(config, tmp_path, Net({local: refused, cloud: say("There is some noise.")})))
    assert deaf.status == "fail" and "did not hear the words" in deaf.detail
    down = await check("voice", rig(config, tmp_path, Net({local: refused, cloud: lambda _: httpx.Response(400, json={})})))
    assert down.status == "fail" and "HTTP 503" in down.detail and "HTTP 400" in down.detail
    alone = Config(home=tmp_path, owner_id=OWNER, models={"chat": config.models["chat"]}, stt=config.stt)
    assert "no media model" in (await check("voice", rig(alone, tmp_path, Net({local: refused})))).detail


async def test_a_web_search_must_find_the_capital_of_france(tmp_path):
    config = config_for(tmp_path)
    found = {"results": [{"title": "France", "url": "https://example.com/fr", "content": "Paris is the capital of France."}]}
    assert (await check("search", rig(config, tmp_path, Net({("search.test", "/search"): found})))).status == "ok"
    other = {"results": [{"title": "Cats", "url": "https://example.com/c", "content": "Cats sleep a lot."}]}
    assert (await check("search", rig(config, tmp_path, Net({("search.test", "/search"): other})))).status == "fail"
    assert (await check("search", rig(config, tmp_path, Net()))).status == "fail"  # the engine is down
    assert (await check("search", rig(Config(home=tmp_path, models={"chat": config.models["chat"]}), tmp_path, Net()))).status == "skip"


async def test_the_scheduled_jobs_output_screen_passes_a_known_clean_text(tmp_path, monkeypatch):
    config = config_for(tmp_path, jobs=JobsConfig(enabled=True))
    monkeypatch.setenv("JEV_API_KEY", "k")

    def jev(clean):
        def reply(request):
            asked = json.loads(request.content)["questions"]
            answer = {"type": "choice", "choice": "no" if clean else "yes", "confidence": 0.97}
            return httpx.Response(200, json={"answers": {key: answer for key in asked}})
        return Net({("jev.test", "/v1/decisions"): reply})

    seen = jev(True)
    assert (await check("screen", rig(config, tmp_path, seen))).status == "ok"
    assert seen.requests, "Jev was asked"
    flagged = await check("screen", rig(config, tmp_path, jev(False)))
    assert flagged.status == "fail" and "flagged" in flagged.detail
    off = await check("screen", rig(config.model_copy(update={"jobs": JobsConfig(enabled=False)}), tmp_path, Net()))
    assert off.status == "skip"


def studio_rig(tmp_path, answer, token="fictional-studio-token", **studio):
    config = config_for(tmp_path, studio=StudioConfig(**{"enabled": True, "base_url": "http://studio.test", **studio}))
    if token:
        (tmp_path / ".env").write_text(f"{config.studio.token_env}={token}\n")
    return rig(config, tmp_path, Net({("studio.test", "/v1/health"): answer} if answer is not None else {}))


async def test_the_studio_check_names_what_the_studio_says_is_failing(tmp_path, monkeypatch):
    monkeypatch.delenv(StudioConfig().token_env, raising=False)
    result = await check("studio", studio_rig(tmp_path, {"problems": {}}))
    assert (result.status, result.group, result.name) == ("ok", "studio", "Studio"), result
    bad = await check("studio", studio_rig(tmp_path, {"problems": {"video": "face-check-failed", "voice": "worker-failed"}}))
    assert bad.status == "fail"
    assert bad.detail == "video notes: face check failed; voice notes: worker failed"
    # One bad clip the studio stopped itself is no outage: Dom isn't told to stop offering video notes over it.
    caught = await check("studio", studio_rig(tmp_path, {"problems": {"video": "no-face-in-clip"}}))
    assert caught.status == "warn" and caught.detail == "video notes: no face in clip"
    again = await check("studio", studio_rig(tmp_path, {"problems": {"video": "no-face-in-any-clip"}}))
    assert again.status == "fail"
    blind = await check("studio", studio_rig(tmp_path, {"problems": {}, "available_memory_bytes": None}))
    assert blind.status == "fail" and "free memory" in blind.detail


async def test_the_studio_check_is_free_and_skips_what_it_cannot_know(tmp_path, monkeypatch):
    monkeypatch.delenv(StudioConfig().token_env, raising=False)
    assert not CHECKS["studio"].paid
    off = await check("studio", studio_rig(tmp_path, {"problems": {}}, enabled=False))
    assert off.status == "skip" and "no local studio" in off.detail
    old = await check("studio", studio_rig(tmp_path, {"available_bytes": 1}))
    assert old.status == "skip" and "doesn't report" in old.detail
    asleep = await check("studio", studio_rig(tmp_path, lambda request: (_ for _ in ()).throw(httpx.ConnectError("asleep"))))
    assert asleep.status == "skip" and "isn't answering" in asleep.detail
    (tmp_path / ".env").write_text("")
    untokened = await check("studio", studio_rig(tmp_path, {"problems": {}}, token=""))
    assert untokened.status == "skip"


async def test_the_dashboard_must_answer(tmp_path):
    config = config_for(tmp_path, web=WebConfig(enabled=True, port=8765, bind="0.0.0.0"))
    up = Net({("127.0.0.1", "/app"): lambda request: httpx.Response(401)})
    assert (await check("dashboard", rig(config, tmp_path, up, running=True))).status == "ok"  # any answer is an answer
    broken = Net({("127.0.0.1", "/app"): lambda request: httpx.Response(500)})
    assert (await check("dashboard", rig(config, tmp_path, broken, running=True))).status == "fail"

    def refuse(request):
        raise httpx.ConnectError("refused")

    assert (await check("dashboard", rig(config, tmp_path, refuse, running=True))).status == "fail"
    assert (await check("dashboard", rig(config, tmp_path, up, running=False))).status == "skip"  # Dom isn't up here
    assert (await check("dashboard", rig(config_for(tmp_path), tmp_path, up, running=True))).status == "skip"  # dashboard off


async def test_the_self_work_network_guard_is_checked_from_inside_the_sandbox(make_app, monkeypatch):
    app = make_app()
    on = app.config.model_copy(update={"self_work": SelfWorkConfig(enabled=True)})
    monkeypatch.setattr(type(on), "desktop_hosts", property(lambda self: [SimpleNamespace(mode="local", name="default")]))
    ran = []

    class Worker:
        def busy(self):
            return state["busy"]

        async def verify_guard(self, guard):
            ran.append(True)
            return answer["why"]

    answer = {"why": None}
    state = {"busy": False}
    async def close():
        return None

    fleet = SimpleNamespace(own_lane=lambda name: _lane(Worker()), close=close)
    app.desktop_worker = fleet
    assert (await check("guard", rig(on, app.home.root, Net(), app=app))).status == "ok" and ran
    answer["why"] = "the LAN answered from inside the sandbox"
    result = await check("guard", rig(on, app.home.root, Net(), app=app))
    assert result.status == "fail" and "LAN" in result.detail
    state["busy"] = True
    assert (await check("guard", rig(on, app.home.root, Net(), app=app))).status == "skip"  # a task has the container
    state["busy"] = False
    assert (await check("guard", rig(on, app.home.root, Net()))).status == "skip"  # needs the running Dom's containers
    off = on.model_copy(update={"self_work": SelfWorkConfig(enabled=False)})
    assert (await check("guard", rig(off, app.home.root, Net(), app=app))).status == "skip"


async def _lane(worker):
    return SimpleNamespace(worker=worker), None


async def test_the_setup_and_model_checks_reuse_the_doctors(tmp_path, monkeypatch):
    offline = [doctor.Check("ok", "soul", "soul", "persona", "fine"), doctor.Check("fail", "state.db", "database", "home", "unreadable"),
               doctor.Check("warn", "self-test", "selftest", "selftest", "last night's own answer"),
               doctor.Check("ok", "plugin sandbox", "plugin.sandbox", "plugins", "passed")]
    monkeypatch.setattr(doctor, "collect", lambda home, **kw: offline)
    forgotten = []
    monkeypatch.setattr(selftest.plugin_runner, "forget_self_tests", lambda: forgotten.append(True))
    results = await selftest._setup(rig(config_for(tmp_path), tmp_path, Net()))
    assert forgotten, "a remembered sandbox pass must be asked again"
    assert [(r.id, r.group, r.status) for r in results] == [
        ("doctor.soul", "setup", "ok"), ("doctor.database", "setup", "fail"), ("doctor.plugin.sandbox", "plugins", "ok"),
    ]

    seen = {}

    async def online(config, *, modules=None, usage=None, allow=None):
        seen.update(modules=modules, usage=usage, allow=allow)
        return [doctor.Check("fail", "models.chat", "models.chat", "models", "HTTP 401")]

    monkeypatch.setattr(doctor, "online_checks", online)
    the_rig = rig(config_for(tmp_path), tmp_path, Net())
    [result] = await selftest._models(the_rig)
    assert (result.id, result.group, result.status) == ("doctor.models.chat", "models", "fail")
    assert seen["modules"] == {"telegram", "models"} and seen["usage"] is the_rig.usage  # search has its own check; calls are counted
    assert seen["allow"] == the_rig.usage.charge  # and each probe asks the cost cap first


# ---- a run -------------------------------------------------------------------------------------------------------


def fake(id, status="ok", detail="", *, paid=False, spend=0.0, group="setup", name=None, seconds=5):
    async def run(rig):
        rig.usage.spent += spend
        if status == "skip":
            raise Skip(detail)
        if status == "fail":
            raise Broken(detail)
        return detail or "fine"

    return Canary(id, group, name or id.title(), run, paid=paid, seconds=seconds)


async def test_a_run_reports_every_check_and_one_that_crashes_does_not_stop_the_others(tmp_path, monkeypatch):
    async def crash(rig):
        raise RuntimeError("secret-token-in-the-message")

    monkeypatch.setattr(selftest, "CANARIES", (Canary("a", "setup", "A", crash), fake("b"), fake("c", "skip", "off")))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(Net())))
    assert [(r.id, r.status) for r in report.results] == [("a", "fail"), ("b", "ok"), ("c", "skip")]
    assert "secret-token" not in report.results[0].detail and "RuntimeError" in report.results[0].detail
    assert [r.id for r in report.failed()] == ["a"]


async def test_a_check_that_failed_is_tried_once_more_and_the_second_answer_stands(tmp_path, monkeypatch):
    tries = []

    async def blip(rig):
        tries.append(True)
        if len(tries) == 1:
            raise Broken("a blip")
        return "fine"

    async def down(rig):
        raise Broken("still down")

    monkeypatch.setattr(selftest, "CANARIES", (Canary("blip", "setup", "Blip", blip), Canary("down", "setup", "Down", down)))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(Net())))
    assert [(r.id, r.status) for r in report.results] == [("blip", "ok"), ("down", "fail")] and len(tries) == 2


async def test_a_second_try_the_caps_hold_back_does_not_hide_the_failure(tmp_path, monkeypatch):
    async def costly(rig):
        rig.usage.spent += selftest.SPEND_CAP_USD + 0.01
        raise Broken("HTTP 500")

    monkeypatch.setattr(selftest, "CANARIES", (Canary("p", "search", "Search", costly, paid=True),))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(Net())))
    assert [(r.status, r.detail) for r in report.results] == [("fail", "HTTP 500")]


async def test_paid_checks_stop_at_the_cost_cap_and_the_rest_are_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(selftest, "CANARIES", (
        fake("free", spend=0.0), fake("p1", paid=True, spend=selftest.SPEND_CAP_USD + 0.01), fake("p2", paid=True), fake("free2"),
    ))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(Net())))
    assert [(r.id, r.status) for r in report.results] == [("free", "ok"), ("p1", "ok"), ("p2", "skip"), ("free2", "ok")]
    assert "cost cap" in report.results[2].detail
    assert report.spent_usd > selftest.SPEND_CAP_USD


async def test_dom_own_spend_cap_holds_paid_checks_back(tmp_path, monkeypatch):
    monkeypatch.setattr(selftest, "CANARIES", (fake("p", paid=True), fake("free")))

    async def blocked():
        return True

    report = await selftest.run(
        config_for(tmp_path), tmp_path, spend_blocked=blocked, http=httpx.AsyncClient(transport=httpx.MockTransport(Net())),
    )
    assert [(r.id, r.status) for r in report.results] == [("p", "skip"), ("free", "ok")]


async def test_a_slow_check_fails_on_its_own_time_limit_and_the_run_has_a_time_cap(tmp_path, monkeypatch):
    async def slow(rig):
        await asyncio.sleep(5)

    http = httpx.AsyncClient(transport=httpx.MockTransport(Net()))
    monkeypatch.setattr(selftest, "CANARIES", (Canary("slow", "setup", "Slow", slow, seconds=0.05), fake("next")))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=http)
    assert [(r.id, r.status) for r in report.results] == [("slow", "fail"), ("next", "ok")]
    monkeypatch.setattr(selftest, "TIME_CAP_SECONDS", 0)
    report = await selftest.run(config_for(tmp_path), tmp_path, http=http)
    assert {r.status for r in report.results} == {"skip"} and "time cap" in report.results[0].detail


async def test_a_run_stops_the_moment_it_is_no_longer_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(selftest, "CANARIES", (fake("a"), fake("b"), fake("c")))
    asked = []

    async def quiet():
        asked.append(True)
        return "in a conversation" if len(asked) > 1 else None

    report = await selftest.run(config_for(tmp_path), tmp_path, quiet=quiet, http=httpx.AsyncClient(transport=httpx.MockTransport(Net())))
    assert [r.id for r in report.results] == ["a"] and report.note == "stopped: in a conversation"


# ---- the nightly job ---------------------------------------------------------------------------------------------


def install(monkeypatch, *checks):
    monkeypatch.setattr(selftest, "CANARIES", checks)


def sends(app):
    return [(call[2]) for call in app.bot.calls if call[0] == "send" and call[1] == OWNER]


async def events(app):
    return [m.text for m in await app.store.get_recent_chat_window(OWNER, 20) if m.role == "event"]


async def test_it_runs_in_the_hours_dom_sleeps(tmp_path):
    habits = parse_habits("sleep: 23:00-07:00")
    assert habits.sleep_start == clock_time(23) and habits.sleep_end == clock_time(7)
    def at(hour, minute=0):
        return datetime(2026, 1, 1, hour, minute, tzinfo=timezone.utc)

    assert [selftest.due(at(h), habits) for h in (22, 23, 0, 3, 6, 7, 12)] == [False, True, True, True, True, False, False]


async def test_a_new_failure_is_told_once_in_doms_voice_with_what_still_works(make_app, monkeypatch):
    app = make_app()
    install(monkeypatch, fake("reminders", group="reminders", name="Reminders"), fake("pictures", "fail", "the media model answered 404", group="pictures", name="Picture descriptions"))
    await selftest.run_night(app)
    [text] = sends(app)
    assert app.bot.of("send", OWNER)[0][3]["disable_notification"] is True  # in the night: no ping
    assert "Something broke overnight" in text and "Picture descriptions: the media model answered 404" in text
    assert "Still working: reminders." in text
    [event] = await events(app)
    assert "Picture descriptions" in event and "Don't promise" in event
    assert selftest.load(app.home.root).notified == {"pictures"}

    app.dispatch.now.advance(days=1)  # the same failure the next night: no repeat
    await selftest.run_night(app)
    assert len(sends(app)) == 1 and len(await events(app)) == 1

    install(monkeypatch, fake("reminders", group="reminders"), fake("pictures", group="pictures"))  # fixed: silent, and forgotten
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert len(sends(app)) == 1 and selftest.load(app.home.root).notified == frozenset()

    install(monkeypatch, fake("pictures", "fail", "gone again", group="pictures", name="Picture descriptions"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert len(sends(app)) == 2  # broken again after passing is new again


async def test_two_new_failures_are_one_message_and_an_old_one_is_not_repeated(make_app, monkeypatch):
    app = make_app()
    install(monkeypatch, fake("a", "fail", "x", name="Alpha"))
    await selftest.run_night(app)
    install(monkeypatch, fake("a", "fail", "x", name="Alpha"), fake("b", "fail", "y", name="Beta"), fake("c", "fail", "z", name="Gamma"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert len(sends(app)) == 2
    assert "Beta" in sends(app)[1] and "Gamma" in sends(app)[1] and "Alpha" not in sends(app)[1]


async def test_all_well_is_silent_and_the_run_is_stored(make_app, monkeypatch):
    app = make_app()
    install(monkeypatch, fake("a"), fake("b", "skip", "off"))
    await selftest.run_night(app)
    assert sends(app) == [] and await events(app) == []
    state = selftest.load(app.home.root)
    assert state.last is not None and [r.status for r in state.last.results] == ["ok", "skip"]
    assert state.history[-1]["failed"] == [] and state.history[-1]["source"] == "night"


async def test_a_night_is_run_once_even_when_the_job_day_turns_over_at_midnight(make_app, monkeypatch):
    app = make_app()
    calls = []

    async def counted(rig):
        calls.append(True)
        return "fine"

    install(monkeypatch, Canary("a", "setup", "A", counted))
    await selftest.run_night(app)
    app.dispatch.now.advance(hours=2)  # still the same night
    await selftest.run_night(app)
    assert len(calls) == 1
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert len(calls) == 2


async def test_nothing_runs_while_off_or_without_an_owner(make_app, monkeypatch):
    calls = []

    async def counted(rig):
        calls.append(True)
        return "fine"

    install(monkeypatch, Canary("a", "setup", "A", counted))
    off = make_app()
    off.config = off.config.model_copy(update={"selftest": SelfTestConfig(enabled=False)})
    await selftest.run_night(off)
    await selftest.run_night(make_app(owner_id=None))
    assert calls == []


async def test_it_waits_while_the_owner_is_talking_or_something_is_running(make_app, monkeypatch):
    app = make_app()
    calls = []

    async def counted(rig):
        calls.append(True)
        return "fine"

    install(monkeypatch, Canary("a", "setup", "A", counted))
    await app.store.record_new_message(__import__("dom.models", fromlist=["StoredMessage"]).StoredMessage(
        chat_id=str(OWNER), msg_id=1, sender_user_id=OWNER, sender_name="Owner", role="user",
        visibility_scope=f"chat:{OWNER}", text="still here?", created_at=app.dispatch.now().isoformat(),
    ))
    with pytest.raises(Unfinished, match="conversation"):
        await selftest.run_night(app)
    app.dispatch.now.advance(hours=1)
    assert await app.self_work.quiet_reason() is None
    app.desktop_worker = SimpleNamespace(lanes={"x": SimpleNamespace(worker=SimpleNamespace(busy=lambda: True))})
    with pytest.raises(Unfinished, match="desktop"):
        await selftest.run_night(app)
    app.desktop_worker = None
    app.self_work._job = asyncio.get_running_loop().create_future()
    with pytest.raises(Unfinished, match="task of his own"):
        await selftest.run_night(app)
    assert calls == [] and selftest.load(app.home.root).last is None


async def test_a_run_cut_short_is_not_kept_and_is_tried_again(make_app, monkeypatch):
    app = make_app()
    state = {"quiet": True}

    async def interrupt(rig):
        state["quiet"] = False  # the owner starts talking after this check
        return "fine"

    install(monkeypatch, Canary("a", "setup", "A", interrupt), fake("b"))

    async def quiet_then_not():
        return None if state["quiet"] else "in a conversation"

    monkeypatch.setattr(app.self_work, "quiet_reason", quiet_then_not)
    with pytest.raises(Unfinished, match="in a conversation"):
        await selftest.run_night(app)
    assert selftest.load(app.home.root).last is None and sends(app) == []


async def test_a_failed_telling_is_tried_again_the_next_night(make_app, monkeypatch):
    app = make_app()
    install(monkeypatch, fake("a", "fail", "x", name="Alpha"))
    boom = {"on": True}
    real = app.bot.send_message

    async def flaky(chat_id, text, **kw):
        if boom["on"]:
            raise RuntimeError("telegram is down")
        return await real(chat_id, text, **kw)

    monkeypatch.setattr(app.bot, "send_message", flaky)
    await selftest.run_night(app)
    assert selftest.load(app.home.root).notified == frozenset()
    boom["on"] = False
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert len(sends(app)) == 1


async def test_a_real_run_never_messages_anyone_or_touches_real_memory_reminders_or_chats(make_app, monkeypatch):
    app = make_app()
    app.config = app.config.model_copy(update={"memory": MemoryConfig(layered=True)})
    monkeypatch.setattr(doctor, "collect", lambda home, **kw: [])

    async def no_probes(config, *, modules=None, usage=None):
        return []

    monkeypatch.setattr(doctor, "online_checks", no_probes)
    before = (await app.store.active_reminders(OWNER), app.store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0],
              await app.store.get_recent_chat_window(OWNER, 20))
    report = await selftest.run(app.config, app.home.root, source="night", app=app)
    assert {r.id: r.status for r in report.results}["reminders"] == "ok" and {r.id: r.status for r in report.results}["memory"] == "ok"
    assert app.bot.calls == []
    assert (await app.store.active_reminders(OWNER), app.store._conn.execute("SELECT COUNT(*) FROM memory_facts").fetchone()[0],
            await app.store.get_recent_chat_window(OWNER, 20)) == before


# ---- where the result shows ---------------------------------------------------------------------------------------


def report(*results, source="night"):
    return Report("2026-12-12T02:10:00+00:00", source, tuple(results), 0.012, 31.0)


@pytest.fixture
def soon_after_the_run(monkeypatch):
    """Pin the clock to a few hours after `report()`'s run, so the run reads as fresh whatever day the tests run on."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc).astimezone(tz) if tz else datetime(2026, 12, 12, 9, 0)

    monkeypatch.setattr(selftest, "datetime", Clock)


def test_a_stored_run_comes_back_and_the_history_is_kept_short(tmp_path):
    assert selftest.load(tmp_path) == selftest.State()
    (tmp_path / selftest.FILE).write_text("not json")
    assert selftest.load(tmp_path) == selftest.State()
    state = selftest.State()
    for day in range(selftest.HISTORY + 3):
        state = selftest.record(state, report(Result("a", "setup", "A", "ok")))
    selftest.save(tmp_path, state)
    loaded = selftest.load(tmp_path)
    assert loaded.last == state.last and len(loaded.history) == selftest.HISTORY


def test_setup_and_doctor_show_the_last_run_in_one_line(tmp_path, soon_after_the_run):
    config = Config(home=tmp_path, timezone="UTC")
    assert selftest.summary(tmp_path, config) is None
    ok = report(Result("a", "setup", "A", "ok"), Result("b", "search", "Web search", "skip", "off"))
    selftest.save(tmp_path, selftest.record(selftest.State(), ok))
    assert selftest.summary(tmp_path, config) == {
        "ok": True, "line": "Self-test Sat 12 Dec 02:10: all 1 checks passed, 1 skipped.", "note": "",
        "results": [{"status": "skip", "name": "Web search", "detail": "off"}],
    }
    bad = report(Result("a", "setup", "A", "ok"), Result("b", "search", "Web search", "fail", "HTTP 500"))
    selftest.save(tmp_path, selftest.record(selftest.State(), bad))
    shown = selftest.summary(tmp_path, config)
    assert shown["ok"] is False and shown["line"] == "Self-test Sat 12 Dec 02:10: 1 of 2 checks failed."
    assert shown["results"] == [{"status": "fail", "name": "Web search", "detail": "HTTP 500"}]
    assert selftest.summary(tmp_path, config.model_copy(update={"selftest": SelfTestConfig(enabled=False)})) is None


def test_dom_doctor_lists_the_last_self_test_as_a_warning_when_something_failed(tmp_path, soon_after_the_run):
    home = tmp_path / "home"
    init_home(home)
    (home / "config.toml").write_text('[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')

    def found():
        return [check for check in doctor.collect(home) if check.id == "selftest"]

    assert found() == []  # nothing until one has run
    selftest.save(home, selftest.record(selftest.State(), report(Result("a", "setup", "A", "ok"))))
    [check] = found()
    assert check.status == "ok" and "all 1 checks passed" in check.detail
    selftest.save(home, selftest.record(selftest.State(), report(Result("b", "search", "Web search", "fail", "HTTP 500"))))
    [check] = found()
    assert check.status == "warn" and "1 of 1 checks failed. Web search" in check.detail and "dom selftest" in check.detail
    assert doctor.collect(home, modules={"home"}) and not [c for c in doctor.collect(home, modules={"home"}) if c.id == "selftest"]


def test_setup_checklist_carries_the_last_run(tmp_path, soon_after_the_run):
    from dom.onboarding import status, web as steps_web

    home = tmp_path / "home"
    init_home(home)
    (home / "config.toml").write_text('[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')
    ctx = steps_web.context(home, "web", lambda _home: 1)
    assert status.rows(ctx)["selftest"] is None
    selftest.save(home, selftest.record(selftest.State(), report(Result("a", "setup", "A", "ok"))))
    assert status.rows(ctx)["selftest"]["ok"] is True


async def test_dom_hears_what_is_broken_in_the_owner_dm_until_it_works_again(make_app, monkeypatch):
    app = make_app()
    assert selftest.turn_note(app) == ""
    install(monkeypatch, fake("pictures", "fail", "the media model answered 404", group="pictures", name="Picture <descriptions>"), fake("reminders", group="reminders"))
    await selftest.run_night(app)
    note = selftest.turn_note(app)
    assert "<self_test>" in note and "Picture &lt;descriptions&gt;: the media model answered 404" in note
    assert "Don't promise" in note and "Still working: reminders." in note
    install(monkeypatch, fake("pictures", group="pictures"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert selftest.turn_note(app) == ""
    app.config = app.config.model_copy(update={"selftest": SelfTestConfig(enabled=False)})
    assert selftest.turn_note(app) == ""


@pytest.mark.parametrize("chat, sender, shown", [(OWNER, OWNER, True), (-1009, 222, False)])
async def test_only_the_owner_dm_turn_note_carries_it(make_app, monkeypatch, chat, sender, shown):
    from tghelpers import FINAL, drain_dispatch, turn_requests

    from dom.models import StoredMessage

    app = make_app(contents=(FINAL, FINAL, FINAL))
    install(monkeypatch, fake("pictures", "fail", "the media model answered 404", group="pictures", name="Picture descriptions"))
    await selftest.run_night(app)
    await app.store.set_chat_auth_status(chat, "approved", title="Chat")
    await app.dispatch.presence.wake(chat, parse_habits(""))
    app.dispatch.now.advance(minutes=2)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(chat), msg_id=1, sender_user_id=sender, sender_name="Someone", role="user", visibility_scope=f"chat:{chat}",
        text="anyone up for climbing?", created_at=app.dispatch.now().isoformat(),
    ))
    for _ in range(3):  # he reads it, then answers
        await app.dispatch.tick()
        await drain_dispatch(app.dispatch)
        app.dispatch.now.advance(minutes=5)
    [request] = turn_requests(app)
    assert ("Picture descriptions" in json.dumps(request["messages"])) is shown


# ---- the command line ----------------------------------------------------------------------------------------------


def test_dom_selftest_runs_everything_now_prints_it_and_tells_nobody(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    init_home(home)
    (home / "config.toml").write_text('[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')
    monkeypatch.setattr(selftest, "CANARIES", (fake("a", detail="fine"), fake("b", "fail", "HTTP 500", name="Web search"), fake("c", "skip", "off")))
    assert cli.main(["selftest", str(home)]) == 1  # something failed
    out = capsys.readouterr().out
    assert "ok A: fine" in out and "fail Web search: HTTP 500" in out and "skip C: off" in out
    assert "1 of 2 checks failed" in out
    state = selftest.load(home.resolve())
    assert state.last is not None and state.last.source == "cli" and state.notified == frozenset()  # kept, never told

    monkeypatch.setattr(selftest, "CANARIES", (fake("a"),))
    assert cli.main(["selftest", str(home)]) == 0


# ---- review round: the caps hold, nothing is lost, nothing hangs ---------------------------------------------------------


async def test_a_paid_request_is_not_made_once_the_cost_cap_is_reached(tmp_path, monkeypatch):
    async def chatty(rig):
        for _ in range(500):  # a check that keeps asking, whatever it costs (the replies carry no cost at all)
            try:
                await rig.http.get("https://paid.test/ask")
            except Exception as exc:
                raise Broken(f"it failed ({type(exc).__name__})") from None
        return "fine"

    net = Net({("paid.test", "/ask"): {"ok": True}})
    monkeypatch.setattr(selftest, "CANARIES", (Canary("p", "search", "Search", chatty, paid=True), fake("free")))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(net)))
    room = (selftest.SPEND_CAP_USD - selftest.CALL_CEILING_USD) / selftest.RESERVE_USD  # one more could cost the ceiling
    assert room - 1 <= len(net.requests) <= room + 1  # stopped at the cap, not 500
    assert [(r.id, r.status) for r in report.results] == [("p", "skip"), ("free", "ok")]  # held back, which is not a finding
    assert "cost cap" in report.results[0].detail


async def test_free_checks_are_not_charged_for_their_requests(tmp_path, monkeypatch):
    async def local(rig):
        for _ in range(200):
            await rig.http.get("https://dashboard.test/app")
        return "fine"

    net = Net({("dashboard.test", "/app"): {"ok": True}})
    monkeypatch.setattr(selftest, "CANARIES", (Canary("d", "dashboard", "Dashboard", local),))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(net)))
    assert [r.status for r in report.results] == ["ok"] and len(net.requests) == 200


async def test_each_model_probe_asks_the_cap_first_and_the_ones_held_back_are_skipped_not_failed(tmp_path, monkeypatch):
    probed = []

    async def model(http, name, endpoint, key, *, usage=None):
        probed.append(name)
        return doctor.Check("ok", name, f"models.{name}", "models", "fine")

    monkeypatch.setattr(doctor, "_model", model)
    the_rig = rig(config_for(tmp_path), tmp_path, Net())
    the_rig.usage.spent = selftest.SPEND_CAP_USD - selftest.CALL_CEILING_USD - selftest.RESERVE_USD / 2  # room for one
    results = await selftest._models(the_rig)
    by_id = {r.id: r.status for r in results if r.id.startswith("doctor.models.")}
    assert sorted(by_id.values()) == ["ok", "skip", "skip"] and len(probed) == 1
    assert not any(r.status == "fail" for r in results)
    assert all("cost cap" in r.detail for r in results if r.status == "skip")


async def test_the_whole_run_is_under_the_time_cap_even_when_a_question_to_the_desktop_hangs(tmp_path, monkeypatch):
    monkeypatch.setattr(selftest, "TIME_CAP_SECONDS", 0.2)
    monkeypatch.setattr(selftest, "CANARIES", (fake("a"), fake("b")))

    async def stuck():
        await asyncio.sleep(30)

    report = await asyncio.wait_for(selftest.run(
        config_for(tmp_path), tmp_path, quiet=stuck, http=httpx.AsyncClient(transport=httpx.MockTransport(Net())),
    ), 5)
    assert [(r.id, r.status) for r in report.results] == [("a", "skip"), ("b", "skip")]
    assert all("time cap" in r.detail for r in report.results) and report.note == ""


async def test_a_nightly_job_whose_database_question_hangs_ends_inside_the_time_limit(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(selftest, "TIME_CAP_SECONDS", 0.1)
    monkeypatch.setattr(selftest, "JOB_SLACK_SECONDS", 0.1)
    monkeypatch.setattr(selftest, "CANARIES", (fake("a"),))

    async def stuck():
        await asyncio.sleep(30)

    monkeypatch.setattr(app.self_work, "quiet_reason", stuck)
    with pytest.raises(Unfinished, match="ran out of time"):
        await asyncio.wait_for(selftest.run_night(app), 5)


async def test_a_check_the_cap_skipped_is_not_a_recovery_and_the_owner_is_not_told_twice(make_app, monkeypatch):
    app = make_app()
    broken = fake("models", "fail", "HTTP 401", group="models", name="Chat model")
    install(monkeypatch, broken, fake("reminders", group="reminders"))
    await selftest.run_night(app)
    assert len(sends(app)) == 1 and selftest.load(app.home.root).notified == {"models"}

    install(monkeypatch, fake("models", "skip", "the run's cost cap of $0.05 was reached", group="models", name="Chat model"), fake("reminders", group="reminders"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    state = selftest.load(app.home.root)
    assert state.notified == {"models"}  # still a failure the owner was told about
    assert [(r.id, r.status) for r in state.last.results if r.group == "models"] == [("models", "skip"), ("models", "fail")]
    assert "not checked again" in state.last.failed()[0].detail and state.last.failed()[0].detail.startswith("HTTP 401")
    assert "Chat model" in selftest.turn_note(app)  # and Dom still knows
    assert selftest.summary(app.home.root, app.config)["ok"] is False

    install(monkeypatch, broken, fake("reminders", group="reminders"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert len(sends(app)) == 1  # it failed again after being skipped: the same ongoing failure, no second message

    install(monkeypatch, fake("models", group="models"), fake("reminders", group="reminders"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert selftest.load(app.home.root).notified == frozenset() and selftest.turn_note(app) == ""


async def test_a_failure_with_its_check_gone_is_forgotten_only_by_a_run_that_looked_at_everything(make_app, monkeypatch):
    app = make_app()
    install(monkeypatch, fake("old", "fail", "x", group="voice", name="Voice"))
    await selftest.run_night(app)
    install(monkeypatch, fake("other", group="setup"), fake("limited", "skip", "off", group="search"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert selftest.load(app.home.root).notified == {"old"}  # a skipped check somewhere: not sure it is gone
    install(monkeypatch, fake("other", group="setup"))
    app.dispatch.now.advance(days=1)
    await selftest.run_night(app)
    assert selftest.load(app.home.root).notified == frozenset()


async def test_waiting_for_a_quiet_moment_does_not_use_up_the_jobs_attempts(make_app, monkeypatch):
    app = make_app()
    install(monkeypatch, fake("a"))
    quiet = {"reason": "in a conversation"}

    async def reason():
        return quiet["reason"]

    monkeypatch.setattr(app.self_work, "quiet_reason", reason)
    jobs = app.dispatch.jobs
    jobs._jobs.clear()
    jobs.register("selftest", lambda local, habits: True, lambda: selftest.run_night(app))
    for _ in range(MAX_ATTEMPTS + 3):  # a long conversation: far more waits than attempts
        await jobs.tick()
        app.dispatch.now.advance(seconds=RETRY_AFTER.total_seconds() + 1)
    assert selftest.load(app.home.root).last is None
    quiet["reason"] = None
    await jobs.tick()
    assert selftest.load(app.home.root).last is not None  # still tried tonight, once it was quiet


async def test_a_real_failure_still_uses_the_jobs_attempts(make_app):
    app = make_app()
    calls = []

    async def boom():
        calls.append(True)
        raise RuntimeError("bad")

    jobs = app.dispatch.jobs
    jobs._jobs.clear()
    jobs.register("selftest", lambda local, habits: True, boom)
    for _ in range(MAX_ATTEMPTS + 3):
        await jobs.tick()
        app.dispatch.now.advance(seconds=RETRY_AFTER.total_seconds() + 1)
    assert len(calls) == MAX_ATTEMPTS


async def test_a_run_waits_while_another_holds_the_lock_and_the_command_line_refuses(make_app, monkeypatch, capsys):
    app = make_app()
    (app.home.root / "config.toml").write_text('[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n')
    install(monkeypatch, fake("a"))
    with selftest.exclusive(app.home.root) as free:
        assert free
        with pytest.raises(Deferred, match="another self-test"):
            await selftest.run_night(app)
        assert selftest.load(app.home.root).last is None
        assert selftest.command(app.home.root, running=False) == 2
        assert "already running" in capsys.readouterr().out
        assert selftest.load(app.home.root).last is None
    await selftest.run_night(app)  # free again
    assert selftest.load(app.home.root).last is not None


def test_a_run_nobody_has_made_for_two_days_says_nothing_about_now(tmp_path):
    config = Config(home=tmp_path, timezone="UTC")
    selftest.save(tmp_path, selftest.record(selftest.State(), report(Result("b", "search", "Web search", "fail", "HTTP 500"))))
    soon = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    assert selftest.summary(tmp_path, config, soon)["ok"] is False and "two days" not in selftest.summary(tmp_path, config, soon)["line"]
    later = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    shown = selftest.summary(tmp_path, config, later)
    assert shown["ok"] is False and selftest.STALE_NOTE in shown["line"]


async def test_dom_stops_hearing_about_a_failure_nobody_has_checked_for_two_days(make_app, monkeypatch):
    app = make_app()
    install(monkeypatch, fake("pictures", "fail", "HTTP 404", group="pictures", name="Picture descriptions"))
    await selftest.run_night(app)
    assert "Picture descriptions" in selftest.turn_note(app)

    def ran(hours_ago):  # the stored run's time, as if it ended that long before Dom's clock now
        state = selftest.load(app.home.root)
        at = (app.dispatch.now() - timedelta(hours=hours_ago)).isoformat()
        selftest.save(app.home.root, replace(state, last=replace(state.last, at=at)))

    ran(40)
    assert "Picture descriptions" in selftest.turn_note(app)
    ran(50)  # the nightly run has stopped
    assert selftest.turn_note(app) == ""
    check = doctor._selftest(app.home.root, app.config)
    assert check.status == "warn" and selftest.STALE_NOTE in check.detail


# ---- the sandbox the guard check starts ----------------------------------------------------------------------------------


class Box:
    """A local container, as far as a worker's own task needs one."""

    def __init__(self, stop_fails=False):
        self.stop_fails, self.stopped, self.release = stop_fails, 0, None

    async def reset_profile(self):
        return None

    async def ensure_running(self):
        return SimpleNamespace()

    def in_use(self):
        from contextlib import nullcontext

        return nullcontext()

    async def stop(self):
        from dom.desktop.client import SandboxError

        if self.release is not None:
            await self.release.wait()
        self.stopped += 1
        if self.stop_fails:
            raise SandboxError("docker rm failed")


def own_worker(app, box):
    from dom.desktop.worker import DesktopWorker

    return DesktopWorker(app, box)


async def test_the_container_stays_reserved_while_it_is_being_removed(make_app):
    from dom.desktop.client import SandboxError

    app = make_app()
    box = Box()
    box.release = asyncio.Event()
    worker = own_worker(app, box)

    async def guard(client):
        return None

    check_task = asyncio.create_task(worker.verify_guard(guard))
    for _ in range(50):
        await asyncio.sleep(0)
        if worker._stopping:
            break
    assert worker._stopping == 1 and worker.busy()  # the job is cleared, the removal is not over: still not free
    with pytest.raises(SandboxError, match="already on something"):  # a task starting now can't take it and be stopped
        async with worker._own_container():
            pass
    box.release.set()
    assert await check_task is None
    assert box.stopped == 1 and not worker.busy() and worker._stopping == 0


async def test_a_container_that_could_not_be_removed_is_not_a_pass(make_app, monkeypatch):
    from dom.desktop.client import NotRemoved

    app = make_app()
    worker = own_worker(app, Box(stop_fails=True))

    async def guard(client):
        return None

    with pytest.raises(NotRemoved, match="could not be removed"):
        await worker.verify_guard(guard)
    assert not worker.busy() and worker._stopping == 0  # the worker is free again for the next try

    on = app.config.model_copy(update={"self_work": SelfWorkConfig(enabled=True)})
    monkeypatch.setattr(type(on), "desktop_hosts", property(lambda self: [SimpleNamespace(mode="local", name="default")]))

    async def close():
        return None

    app.desktop_worker = SimpleNamespace(own_lane=lambda name: _lane(worker), close=close)
    result = await check("guard", rig(on, app.home.root, Net(), app=app))
    assert result.status == "fail" and "removed" in result.detail


# ---- review round two ---------------------------------------------------------------------------------------------------


async def test_the_running_doms_picture_reader_is_asked_once_on_the_runs_own_metered_client(make_app):
    from dom.llm import ChatClient

    app = make_app()
    net = Net({("reader.test", "/v1/chat/completions"): lambda request: httpx.Response(200, json={
        **say("A red circle on white."), "usage": {"prompt_tokens": 90, "completion_tokens": 9, "cost": 0.003},
    })})
    elsewhere = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: pytest.fail("Dom's own client was used")))
    endpoint = ModelEndpoint(base_url="https://reader.test/v1", model="vision-chat", input=("text", "image"))

    async def reader(size=None):
        return ChatClient(endpoint, "key", elsewhere, usage=None, kind="media")

    app.media_describer.image_reader = reader
    the_rig = rig(config_for(app.home.root), app.home.root, net, app=app)
    the_rig.paying = True
    result = await check("pictures", the_rig)
    assert result.status == "ok", result
    assert len(net.requests) == 1 and json.loads(net.requests[0].content)["max_tokens"] == selftest.PICTURE_TOKENS
    assert the_rig.usage.spent == pytest.approx(0.003)  # its real cost reached the run's tally

    failing = Net({("reader.test", "/v1/chat/completions"): lambda request: httpx.Response(500, json={})})
    the_rig = rig(config_for(app.home.root), app.home.root, failing, app=app)
    await selftest._once(the_rig, CHECKS["pictures"])  # one try of the check, not the run's second try after a failure
    assert len([r for r in failing.requests if r.url.host == "reader.test"]) == 1  # no retries of a paid call


async def test_a_retry_keeps_the_first_failure_of_a_probe_the_cap_held_back_the_second_time(tmp_path, monkeypatch):
    calls = []

    async def probes(rig):
        calls.append(True)
        if len(calls) == 1:
            return [Result("p.a", "models", "A", "fail", "HTTP 500"), Result("p.b", "models", "B", "fail", "HTTP 500")]
        return [Result("p.a", "models", "A", "skip", "the run's cost cap of $0.05 was reached"), Result("p.b", "models", "B", "ok", "fine")]

    canary = Canary("models", "models", "Models", probes)
    the_rig = rig(config_for(tmp_path), tmp_path, Net())
    results = await selftest._execute(the_rig, canary)
    assert [(r.id, r.status) for r in results] == [("p.a", "fail"), ("p.b", "ok")]  # B recovered, A is not known to have


def test_a_skipped_setup_check_keeps_the_plugin_failures_it_covered(tmp_path):
    old = report(Result("doctor.plugin.sandbox", "plugins", "plugin sandbox", "fail", "no isolation"), Result("doctor.soul", "setup", "soul", "ok"))
    new = report(Result("setup", "setup", "Setup checks", "skip", "it did not finish in time"))
    carried = selftest.carry(old, new)
    assert [r.id for r in carried.failed()] == ["doctor.plugin.sandbox"]


async def test_no_check_starts_once_dom_is_waking_up_and_the_rest_is_skipped(tmp_path, monkeypatch):
    state = {"asleep": True}

    async def wake(rig):
        state["asleep"] = False  # the sleep window ends while this check runs
        return "fine"

    monkeypatch.setattr(selftest, "CANARIES", (Canary("a", "setup", "A", wake), fake("b"), fake("c", paid=True)))
    report = await selftest.run(
        config_for(tmp_path), tmp_path, asleep=lambda: state["asleep"],
        http=httpx.AsyncClient(transport=httpx.MockTransport(Net())),
    )
    assert [(r.id, r.status) for r in report.results] == [("a", "ok"), ("b", "skip"), ("c", "skip")]
    assert "waking up" in report.results[1].detail and report.note == ""


async def test_the_nightly_run_stops_starting_checks_when_the_sleep_window_ends(make_app, monkeypatch):
    app = make_app()

    async def late(rig):
        app.dispatch.now.advance(hours=12)  # past the sleep window
        return "fine"

    install(monkeypatch, Canary("a", "setup", "A", late), fake("b"))
    monkeypatch.setattr(selftest, "read_habits", lambda home: sleeping(8, 18))
    await selftest.run_night(app)
    last = selftest.load(app.home.root).last
    assert [(r.id, r.status) for r in last.results] == [("a", "ok"), ("b", "skip")] and "waking up" in last.results[1].detail


async def test_yesterdays_attempt_time_does_not_delay_todays_job(make_app):
    app = make_app()
    ran = []

    async def work():
        ran.append(True)

    jobs = app.dispatch.jobs
    jobs._jobs.clear()
    jobs.register("late", lambda local, habits: True, work)
    now = app.dispatch.now()
    yesterday = (now - timedelta(days=1)).astimezone(__import__("zoneinfo").ZoneInfo(app.config.timezone)).date().isoformat()
    await app.store.kv_set("job:late:attempts", f"{yesterday}/1/{(now - timedelta(minutes=5)).isoformat()}")
    await jobs.tick()
    assert ran == [True]


# ---- review round three -------------------------------------------------------------------------------------------------


async def test_a_picture_is_one_request_to_one_provider_with_a_short_answer(tmp_path):
    media = ModelEndpoint(
        base_url="https://media.test/v1", model="vision", fallbacks=[ModelEndpoint(base_url="https://backup.test/v1", model="backup")],
    )
    config = config_for(tmp_path)
    config = config.model_copy(update={"models": {**config.models, "media": media}})
    net = Net({
        ("media.test", "/v1/chat/completions"): lambda request: httpx.Response(500, json={}),
        ("backup.test", "/v1/chat/completions"): say("A red circle."),
    })
    the_rig = rig(config, tmp_path, net)
    result = (await selftest._once(the_rig, CHECKS["pictures"]))[0]
    assert result.status == "fail"  # the backup was never asked, however the first answered
    assert [r.url.host for r in net.requests] == ["media.test"]
    assert json.loads(net.requests[0].content)["max_tokens"] == selftest.PICTURE_TOKENS


async def test_a_check_that_may_make_one_request_is_stopped_at_its_second(tmp_path, monkeypatch):
    net = Net({("a.test", "/x"): {"ok": True}})

    async def one_only(rig):
        rig.requests_left = 1
        await rig.http.get("https://a.test/x")
        with pytest.raises(selftest.CapReached):
            await rig.http.get("https://a.test/x")
        return "stopped"

    monkeypatch.setattr(selftest, "CANARIES", (Canary("a", "setup", "A", one_only),))
    report = await selftest.run(config_for(tmp_path), tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(net)))
    assert [(r.status, r.detail) for r in report.results] == [("ok", "stopped")]
    assert len(net.requests) == 1


async def test_a_paid_reply_without_a_cost_counts_as_the_most_it_could_have_cost(tmp_path):
    tally = selftest.Tally(None)
    await tally.record("chat", "m", "api.example.com", {"prompt_tokens": 5})
    assert tally.spent == selftest.CALL_CEILING_USD
    await tally.record("chat", "m", "api.example.com", {"cost": 0.0002})
    await tally.record("chat", "m", "api.example.com", {"cost": 0})  # a price of nothing is a price
    assert tally.spent == pytest.approx(selftest.CALL_CEILING_USD + 0.0002)
    await tally.record("chat", "m", "localhost:8000", {})  # the owner's own machine costs nothing
    assert tally.spent == pytest.approx(selftest.CALL_CEILING_USD + 0.0002)


async def test_a_check_waiting_on_the_spend_question_does_not_start_after_dom_wakes(tmp_path, monkeypatch):
    state = {"asleep": True}
    ran = []

    async def blocked():
        state["asleep"] = False  # the sleep window ends while this is being asked
        return False

    async def work(rig):
        ran.append(True)
        return "fine"

    monkeypatch.setattr(selftest, "CANARIES", (Canary("p", "search", "Search", work, paid=True),))
    report = await selftest.run(
        config_for(tmp_path), tmp_path, spend_blocked=blocked, asleep=lambda: state["asleep"],
        http=httpx.AsyncClient(transport=httpx.MockTransport(Net())),
    )
    assert ran == [] and [(r.id, r.status) for r in report.results] == [("p", "skip")] and "waking up" in report.results[0].detail


async def test_a_setup_check_that_timed_out_and_then_got_through_leaves_no_failure_behind(tmp_path):
    calls = []

    async def aggregate(rig):
        calls.append(True)
        if len(calls) == 1:
            raise Broken("it did not finish in time")
        return [Result("doctor.soul", "setup", "soul", "ok", "fine"), Result("doctor.disk", "setup", "disk", "ok", "fine")]

    results = await selftest._execute(rig(config_for(tmp_path), tmp_path, Net()), Canary("setup", "setup", "Setup checks", aggregate))
    assert [(r.id, r.status) for r in results] == [("doctor.soul", "ok"), ("doctor.disk", "ok")]

    calls.clear()

    async def still_stuck(rig):
        calls.append(True)
        raise Broken("it did not finish in time")

    stuck = await selftest._execute(rig(config_for(tmp_path), tmp_path, Net()), Canary("setup", "setup", "Setup checks", still_stuck))
    assert [(r.id, r.status) for r in stuck] == [("setup", "fail")]
