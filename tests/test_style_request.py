"""O3: the rewording request says what to keep, so a paid rewording is not thrown away for adding a promise."""

import json

from dom.agent import run_turn, style_request
from dom.style import REPEAT_REQUEST
from test_agent import LONG, SHORT, Script, ctx_for, env, make_client, reply, turn_style  # noqa: F401  (env is a fixture)

KEEP = (
    "Keep what your first answer said, its facts and its point, and change only its length or wording; "
    "add no new claim about what you did or will do."
)
TAIL = "Do not call tools. Answer again with ONLY the JSON object described in the instructions, and nothing else."
LENGTH_NOTE = "messages here run about 6 words; yours is 40. Say it in about that, one message, unless they asked for the detail."


def test_the_request_says_to_keep_what_was_said_and_add_no_promise():
    for notes in ([LENGTH_NOTE], [REPEAT_REQUEST], [LENGTH_NOTE, REPEAT_REQUEST]):
        text = style_request(notes)
        assert text.count(KEEP) == 1
        assert text.startswith(notes[0][0].upper() + notes[0][1:])  # the faults come first, as before
        assert "Do not call tools." in text
        assert text.endswith("Answer again with ONLY the JSON object described in the instructions, and nothing else.")


def test_the_request_is_the_notes_the_sentence_and_the_fixed_tail_and_nothing_else():
    # The worn bit is never named: the request is built from the notes alone.
    assert style_request([REPEAT_REQUEST]) == f"{REPEAT_REQUEST[0].upper() + REPEAT_REQUEST[1:]} {KEEP} {TAIL}"
    assert style_request([LENGTH_NOTE, REPEAT_REQUEST]) == (
        f"{LENGTH_NOTE[0].upper() + LENGTH_NOTE[1:]} {REPEAT_REQUEST[0].upper() + REPEAT_REQUEST[1:]} {KEEP} {TAIL}"
    )


async def test_the_rewording_round_sends_the_sentence(env):
    script = Script(reply(LONG), reply(SHORT))
    actions = await run_turn(make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style())
    assert [b.text for b in actions.bubbles] == ["yeah all good"]
    assert KEEP in script.requests[1]["messages"][-1]["content"]


async def test_a_reply_that_needs_no_rewording_never_sees_the_sentence(env):
    script = Script(reply(SHORT))
    await run_turn(make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style())
    assert len(script.requests) == 1 and KEEP not in json.dumps(script.requests[0])


CANCELLED = (
    "All four cancelled: stretch (today 04:35), water cactus (today 10:00), sort test records (Mon 14 Dec 15:00), "
    "repot cactus (Wed 16 Dec 20:00). Only the resin cure check this morning is left, so the rest of the week is clear "
    "for whatever you want to do with it."
)
REWORDED = (
    "Killed all four, stretch and cactus water tonight, test records Monday 15:00, repot Wednesday 20:00. "
    "Still running: the resin cure check at 9 this morning."
)


async def test_a_rewording_keeps_the_first_answers_days_and_times_and_never_loses_them(env, monkeypatch):
    """R4-4, live: after 4 reminders were cancelled, "say it a new way" turned "water cactus (today 10:00)" into
    "cactus water tonight"; the claim check then cut that line and the owner saw only "Still running: …". The request
    quotes every day and time back, and a rewording the claim check would cut gives way to the first answer."""
    from dom import agent

    async def claim_check(actions, *args, **kwargs):  # stands in for the receipts: "tonight" is not when it was
        return actions.model_copy(update={"bubbles": [
            bubble.model_copy(update={"text": bubble.text.split(". ", 1)[1]}) if "tonight" in bubble.text else bubble
            for bubble in actions.bubbles
        ]})

    monkeypatch.setattr(agent, "verify", claim_check)
    script = Script(reply(json.dumps({"bubbles": [{"text": CANCELLED}]})),
                    reply(json.dumps({"bubbles": [{"text": REWORDED}]})))
    actions = await run_turn(make_client(script), [{"role": "user", "content": "cancel them"}], [], ctx_for(env),
                             style=turn_style())
    asked = script.requests[1]["messages"][-1]["content"]
    assert ('"today 04:35", "today 10:00", "Mon 14 Dec 15:00", "Wed 16 Dec 20:00", "this morning"' in asked)
    assert [b.text for b in actions.bubbles] == [CANCELLED]
