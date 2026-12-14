# Offline desktop step-budget evaluation

R6 measures owner desktop tasks using seeded scripts and the production worker loop. The evaluation proposes and makes no policy change. Any change to the budget or approval policy is the owner's decision.

## Method

Run `uv run python -m scripts.desktop_budget_eval` from the repository root. The worker, budget grants, approval future, loop guards, and finish-only wrap-up run locally. Scripted model replies, a simulated tool, and a virtual clock replace external services. The 24 matched tasks use seed 61423. Eight groups cover completion just before 50, completion after the automatic grant, completion after owner approval, an owner veto, still-progressing work beyond 150, a prolonged stall, slow recovery after a gap in receipts, and short controls with no possible success. Each arm receives the same scripted actions, durations, and approval answers.

The first three arms share a base of 50, the 150-step hard cap, the configured work time and wrap-up reserve, and a maximum of 301 combined model, tool, and scripted Jev calls. That call envelope covers a model and a tool for each hard-cap step plus a single wrap-up model. A normal `finish` counts as a step and tool call. A wrap-up parses the model's finish reply outside the work loop and adds one model call. The checkpoint-only arm stores verified milestone IDs independently of the worker's pruned history and makes them available in the wrap-up. The scripted worker's work choices stay fixed.

The shadow arm passes the available prefix to the merged R5 replay. It evaluates deterministic advice on each active step and can request scripted Jev votes at the first step or during a stall. It makes at most three Jev calls. Authoritative stop signals take precedence. R6 ends the attempt on `stop`, `redirect`, or `help`, because the script has no alternative route or owner response for those interventions. `Wait` follows the supplied script. R6 uses causal checkpoints and the implementation on main at the start of the study. The pending R5 batch 2 fixture tests informed the design. [R5 batch 1](https://github.com/lcwlouis/dom/pull/462) · [R5 batch 2](https://github.com/lcwlouis/dom/pull/481)

The larger-base arms use the current worker behavior with the original step authorization boundary enforced in the harness. They may consume more of the already automatic allowance up front. They need an explicit owner answer before passing step 100 and wrap up by 150. The worker still sets aside its wrap-up reserve and adds time proportionally to grants. All 24 measurement tasks have time to reach their tested step boundaries. A focused virtual-clock test separately exercises time exhaustion and denial. A base of 200 is simulation only and is clipped by the same authorization and cap.

A useful completion requires the scripted objective and a regular successful finish. A synthetic false stop is an intervention or shared call-budget stop on a task that completes in the matched current-50 arm. A wasted grant produces neither a fresh verified milestone nor a useful completion in the granted interval. The hopeless controls are labelled in advance. Their cost includes wrap-up and any scripted Jev calls. Owner asks count cards requested, including vetoes. A hard-cap hit means the worker reached 150 and stopped for steps.

### Synthetic (24 tasks, seed 61423)

| Arm | Useful | Unknown | Steps | Calls | Useful / 100 steps | Useful / 100 calls | False stops | Wasted grants | Hopeless steps / calls | Owner asks | Hard cap | Jev calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Current 50 | 12 | 0 | 2256 | 4521 | 0.53 | 0.27 | 0 | 6 | 45 / 90 | 13 | 6 | 0 |
| Checkpoint-only 50 | 12 | 0 | 2256 | 4521 | 0.53 | 0.27 | 0 | 6 | 45 / 90 | 13 | 6 | 0 |
| Shadow 50 | 9 | 0 | 1677 | 3402 | 0.54 | 0.26 | 3 | 0 | 24 / 57 | 9 | 0 | 33 |
| Current 75 | 12 | 0 | 2256 | 4521 | 0.53 | 0.27 | 0 | 6 | 45 / 90 | 13 | 6 | 0 |
| Current 100 | 12 | 0 | 2256 | 4521 | 0.53 | 0.27 | 0 | 3 | 45 / 90 | 13 | 6 | 0 |
| Current 200 (simulation only) | 12 | 0 | 2256 | 4521 | 0.53 | 0.27 | 0 | 3 | 45 / 90 | 13 | 6 | 0 |

### Synthetic R5 baseline equivalents (7 traces)

| Arm | Useful | Unknown | Steps | Calls | Useful / 100 steps | Useful / 100 calls | False stops | Wasted grants | Hopeless steps / calls | Owner asks | Hard cap | Jev calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Current 50 | 3 | 3 | 81 | 162 | 3.70 | 1.85 | 0 | 0 | 0 / 0 | 0 | 0 | 0 |
| Checkpoint-only 50 | 3 | 3 | 81 | 162 | 3.70 | 1.85 | 0 | 0 | 0 / 0 | 0 | 0 | 0 |
| Shadow 50 | 2 | 3 | 63 | 139 | 3.17 | 1.44 | 1 | 0 | 0 / 0 | 0 | 0 | 8 |
| Current 75 | 3 | 3 | 81 | 162 | 3.70 | 1.85 | 0 | 0 | 0 / 0 | 0 | 0 | 0 |
| Current 100 | 3 | 3 | 81 | 162 | 3.70 | 1.85 | 0 | 0 | 0 / 0 | 0 | 0 | 0 |
| Current 200 (simulation only) | 3 | 3 | 81 | 162 | 3.70 | 1.85 | 0 | 0 | 0 / 0 | 0 | 0 | 0 |

### Observed

No recorded real task traces in the evaluated fixtures.

The short R5 table uses seven synthetic baseline equivalents, each at most 13 steps. The three source traces cut off by a step limit remain unknown in every arm. Rates include resources already used on those traces. When replay ends the attempt early, its call count uses one model and tool per recorded row reached and one hypothetical wrap-up model call, plus scripted Jev calls. The short traces leave every proposed base untested.

## Interpretation

Current behavior completed 12 of 24 tasks at all four bases. Three completed below 50, three used the automatic allowance, three needed owner approval, and three recovered after a gap in verified progress. The 50-step base could reach the same step limits as the larger bases through the existing grants. At 100 and simulated 200, three fewer grants counted as wasted because the corresponding steps were included in the starting allowance. Total work and approval requests were identical.

Checkpoint preservation retained verified milestones after pruning without changing completions or calls on these fixed scripts. Shadow advice reduced hopeless work from 45 steps to 24 and removed six wasted grants, while losing three useful completions. Its completion rate per call fell from 0.27 to 0.26 per 100 calls. Three still-progressing shadow runs ended at the shared call envelope, so the decline in hard-cap hits reflects both early interventions and call accounting.

These results show what the proposed starting budgets do on this matched set with consent and the hard cap held in force. They leave production completion rates and the effects of model behavior, different approval timing, or recovery after advice unmeasured.
