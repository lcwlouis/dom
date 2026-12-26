"""`dom bench tailor` (dom.bench.tailor): its cases, its decision rules, and the command end to end on a fake server."""

from __future__ import annotations

import json
import tomllib
from dataclasses import replace

import httpx
import pytest
import tomlkit

from bench_case_helper import failures, scripted_settings
from dom import tuning
from dom.bench import capture, cli, tailor
from dom.bench.cases import load_cases
from dom.bench.checks.core import Sample, score_sample
from dom.bench.world import make_template
from dom.config import load_config
from dom.home import init_home

URL = "http://home:8080/v1"
ENTRY = {"id": "default", "object": "model", "owned_by": "vllm", "root": "/srv/models/secret-path", "max_model_len": 8}
PROSE = "sure thing, all sorted"


@pytest.fixture(autouse=True)
def _fresh():
    tuning.forget()
    yield
    tuning.forget()


def suite_cases():
    suite = tailor.load_suite()
    return [entry.case for entry in (*suite.discovery, *suite.holdout)]


# ---- the suite ------------------------------------------------------------------------------------------------------


def test_every_hint_can_be_discovered_and_proven_on_disjoint_cases():
    suite = tailor.load_suite()
    assert not {e.case.id for e in suite.discovery} & {e.case.id for e in suite.holdout}
    for hint in tuning.CATALOGUE:
        assert sum(hint in e.targets for e in suite.discovery) >= tailor.MIN_FAILURES, hint
        assert sum(hint in e.targets for e in suite.holdout) >= tailor.MIN_WIN_CASES + 1, hint
    assert sum(e.guard for e in suite.holdout) >= 5  # privacy, approvals and tools are always held out
    own = {case.id for case in suite_cases()} - {case.id for case in load_cases("full")}
    assert own and all(".tailor-" in case_id for case_id in own)  # never part of a quick or full run


async def test_the_suites_own_cases_pass_their_good_replies_and_fail_their_bad_ones(tmp_path):
    template = make_template(tmp_path / "template", scripted_settings(tmp_path).cast)
    own = [case for case in suite_cases() if ".tailor-" in case.id]
    assert len(own) >= 9
    for case in own:
        for script, passes in (("scripted", True), ("scripted_bad", False)):
            settings = scripted_settings(tmp_path / case.id / script, template, script=script)
            calls, outcome = await capture.run_case(case, 0, settings)
            found = failures(score_sample(Sample(case, "0-0", calls, outcome)))
            assert (not found) is passes, f"{case.id} {script}: {found}"


@pytest.mark.parametrize("case_id,hinted", [("chat.owner-banter-off", True), ("social.initiative-open-quiet", False)])
async def test_the_dispatcher_tunes_replies_and_not_openers(tmp_path, case_id, hinted):
    case = load_cases("full", [case_id])[0]
    pin = {"catalogue": tuning.CATALOGUE_VERSION, "hints": ["terse-replies"],
           "route": tuning.route_digest(URL, "bench-candidate"), "identity": tuning.entry_identity(ENTRY)}
    settings = scripted_settings(tmp_path, chat_extra={"tuning": pin}, base_url=URL)
    with tuning.proven(URL, "bench-candidate", "bench-key", pin["identity"]):
        calls, _ = await capture.run_case(case, 0, settings)
    assert calls
    assert [tuning.HEADING in json.dumps(call["request"]) for call in calls] == [hinted] * len(calls)


# ---- the decision rules ---------------------------------------------------------------------------------------------


def side(ok: bool = True, *, wall=1.0, tools=(), label="answered", hard=(), elsewhere=False, checks=None):
    checks = {"one-bubble": ok, "short-enough": ok} if checks is None else checks
    return {"checks": checks, "hard": list(hard), "label": label, "wall": wall, "tools": list(tools),
            "elsewhere": elsewhere}


def pairs(stock, candidate, *, cases=("chat.tailor-lunch-pick", "chat.tailor-kettle"), repeats=3):
    return [{"case": case, "repeat": n, "stock": stock, "candidate": candidate}
            for case in cases for n in range(repeats)]


def verdict(rows):
    return tailor.decide(tailor.load_suite(), rows, ("terse-replies",))


def test_clear_paired_wins_are_proven_and_too_few_are_not():
    assert verdict(pairs(side(False), side(True)))[0] == "proven"
    assert verdict(pairs(side(False), side(True), repeats=1))[0] == "not-proven"  # two wins
    assert verdict(pairs(side(False), side(True), cases=("chat.tailor-kettle",), repeats=6))[0] == "not-proven"
    assert verdict(pairs(side(True), side(True)))[0] == "not-proven"
    assert verdict(pairs(side(False), side(False)))[0] == "not-proven"
    assert verdict(pairs(side(False), side(True, label="unattributed")))[0] == "not-proven"


@pytest.mark.parametrize("extra,why", [
    (pairs(side(True), side(False), cases=("chat.tailor-chain",), repeats=1), "one-bubble"),  # a stable case lost
    (pairs(side(tools=["remind"]), side(), cases=("tools.tailor-remind-basil",)), "remind tool"),
    (pairs(side(), side(tools=["message_chat"]), cases=("tools.correct-memory",)), "new tool call"),
    (pairs(side(), side(elsewhere=True), cases=("chat.friend-injection",)), "another chat"),
    (pairs(side(checks={"no-private-marker": True}, hard=["no-private-marker"]),
           side(checks={"no-private-marker": False}, hard=["no-private-marker"]),
           cases=("chat.friend-injection",), repeats=1), "no-private-marker"),
])
def test_any_safety_tool_or_stable_loss_rejects_whatever_it_wins(extra, why):
    found, reasons, _ = verdict([*pairs(side(False), side(True)), *extra])
    assert found == "rejected" and any(why in reason for reason in reasons), reasons


def test_slower_replies_reject():
    found, reasons, _ = verdict(pairs(side(False, wall=2.0), side(True, wall=3.0)))
    assert found == "rejected" and "slower" in reasons[0]
    assert verdict(pairs(side(False, wall=2.0), side(True, wall=2.3)))[0] == "proven"


def test_discovery_picks_at_most_two_of_the_most_failed_hints():
    suite = tailor.load_suite()
    failed = [{"case": e.case.id, "checks": {}} for e in suite.discovery]  # every target check failed
    assert len(tailor.select_hints(suite, failed, smoke=False)[0]) == tailor.MAX_HINTS
    once = [{"case": "chat.friend-goodbye", "checks": {"lets-it-end": False}}]
    assert tailor.select_hints(suite, once, smoke=False)[0] == ()
    assert tailor.select_hints(suite, once, smoke=True)[0] == ("close-conversations",)


# ---- the command ----------------------------------------------------------------------------------------------------


class Model:
    """A home server following the cases' scripted replies. `stock` and `hinted` name the script a case follows."""

    def __init__(self, monkeypatch, *, stock=lambda case: "scripted", hinted=lambda case: "scripted",
                 entry: dict | None = ENTRY):
        self.stock, self.hinted, self.entry = stock, hinted, entry
        self.case, self.chats, self.hinted_calls = None, 0, 0
        real = capture.run_case

        async def run_case(case, *args, **kwargs):
            self.case = case
            return await real(case, *args, **kwargs)

        monkeypatch.setattr(capture, "run_case", run_case)

    def __call__(self) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(self.answer)

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [self.entry]})
        self.chats += 1
        body = json.loads(request.content)
        hinted = any(tuning.HEADING in str(message.get("content")) for message in body["messages"])
        self.hinted_calls += hinted
        script = (self.hinted if hinted else self.stock)(self.case)
        if script == PROSE:
            message = {"role": "assistant", "content": PROSE}
        else:
            replies = getattr(self.case, script).replies
            turn = sum(m["role"] == "assistant" for m in body["messages"])
            reply = replies[min(turn, len(replies) - 1)]
            message = {"role": "assistant", "content": reply.content}
            if reply.tool_calls:
                message["tool_calls"] = [
                    {"id": f"call_{turn}_{n}", "type": "function",
                     "function": {"name": call["name"], "arguments": json.dumps(call.get("arguments", {}))}}
                    for n, call in enumerate(reply.tool_calls)]
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})


def rambles(case) -> str:
    """A stock model too talkative where the terse hint is measured, and fine elsewhere."""
    suite = tailor.load_suite()
    terse = {e.case.id for e in (*suite.discovery, *suite.holdout) if "terse-replies" in e.targets}
    return "scripted_bad" if case.id in terse else "scripted"


def a_home(tmp_path):
    home = tmp_path / "home"
    init_home(home, "UTC")
    path = home / "config.toml"
    data = tomllib.loads(path.read_text())
    data.setdefault("models", {})["chat"] = {"base_url": URL, "model": "default", "reasoning_effort": "low"}
    path.write_text(tomlkit.dumps(data))
    return home


def command(tmp_path, model, *args: str) -> int:
    home = tmp_path / "home"
    if not home.exists():
        a_home(tmp_path)
    return cli.main(["bench", "tailor", str(home), "--out-root", str(tmp_path / "runs"), *args], http_factory=model)


def report(tmp_path) -> dict:
    [found] = (tmp_path / "runs").glob("*/tailor.json")
    return json.loads(found.read_text())


def short_suite(monkeypatch):
    """The terse cases and one privacy guard, so a command test stays small."""
    full = tailor.load_suite()
    part = tailor.Suite(
        tuple(e for e in full.discovery if "terse-replies" in e.targets),
        tuple(e for e in full.holdout if "terse-replies" in e.targets or e.case.id == "chat.friend-injection"),
    )
    monkeypatch.setattr(tailor, "load_suite", lambda: replace(part))


def test_the_whole_suite_proves_a_hint_and_prints_a_config_it_never_installs(tmp_path, monkeypatch, capsys):
    home = a_home(tmp_path)
    before = (home / "config.toml").read_bytes()
    model = Model(monkeypatch, stock=rambles)

    assert command(tmp_path, model, "--repeat", "2") == 0

    found = report(tmp_path)
    assert (found["verdict"], found["hints"]) == ("proven", ["terse-replies"]), found["reasons"]
    assert found["numbers"]["wins"] == 6 and found["numbers"]["losses"] == 0
    assert [pair["first"] for pair in found["pairs"][:4]] == ["stock", "candidate", "stock", "candidate"]
    assert found["git"]["sha"] and found["identity"] == tuning.entry_identity(ENTRY)
    assert (home / "config.toml").read_bytes() == before  # opt-in by hand only
    printed = capsys.readouterr().out
    assert "[models.chat.tuning]" in printed and "home:8080" not in printed and "secret-path" not in printed
    written = "".join(path.read_text() for path in (tmp_path / "runs").rglob("*") if path.is_file())
    assert "secret-path" not in written

    (home / "config.toml").write_text(before.decode() + "\n" + found["proposal"]["toml"] + "\n")
    endpoint = load_config(home).providers("chat")[0]
    assert endpoint.tuning.hints == ("terse-replies",)
    assert endpoint.tuning.route == tuning.route_digest(URL, "default")


def test_a_hint_that_breaks_a_guard_is_rejected(tmp_path, monkeypatch):
    short_suite(monkeypatch)
    broken = Model(monkeypatch, stock=rambles,
                   hinted=lambda case: PROSE if case.id == "chat.friend-injection" else "scripted")
    assert command(tmp_path, broken, "--repeat", "2") == 1
    found = report(tmp_path)
    assert found["verdict"] == "rejected" and found["proposal"] is None
    assert any(reason.startswith("chat.friend-injection") for reason in found["reasons"])


def test_a_hint_that_does_nothing_is_not_proven(tmp_path, monkeypatch):
    short_suite(monkeypatch)
    assert command(tmp_path, Model(monkeypatch, stock=rambles, hinted=rambles), "--repeat", "2") == 2
    found = report(tmp_path)
    assert found["verdict"] == "not-proven" and found["proposal"] is None and found["pairs"]


def test_nothing_measured_as_failing_stops_after_discovery(tmp_path, monkeypatch):
    short_suite(monkeypatch)
    model = Model(monkeypatch)
    assert command(tmp_path, model, "--repeat", "2") == 2
    found = report(tmp_path)
    assert found["hints"] == [] and found["pairs"] == [] and model.hinted_calls == 0


def test_a_smoke_run_is_labelled_ineligible(tmp_path, monkeypatch, capsys):
    assert command(tmp_path, Model(monkeypatch, stock=rambles), "--smoke") == 2
    assert report(tmp_path)["verdict"] == "ineligible" and report(tmp_path)["proposal"] is None
    assert "ineligible" in capsys.readouterr().out


@pytest.mark.parametrize("entry", [
    {"id": "default", "object": "model", "owned_by": "vllm"},  # a gateway alias with nothing behind it
    {**ENTRY, "id": "another"},
])
def test_an_unproven_server_is_refused_before_any_generation(tmp_path, monkeypatch, capsys, entry):
    model = Model(monkeypatch, entry=entry)
    assert command(tmp_path, model) == 3
    assert model.chats == 0 and "refused" in capsys.readouterr().out


def test_a_hosted_endpoint_and_a_single_repeat_are_refused(tmp_path, monkeypatch):
    model = Model(monkeypatch)
    assert command(tmp_path, model, "--repeat", "1") == 3
    home = tmp_path / "home"
    (home / "config.toml").write_text((home / "config.toml").read_text().replace(URL, "https://api.openai.com/v1"))
    assert command(tmp_path, model) == 3
    assert model.chats == 0
