"""No claim without a receipt, for sound: what Dom is told of a clip's audio, and what he may say he heard.

Every clip, name and message here is made up."""

import json
from dataclasses import replace

import pytest

from dom import native_media, prompt, style
from dom.actions import Actions, Bubble
from dom.models import StoredMessage
from dom.tools import TurnCtx
from dom.turn_ledger import TurnLedger, verify
from dom.video_links import Report, status_line
from test_w11_media import arrive, wire
from tghelpers import OWNER, drain_dispatch

ASKED = "u can’t hear this one can u"


def ctx(app, *, clip_sound, asked=ASKED, **kw):
    return TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app, owner_texts=(asked,),
                   clip_sound=clip_sound, **kw)


async def checked(draft, here, ledger=None):
    answer = await verify(Actions(bubbles=[Bubble(text=draft)]), ledger or TurnLedger(), (), here, False)
    return " ".join(bubble.text for bubble in answer.bubbles)


@pytest.mark.parametrize("draft", [
    "yep", "yep but the end just falls apart", "yeah lah", "can", "heard it lol", "i listened to the whole thing",
    "i could hear that", "the narration is clean ngl", "your voice note sounds tired",
])
async def test_saying_he_heard_a_clip_no_sound_of_which_reached_him_is_cut(make_app, draft):
    app = make_app()
    assert "didn't get any sound" in await checked(draft, ctx(app, clip_sound="it has no sound"))


@pytest.mark.parametrize("draft", [
    "nope, no sound reached me on that one", "yeah no, i couldn't hear anything", "the audio is missing on my end",
    "i haven't heard it", "bet the narration is dramatic", "did you hear it though?", "i heard it's closing soon",
])
async def test_honest_answers_about_an_unheard_clip_go_out(make_app, draft):
    app = make_app()
    assert await checked(draft, ctx(app, clip_sound="it has no sound")) == draft


@pytest.mark.parametrize("clip_sound", [None, ""])
@pytest.mark.parametrize("draft", ["yep", "heard it lol"])
async def test_sound_that_reached_him_or_no_clip_at_all_leaves_the_reply(make_app, clip_sound, draft):
    app = make_app()
    assert await checked(draft, ctx(app, clip_sound=clip_sound)) == draft


async def test_a_yes_to_hearing_about_something_is_not_about_the_clip(make_app):
    app = make_app()
    here = ctx(app, clip_sound="it has no sound", asked="did u hear about the bake sale")
    assert await checked("yeah", here) == "yeah"


@pytest.mark.parametrize(("report", "kept"), [
    (Report("youtube", "https://www.youtube.com/watch?v=abcdefghijk", captions="hi", captions_from="en"), False),
    (Report("youtube", "https://www.youtube.com/watch?v=abcdefghijk", heard="hi", looked=30.0), True),
])
async def test_captions_alone_are_not_hearing_a_linked_video(make_app, report, kept):
    app = make_app()
    ledger = TurnLedger()
    call = {"name": "watch_video", "arguments": json.dumps({"url": report.url})}
    ledger.record(call, f"{status_line(report)}\n...", ("watch_video", call["arguments"], 0))
    answer = await checked("i listened to it", ctx(app, clip_sound=None, asked="thoughts"), ledger)
    assert (answer == "i listened to it") is kept


@pytest.mark.parametrize(("media", "as_audio", "reason"), [
    ({"kind": "video", "watched": {"sound": "heard"}}, False, ""),
    ({"kind": "video", "watched": {"sound": "no sound"}}, False, "it has no sound"),
    ({"kind": "video", "watched": {"sound": "no speech"}}, False, "no speech was picked up in it"),
    ({"kind": "video", "watched": {"sound": "not transcribed"}}, False, "its sound was not transcribed"),
    ({"kind": "voice", "description": "see you at eight"}, False, ""),
    ({"kind": "voice", "description": "(no speech)"}, False, "no speech was picked up in it"),
    ({"kind": "voice"}, True, ""),
    ({"kind": "voice"}, False, "none of it reached you"),
    ({"kind": "animation", "description": "a cat waves"}, False, "a GIF has no sound"),
])
def test_why_a_clips_sound_did_not_reach_him(media, as_audio, reason):
    assert native_media.unheard(media, as_audio=as_audio) == reason


def row(msg_id, text, media=None, reply_to=None, role="user"):
    return StoredMessage(
        chat_id=str(OWNER), msg_id=msg_id, role=role, visibility_scope="owner", text=text, reply_to_msg_id=reply_to,
        media_json=json.dumps(media) if media else None, created_at="2026-01-01T12:00:00+00:00",
    )


async def test_the_clip_a_turn_is_about(make_app):
    native = make_app().dispatch.native
    silent = row(1, "[video]", {"kind": "video", "watched": {"sound": "no sound"}})
    joke = row(2, "that ending lol", role="assistant")
    question = row(3, ASKED, reply_to=2)
    window = [silent, joke, question]
    assert await native.clip_sound([(3, ASKED)], window) == "it has no sound"  # talks about sound: the latest clip
    assert await native.clip_sound([(3, "lunch?")], window) is None
    assert await native.clip_sound([(3, "did u hear about lunch")], window) is None
    assert await native.clip_sound([(1, "[video]")], window) == "it has no sound"
    assert await native.clip_sound([(4, "this one")], [*window, row(4, "this one", reply_to=1)]) == "it has no sound"
    linked = row(5, "https://youtu.be/abcdefghijk")
    assert await native.clip_sound([(6, ASKED)], [silent, linked, row(6, ASKED)]) is None  # the link took its place


async def test_a_new_clip_nothing_of_which_arrived_says_so(make_app):
    native = make_app().dispatch.native
    window = [row(1, "[voice]", {"kind": "voice", "file_id": "f"})]
    attachments, notes = await native.prepare(OWNER, window)
    assert not attachments and "you haven't heard it" in notes[1]


async def test_a_reply_claiming_to_have_heard_a_silent_clip_is_put_back(make_app, monkeypatch):
    app, _, _ = await arrive(
        make_app, monkeypatch, audio=None,
        contents=('{"bubbles": ["heard it lol"]}', '{"bubbles": ["no sound on that one"]}'),
    )
    await drain_dispatch(app.dispatch)
    assert "It has no sound, so you heard nothing from it." in wire(app)
    assert [call[2] for call in app.bot.of("send", OWNER)] == ["no sound on that one"]
    assert "you got no sound from it: it has no sound" in json.dumps(app.script.requests[-1]["messages"][-1])


def test_a_transcript_is_called_a_transcript():
    line = native_media.sound_line({"sound": "heard", "transcript": "see you at eight"})
    assert line == 'Heard by speech-to-text, which can mishear: "see you at eight"'
    assert "speech-to-text transcript" in prompt.FRAME and "can mishear" in prompt.FRAME


def test_an_answer_about_what_he_heard_is_not_cut_to_a_few_words():
    room = replace(style.BASELINE, median_length=20)
    honest = "i only got a transcript of it, and the end came out garbled, which could just be my transcriber"
    assert not style.too_long([honest], ASKED, room)
    assert not style.too_long([honest], "did you actually watch it", room)
    assert style.too_long([honest * 3], ASKED, room)  # an essay is still put back
    assert style.too_long([honest], "lunch at eight", room)
    assert "never shorten a limit or a doubt into a plain yes" in style.length_request([honest], ASKED, room)


def test_made_up_specifics_about_people_are_ruled_out_in_the_frame():
    assert "Never invent specifics about a real person" in prompt.FRAME and "jokes too" in prompt.FRAME
