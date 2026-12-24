"""The private note (`elsewhere`, `side_summary`) is never sent as chat text, however the model wrote it."""
import json

import pytest

from dom.actions import Actions, Bubble
from dom.agent import _final, parse_actions

NOTE = "Fran asked about the cello"


def said(actions):
    return [bubble.text for bubble in actions.bubbles]


@pytest.mark.parametrize("bubbles, sent", [
    ([{"text": "hi"}, {"text": f"elsewhere: {NOTE}"}], ["hi"]),
    (["hi", f"elsewhere: {NOTE}"], ["hi"]),
    ([{"text": f"hi\n\nelsewhere: {NOTE}"}], ["hi"]),
    ([{"text": f'hi\n"elsewhere": {NOTE}'}, {"text": "you?"}], ["hi", "you?"]),
    ([{"text": f"**elsewhere**: {NOTE}"}, {"text": "hi"}], ["hi"]),
])
def test_a_note_written_as_text_moves_to_its_field(bubbles, sent):
    actions = parse_actions(json.dumps({"bubbles": bubbles}))
    assert said(actions) == sent and actions.elsewhere == NOTE


def test_a_note_in_its_own_field_wins_and_the_text_is_still_not_sent():
    actions = parse_actions(json.dumps({"bubbles": ["hi", "elsewhere: another"], "elsewhere": NOTE}))
    assert said(actions) == ["hi"] and actions.elsewhere == NOTE


def test_the_side_summary_is_held_to_the_same():
    actions = parse_actions(json.dumps({"bubbles": ["ok", "side_summary: picking a date"]}))
    assert said(actions) == ["ok"] and actions.side_summary == "picking a date"


def test_dom_building_an_answer_from_plain_text_keeps_the_note_out_too():
    actions = Actions(bubbles=[Bubble(text=f"It's at nine.\nelsewhere: {NOTE}", reply_to=4)])
    assert said(actions) == ["It's at nine."] and actions.bubbles[0].reply_to == 4 and actions.elsewhere == NOTE


def test_a_reply_that_is_only_the_note_is_asked_for_again():
    assert _final({"content": json.dumps({"bubbles": [f"elsewhere: {NOTE}"]})}) is None


@pytest.mark.parametrize("text", [
    "maybe look elsewhere: this place is full", "let's go elsewhere", "Elsewhere: the football finished 2-1",
])
def test_ordinary_words_are_left_alone(text):
    actions = parse_actions(json.dumps({"bubbles": [text]}))
    assert said(actions) == [text] and actions.elsewhere is None
