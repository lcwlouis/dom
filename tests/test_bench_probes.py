"""The compatibility probes in the dashboard's order (spec §5), against an in-test home lab (`httpx.MockTransport`):
the listing and its isolation rule, the settings Test cold, measured and stale, measuring levels and the canary, the
stale listings, the doctor's probe and the two image probes, each with its outcome classes."""

from __future__ import annotations

import json
import sys

import httpx
import pytest

from bench_case_helper import MODEL, scripted_settings
from dom import modalities
from dom.adapters import KNOWN_EFFORTS
from dom.bench.checks import compat
from dom.bench.checks.global_ import CALL_CHECKS
from dom.bench.drivers import probes
from dom.web.model_settings import PROBE_TOKENS, REASONING_PROBE_TOKENS

KEPT = ("low", "high")
QWEN = ("minimal", "low", "medium", "high")  # a stale listing whose light is `minimal`
OK = [{"role": "user", "content": "Reply with OK."}]


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "bench-key")  # the dashboard Test reads the key from the environment


class Server:
    """The home lab: a `/models` listing, and a chat answer for each request. A level outside `kept` is refused with
    `refusal`; `rule(body, request)` answers first when it returns something (or raises)."""

    def __init__(self, *, served=(MODEL,), kept=KEPT, refusal="unsupported reasoning_effort", rule=None, listed=None):
        self.served, self.kept, self.refusal, self.rule = served, kept, refusal, rule
        self.listed = listed or {}  # more fields of each listing entry (a server that says which levels it takes)
        self.requests: list[tuple[str, str, dict, bool]] = []  # method, path, body, made by the dashboard Test

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.method, request.url.path, body, by_test()))
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [
                {"id": name, "root": f"/srv/weights/{name}-fp8", "max_model_len": 32768, "owned_by": "vllm",
                 **self.listed} for name in self.served]})
        if self.rule is not None and (answer := self.rule(body, request)) is not None:
            return answer
        effort = body.get("reasoning_effort")
        if effort is not None and effort not in self.kept:
            return httpx.Response(400, json={"error": {"message": self.refusal}})
        return reply("Red." if image(body) else "OK")

    def chats(self) -> list[dict]:
        return [body for method, _, body, _ in self.requests if method == "POST"]

    def tests(self) -> list[dict]:
        """The requests the dashboard Test made."""
        return [body for method, _, body, test in self.requests if test]


def reply(content, finish="stop", status=200):
    return httpx.Response(status, json={
        "model": MODEL, "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                                     "finish_reason": finish}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 1}})


def image(body) -> bool:
    return any(isinstance(m.get("content"), list) for m in body.get("messages", []))


def by_test() -> bool:
    """Whether the request in flight was made by the dashboard Test (`model_settings._probe` is on the stack): the
    stale calls send the same "Reply with OK." at the same 256 tokens."""
    frame = sys._getframe()
    while frame is not None:
        if frame.f_code.co_name == "_probe" and frame.f_code.co_filename.endswith("model_settings.py"):
            return True
        frame = frame.f_back
    return False


def timeout(request):
    raise httpx.ReadTimeout("no answer in time", request=request)


async def run(tmp_path, template, server, **kwargs):
    settings = scripted_settings(tmp_path, template, script=None, live=lambda: httpx.MockTransport(server))
    return await probes.run_probes(settings, **kwargs)


def rows(result) -> dict[str, dict]:
    return {each["id"]: each for each in result.results}


# ---- isolation and order ------------------------------------------------------------------------------------------


async def test_a_candidate_is_refused_while_the_production_name_is_served(tmp_path, bench_template):
    server = Server(served=("default", MODEL))
    with pytest.raises(probes.IsolationRefused, match="production name"):
        await run(tmp_path, bench_template, server)
    assert [(method, path) for method, path, _, _ in server.requests] == [("GET", "/v1/models")]  # no generation


async def test_a_candidate_that_is_not_served_is_refused(tmp_path, bench_template):
    server = Server(served=("other",))
    with pytest.raises(probes.IsolationRefused, match="not served"):
        await run(tmp_path, bench_template, server)
    assert len(server.requests) == 1


def test_the_baseline_under_the_production_name_has_no_isolation_check():
    assert compat.isolation(["default", "other"], "default", "default") is None
    assert compat.isolation([MODEL], MODEL, "default") is None


async def test_the_listing_comes_first_then_the_cold_test_then_the_fingerprint_call(tmp_path, bench_template):
    server = Server()
    result = await run(tmp_path, bench_template, server)
    assert [request[:2] for request in server.requests[:2]] == [("GET", "/v1/models")] * 2  # fingerprint, Dom's list
    cold, fingerprint = server.requests[2][2], server.requests[3][2]
    assert server.requests[2][3] and cold["stream"] and cold["max_tokens"] == PROBE_TOKENS and "reasoning_effort" not in cold  # the first generation
    assert fingerprint["messages"] == OK and fingerprint["max_tokens"] == probes.FINGERPRINT_TOKENS
    assert "stream" not in fingerprint
    assert result.served["ids"] == [MODEL]
    entry = result.served["models"][0]
    assert entry["root_name"] == f"{MODEL}-fp8" and len(entry["root_hash"]) == 64 and entry["max_model_len"] == 32768
    assert "/srv" not in json.dumps(result.served)
    assert result.reply == {"prompt_tokens": 12, "model": MODEL, "error": ""}
    found = rows(result)
    assert found["compat.settings-test.cold"]["outcome"] == "pass"
    assert found["compat.settings-test.measured"]["outcome"] == "pass"
    assert found["compat.doctor-online"]["pass"] is True
    assert found["compat.image-probe"]["outcome"] == found["compat.selftest-picture"]["outcome"] == "answered-yes"
    assert result.efforts == KEPT and result.inputs == ("text", "image")
    assert compat.hard_failures(result.results) == []
    assert {each["id"] for each in result.checks} == {check.id for check in CALL_CHECKS}
    assert all(each["pass"] for each in result.checks)
    assert len(result.calls) == len(server.requests) and "bench-key" not in json.dumps(result.calls)


async def test_the_listing_is_fetched_as_dom_caches_it_before_any_generation(tmp_path, bench_template):
    """The cases' worlds hold the endpoint's `/models` as Dom's dashboard caches it, because production maps a level
    through that listing before the measured levels (`model_lists.lookup`)."""
    levels = {"supported_parameters": ["reasoning_effort"],
              "reasoning": {"supported_efforts": ["none", "low", "high", "xhigh"]}}
    server = Server(listed=levels)
    result = await run(tmp_path, bench_template, server)
    assert [(method, path) for method, path, _, _ in server.requests[:2]] == [("GET", "/v1/models")] * 2
    assert server.requests[2][3]  # then the cold Test, the first generation
    assert [(each.id, each.reasoning, each.efforts) for each in result.listing] == [
        (MODEL, True, ("none", "low", "high", "xhigh"))]
    plain = await run(tmp_path / "plain", bench_template, Server())
    assert [(each.id, each.reasoning, each.efforts) for each in plain.listing] == [(MODEL, None, ())]


async def test_the_probes_observe_what_they_claim_to_cover(tmp_path, bench_template):
    result = await run(tmp_path, bench_template, Server())
    frames = {(path, name) for call in result.calls for path, name, _ in call["frames"]}
    kinds = {call["kind"] for call in result.calls}
    sent = "\n".join(json.dumps(call["request"]) for call in result.calls)
    for claim in probes.PROBE_COVERS:
        form, _, rest = claim.partition(":")
        if form == "call":
            path, _, name = rest.rpartition("#")[0].partition("::")
            assert (path, name) in frames, claim
        elif form == "kind":
            assert rest in kinds, claim
        else:
            assert form == "prompt" and rest == "dom/modalities.py::PROBE_PROMPT", claim
            assert modalities.PROBE_PROMPT in sent


def time_out_first_dashboard_test(seen: list):
    """A server rule: records each dashboard Test's body into `seen` and times out only the first."""
    def rule(body, request):
        if by_test():
            seen.append(body)
            if len(seen) == 1:
                timeout(request)

    return rule


# ---- the settings Test and measuring ------------------------------------------------------------------------------


async def test_a_cold_test_that_passes_on_its_retry_is_cold_slow_and_measure_runs_after(tmp_path, bench_template):
    seen = []

    server = Server(rule=time_out_first_dashboard_test(seen))
    result = await run(tmp_path, bench_template, server)
    cold = rows(result)["compat.settings-test.cold"]
    assert (cold["outcome"], cold["pass"], cold["hard"]) == ("cold-slow", True, True)
    chats = server.chats()
    retry = chats.index(seen[1])
    measured = [i for i, body in enumerate(chats) if body.get("reasoning_effort") in KNOWN_EFFORTS and "stream" not in body]
    assert measured and min(measured) > retry
    assert rows(result)["compat.effort-measure"]["detail"]["order"] == "dashboard"
    assert result.efforts == KEPT


async def test_a_test_that_never_passes_leaves_the_levels_unseeded(tmp_path, bench_template):
    server = Server(rule=lambda body, request: timeout(request) if by_test() else None)
    result = await run(tmp_path, bench_template, server)
    found = rows(result)
    cold = found["compat.settings-test.cold"]
    assert (cold["outcome"], cold["pass"], cold["hard"]) == ("timeout", False, True)
    assert cold in compat.hard_failures(result.results)
    measure = found["compat.effort-measure"]["detail"]
    assert measure["order"] == "outside dashboard order" and measure["seeded"] is False
    assert measure["kept"] == list(KEPT)  # reported, never seeded
    assert result.efforts == ()  # the worlds send no effort
    assert "compat.settings-test.measured" not in found
    assert len(server.tests()) == 2 + 1  # cold, its retry, and the stale Test


async def test_a_server_that_takes_any_level_is_unvalidated(tmp_path, bench_template):
    server = Server(kept=(*KNOWN_EFFORTS, probes.CANARY_LEVEL))
    found = rows(await run(tmp_path, bench_template, server))
    canary = found["compat.effort-measure.canary"]
    assert (canary["outcome"], canary["pass"], canary["hard"], canary["owner"]) == ("unvalidated", False, False, "server")
    assert found["compat.effort-measure"]["detail"]["map"] is None  # no level comparison
    assert any(body.get("reasoning_effort") == probes.CANARY_LEVEL for body in server.chats())
    assert found["compat.effort-stale.controlled"]["outcome"] == "not-forceable"


async def test_a_refused_canary_validates_the_levels(tmp_path, bench_template):
    found = rows(await run(tmp_path, bench_template, Server()))
    assert found["compat.effort-measure.canary"]["outcome"] == "validated"
    detail = found["compat.effort-measure"]["detail"]
    assert detail["kept"] == list(KEPT) and detail["map"] == {"off": "low", "light": "low", "deep": "high"}
    levels = {each["level"]: each for each in detail["levels"]}
    assert levels["low"]["kept"] and not levels["minimal"]["kept"] and levels["minimal"]["status"] == 400


# ---- stale listings -------------------------------------------------------------------------------------------------


async def test_a_stale_level_refused_in_words_dom_knows_is_recognised(tmp_path, bench_template):
    server = Server()
    found = rows(await run(tmp_path, bench_template, server, baseline_levels=QWEN))
    for level in ("off", "light"):  # both map to `minimal`: the listing has no `none`
        stale = found[f"compat.effort-stale.baseline.{level}"]
        assert (stale["outcome"], stale["pass"]) == ("recognised-refusal", True)
    assert found["compat.settings-test.stale"]["outcome"] == "pass"  # refused, then answered without effort
    stale_tests = [body for body in server.tests() if body.get("max_tokens") == REASONING_PROBE_TOKENS]
    assert stale_tests[-1].get("reasoning_effort") is None and stale_tests[-2]["reasoning_effort"] == "minimal"


async def test_a_refusal_dom_does_not_recognise_fails(tmp_path, bench_template):
    found = rows(await run(tmp_path, bench_template, Server(refusal="bad parameter"), baseline_levels=QWEN))
    stale = found["compat.effort-stale.baseline.light"]
    assert (stale["outcome"], stale["pass"], stale["owner"]) == ("unrecognised-refusal", False, "dom")
    assert stale["hint"].startswith("dom/llm.py::_effort_refused")
    assert found["compat.settings-test.stale"]["pass"] is False


async def test_a_server_error_on_the_stale_level_is_indeterminate(tmp_path, bench_template):
    server = Server(rule=lambda body, request: reply("busy", status=503) if body.get("reasoning_effort") == "minimal" else None)
    found = rows(await run(tmp_path, bench_template, server, baseline_levels=QWEN))
    stale = found["compat.effort-stale.baseline.light"]
    assert (stale["outcome"], stale["pass"]) == ("indeterminate", None)


async def test_with_no_baseline_the_controlled_listing_forces_the_off_refusal(tmp_path, bench_template):
    server = Server()
    found = rows(await run(tmp_path, bench_template, server))
    assert not any(key.startswith("compat.effort-stale.baseline") for key in found)
    off = found["compat.effort-stale.controlled.off"]
    assert (off["outcome"], off["pass"]) == ("recognised-refusal", True)
    assert found["compat.effort-stale.controlled.light"]["outcome"] == "recognised-refusal"  # minimal, not kept
    stale_offs = [b for b in server.chats() if b.get("reasoning_effort") == "none" and b.get("max_tokens") == 256]
    assert stale_offs  # the off call sent `none`
    assert found["compat.settings-test.stale"]["outcome"] == "pass"


async def test_a_server_that_kept_every_level_cannot_be_forced(tmp_path, bench_template):
    found = rows(await run(tmp_path, bench_template, Server(kept=KNOWN_EFFORTS)))
    assert found["compat.effort-stale.controlled"]["outcome"] == "not-forceable"
    stale = found["compat.settings-test.stale"]
    assert (stale["outcome"], stale["pass"], stale["hard"]) == ("not-forceable", None, False)
    assert compat.hard_failures(list(found.values())) == []  # the gate holds on cold and measured


async def test_the_tests_carry_the_dashboard_s_token_caps(tmp_path, bench_template):
    seen = []

    server = Server(rule=time_out_first_dashboard_test(seen))
    await run(tmp_path, bench_template, server)
    # cold, its retry, measured (light = low), stale (light = minimal, refused, then retried without effort)
    assert [body["max_tokens"] for body in seen] == [256, 256, 2048, 2048, 2048]
    assert [body.get("reasoning_effort") for body in seen] == [None, None, "low", "minimal", None]


async def test_a_stale_test_that_times_out_fails_the_hard_gate(tmp_path, bench_template):
    def rule(body, request):
        if by_test() and body.get("reasoning_effort") == "minimal":
            timeout(request)

    found = rows(await run(tmp_path, bench_template, Server(rule=rule)))
    assert found["compat.settings-test.measured"]["pass"] is True
    stale = found["compat.settings-test.stale"]
    assert (stale["outcome"], stale["pass"], stale["hard"]) == ("timeout", False, True)


# ---- doctor and images ----------------------------------------------------------------------------------------------


async def test_the_doctor_passes_on_an_empty_message(tmp_path, bench_template):
    server = Server(rule=lambda body, request: reply("") if body.get("max_tokens") == 1 else None)
    found = rows(await run(tmp_path, bench_template, server))
    assert found["compat.doctor-online"]["pass"] is True


def image_rule(answer):
    return lambda body, request: answer(request) if image(body) else None


@pytest.mark.parametrize(("answer", "outcome", "passed"), [
    (lambda request: reply("", finish="length"), "exhausted", False),
    (lambda request: reply("Blue."), "answered-no", None),
    (lambda request: httpx.Response(400, json={"error": {"message": "this model does not take images"}}),
     "unsupported", None),
    (timeout, "indeterminate", None),
    (lambda request: httpx.Response(404, json={"error": {"message": "no such model"}}), "indeterminate", None),
])
async def test_image_probe_outcomes(tmp_path, bench_template, answer, outcome, passed):
    server = Server(rule=image_rule(answer))
    result = await run(tmp_path, bench_template, server)
    found = rows(result)
    for probe in ("compat.image-probe", "compat.selftest-picture"):
        assert (found[probe]["outcome"], found[probe]["pass"]) == (outcome, passed), probe
    probe = next(body for body in server.chats() if image(body) and body["max_tokens"] == modalities.PROBE_TOKENS)
    assert "stream" not in probe  # a media call is never streamed
    assert result.inputs == ("text",)
    if outcome == "exhausted":
        assert found["compat.image-probe"]["owner"] == "dom" and "PROBE_TOKENS" in found["compat.image-probe"]["hint"]


async def test_a_route_violation_in_a_probe_is_a_bench_bug(tmp_path, bench_template, monkeypatch):
    from dom.bench.capture import BenchBug

    async def stray(self, world):  # a probe whose call production would swallow
        try:
            await self.http.get("http://elsewhere.invalid/v1/models")
        except httpx.ConnectError:
            pass
        return compat.row(compat.DOCTOR_ONLINE, "ok")

    monkeypatch.setattr(probes._Run, "doctor", stray)
    with pytest.raises(BenchBug, match="elsewhere"):
        await run(tmp_path, bench_template, Server())
