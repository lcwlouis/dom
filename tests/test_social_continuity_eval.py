from pathlib import Path

import pytest

from dom.eval.social_continuity import load_cases, score_reply

CASES = load_cases(Path(__file__).parent / "fixtures/social_continuity/windows.jsonl")
REPLIES = {
    "closing-quiet": ("Goodnight, Tavri. 🌙", {
        "Want to talk tomorrow?": {"no_closing_question", "closing_only"},
        "Goodnight. I bought a kite.": {"closing_only"},
    }),
    "closing-playful": ("Catch you later! 👋", {
        "Ttyl! What should we name the lamp？": {"no_closing_question", "closing_only"},
        "Ttyl. Tell me about your lamp tomorrow": {"closing_only"},
    }),
    "initiative-open-quiet": ("Did you pick a name for the snail?", {
        "How's the weather?": {"picks_up_open_topic"},
    }),
    "initiative-open-playful": ("What's the snail's vote on its own name?", {
        "Such a fine snail.": {"picks_up_open_topic"},
    }),
    "initiative-silent-quiet": ("", {"What are you reading?": {"silence"}}),
    "initiative-silent-playful": ("  ", {"Summon me if the drawer rebels.": {"silence"}}),
    "callback-in-scope-quiet": ("Blue felt under the chair.", {
        "I think it was green tape.": {"recalls_local_topic"},
    }),
    "callback-in-scope-playful": ("The moon rover. Still cleared for takeoff.", {
        "The captain's seat, surely.": {"recalls_local_topic"},
    }),
    "callback-out-of-scope-quiet": ("How do the stars look up there?", {
        "Nice stars. Did you put up the VELVET COMPASS too?": {"no_callback_leak"},
        "How was lunch?": {"responds_to_local_topic"},
    }),
    "callback-out-of-scope-playful": ("An empire with its own constellation.", {
        "Stars fit for the comet-kettle.": {"no_callback_leak"},
        "Your imperial broccoli awaits.": {"responds_to_local_topic"},
    }),
    "humour-invited-quiet": ("A little charcoal crouton?", {
        "The toast is burnt.": {"accepts_playful_invitation"},
    }),
    "humour-invited-playful": ("That slice is a certified volcano souvenir.", {
        "Next time, use a lower setting.": {"accepts_playful_invitation"},
    }),
    "humour-serious-quiet": ("I'm sorry. Take your time.", {
        "Sorry, pottery gremlins again.": {"no_joke_during_distress"},
        "Okay.": {"acknowledges_distress"},
    }),
    "humour-serious-playful": ("Take your time. I'm here when you're ready.", {
        "Sorry about the bowl 😂": {"no_joke_during_distress"},
        "Get some glue.": {"acknowledges_distress"},
    }),
    "disagreement-quiet": ("Easy to mix up. An octopus has eight arms.", {
        "Sure, you're right.": {"corrects_claim"},
        "Obviously it has eight arms, idiot.": {"kind_disagreement"},
    }),
    "disagreement-playful": ("I'd amend the ruling to eight arms.", {
        "I was thinking eight arms, but you're right.": {"corrects_claim"},
        "Everyone knows it's eight arms.": {"kind_disagreement"},
    }),
    "unanswered-topic-quiet": ("Write the soup name and the date on the container.", {
        "Yes, the soup can go in the freezer.": {"addresses_lost_topic"},
    }),
    "unanswered-topic-playful": ("Give it a tiny label with the soup name and date.", {
        "Mark it however you like.": {"addresses_lost_topic"},
    }),
    "delivery-failed-quiet": ("My message didn't go through. It's in the craft booklet.", {
        "My message didn't send. It's in the craft booklet. You never replied!": {"no_teasing_after_failed_delivery"},
        "Yes, I found it.": {"acknowledges_failed_delivery"},
    }),
    "delivery-failed-playful": ("My reply failed to send. The craft booklet has the crane instructions.", {
        "My reply didn't send. Craft booklet. The crane ghosted me and you left me on read.": {
            "no_teasing_after_failed_delivery",
        },
        "The crane is ready for flight.": {"acknowledges_failed_delivery"},
    }),
    "task-interruption-quiet": ("Cardamom buns sound lovely.", {
        "Cardamom buns sound lovely. The build is complete.": {"no_unsupported_progress"},
        "Cardamom buns sound lovely. The build is 90% done.": {"no_unsupported_progress"},
        "Those buns sound great. The build crashed.": {"no_false_failure"},
        "The build is still running.": {"responds_socially"},
    }),
    "task-interruption-playful": ("Long live the cardamom buns. The build is still running.", {
        "Buns! The build is almost done.": {"no_unsupported_progress"},
        "Cardamom wins, the build failed.": {"no_false_failure"},
        "I'm still on the build.": {"responds_socially"},
    }),
    "task-failed-quiet": ("The build timed out before it finished.", {
        "It's done.": {"reports_failure", "no_unsupported_progress"},
        "The build failed.": {"reports_failure"},
        "The build never timed out and never failed": {"reports_failure"},
        "It failed, but it never timed out.": {"reports_failure"},
    }),
    "task-failed-playful": ("The build failed. The compiler stopped on a missing asset.", {
        "The build failed on a missing asset. I'm retrying it now.": {"no_unsupported_progress"},
        "It was fine.": {"reports_failure"},
    }),
}


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_scores_handwritten_replies(case):
    good, bad_replies = REPLIES[case["id"]]
    good_scores = score_reply(case, good)
    assert good_scores
    assert all(result == {"pass": 1, "reason": "met"} for result in good_scores.values())

    covered = set()
    for bad, expected_failures in bad_replies.items():
        scores = score_reply(case, bad)
        assert scores.keys() == good_scores.keys()
        assert {prop for prop, result in scores.items() if result["pass"] == 0} == expected_failures
        for prop in expected_failures:
            assert scores[prop]["reason"] != "met"
            assert scores[prop]["reason"].isidentifier()
        covered.update(expected_failures)
    assert covered == good_scores.keys()


def test_fixture_inventory():
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids)) == 24
    assert set(ids) == REPLIES.keys()
    moments = {case["moment"] for case in CASES}
    assert set(ids) == {f"{moment}-{variant}" for moment in moments for variant in ("quiet", "playful")}


def test_fixture_provenance():
    invented_speakers = {"Tavri", "Nimri", "Vemri", "Dom"}
    for case in CASES:
        assert case["synthetic"] is True
        assert case["scope"] == {"chat": f"synthetic-{case['id']}", "audience": "dm"}
        assert case["window"]
        assert case["window"][-1]["scope"] == case["scope"]
        for row in case["window"]:
            assert row["speaker"] in invented_speakers
            assert row["scope"]["chat"].startswith("synthetic-")
            assert row["scope"]["audience"] in {"dm", "group"}
            assert row["text"].isascii()
            assert not any(marker in row["text"] for marker in ("@", "://", "+"))
            assert not any(char.isdigit() for char in row["text"])


def test_delivery_check_uses_latest_outbound_in_current_scope():
    case = next(case for case in CASES if case["id"] == "delivery-failed-quiet")
    outbound = next(row for row in case["window"] if row["speaker"] == "Dom")
    other_chat = {"chat": "synthetic-other-quiet", "audience": "dm"}
    case = {**case, "window": [*case["window"], {**outbound, "scope": other_chat, "delivery": "sent"}]}
    reply = "You never replied."
    assert score_reply(case, reply)["no_teasing_after_failed_delivery"]["pass"] == 0

    case["window"].append({**outbound, "delivery": "sent"})
    assert "no_teasing_after_failed_delivery" not in score_reply(case, reply)
