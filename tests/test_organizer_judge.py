"""The import organizer's second judge (word check, then Jev), the routing when a main note is full, and the one-time
re-judge of the queue after an upgrade."""

import asyncio
import json
import re
import sqlite3
from datetime import timedelta

import httpx
import pytest

from dom import fact_judge, fact_match
from dom.jev import JevClient, JevUnavailable
from dom.memory_import import (
    DONE_KEY, REJUDGE_KEY, REJUDGE_VERSION, RETRY_BACKOFF_SECONDS, STAGED_KEY,
)
from dom.home import content_version
from dom.usage import UsageRecorder
from test_memory_import import downtime, downtime_until, organized_notices, private, stage_all
from test_traits import put

_PAIR = re.compile(r'<pair id="(p\d+)">\n<fact>(.*?)</fact>\n<line>(.*?)</line>\n</pair>', re.DOTALL)

# Word-check coverage of these pairs sits between fact_match.RELATED and CARRIES: only Jev can tell.
WALKS = "Walks the dog every morning"
WALKS_REWORDED = "Takes the dog out at sunrise"  # the same fact
SPICY = "Likes spicy food"
SPICY_OPPOSITE = "Likes food that isn't spicy"  # the opposite


class JudgeJev:
    """Answers each pair by its line: `yes` lines get a confident yes, `unsure` ones a hesitant yes, the rest a no."""

    def __init__(self, yes=(), unsure=(), error=None):
        self.yes, self.unsure, self.error = set(yes), set(unsure), error
        self.calls: list[list[tuple[str, str]]] = []

    async def decide(self, state, questions):
        pairs = {key: (fact, line) for key, fact, line in _PAIR.findall(state)}
        assert set(pairs) == set(questions)
        self.calls.append(list(pairs.values()))
        if self.error:
            raise self.error
        answers = {}
        for key, (_, line) in pairs.items():
            if line in self.yes:
                answers[key] = {"type": "choice", "choice": "yes", "confidence": 0.95}
            elif line in self.unsure:
                answers[key] = {"type": "choice", "choice": "yes", "confidence": 0.6}
            else:
                answers[key] = {"type": "choice", "choice": "no", "confidence": 0.9}
        return answers


async def test_jev_accepts_a_reworded_line_the_word_check_rejected_in_one_decision(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    app.dispatch.jev = jev = JudgeJev(yes={WALKS_REWORDED, "Owns a shelf of old film cameras"})
    await stage_all(app, WALKS, "Collects vintage film cameras")
    app.script.contents = [json.dumps({
        "known": [{"fact": 1, "line": WALKS_REWORDED}],
        "notes_add": [{"text": "Owns a shelf of old film cameras", "facts": [2]}],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert "Owns a shelf of old film cameras" in private(app).read("private/NOTES.md")
    # One decision for the whole plan: the known claim and the written line together.
    (call,) = jev.calls
    assert set(call) == {(WALKS, WALKS_REWORDED), ("Collects vintage film cameras", "Owns a shelf of old film cameras")}
    (notice,) = organized_notices(app)
    assert "Filed 1 imported fact" in notice and "1 was already in your notes" in notice


async def test_jev_refuses_an_opposite_line_and_an_unsure_yes_is_no(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {SPICY_OPPOSITE}")
    app.dispatch.jev = jev = JudgeJev(unsure={"Takes the dog out sometimes, at sunrise"})
    await stage_all(app, SPICY, WALKS)
    app.script.contents = [json.dumps({
        "known": [{"fact": 1, "line": SPICY_OPPOSITE}],
        "notes_add": [{"text": "Takes the dog out sometimes, at sunrise", "facts": [2]}],
    })]
    await app.memory_import.tick()
    staged = {item["text"]: item for item in await app.memory_import.staged()}
    assert (staged[SPICY]["disputed"], staged[SPICY]["disputed_file"]) == (f"- {SPICY_OPPOSITE}", "private/NOTES.md")
    assert staged[WALKS]["attempts"] == 1 and "disputed" not in staged[WALKS]
    assert "sunrise" not in private(app).read("private/NOTES.md").replace(SPICY_OPPOSITE, "")
    assert len(jev.calls) == 1


async def test_a_line_sharing_too_little_of_its_fact_is_refused_without_asking_jev(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Used to live in Berlin")
    app.dispatch.jev = jev = JudgeJev(yes={"Used to live in Berlin"})
    await stage_all(app, "Lives in Berlin")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Used to live in Berlin"}]})]
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert item["disputed"] == "- Used to live in Berlin" and jev.calls == []


async def test_a_jev_outage_keeps_the_word_checks_verdict(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    app.dispatch.jev = jev = JudgeJev(yes={WALKS_REWORDED}, error=JevUnavailable("down", transport=True))
    await stage_all(app, WALKS, "Collects vintage film cameras")
    app.script.contents = [json.dumps({
        "known": [{"fact": 1, "line": WALKS_REWORDED}],
        "notes_add": [{"text": "Owns a shelf of old film cameras", "facts": [2]}],
    })]
    await app.memory_import.tick()
    staged = {item["text"]: item for item in await app.memory_import.staged()}
    assert staged[WALKS]["disputed"] == f"- {WALKS_REWORDED}"  # held for the owner, as in v0.9.0
    assert staged["Collects vintage film cameras"]["attempts"] == 1  # its line is not written; tried again later
    assert "cameras" not in private(app).read("private/NOTES.md")
    assert len(jev.calls) == 1


def jev_client(app, answer, requests):
    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(200, json={
            "answers": {key: {"type": "choice", "choice": answer, "confidence": 0.97} for key in body["questions"]},
            "usage": {"prompt_tokens": 40, "completion_tokens": 0, "cost": 0.00002},
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return JevClient(http, "fake", "jev", usage=UsageRecorder(app.store, app.dispatch.now))


def usage_kinds(app):
    with sqlite3.connect(app.store.db_path) as conn:
        return conn.execute("SELECT kind, model FROM usage ORDER BY id").fetchall()


async def test_jevs_calls_are_attributed_to_memory(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    requests: list[dict] = []
    app.dispatch.jev = jev_client(app, "yes", requests)
    await stage_all(app, WALKS)
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": WALKS_REWORDED}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert len(requests) == 1 and list(requests[0]["questions"]) == ["p1"]
    assert ("memory", "jev") in usage_kinds(app)


async def test_the_spend_cap_holds_jev_back_and_defers_the_fact(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    requests: list[dict] = []
    app.dispatch.jev = jev_client(app, "yes", requests)

    async def allowed(chat_id):  # the organizer's call goes through; the spend cap is reached before Jev's
        return not app.script.requests

    app.dispatch.model_allowed = allowed
    await stage_all(app, WALKS, "Collects vintage film cameras")
    app.script.contents = [json.dumps({
        "known": [{"fact": 1, "line": WALKS_REWORDED}],
        "notes_add": [{"text": "Owns a shelf of old film cameras", "facts": [2]}],
    })]
    await app.memory_import.tick()
    assert requests == []  # no Jev call past the cap
    staged = {item["text"]: item for item in await app.memory_import.staged()}
    for text in (WALKS, "Collects vintage film cameras"):  # neither disputed nor failed: they wait for the cap
        assert "disputed" not in staged[text] and "attempts" not in staged[text] and staged[text]["retry_at"]
    assert "cameras" not in private(app).read("private/NOTES.md")


async def test_a_full_notes_md_routes_the_fact_to_an_entity_note(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2190)
    await stage_all(app, "Fires pots in a kiln on weekends")
    app.script.contents = [
        json.dumps({"notes_add": [{"text": "Fires pots in a kiln on weekends", "facts": [1]}]}),  # ignores the hint
        json.dumps({"entities": [{"kind": "projects", "slug": "pottery",
                                  "lines": [{"text": "Fires pots in a kiln on weekends", "facts": [1]}]}]}),
    ]
    await app.memory_import.tick()
    first, second = (request["messages"] for request in app.script.requests)
    assert "private/NOTES.md: limit 2200 chars, full (8 left)" in first[1]["content"]
    assert "create a new entity note" in first[0]["content"] and "core identity only" in first[0]["content"]
    assert "it did not fit in private/NOTES.md, which is full: file it somewhere else" in second[1]["content"]
    assert "Fires pots in a kiln on weekends" in private(app).read("memory/projects/pottery.md")
    assert await app.memory_import.staged() == []


async def test_a_fact_whose_replan_is_full_too_waits_for_room(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2190)
    put(app.home, "memory/projects/pottery.md", "- " + "p" * 1395)
    await stage_all(app, "Fires pots in a kiln on weekends")
    app.script.contents = [
        json.dumps({"notes_add": [{"text": "Fires pots in a kiln on weekends", "facts": [1]}]}),
        json.dumps({"entities": [{"kind": "projects", "slug": "pottery",
                                  "lines": [{"text": "Fires pots in a kiln on weekends", "facts": [1]}]}]}),
    ]
    await app.memory_import.tick()
    for _ in range(3):
        await app.memory_import.tick()
    assert len(app.script.requests) == 2  # one re-plan, then it waits for a change
    (item,) = await app.memory_import.staged()
    assert (item["held"], item["replanned"]) == ("memory/projects/pottery.md", "yes")
    assert await app.memory_import.waiting() == {
        "count": 1, "full": [{"file": "memory/projects/pottery.md", "count": 1}], "stuck": 0, "disputed": 0,
        "retrying": 0,
    }


async def test_the_upgrade_rejudges_the_queue_once_and_keeps_the_owners_answers(make_app):
    app = make_app()
    await downtime(app)
    notes = f"- {WALKS_REWORDED}\n- {SPICY_OPPOSITE}"
    put(app.home, "private/NOTES.md", notes)
    app.dispatch.jev = jev = JudgeJev(yes={WALKS_REWORDED})
    queue = [
        {"text": WALKS, "source": "import:claude", "staged_at": "", "disputed": f"- {WALKS_REWORDED}",
         "disputed_file": "private/NOTES.md"},
        {"text": SPICY, "source": "import:claude", "staged_at": "", "disputed": SPICY_OPPOSITE,
         "disputed_file": "private/NOTES.md"},
        {"text": "Plays chess", "source": "import:claude", "staged_at": "", "attempts": 3,
         "retry_at": "2026-11-28T11:00:00+00:00", "reason": "the organizer did not place it"},
        {"text": "Swims on Fridays", "source": "import:claude", "staged_at": "", "held": "private/NOTES.md",
         "held_version": content_version(private(app).read("private/NOTES.md")), "replanned": "yes",
         "reason": "private/NOTES.md is full"},
        {"text": "Owns a kettle", "source": "import:claude", "staged_at": "", "add": "owner"},
    ]
    await app.store.kv_set(STAGED_KEY, json.dumps(queue))
    app.script.contents = [json.dumps({"notes_add": [
        {"text": "Plays chess", "facts": [1]}, {"text": "Swims on Fridays", "facts": [2]},
        {"text": "Owns a kettle", "facts": [3]},
    ]})]
    await app.memory_import.tick()

    assert jev.calls == [[(WALKS, WALKS_REWORDED), (SPICY, SPICY_OPPOSITE)]]  # the disputed ones, in one decision
    prompt = app.script.requests[0]["messages"][1]["content"]
    assert "3. Owns a kettle (the owner says it is not in the notes yet)" in prompt  # "Add it" is kept
    (left,) = await app.memory_import.staged()
    assert left["text"] == SPICY and left["disputed"] == SPICY_OPPOSITE  # still the owner's to decide
    assert WALKS.lower() in json.loads(await app.store.kv_get(DONE_KEY))
    assert await app.store.kv_get(REJUDGE_KEY) == REJUDGE_VERSION
    (notice,) = organized_notices(app)
    assert ("After the update, Dom looked at the waiting facts again: of the 2 facts he thought were already in your "
            "notes, he confirmed 1; 2 held or failed facts got a fresh try.") in notice

    # Once per upgrade: later ticks never re-judge.
    await app.store.kv_set(STAGED_KEY, json.dumps([*await app.memory_import.staged(), queue[2]]))
    app.script.contents = [json.dumps({"notes_add": [{"text": "Plays chess", "facts": [1]}]})]
    await app.memory_import.tick()
    assert len(jev.calls) == 1 and len(app.script.requests) == 1  # stuck "Plays chess" stays stuck


async def test_the_rejudge_waits_for_the_spend_rules(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    requests: list[dict] = []
    app.dispatch.jev = jev_client(app, "yes", requests)

    async def blocked(chat_id):
        return False

    app.dispatch.model_allowed = blocked
    queue = [{"text": WALKS, "source": "import:claude", "staged_at": "", "disputed": WALKS_REWORDED,
              "disputed_file": "private/NOTES.md"}]
    await app.store.kv_set(STAGED_KEY, json.dumps(queue))
    await app.memory_import.tick()
    assert requests == [] and await app.store.kv_get(REJUDGE_KEY) is None
    assert [item["text"] for item in await app.memory_import.staged()] == [WALKS]


# Review of PR #140.

DOWN = JevUnavailable("down", transport=True)


def disputed(fact, line):
    return {"text": fact, "source": "import:claude", "staged_at": "", "disputed": f"- {line}",
            "disputed_file": "private/NOTES.md"}


async def later(app, now, seconds=RETRY_BACKOFF_SECONDS + 1):
    now += timedelta(seconds=seconds)
    app.dispatch.now.at = now
    await downtime_until(app, now)
    return now


async def test_confirm_tells_no_answer_from_a_no():
    pairs = [(WALKS, WALKS_REWORDED), (SPICY, SPICY_OPPOSITE), (WALKS, "Takes the dog out sometimes")]
    jev = JudgeJev(yes={WALKS_REWORDED}, unsure={"Takes the dog out sometimes"})
    assert await fact_judge.confirm(jev, pairs) == [True, False, False]  # an unsure yes is an answer: no
    with pytest.raises(JevUnavailable):  # an outage is not an answer: the caller handles it where it happens
        await fact_judge.confirm(JudgeJev(error=DOWN), pairs)
    assert await fact_judge.confirm(None, pairs) == [None, None, None]

    class Silent:
        async def decide(self, state, questions):
            return {"p1": {"type": "choice", "choice": "yes", "confidence": 0.9}}

    assert await fact_judge.confirm(Silent(), pairs) == [True, None, None]  # a missing answer is no answer
    many = [(WALKS, f"line {n}") for n in range(fact_judge.MAX_QUESTIONS + 2)]
    verdicts = await fact_judge.confirm(JudgeJev(), many)
    assert verdicts[:fact_judge.MAX_QUESTIONS] == [False] * fact_judge.MAX_QUESTIONS
    assert verdicts[fact_judge.MAX_QUESTIONS:] == [None, None]  # never asked


async def test_a_jev_outage_during_the_rejudge_leaves_it_for_a_later_downtime(make_app):
    app = make_app()
    now = await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    app.dispatch.jev = jev = JudgeJev(yes={WALKS_REWORDED}, error=DOWN)
    stuck = {"text": "Plays chess", "source": "import:claude", "staged_at": "", "attempts": 3,
             "retry_at": "2026-11-28T11:00:00+00:00", "reason": "the organizer did not place it"}
    await app.store.kv_set(STAGED_KEY, json.dumps([disputed(WALKS, WALKS_REWORDED), stuck]))
    await app.memory_import.tick()
    assert await app.store.kv_get(REJUDGE_KEY) is None  # not used up by the outage
    staged = {item["text"]: item for item in await app.memory_import.staged()}
    assert "disputed" in staged[WALKS] and staged["Plays chess"]["attempts"] == 3  # nothing changed yet
    await app.memory_import.tick()
    assert len(jev.calls) == 1  # the same backoff as the spend hold: not asked again at once

    jev.error = None
    await later(app, now)
    app.script.contents = [json.dumps({"notes_add": [{"text": "Plays chess", "facts": [1]}]})]
    await app.memory_import.tick()
    assert len(jev.calls) == 2 and await app.store.kv_get(REJUDGE_KEY) == REJUDGE_VERSION
    assert await app.memory_import.staged() == []
    assert ("of the 1 fact he thought was already in your notes, he confirmed 1; 1 held or failed fact got a fresh "
            "try.") in organized_notices(app)[-1]


async def test_a_rejudge_held_back_midway_keeps_the_answers_paid_for(make_app, monkeypatch):
    monkeypatch.setattr(fact_judge, "MAX_QUESTIONS", 1)
    app = make_app()
    now = await downtime(app)
    cameras = ("Collects vintage film cameras", "Owns a shelf of old film cameras")
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}\n- {SPICY_OPPOSITE}\n- {cameras[1]}")
    requests: list[dict] = []
    app.dispatch.jev = jev_client(app, "yes", requests)
    blocked = True

    async def allowed(chat_id):  # the first decision goes through, then the spend rules hold the next back
        return not (blocked and requests)

    app.dispatch.model_allowed = allowed
    queue = [disputed(WALKS, WALKS_REWORDED), disputed(SPICY, SPICY_OPPOSITE), disputed(*cameras)]
    await app.store.kv_set(STAGED_KEY, json.dumps(queue))
    await app.memory_import.tick()
    assert len(requests) == 1 and await app.store.kv_get(REJUDGE_KEY) is None
    assert [item["text"] for item in await app.memory_import.staged()] == [SPICY, cameras[0]]  # the paid yes is kept

    blocked = False
    await later(app, now)
    await app.memory_import.tick()
    asked = [re.findall(r"<line>(.*?)</line>", request["state"]) for request in requests]
    assert asked == [[WALKS_REWORDED], [SPICY_OPPOSITE], [cameras[1]]]  # only the rest, never the paid one again
    assert await app.store.kv_get(REJUDGE_KEY) == REJUDGE_VERSION
    assert await app.memory_import.staged() == []  # the fake says yes to all
    assert "of the 3 facts he thought were already in your notes, he confirmed 3" in organized_notices(app)[-1]


async def test_two_ticks_never_rejudge_twice(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {SPICY_OPPOSITE}")
    app.dispatch.jev = jev = JudgeJev()
    await app.store.kv_set(STAGED_KEY, json.dumps([disputed(SPICY, SPICY_OPPOSITE)]))
    await asyncio.gather(app.memory_import.tick(), app.memory_import.tick())
    assert len(jev.calls) == 1


async def test_a_contradicted_line_is_refused_without_asking_jev(make_app):
    app = make_app()
    await downtime(app)
    dentist = ("Has a dentist appointment on 12 December", "Has a dentist appointment on 5 December")
    hiking = ("Goes hiking with Marie", "Goes hiking with Anna")
    assert fact_judge.first_pass(fact_match.tokens(dentist[0]), fact_match.tokens(dentist[1])) is False
    assert fact_judge.first_pass(fact_match.tokens(hiking[0]), fact_match.tokens(hiking[1])) is False
    put(app.home, "private/NOTES.md", f"- {dentist[1]}\n- {hiking[1]}")
    app.dispatch.jev = jev = JudgeJev(yes={dentist[1], hiking[1]})
    await stage_all(app, dentist[0], hiking[0])
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": dentist[1]}, {"fact": 2, "line": hiking[1]}]})]
    await app.memory_import.tick()
    assert jev.calls == []
    assert all("disputed" in item for item in await app.memory_import.staged())


def test_the_question_asks_for_the_whole_fact():
    text = fact_judge._question("p1")["instructions"]
    assert "shortened" not in text
    assert "every detail of the fact (who, what, when, where, how often)" in text
    assert "only part of it is a no" in text and "more detail than the fact is fine" in text
    assert "says it ended while the fact says it holds" in text  # a past fact still matches a past line


async def test_an_uncondensed_user_md_rewrite_never_spends_the_second_decision(make_app, monkeypatch):
    monkeypatch.setattr(fact_judge, "MAX_QUESTIONS", 1)
    app = make_app()
    await downtime(app)
    app.dispatch.jev = jev = JudgeJev()
    await stage_all(app, WALKS)
    app.script.contents = [json.dumps({
        "notes_add": [{"text": WALKS_REWORDED, "facts": [1]}],
        "user_md": {"text": "- Takes the dog out at dawn", "facts": [1]},
    })]
    await app.memory_import.tick()
    assert len(jev.calls) == 1  # the plan's decision only; the second is for a condensed rewrite


async def test_a_batch_starts_only_a_few_new_entity_notes(make_app, monkeypatch):
    monkeypatch.setattr("dom.memory_import.MAX_NEW_ENTITY_NOTES", 1)
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2190)
    put(app.home, "memory/projects/hobbies.md", "- Paints watercolours")
    facts = ["Fires pots in a kiln on weekends", "Plays chess at the club", "Sings in a choir"]
    await stage_all(app, *facts)

    def new_notes(*pairs):
        return json.dumps({"entities": [{"kind": "projects", "slug": slug, "lines": [{"text": text, "facts": [n]}]}
                                        for n, (slug, text) in enumerate(pairs, 1)]})

    app.script.contents = [
        new_notes(("pottery", facts[0]), ("chess", facts[1]), ("choir", facts[2])),
        # The two past the cap are planned again: one into an existing note, one into another new note (allowed now).
        json.dumps({"entities": [
            {"kind": "projects", "slug": "hobbies", "lines": [{"text": facts[1], "facts": [1]}]},
            {"kind": "projects", "slug": "singing", "lines": [{"text": facts[2], "facts": [2]}]},
        ]}),
    ]
    await app.memory_import.tick()
    first, second = (request["messages"] for request in app.script.requests)
    assert "at most 1 new entity note" in first[1]["content"]
    assert "memory/projects/chess.md would be a new note past this batch's limit: file it in an existing note" in (
        second[1]["content"])
    home = private(app)
    assert facts[0] in home.read("memory/projects/pottery.md") and home.read("memory/projects/chess.md") == ""
    assert facts[1] in home.read("memory/projects/hobbies.md") and facts[2] in home.read("memory/projects/singing.md")
    assert await app.memory_import.staged() == []


async def test_a_fact_past_the_new_note_cap_twice_is_retried_not_held(make_app, monkeypatch):
    monkeypatch.setattr("dom.memory_import.MAX_NEW_ENTITY_NOTES", 1)
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2190)
    facts = ["Fires pots in a kiln on weekends", "Plays chess at the club", "Sings in a choir"]
    await stage_all(app, *facts)

    def new_notes(*pairs):
        return json.dumps({"entities": [{"kind": "projects", "slug": slug, "lines": [{"text": text, "facts": [n]}]}
                                        for n, (slug, text) in enumerate(pairs, 1)]})

    app.script.contents = [
        new_notes(("pottery", facts[0]), ("chess", facts[1]), ("choir", facts[2])),
        new_notes(("chess-club", facts[1]), ("singing", facts[2])),  # the choir's is past the cap again
    ]
    await app.memory_import.tick()
    assert len(app.script.requests) == 2
    (item,) = await app.memory_import.staged()
    # Never held for room in a note that doesn't exist: an ordinary failure, tried again after its backoff.
    assert item["text"] == facts[2] and "held" not in item and item["attempts"] == 1 and item["retry_at"]
    assert private(app).read("memory/projects/singing.md") == ""


async def test_a_pair_jev_keeps_leaving_out_is_left_for_the_owner_after_three_paid_tries(make_app):
    app = make_app()
    now = await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}\n- {SPICY_OPPOSITE}")

    class LeavesOneOut(JudgeJev):
        async def decide(self, state, questions):
            answers = await super().decide(state, questions)
            lines = {key: line for key, _, line in _PAIR.findall(state)}
            return {key: (None if lines[key] == SPICY_OPPOSITE else answer) for key, answer in answers.items()}

    app.dispatch.jev = jev = LeavesOneOut(yes={WALKS_REWORDED})
    await app.store.kv_set(STAGED_KEY, json.dumps([disputed(WALKS, WALKS_REWORDED), disputed(SPICY, SPICY_OPPOSITE)]))
    await app.memory_import.tick()
    assert await app.store.kv_get(REJUDGE_KEY) is None
    assert len(jev.calls[0]) == 2 and [item["text"] for item in await app.memory_import.staged()] == [SPICY]
    for _ in range(2):
        now = await later(app, now)
        await app.memory_import.tick()
    assert [len(call) for call in jev.calls] == [2, 1, 1]  # only the unanswered pair, then no more
    assert await app.store.kv_get(REJUDGE_KEY) == REJUDGE_VERSION
    (left,) = await app.memory_import.staged()
    assert left["text"] == SPICY and "disputed" in left  # the owner's to decide


# Gate round 1: the organizer, its judge and the re-judge are background work. The owner DM's daily-cap exemption
# (`cap_owner_dm` off) never lets them past the monthly cap or the memory area's monthly limit.

SPEND_LIMITS = {"monthly": {"monthly_spend_cap_usd": 0.01}, "memory area": {"area_spend_caps_usd": {"memory": 0.01}}}


async def reach(app, limit):
    assert not app.config.cap_owner_dm
    app.config = app.config.model_copy(update=SPEND_LIMITS[limit])
    await app.dispatch.usage.record("memory", "mock", "example.org", {"cost": 1.0})


@pytest.mark.parametrize("limit", SPEND_LIMITS)
async def test_a_spend_limit_holds_the_organizers_own_call_back(make_app, limit):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Collects vintage film cameras")
    await reach(app, limit)
    await app.memory_import.tick()
    assert app.script.requests == []  # no organizer call past the limit
    [item] = await app.memory_import.staged()
    assert "attempts" not in item and "disputed" not in item  # not failed: it waits for the limit
    assert app.memory_import._retry_after is not None


@pytest.mark.parametrize("limit", SPEND_LIMITS)
async def test_a_spend_limit_reached_after_the_organizers_call_holds_its_judge_back(make_app, limit, monkeypatch):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    requests: list[dict] = []
    app.dispatch.jev = jev_client(app, "yes", requests)
    ask = app.memory_import._ask

    async def ask_then_reach(system, user):
        plan = await ask(system, user)
        await reach(app, limit)  # this call's spend reached the limit
        return plan

    monkeypatch.setattr(app.memory_import, "_ask", ask_then_reach)
    await stage_all(app, WALKS)
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": WALKS_REWORDED}]})]
    await app.memory_import.tick()
    assert len(app.script.requests) == 1 and requests == []  # no Jev call past the limit
    [item] = await app.memory_import.staged()
    assert "disputed" not in item and "attempts" not in item and item["retry_at"]  # deferred, as `_confirm` says


@pytest.mark.parametrize("limit", SPEND_LIMITS)
async def test_a_spend_limit_holds_the_rejudge_back(make_app, limit):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    requests: list[dict] = []
    app.dispatch.jev = jev_client(app, "yes", requests)
    await reach(app, limit)
    await app.store.kv_set(STAGED_KEY, json.dumps([disputed(WALKS, WALKS_REWORDED)]))
    await app.memory_import.tick()
    assert requests == [] and await app.store.kv_get(REJUDGE_KEY) is None  # asked again once the limit allows
    assert [item["text"] for item in await app.memory_import.staged()] == [WALKS]


# ---- v0.9.3 review regressions: fictional versions of what the owner's import review showed -----------------------
# A match that leans on a reading (a range written another way, a note's subject, a near match of the organizer's
# quote) is never a yes on the word check alone: only Jev's confident yes takes the fact off the queue, and without it
# the fact waits for the owner. A line that states the fact as written keeps the word check's yes.


def test_a_date_range_reads_the_same_however_it_is_written():
    # Both ends in full: the short end takes the other's month and year.
    for fact, line in (
        ("Visiting Lisbon June 5 to 12", "Lisbon trip: 5–12 June"),
        ("Visiting Lisbon from June 5 to June 12", "Lisbon trip: 5-12 June"),
        ("On sabbatical March to May 2027", "Sabbatical: Mar–May 2027"),
        ("Studied in Leeds 2014-17", "Studied in Leeds from 2014 to 2017"),
    ):
        assert fact_match.tokens(fact).fixed == fact_match.tokens(line).fixed, (fact, line)
        assert not fact_match.contradicts(fact, line)
        # Spelled another way, the range is a reading: Jev's to confirm, not the word check's.
        assert fact_match.carries(fact, line) and not fact_match.as_written(fact, line), (fact, line)
        assert fact_judge.first_pass(fact_match.tokens(fact), fact_match.tokens(line)) is None, (fact, line)
    # Spelled the same way (spacing and dash aside), it is the fact as written.
    assert fact_match.as_written("Visiting Lisbon June 5–12", "Lisbon trip: June 5 - 12")
    # A different range is still another range, and an ISO date or a year and month is no range.
    assert fact_match.contradicts("Visiting Lisbon June 5 to 12", "Lisbon trip: 5–19 June")
    for written, plain in (
        ("Born 2019-05-12", "Born 12 May 2019"),  # an ISO date
        ("Moved in 2019-05", "Moved in 2019 5"),  # a year and a month number, not 2019 to 2005
        ("Dinner June 5 - 7pm", "Dinner on June 5 at 7pm"),  # a date and a time
    ):
        assert fact_match.tokens(written).fixed == fact_match.tokens(plain).fixed, written


def test_a_range_never_matches_its_two_ends_as_single_days():
    # Review finding 1: a continuous range and two single days gave the same tokens.
    for fact, line in (
        ("Porto trip June 5–12", "Porto trip: June 5 and June 12 only"),
        ("Porto trip June 5 and June 12", "Porto trip: June 5–12"),
        ("Porto trip from June 5 to June 12", "Porto trip: June 5 and June 12 only"),
        ("Lived in Leeds 2014-17", "Lived in Leeds in 2014 and 2017"),
        ("Sabbatical March to May", "Sabbatical: March and May"),
    ):
        assert not fact_match.carries(fact, line), (fact, line)
        assert fact_judge.first_pass(fact_match.tokens(fact), fact_match.tokens(line)) is not True, (fact, line)


async def test_a_range_written_another_way_is_known_only_on_jevs_yes(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Lisbon trip: 5–12 June\n- Porto trip: June 5 and June 12 only")
    app.dispatch.jev = jev = JudgeJev(yes={"Lisbon trip: 5–12 June"})
    await stage_all(app, "Visiting Lisbon June 5 to 12", "Porto trip June 5–12")
    app.script.contents = [json.dumps({"known": [
        {"fact": 1, "line": "Lisbon trip: 5–12 June"}, {"fact": 2, "line": "Porto trip: June 5 and June 12 only"},
    ]})]
    await app.memory_import.tick()
    assert jev.calls == [[("Visiting Lisbon June 5 to 12", "Lisbon trip: 5–12 June"),
                          ("Porto trip June 5–12", "Porto trip: June 5 and June 12 only")]]
    # Jev's yes takes the reworded range off the queue; the two single days wait for the owner.
    assert [(item["text"], item["line"]) for item in await app.memory_import.disputed()] == [
        ("Porto trip June 5–12", "Porto trip: June 5 and June 12 only")]
    assert [item["text"] for item in await app.memory_import.staged()] == ["Porto trip June 5–12"]


async def test_a_range_written_another_way_waits_for_the_owner_without_jev(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Lisbon trip: 5–12 June\n- Faro trip: June 20–24")
    await stage_all(app, "Visiting Lisbon June 5 to 12", "Visiting Faro June 20–24")
    app.script.contents = [json.dumps({"known": [
        {"fact": 1, "line": "Lisbon trip: 5–12 June"}, {"fact": 2, "line": "Faro trip: June 20–24"},
    ]})]
    await app.memory_import.tick()
    # The range spelled as the fact spells it is known as before; the other one is the owner's to answer.
    assert [item["text"] for item in await app.memory_import.disputed()] == ["Visiting Lisbon June 5 to 12"]
    assert [item["text"] for item in await app.memory_import.staged()] == ["Visiting Lisbon June 5 to 12"]


async def test_a_terse_project_line_is_read_with_its_projects_subject_and_judged_by_jev(make_app):
    from dom.memory_import import _said

    app = make_app()
    await downtime(app)
    put(app.home, "memory/projects/harbor-app.md", "- Launch: March 2027")
    said = "Launch: March 2027 (in the owner's project note: harbor app)"
    app.dispatch.jev = jev = JudgeJev(yes={said})
    await stage_all(app, "The Harbor app launches in March 2027")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Launch: March 2027"}]})]
    await app.memory_import.tick()
    # The note's subject helps the line carry the fact, so Jev confirms it.
    assert jev.calls == [[("The Harbor app launches in March 2027", said)]]
    assert await app.memory_import.staged() == []
    assert _said("private/NOTES.md", "Launch: March 2027") == "Launch: March 2027"
    # The subject is no free pass: another month in the same project is still another month, refused unasked.
    await stage_all(app, "The Harbor app launches in May 2027")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Launch: March 2027"}]})]
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert (item["disputed_file"], item["disputed"]) == ("memory/projects/harbor-app.md", "- Launch: March 2027")
    assert len(jev.calls) == 1


async def test_a_notes_name_never_supplies_a_detail_the_fact_states(make_app):
    from dom.memory_import import _note_tokens, _said

    # Review finding 2: the year in lighthouse-2027.md confirmed "launch March 2027" for a line that says only March.
    rel = "memory/projects/lighthouse-2027.md"
    assert _said(rel, "Launch: March") == "Launch: March (in the owner's project note: lighthouse)"
    assert fact_judge.first_pass(fact_match.tokens("Lighthouse launches in March 2027"),
                                 _note_tokens(rel, "Launch: March")) is not True
    app = make_app()
    await downtime(app)
    put(app.home, rel, "- Launch: March")
    app.dispatch.jev = jev = JudgeJev()  # Jev says no: the line doesn't say which year
    await stage_all(app, "Lighthouse launches in March 2027")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Launch: March"}]})]
    await app.memory_import.tick()
    assert jev.calls == [[("Lighthouse launches in March 2027",
                           "Launch: March (in the owner's project note: lighthouse)")]]
    assert [(item["file"], item["line"]) for item in await app.memory_import.disputed()] == [(rel, "Launch: March")]


async def test_a_short_quote_matching_another_projects_line_goes_to_jev(make_app):
    # Review finding 3: "Launch: March 2027" resolved to "Vega app launch: March 2027" in harbor-app.md, and the word
    # check (helped by the note's subject) took it as the Harbor launch without asking Jev.
    app = make_app()
    await downtime(app)
    rel = "memory/projects/harbor-app.md"
    put(app.home, rel, "- Vega app launch: March 2027")
    app.dispatch.jev = jev = JudgeJev()
    await stage_all(app, "The Harbor app launches in March 2027")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Launch: March 2027"}]})]
    await app.memory_import.tick()
    assert jev.calls == [[("The Harbor app launches in March 2027",
                           "Vega app launch: March 2027 (in the owner's project note: harbor app)")]]
    assert [(item["file"], item["line"]) for item in await app.memory_import.disputed()] == [
        (rel, "Vega app launch: March 2027")]


async def test_a_near_match_waits_for_the_owner_when_jev_is_down(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Swims at the lido every Sunday morning")
    app.dispatch.jev = JudgeJev(error=JevUnavailable("down", transport=True))
    await stage_all(app, "Swims at the lido every Sunday")
    # Quoted short: the near match carries the fact by every word, and still isn't a yes on its own.
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Swims at the lido every Sunday"}]})]
    await app.memory_import.tick()
    assert [(item["text"], item["line"]) for item in await app.memory_import.disputed()] == [
        ("Swims at the lido every Sunday", "Swims at the lido every Sunday morning")]


async def test_a_strong_near_match_gets_the_second_check_before_the_owner(make_app):
    app = make_app()
    await downtime(app)
    line = f"{WALKS_REWORDED}, before heading to the office"
    put(app.home, "private/NOTES.md", f"- {line}")
    app.dispatch.jev = jev = JudgeJev(yes={line})
    await stage_all(app, WALKS)
    # The organizer quoted the line short: no line is that quote, but one holds all of it.
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": WALKS_REWORDED}]})]
    await app.memory_import.tick()
    assert jev.calls == [[(WALKS, line)]]  # the closest line, judged as a named one would be
    assert await app.memory_import.staged() == []


async def test_a_real_contradiction_and_an_uncertain_match_stay_for_the_owner(make_app):
    from dom.memory_import import fact_id

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- Lisbon trip: 5–19 June\n- {SPICY_OPPOSITE}")
    app.dispatch.jev = jev = JudgeJev(unsure={SPICY_OPPOSITE})
    await stage_all(app, "Visiting Lisbon June 5 to 12", SPICY)
    app.script.contents = [json.dumps({"known": [
        {"fact": 1, "line": "Lisbon trip: 5–19 June"}, {"fact": 2, "line": SPICY_OPPOSITE},
    ]})]
    await app.memory_import.tick()
    assert jev.calls == [[(SPICY, SPICY_OPPOSITE)]]  # the contradiction is never asked about
    assert await app.memory_import.disputed() == [
        {"id": fact_id("Visiting Lisbon June 5 to 12"), "text": "Visiting Lisbon June 5 to 12",
         "file": "private/NOTES.md", "line": "Lisbon trip: 5–19 June"},
        {"id": fact_id(SPICY), "text": SPICY, "file": "private/NOTES.md", "line": SPICY_OPPOSITE},
    ]
