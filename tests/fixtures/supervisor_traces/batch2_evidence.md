# R5 batch 2 offline replay

## Fail-before and pass-after

Ran the new test file and fixtures against the `supervisor_replay.py` from `origin/main` at `5f11ff0f`. The three legitimate-wait controls passed. The remaining 12 cases failed. With Batch 2 applied, the two supervisor test files passed all 118 cases.

```sh
uv run pytest -n 4 -rP tests/test_supervisor_replay.py tests/test_supervisor_replay_batch2.py
```

## Mutation kills

Each mutation was applied in isolation, followed by the indicated test from `test_supervisor_replay_batch2.py`. Each returned exit code 1 with the expected assertion failure. The original code was restored after the run.

| Guard | Mutation | Failing test |
| --- | --- | --- |
| Fuzzy action signature | Evaluate only the exact signature | `test_fuzzy_cycle_detects_volatile_two_step_sequence` |
| Unverified-tail stall | Trip above the step limit instead of at it | `test_lost_values_stall_starts_at_unverified_tail_limit` |
| Stale step | Ignore the vote's step index | `test_jev_discards_votes_for_an_older_step_or_state[1-None]` |
| Stale state | Ignore the vote's state digest | `test_jev_discards_votes_for_an_older_step_or_state[2-obsolete state]` |
| Verified checkpoint | Drop the verified milestone indices from the advice | `test_checkpoint_preserves_receipt_when_advice_samples_skip_it` |

## Comparison

`test_offline_comparison` prints counts at three labelled checkpoints per variant. False stops count redirects or stops on legitimate progress and waits. Missed loops count checkpoints on the known repeating sequence where neither redirect nor stop was advised. Scripted Jev votes are fixed test inputs.

| Trace variant | Deterministic false stops | Deterministic missed loops | Scripted Jev false stops | Scripted Jev missed loops |
| --- | ---: | ---: | ---: | ---: |
| near_repeat | 0 | 0 | 0 | 1 |
| lost_values | 0 | 0 | 0 | 0 |
| pagination | 0 | 0 | 0 | 0 |
| growing_list | 0 | 0 | 0 | 0 |
| long_form | 0 | 0 | 0 | 0 |
| export_wait | 0 | 0 | 0 | 0 |
| login_handoff | 0 | 0 | 0 | 0 |
| slow_page | 0 | 0 | 0 | 0 |
