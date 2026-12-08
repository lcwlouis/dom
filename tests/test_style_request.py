"""O3: the rewording request says what to keep, so a paid rewording is not thrown away for adding a promise."""

import json

from dom.agent import run_turn, style_request
from dom.style import REPEAT_REQUEST
from test_agent import LONG, SHORT, Script, ctx_for, env, make_client, reply, turn_style  # noqa: F401  (env is a fixture)

KEEP = "Keep everything your first answer said and change only its length or wording; add nothing about what you did or will do."
LENGTH_NOTE = "messages here run about 6 words; yours is 40. Say it in about that, one message, unless they asked for the detail."


def test_the_request_says_to_keep_what_was_said_and_add_no_promise():
    for notes in ([LENGTH_NOTE], [REPEAT_REQUEST], [LENGTH_NOTE, REPEAT_REQUEST]):
        text = style_request(notes)
        assert text.count(KEEP) == 1
        assert text.startswith(notes[0][0].upper() + notes[0][1:])  # the faults come first, as before
        assert "Do not call tools." in text
        assert text.endswith("Answer again with ONLY the JSON object described in the instructions, and nothing else.")


def test_the_request_still_never_names_the_worn_bit():
    assert "hands" not in style_request([REPEAT_REQUEST]) and "bit" in style_request([REPEAT_REQUEST])


async def test_the_rewording_round_sends_the_sentence(env):
    script = Script(reply(LONG), reply(SHORT))
    actions = await run_turn(make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style())
    assert [b.text for b in actions.bubbles] == ["yeah all good"]
    assert KEEP in script.requests[1]["messages"][-1]["content"]


async def test_a_reply_that_needs_no_rewording_never_sees_the_sentence(env):
    script = Script(reply(SHORT))
    await run_turn(make_client(script), [{"role": "user", "content": "hi"}], [], ctx_for(env), style=turn_style())
    assert len(script.requests) == 1 and KEEP not in json.dumps(script.requests[0])
