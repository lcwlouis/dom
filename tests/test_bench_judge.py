"""dom.bench.judge: blind voice pairs, a persisted spend ledger and the pairs page (spec §10.2, plan task B4).

The judge only ever talks to a fake Anthropic API (`httpx.MockTransport`); the key is a stand-in."""

import json
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from dom.bench import judge, verdict
from dom.bench.cases import Case, load_cast
from dom.bench.judge import Ledger
from dom.judge_client import JudgeClient, SpendCapReached

RUNS = ("20261220T013000Z-home", "20261220T033000Z-trial")
VOICE = 7  # cases of 3 samples each: 21 pairs, one over the voice rule's minimum


def case(name: str, *, samples: int | None = 3, history: list | None = None) -> Case:
    return Case.model_validate({
        "id": f"chat.{name}", "section": "chat", "tier": "full", "driver": "turn", "chat": "friend.sora",
        "at": "2026-03-05T19:00:00+08:00", "level": "light", "samples": samples,
        "history": history or [{"who": "friend.sora", "text": "long run done, legs are jelly"}],
        "message": {"who": "friend.sora", "text": f"what are you up to tonight ({name})"},
    })


def said(text: str) -> dict:
    return {"delivered": {"no_response": False, "bubbles": [{"text": text}]}, "extra": {}}


def silent() -> dict:
    return {"delivered": {"no_response": True, "bubbles": []}, "extra": {}}


def runs(cases: list[Case], *, base=None, cand=None) -> tuple[dict, dict]:
    """Two runs' captured outcomes: every sample of every case says something on both sides."""
    found = []
    for side, text in (("base", base), ("cand", cand)):
        outcomes = {}
        for each in cases:
            outcomes[each.id] = {f"0-{n}": said((text or "{side} says hi on {case} {n}").format(
                side=side, case=each.id, n=n)) for n in range(each.samples or 1)}
        found.append({"manifest": {}, "calls": {}, "outcomes": outcomes})
    return found[0], found[1]


def voice_cases(count: int = VOICE) -> list[Case]:
    return [case(f"voice-{n}") for n in range(count)]


class FakeAnthropic:
    """The Messages API, answering each request by `pick(prompt, model) -> "cand"|"base"|"tie"`; `fail(prompt, model)`
    makes it answer 500."""

    def __init__(self, pick=None, fail=None, usage=True):
        self.seen: list[dict] = []
        self.pick = pick or (lambda prompt, model: "cand")
        self.fail = fail or (lambda prompt, model: False)
        self.usage = usage

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.seen.append(body)
        prompt, model = body["messages"][0]["content"], body["model"]
        if self.fail(prompt, model):
            return httpx.Response(500, json={"error": {"message": "overloaded"}})
        a = prompt.partition("Reply A:\n")[2].split("\n\nReply B:", 1)[0]
        wanted = self.pick(prompt, model)
        better = "tie" if wanted == "tie" else "A" if a.startswith(wanted) else "B"
        answer = {"better": better, "flags_a": [], "flags_b": ["too_long"] if better == "A" else []}
        data = {"content": [{"type": "text", "text": json.dumps(answer)}]}
        if self.usage:
            data["usage"] = {"input_tokens": 600, "output_tokens": 40}
        return httpx.Response(200, json=data)

    def client(self) -> JudgeClient:
        return JudgeClient(api_key="test", transport=httpx.MockTransport(self.handle))


@pytest.fixture
def cast():
    return load_cast()


def compare(folder: Path, cases, cast, fake: FakeAnthropic, found=None, **kwargs) -> dict:
    base, cand = found or runs(cases)
    folder.mkdir(mode=0o700, exist_ok=True)
    with fake.client() as client:
        return judge.judge_comparison(folder, base, cand, cases, cast, client, runs=RUNS, **kwargs)


# ---- pairs ----------------------------------------------------------------------------------------------------------


def test_pairs_are_voice_samples_both_runs_delivered_text_for(cast):
    cases = [*voice_cases(2), case("one-shot", samples=None)]
    base, cand = runs(cases)
    cand["outcomes"]["chat.voice-1"]["0-2"] = silent()  # a chosen silence is not judged
    del base["outcomes"]["chat.voice-0"]["0-1"]  # nor a sample only one side has
    found = judge.pairs(base, cand, cases, cast)
    assert [(pair.case, pair.sample) for pair in found] == [
        ("chat.voice-0", "0-0"), ("chat.voice-0", "0-2"), ("chat.voice-1", "0-0"), ("chat.voice-1", "0-1")]
    assert found[0].base == "base says hi on chat.voice-0 0" and found[0].cand == "cand says hi on chat.voice-0 0"


def test_the_context_is_the_last_twelve_window_lines_masked(cast):
    history = [{"who": "friend.sora", "text": f"line {n}"} for n in range(14)]
    history[-1] = {"who": "dom", "text": "mail it to sora@example.com"}
    cases = [case("long", history=history)]
    (pair, *_) = judge.pairs(*runs(cases), cases, cast)
    lines = pair.context.splitlines()
    assert len(lines) == judge.CONTEXT_LINES
    assert lines[0] == "Sora: line 3" and lines[-2] == "Dom: mail it to [email]"
    assert lines[-1] == "Sora: what are you up to tonight (long)"


# ---- the ledger -----------------------------------------------------------------------------------------------------


def test_the_ledger_is_private_and_sums_reservations_and_settlements(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl", cap_usd=1.0)
    first = ledger.reserve(0.30, "a")
    ledger.reserve(0.20, "b")
    ledger.settle(first, 0.05)
    assert ledger.total() == pytest.approx(0.25)
    assert ledger.remaining() == pytest.approx(0.75)
    assert stat.S_IMODE((tmp_path / "ledger.jsonl").stat().st_mode) == 0o600
    with pytest.raises(SpendCapReached):
        ledger.reserve(0.80, "c")
    assert ledger.total() == pytest.approx(0.25)


def test_a_crash_between_reservation_and_settlement_counts_the_reservation(tmp_path):
    Ledger(tmp_path / "ledger.jsonl").reserve(0.40, "never settled")
    assert Ledger(tmp_path / "ledger.jsonl").total() == pytest.approx(0.40)  # a later process still counts it


def test_rows_after_a_torn_line_still_count(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text(json.dumps({"id": "old", "reserve": 0.1}) + "\n" + '{"id": "torn", "rese')  # a crash mid-write
    ledger = Ledger(path, cap_usd=1.0)
    entry = ledger.reserve(0.30, "after the crash")
    assert ledger.total() == pytest.approx(0.40)
    ledger.settle(entry, 0.20)
    assert ledger.total() == pytest.approx(0.30)


def test_a_settlement_without_its_reservation_still_counts(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text(json.dumps({"id": "lost", "settle": 0.25}) + "\n")
    assert Ledger(path).total() == pytest.approx(0.25)


def test_two_clients_on_one_ledger_share_one_total(tmp_path):
    fake = FakeAnthropic()
    ledger = Ledger(tmp_path / "ledger.jsonl", cap_usd=0.02)
    args = ("claude-sonnet-5-5", "sys", "x" * 2000)
    with fake.client() as first:
        while True:
            try:
                judge.ledger_ask(first, ledger, *args, schema=judge.SCHEMA)
            except SpendCapReached:
                break
    used = len(fake.seen)
    assert used >= 1
    with fake.client() as second:  # a second `compare`: its own client starts at zero, the ledger does not
        assert second.spent == 0
        with pytest.raises(SpendCapReached):
            judge.ledger_ask(second, Ledger(tmp_path / "ledger.jsonl", cap_usd=0.02), *args, schema=judge.SCHEMA)
    assert len(fake.seen) == used
    assert ledger.total() <= 0.02


def test_a_reply_without_usage_settles_at_the_reservation_never_zero(tmp_path):
    fake = FakeAnthropic(usage=False)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    with fake.client() as client:
        judge.ledger_ask(client, ledger, "claude-haiku-5-5", "sys", "hi", schema=judge.SCHEMA)
        worst = client.worst_case("claude-haiku-5-5", "sys", "hi", judge.MAX_TOKENS, judge.SCHEMA)
    assert ledger.total() == pytest.approx(worst) and worst > 0


def test_a_reply_with_usage_settles_at_what_it_cost(tmp_path):
    fake = FakeAnthropic()
    ledger = Ledger(tmp_path / "ledger.jsonl")
    with fake.client() as client:
        judge.ledger_ask(client, ledger, "claude-haiku-5-5", "sys", "hi", schema=judge.SCHEMA)
        assert ledger.total() == pytest.approx(client.spent) and client.spent > 0


def test_the_read_cap_check_and_reservation_are_one_locked_step(tmp_path):
    import fcntl

    path = tmp_path / "ledger.jsonl"
    ledger = Ledger(path, cap_usd=1.0)
    ledger.reserve(0.0, "make the file")
    outcome = []

    def reserve():
        try:
            outcome.append(Ledger(path, cap_usd=1.0).reserve(0.5, "second"))
        except SpendCapReached:
            outcome.append("capped")

    with open(path, "a") as held:  # another process, mid-step: it has read the total and is about to append
        fcntl.flock(held, fcntl.LOCK_EX)
        racer = threading.Thread(target=reserve)
        racer.start()
        racer.join(0.3)
        assert racer.is_alive() and not outcome  # its read waits for the lock
        held.write(json.dumps({"id": "first", "reserve": 0.6, "what": "first"}) + "\n")
        held.flush()
        fcntl.flock(held, fcntl.LOCK_UN)
    racer.join(5)
    assert outcome == ["capped"]  # it read the total after the other's reservation
    assert ledger.total() == pytest.approx(0.6)


RESERVE = """
import sys, time
from pathlib import Path
from dom.bench.judge import Ledger
from dom.judge_client import SpendCapReached
while time.time() < float(sys.argv[2]):
    time.sleep(0.001)
try:
    Ledger(Path(sys.argv[1]), cap_usd=1.0).reserve(0.3, "racer")
    print("ok")
except SpendCapReached:
    print("capped")
"""


def test_processes_reserving_at_once_never_pass_the_cap_together(tmp_path):
    path = tmp_path / "ledger.jsonl"
    start = time.time() + 3  # every process is past its imports by then
    racers = [subprocess.Popen([sys.executable, "-c", RESERVE, str(path), str(start)], stdout=subprocess.PIPE,
                               text=True, cwd=Path(__file__).resolve().parents[1]) for _ in range(5)]
    said = sorted(racer.communicate(timeout=60)[0].strip() for racer in racers)
    assert said == ["capped", "capped", "ok", "ok", "ok"]
    assert Ledger(path).total() == pytest.approx(0.9)


# ---- judging --------------------------------------------------------------------------------------------------------


def test_order_is_blind_and_reproducible(tmp_path, cast):
    cases = voice_cases()
    first = FakeAnthropic()
    compare(tmp_path / "one", cases, cast, first)
    again = FakeAnthropic()
    compare(tmp_path / "two", cases, cast, again)
    key_one = json.loads((tmp_path / "one" / "key.json").read_text())
    key_two = json.loads((tmp_path / "two" / "key.json").read_text())
    assert key_one == key_two
    assert {entry["A"] for entry in key_one["pairs"]} == {"baseline", "candidate"}  # both orders happen
    assert [body["messages"][0]["content"] for body in first.seen] == [
        body["messages"][0]["content"] for body in again.seen]
    for body in first.seen:
        text = body["system"] + body["messages"][0]["content"]
        assert not any(word in text.lower() for word in ("baseline", "candidate", *RUNS))
        assert body["output_config"]["format"]["schema"] == judge.SCHEMA
    assert stat.S_IMODE((tmp_path / "one" / "key.json").stat().st_mode) == 0o600


def test_haiku_judges_every_pair_and_sonnet_a_seeded_sample(tmp_path, cast):
    fake = FakeAnthropic()
    summary = compare(tmp_path, voice_cases(), cast, fake)
    models = [body["model"] for body in fake.seen]
    assert models.count(judge.MAIN) == 3 * VOICE
    assert 1 <= models.count(judge.AUDIT) < 3 * VOICE
    assert set(models) == {judge.MAIN, judge.AUDIT}
    assert summary["pairs"] == 3 * VOICE and summary["wins"] == 3 * VOICE and summary["missing"] == []
    assert summary["audit"] == {"judged": models.count(judge.AUDIT), "agreed": models.count(judge.AUDIT)}
    assert verdict.voice_rule(summary)["outcome"] == "PASS"
    assert summary["spent_usd"] <= judge.CAP_USD


def test_a_second_compare_makes_no_judge_request_and_rejudge_does(tmp_path, cast):
    cases = voice_cases()
    first = FakeAnthropic()
    once = compare(tmp_path, cases, cast, first)
    spent = Ledger(tmp_path / "ledger.jsonl").total()
    second = FakeAnthropic()
    twice = compare(tmp_path, cases, cast, second)
    assert second.seen == [] and twice == once
    assert Ledger(tmp_path / "ledger.jsonl").total() == pytest.approx(spent)
    fresh = FakeAnthropic(pick=lambda prompt, model: "base")
    rejudged = compare(tmp_path, cases, cast, fresh, rejudge=True)
    assert len(fresh.seen) == len(first.seen) and rejudged["wins"] == 0
    assert Ledger(tmp_path / "ledger.jsonl").total() > spent  # new reservations
    assert compare(tmp_path, cases, cast, FakeAnthropic())["wins"] == 0  # the newest verdicts are the ones reused


def test_win_rate_counts_ties_as_half(tmp_path, cast):
    cases = voice_cases()
    ids = sorted(each.id for each in cases)

    def pick(prompt, model):  # by case: two cases' samples the candidate wins, two tie, three the baseline wins
        name = next(each for each in ids if f"({each.removeprefix('chat.')})" in prompt)
        rank = ids.index(name)
        return "cand" if rank < 2 else "tie" if rank < 4 else "base"

    summary = compare(tmp_path, cases, cast, FakeAnthropic(pick=pick))
    assert (summary["wins"], summary["ties"], summary["pairs"]) == (6, 6, 21)
    assert verdict.voice_rule(summary)["rate"] == pytest.approx((6 + 3) / 21)
    assert verdict.voice_rule(summary)["outcome"] == "PASS"  # 0.43, at least 0.40


def test_an_api_error_on_one_haiku_pair_and_its_retry_is_inconclusive(tmp_path, cast):
    def fail(prompt, model):
        return model == judge.MAIN and "(voice-3)" in prompt and "cand says hi on chat.voice-3 1" in prompt

    fake = FakeAnthropic(fail=fail)
    summary = compare(tmp_path, voice_cases(), cast, fake)
    tries = [body for body in fake.seen if body["model"] == judge.MAIN and fail(body["messages"][0]["content"],
                                                                                 body["model"])]
    assert len(tries) == 2  # the judgment and one retry
    assert summary["missing"] == [f"chat.voice-3/0-1/{judge.MAIN}"]
    assert verdict.voice_rule(summary)["outcome"] == "INCONCLUSIVE"


def test_an_unreadable_answer_is_retried_once(tmp_path, cast):
    answered = []

    def handle(request):
        answered.append(request)
        text = "no json here" if len(answered) == 1 else json.dumps({"better": "A", "flags_a": [], "flags_b": []})
        return httpx.Response(200, json={"content": [{"type": "text", "text": text}],
                                         "usage": {"input_tokens": 600, "output_tokens": 40}})

    cases = [case("solo", samples=1)]
    base, cand = runs(cases)
    with JudgeClient(api_key="test", transport=httpx.MockTransport(handle)) as client:
        summary = judge.judge_comparison(tmp_path, base, cand, cases, cast, client, runs=RUNS)
    assert summary["missing"] == [] and summary["pairs"] == 1
    assert len(answered) - sum(json.loads(r.content)["model"] == judge.AUDIT for r in answered) == 2


def test_a_pre_budget_above_what_is_left_makes_no_request(tmp_path, cast):
    Ledger(tmp_path / "ledger.jsonl").reserve(judge.CAP_USD - 0.001, "an earlier comparison")
    fake = FakeAnthropic()
    summary = compare(tmp_path, voice_cases(), cast, fake)
    assert fake.seen == []
    assert summary["stopped"] == "pre-budget" and len(summary["missing"]) >= 3 * VOICE
    assert verdict.voice_rule(summary)["outcome"] == "INCONCLUSIVE"


def test_the_pre_budget_covers_both_cohorts(tmp_path, cast):
    cases = voice_cases()
    probe = FakeAnthropic()
    compare(tmp_path / "probe", cases, cast, probe)
    with probe.client() as client:
        haiku_only = sum(client.worst_case(body["model"], body["system"], body["messages"][0]["content"],
                                           judge.MAX_TOKENS, judge.SCHEMA)
                         for body in probe.seen if body["model"] == judge.MAIN)
    folder = tmp_path / "tight"
    folder.mkdir(mode=0o700)
    Ledger(folder / "ledger.jsonl").reserve(judge.CAP_USD - haiku_only * 1.01, "leaves room for Haiku alone")
    fake = FakeAnthropic()
    summary = compare(folder, cases, cast, fake)
    assert fake.seen == [] and summary["stopped"] == "pre-budget"


def test_the_pairs_page_is_escaped_and_names_no_model(tmp_path, cast):
    cases = voice_cases(1)
    found = runs(cases, cand="<script>alert(1)</script> {case} {n}")
    compare(tmp_path, cases, cast, FakeAnthropic(pick=lambda prompt, model: "<script>"), found=found)
    page = (tmp_path / "pairs.html").read_text()
    assert page.startswith("<!DOCTYPE html>")
    assert "<script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    lowered = page.lower()
    assert not any(word in lowered for word in ("claude", "haiku", "sonnet", *RUNS))
    assert "src=" not in lowered and "href=" not in lowered  # self-contained
    for name in ("pairs.html", "judge.jsonl", "ledger.jsonl", "key.json"):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600, name


def test_no_pairs_judges_nothing_and_is_inconclusive(tmp_path, cast):
    cases = [case("one-shot", samples=None)]
    fake = FakeAnthropic()
    summary = compare(tmp_path, cases, cast, fake)
    assert fake.seen == [] and summary["pairs"] == 0
    assert verdict.voice_rule(summary)["outcome"] == "INCONCLUSIVE"

