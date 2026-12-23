"""The last touches on a turn's answer (dom.dispatch.finished) and what counts as text alone (dom.dispatch.only_text)."""
import pytest

from dom.actions import Actions, Bubble
from dom.dispatch import finished, only_text

HI = [Bubble(text="hi")]


@pytest.mark.parametrize("actions, alone", [
    (Actions(bubbles=HI), True),
    (Actions(no_response=True), False),
    (Actions(bubbles=[Bubble(text="hi", delete_after=20)]), False),
    (Actions(bubbles=HI, private=True), False),
    (Actions(bubbles=HI, sticker="🙂"), False),
])
def test_only_lasting_text_counts_as_text_alone(actions, alone):
    assert only_text(actions) is alone


def test_a_picture_wears_only_what_dom_owns():
    picture = Actions(bubbles=HI, image="a mug on a desk", outfit="tuxedo")
    assert finished(picture, {"photo"}, ("hoodie", "coat"), final_bot_turn=False).outfit == "hoodie"
    assert finished(picture, {"photo"}, (), final_bot_turn=False).outfit is None
    kept = picture.model_copy(update={"outfit": "coat"})
    assert finished(kept, {"photo"}, ("hoodie", "coat"), final_bot_turn=False).outfit == "coat"


def test_the_last_word_to_a_bot_is_one_line():
    two = Actions(bubbles=[Bubble(text="one"), Bubble(text="two")], image="a mug on a desk")
    last = finished(two, {"photo"}, (), final_bot_turn=True)
    assert [b.text for b in last.bubbles] == ["one"] and last.image is None
    assert finished(Actions(no_response=True), (), (), final_bot_turn=True).bubbles[0].text == "I'll leave it there for now."


def test_an_ordinary_answer_is_left_alone():
    plain = Actions(bubbles=HI)
    assert finished(plain, (), (), final_bot_turn=False) == plain
