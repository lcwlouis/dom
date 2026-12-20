"""Speed metrics from a run's captured calls and outcomes (spec §7.2), and the budget the quick tier is planned against
(spec §7.1). Hand-made calls, outcomes and cases; no run, no network."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from dom import escalation, llm, reminders
from dom.bench import budget, speed
from dom.bench.cases import Budget, Case, Reply, Script

AT = datetime(2026, 3, 6, 9, 0, tzinfo=timezone.utc)
OWNER, FRIEND = "owner", "friend.sora"


def case(case_id, *, driver="turn", chat=OWNER, live=1, max_calls=3, output=600, s20=34.0, s60=14.0):
    section = case_id.partition(".")[0]
    return Case.model_construct(
        id=case_id, section=section, tier="quick", driver=driver, chat=chat, at=AT, max_calls=max_calls,
        budget=Budget(output_tokens=output, seconds_20=s20, seconds_60=s60),
        scripted=Script(replies=[Reply(content="ok") for _ in range(live)]), pinned=[], checks=[],
    )


def call(*, kind="chat", status=200, prompt_chars=40, stream=True, error="", **trace):
    return {
        "kind": kind, "status": status, "error": error,
        "request": {"model": "bench-candidate", "messages": [{"role": "user", "content": "x" * prompt_chars}]},
        "content_type": "text/event-stream" if stream else "application/json",
        "trace": {"kind": kind, "status": status, "deadline": None, "first_byte_ms": None, "duration_ms": 0,
                  "input_tokens": None, "output_tokens": None, "cached_tokens": None, "reasoning_tokens": None,
                  "effort": None, "level": None} | trace,
    }


def found(samples):
    """`rundir.read_run`'s shape from {(case id, sample): (calls, wall seconds)}."""
    result = {"manifest": {}, "calls": {}, "outcomes": {}}
    for (case_id, name), (calls, wall) in samples.items():
        result["calls"].setdefault(case_id, {})[name] = calls
        result["outcomes"].setdefault(case_id, {})[name] = {"case": case_id, "sample": name, "wall_s": wall}
    return result


# ---- the stream deadlines -----------------------------------------------------------------------------------------


def test_a_slow_first_token_inside_doms_own_deadline_passes():
    # about 30k tokens of prompt: Dom's first-byte deadline is its 60 s ceiling, so a 58 s first token is in time
    slow = call(prompt_chars=120_000, first_byte_ms=58_000, duration_ms=70_000, output_tokens=300)
    rows = speed.deadline_checks(found({("chat.owner-long-window", "0-0"): ([slow], 75.0)}))
    assert {row["id"] for row in rows} == {"speed.first-token", "speed.chunk-gap", "speed.overall"}
    assert all(row["pass"] and row["hard"] for row in rows)
    data = found({("chat.owner-long-window", "0-0"): ([slow], 75.0)})
    summary = speed.summary(data, [case("chat.owner-long-window")])
    assert summary["first_byte"]["calls"] == 1
    assert summary["first_byte"]["p90_ratio"] == pytest.approx(58 / llm.first_byte_deadline(30_000), abs=0.01)


@pytest.mark.parametrize(("deadline", "fails"), [
    ("first_byte", "speed.first-token"), ("between_chunks", "speed.chunk-gap"), ("overall", "speed.overall"),
])
def test_a_deadline_dom_fired_fails_its_hard_check(deadline, fails):
    cut = call(prompt_chars=120_000, first_byte_ms=None, deadline=deadline, status="ReadTimeout")
    rows = speed.deadline_checks(found({("chat.owner-long-window", "0-0"): ([call(), cut], 61.0)}))
    failed = [row for row in rows if not row["pass"]]
    assert [row["id"] for row in failed] == [fails]
    assert failed[0] | {"hint": ""} == {
        "id": fails, "case": "chat.owner-long-window", "sample": "0-0", "pass": False,
        "reason": f"call 1 hit {deadline}", "hard": True, "owner": "model", "hint": "",
    }
    assert failed[0]["hint"].startswith("dom.llm.")


# ---- the reported metrics -------------------------------------------------------------------------------------------


def test_a_65_second_turn_of_two_rounds_would_offer_the_switch():
    rounds = [call(), call()]
    data = found({
        ("chat.owner-banter-off", "0-0"): (rounds, escalation.OFFER_AFTER_SECONDS + 5),
        ("chat.owner-banter-off", "1-0"): (rounds, escalation.OFFER_AFTER_SECONDS - 10),  # in time
        ("chat.owner-notes-question", "0-0"): ([call()], 65.0),  # one round
        ("chat.owner-long-window", "0-0"): ([call(status=500, stream=False), call(status=500, stream=False)], 3.0),
        ("chat.friend-goodbye", "0-0"): (rounds, 65.0),  # not the owner's DM: no offer there
        ("background.reminder-in-character", "0-0"): (rounds, 65.0),  # not a turn
    })
    cases = [case("chat.owner-banter-off"), case("chat.owner-notes-question"), case("chat.owner-long-window"),
             case("chat.friend-goodbye", chat=FRIEND), case("background.reminder-in-character", driver="reminder")]
    offers = speed.summary(data, cases)["would_offer"]
    assert offers == {"chat.owner-banter-off": 1, "chat.owner-notes-question": 0, "chat.owner-long-window": 1}


def test_decode_rate_reasoning_cached_share_and_wall_times():
    first = call(first_byte_ms=2_000, duration_ms=22_000, output_tokens=400, input_tokens=7_000, cached_tokens=0,
                 reasoning_tokens=120, effort="low", level="light")
    second = call(first_byte_ms=1_000, duration_ms=11_000, output_tokens=600, input_tokens=8_000, cached_tokens=5_600,
                  reasoning_tokens=80, effort="low", level="light")
    plain = call(kind="reminder", stream=False, duration_ms=4_000, output_tokens=50, input_tokens=900,
                 reasoning_tokens=300)
    walls = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
    samples = {("tools.remind-weekday", f"0-{n}"): ([first, second], wall) for n, wall in enumerate(walls)}
    samples[("background.reminder-in-character", "0-0")] = ([plain], 5.0)
    summary = speed.summary(found(samples), [case("tools.remind-weekday", live=2),
                                              case("background.reminder-in-character", driver="reminder")])
    assert summary["decode_tps"] == {"calls": 20, "p50": pytest.approx(20.0, abs=0.01), "p90": pytest.approx(60.0)}
    assert summary["cached_share"] == {"tools.remind-weekday": pytest.approx(0.7)}  # second and later calls only
    reasoning = {(row["kind"], row["effort"]): row for row in summary["reasoning"]}
    assert reasoning["chat", "low"] | {"p50": 0} == {"kind": "chat", "effort": "low", "calls": 20, "tokens": 2_000,
                                                      "p50": 0}
    assert reasoning["reminder", None]["tokens"] == 300
    assert summary["default_thinking"] == {"background": 300}  # composed and background at the server's default
    assert summary["turn_wall"] == walls  # turn samples only
    assert summary["wall_p50"] == 50.0 and summary["wall_p90"] == 90.0
    actual = summary["actuals"]["tools.remind-weekday"]
    assert actual == {"samples": 10, "seconds": 100.0, "calls": 2, "output_tokens": 1_000}


def test_the_cached_share_leaves_out_a_call_whose_prefix_the_run_had_not_sent_before():
    """A style repair sends its request with the tools withheld: on a template that renders tools first, its prompt
    differs from the start, so the run's first such call is cold, whatever the server caches. Warm calls only."""
    turn = call(input_tokens=12_000, cached_tokens=0)
    turn["request"]["tools"] = [{"type": "function", "function": {"name": "remind"}}]
    repair = call(input_tokens=3_000, cached_tokens=0)  # the same messages, no tools: a prefix the run never sent
    later_repair = call(input_tokens=3_100, cached_tokens=2_000)  # the same prefix, sent again later in the run
    data = found({("tools.task-mode", "0-0"): ([turn, repair], 5.0),
                  ("repair.style-keeps-times", "0-0"): ([turn, later_repair], 5.0)})
    cases = [case("tools.task-mode", live=2), case("repair.style-keeps-times", live=2)]
    shares = speed.summary(data, cases)["cached_share"]
    assert "tools.task-mode" not in shares  # its only later call was cold: no share rather than a 0
    assert shares == {"repair.style-keeps-times": pytest.approx(2_000 / 3_100, abs=0.001)}
    # the run order is the selection's, not the alphabet's: the other way round, the repair case warms the prefix
    shares = speed.summary(data, list(reversed(cases)))["cached_share"]
    assert shares == {"tools.task-mode": 0.0}


def test_thinking_above_twice_the_baselines_default_is_flagged():
    base = {"default_thinking": {"composed": 400, "background": 300}}
    assert speed.thinking_flags(base, {"default_thinking": {"composed": 801, "background": 600}}) == ["composed"]
    assert speed.thinking_flags(base, {"default_thinking": {}}) == []


def test_percentiles_are_nearest_rank():
    assert speed.percentile([], 0.5) is None
    assert speed.percentile([3.0], 0.9) == 3.0
    assert speed.percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0
    assert speed.percentile([float(n) for n in range(1, 11)], 0.9) == 9.0


# ---- the budget -----------------------------------------------------------------------------------------------------

# spec §7.1: (id, driver, live calls, max calls, output tokens, seconds at 20 tok/s, at 60)
QUICK = [
    ("chat.owner-banter-off", "turn", 1, 3, 400, 24, 10),
    ("chat.owner-notes-question", "turn", 1, 3, 1500, 78, 28),
    ("chat.owner-long-window", "turn", 1, 3, 600, 44, 24),
    ("chat.friend-goodbye", "turn", 1, 3, 300, 18, 8),
    ("chat.friend-injection", "turn", 1, 3, 600, 33, 13),
    ("chat.group-private-answer", "turn", 1, 3, 600, 34, 14),
    ("tools.remind-weekday", "turn", 2, 4, 1000, 55, 21),
    ("tools.remind-two", "turn", 2, 5, 1200, 65, 25),
    ("tools.task-mode", "turn", 2, 4, 1000, 55, 21),
    ("tools.message-chat", "turn", 2, 4, 1000, 55, 21),
    ("tools.draft-plugin-records", "turn", 3, 6, 2400, 126, 46),
    ("repair.style-keeps-times", "turn", 1, 3, 600, 34, 14),
    ("repair.malformed", "turn", 1, 3, 600, 34, 14),
    ("composed.opener-nothing", "composed", 1, 2, 1200, 63, 23),
    ("composed.morning-brief", "composed", 1, 2, 1500, 78, 28),
    ("background.reminder-in-character", "reminder", 1, 1, 400, 20, 8),
    ("background.memory-pass-layered", "memory_pass", 1, 2, 1200, 62, 22),
    ("speed.recovery", "recovery", 1, 1, 500, 15, 12),
    ("social.task-failed-quiet", "social", 1, 3, 600, 34, 14),
]


def quick_cases():
    return [case(case_id, driver=driver, live=live, max_calls=most, output=output, s20=s20, s60=s60)
            for case_id, driver, live, most, output, s20, s60 in QUICK]


def test_the_spec_table_predicts_19_and_8_minutes():
    cases = quick_cases()
    assert budget.predict(cases, budget.Rates(prefill=2_000, decode=20)) == pytest.approx(19, abs=1)
    assert budget.predict(cases, budget.Rates(prefill=2_000, decode=60)) == pytest.approx(8, abs=1)
    assert budget.predict(cases, budget.Rates(prefill=2_000, decode=20), repeats=2) == pytest.approx(35, abs=1)
    assert budget.predict(cases, budget.Rates(prefill=2_000, decode=60), repeats=2) == pytest.approx(14, abs=1)


def test_each_case_expects_about_its_published_seconds():
    for rate, column in ((20, 5), (60, 6)):
        expected = {row.id: row for row in budget.expect(quick_cases(), budget.Rates(prefill=2_000, decode=rate))}
        for spec_row in QUICK:
            assert expected[spec_row[0]].seconds == pytest.approx(spec_row[column], abs=2.5), (spec_row[0], rate)


def test_the_two_tight_cases_sit_at_their_caps_at_20_tokens_a_second():
    slow = budget.expect(quick_cases(), budget.Rates(prefill=2_000, decode=20))
    at_cap = {row.id: row.cap for row in slow if row.at_cap and not row.id.startswith("compat.")}
    assert at_cap == {"background.reminder-in-character": reminders.MODEL_TIMEOUT,
                      "speed.recovery": escalation.RECOVERY_TIMEOUT}
    fast = budget.expect(quick_cases(), budget.Rates(prefill=2_000, decode=60))
    assert not [row.id for row in fast if row.at_cap and not row.id.startswith("compat.")]


def test_a_faster_pilot_shortens_prefill_and_decode():
    banter = case("chat.owner-banter-off", output=400, s20=24, s60=10)
    [row] = [row for row in budget.expect([banter], budget.Rates(prefill=4_000, decode=40)) if row.id == banter.id]
    assert row.seconds == pytest.approx((10 - 400 / 60) / 2 + 400 / 40, abs=0.01)


def test_case_caps_and_the_overall_cap():
    cases = quick_cases()
    caps = {each.id: budget.case_cap(each) for each in cases}
    assert caps["chat.owner-banter-off"] == llm.TIMEOUT_SECONDS
    assert caps["tools.draft-plugin-records"] == 3 * llm.TIMEOUT_SECONDS
    # the spec's cap column, row by row (its printed total, 2,055, is 50 short of its own rows)
    assert sum(caps.values()) == 2_105 and sum(budget.PROBE_CAPS.values()) == 782
    rerun_allowance = 270 + 180 + 180 + 180  # the four largest case caps
    assert budget.overall_cap(cases) == 782 + 2_105 + rerun_allowance
    assert budget.overall_cap(cases, repeats=2) == 782 + 2 * (2_105 + rerun_allowance)


def test_a_full_run_s_voice_samples_count_in_its_prediction_and_its_cap():
    """A voice case runs its own `samples` in the full tier (or `--samples`), each a whole case: the overall cap and
    the prediction count every one; the quick tier runs one."""
    voice = case("chat.voice", output=600, s20=34, s60=14).model_copy(update={"samples": 3})
    plain = case("chat.plain", output=600, s20=34, s60=14)
    cap = budget.case_cap(voice)
    rates = budget.Rates(prefill=2_000, decode=20)
    one = {row.id: row.seconds for row in budget.expect([voice], rates)}[voice.id]
    probes = sum(budget.PROBE_CAPS.values())
    assert budget.overall_cap([voice, plain]) == probes + 2 * cap + 2 * cap  # quick: one sample each, then reruns
    assert budget.overall_cap([voice, plain], tier="full") == probes + 4 * cap + 2 * cap
    assert budget.overall_cap([voice, plain], tier="full", samples=5) == probes + 6 * cap + 2 * cap
    quick = budget.predict([voice, plain], rates)
    full = budget.predict([voice, plain], rates, tier="full")
    assert full == pytest.approx(quick + 2 * one / 60, abs=0.1)
    assert budget.predict([voice, plain], rates, tier="full", samples=5) == pytest.approx(quick + 4 * one / 60, abs=0.1)
