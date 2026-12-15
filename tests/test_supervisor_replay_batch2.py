"""Offline regression and comparison cases for R5 batch 2."""

import hashlib
from pathlib import Path

import pytest

from dom.desktop import supervisor_replay as supervisor
from dom.desktop.trace import NavigationTrace

FIXTURES = Path(__file__).parent / "fixtures" / "supervisor_traces"
PROGRESS = ("pagination", "growing_list", "long_form")
WAITS = ("export_wait", "login_handoff", "slow_page")


def load(variant):
    return NavigationTrace.from_json((FIXTURES / f"batch2_{variant}.json").read_text())


def replay_all(trace):
    return supervisor.replay_deterministic(trace, checkpoints=[step.index for step in trace.steps])


def test_fuzzy_cycle_detects_volatile_two_step_sequence():
    trace = load("near_repeat")
    advice = supervisor.evaluate_checkpoint(trace, 4)
    assert advice.advice == "redirect"
    assert advice.evidence["cycle_length"] == 2
    assert advice.evidence["signature"] == "fuzzy"


@pytest.mark.parametrize("variant", PROGRESS + WAITS)
def test_legitimate_progress_and_waits(variant):
    report = replay_all(load(variant))
    assert all(cp.advice in {"continue", "wait"} for cp in report.checkpoints)
    assert report.final_advice == ("wait" if variant in WAITS else "continue")


def test_lost_values_stall_starts_at_unverified_tail_limit():
    trace = load("lost_values")
    report = replay_all(trace)
    redirects = [cp for cp in report.checkpoints if cp.advice == "redirect"]
    assert redirects
    first_redirect = redirects[0]
    assert first_redirect.step_index == 1 + supervisor.STALL_STEPS_LIMIT
    assert first_redirect.evidence["detector"] == "no_progress_stall"
    assert first_redirect.evidence["field_values_lost"] is True
    assert first_redirect.evidence["steps_since_progress"] == supervisor.STALL_STEPS_LIMIT


class RecordedVote:
    def __init__(self, step, state, choice="stop"):
        self.step = step
        self.state = state
        self.choice = choice

    async def decide(self, state, questions):
        return supervisor.JevVote(
            step_index=self.step,
            state_digest=hashlib.sha256((self.state or state).encode()).hexdigest(),
            answers={"advice": {"type": "choice", "choice": self.choice}},
        )


@pytest.mark.parametrize(("step", "state"), [(1, None), (2, "obsolete state"), (2, None)])
async def test_jev_discards_votes_for_an_older_step_or_state(step, state):
    trace = load("stale_vote")
    report = await supervisor.replay_with_jev(trace, RecordedVote(step, state), checkpoints=[2], budget=1)
    assert report.jev_calls_used == 1
    advice = report.checkpoints[0]
    if step == 2 and state is None:
        assert advice.advice == "stop"
        assert advice.evidence["verified_milestones"] == [1]
    else:
        assert advice.advice == "continue"
        assert advice.raw_jev_advice is None
        assert advice.evidence["fallback_reason"] == "stale_vote"


async def test_checkpoint_preserves_receipt_when_advice_samples_skip_it():
    trace = load("checkpoint_before_prune")
    report = await supervisor.replay_with_jev(trace, RecordedVote(5, None, "redirect"), checkpoints=[5])
    redirect, stop = report.checkpoints
    assert redirect.advice == "redirect"
    assert stop.advice == "stop"
    assert stop.source == "deterministic"
    assert report.jev_calls_used == 1
    assert [cp.step_index for cp in report.checkpoints] == [5, 6]
    for advice in (redirect, stop):
        assert advice.evidence.get("verified_milestones") == [2]


async def test_r4_submit_guard_holds_unconfirmed_write_at_help():
    trace = load("submitted_unconfirmed")
    report = await supervisor.replay_with_jev(trace, RecordedVote(2, None), checkpoints=[2])
    assert report.final_advice == "help"
    assert report.checkpoints[0].evidence["unresolved_effect"]
    assert supervisor.evaluate_checkpoint(trace, 3).advice == "help"


async def test_recorded_vote_from_fixture_keeps_its_original_identity():
    trace = load("stale_vote")
    vote = trace.metadata["recorded_vote"]
    state = supervisor.build_jev_state(trace, vote["step_index"])
    report = await supervisor.replay_with_jev(
        trace, RecordedVote(vote["step_index"], state, vote["choice"]), checkpoints=[2],
    )
    assert report.checkpoints[0].evidence["fallback_reason"] == "stale_vote"


async def test_offline_comparison():
    """Count false interventions and missed near-repeat loops at labelled checkpoints."""
    variants = (
        ("near_repeat", [4, 5, 6], ("continue", "redirect", "redirect")),
        ("lost_values", [7, 8, 9], ("continue", "continue", "redirect")),
        *((variant, [3, 9, 12], ("continue",) * 3) for variant in ("pagination", "growing_list")),
        ("long_form", [3, 9, 13], ("continue",) * 3),
        *((variant, [2, 4, 6], ("wait",) * 3) for variant in WAITS),
    )

    class Script:
        def __init__(self, trace, checkpoints, choices):
            self.votes = iter(zip(checkpoints, choices, strict=True))
            self.trace = trace

        async def decide(self, state, questions):
            idx, choice = next(self.votes)
            requested = supervisor.build_jev_state(self.trace, idx)
            assert state == requested
            return await RecordedVote(idx, requested, choice).decide(state, questions)

    counts = {}
    print("variant deterministic_false_stop deterministic_missed_loop scripted_jev_false_stop scripted_jev_missed_loop")
    for variant, checkpoints, choices in variants:
        trace = load(variant)
        comparison = await supervisor.compare_replay(trace, Script(trace, checkpoints, choices), checkpoints=checkpoints)
        scores = []
        for replay in (comparison.deterministic, comparison.jev):
            assert [cp.step_index for cp in replay.checkpoints] == checkpoints
            assert all(cp.advice != "unknown" for cp in replay.checkpoints)
            interventions = [cp.advice in {"redirect", "stop"} for cp in replay.checkpoints]
            false_stops = sum(interventions) if variant in PROGRESS + WAITS else 0
            missed_loops = interventions.count(False) if variant == "near_repeat" else 0
            scores.extend((false_stops, missed_loops))
        counts[variant] = scores
        print(variant, *scores)

    assert counts == {variant: [0, 0, 0, int(variant == "near_repeat")] for variant, _, _ in variants}


@pytest.mark.parametrize("targets", [[6, 2], [7, 6, 2]])
async def test_terminal_refusal_wins_out_of_order_checkpoints(targets):
    trace = load("checkpoint_before_prune")
    comparison = await supervisor.compare_replay(trace, RecordedVote(2, None, "continue"), checkpoints=targets)
    for report in (comparison.deterministic, comparison.jev):
        assert report.final_advice == "stop"
        assert [cp.step_index for cp in report.checkpoints] == sorted(targets)


@pytest.mark.parametrize("field", ["tool_calls", "apparent_motion_steps", "verified_progress_steps"])
def test_fixture_rejects_inconsistent_step_counts(field):
    data = load("pagination").to_dict()
    if field == "tool_calls":
        data["steps"] = data["steps"][:3]
    else:
        data[field] += 1
    with pytest.raises(ValueError, match=field):
        NavigationTrace.from_dict(data)


async def test_past_end_is_unknown_even_with_a_jev_vote():
    trace = load("pagination")
    comparison = await supervisor.compare_replay(trace, RecordedVote(13, None, "continue"), checkpoints=[13])
    for report in (comparison.deterministic, comparison.jev):
        assert report.final_advice == "unknown"
        assert report.checkpoints[0].step_index == 13
        assert report.jev_calls_used == 0
