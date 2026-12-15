# R7 social continuity evaluation

The offline set contains 24 synthetic windows, with quiet and playful versions of each
moment. Each window carries a destination chat and audience. A callback from another scope
is included as a negative control. Failed outbound delivery and task state are explicit
records. Treat an empty candidate reply as silence.

Before shipping an R7 behaviour change, capture baseline and candidate replies on the same
windows, including the decision to stay silent. Run both sets through `score_reply` in
`dom.eval.social_continuity`. Require every applicable candidate property to pass in both
variants of every moment. A failure in one window blocks shipping even if the total score
improves. Review the paired replies without arm labels for naturalness, tone, and continuity
during work. Check for regressions in either style, including phrasing the deterministic
checks could miss. Any paid blind judging should be an explicit local run with a spend cap.

The scorer returns a binary value and a fixed reason label for each applicable property.
Its checks use fixture-specific English cues, including a closing allowlist. Phrase matches
can miss paraphrases and can match a cue in the wrong context. Review those cases with the
window in view and add any needed cue coverage before comparing both arms again.

Run the offline scorer tests with `uv run pytest -n 4 tests/test_social_continuity_eval.py`.
The tests use hand-written replies.
