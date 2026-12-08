"""The import organizer's second judge (word check, then Jev), the routing when a main note is full, and the one-time
re-judge of the queue after an upgrade."""

import json
import re
import sqlite3

import httpx
import pytest

from dom import fact_judge, fact_match
from dom.jev import JevClient, JevUnavailable
from dom.memory_import import (
    DONE_KEY, REJUDGE_KEY, REJUDGE_VERSION, STAGED_KEY,
)
from dom.home import content_version
from dom.usage import UsageRecorder
from test_memory_import import downtime, organized_notices, private, stage_all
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


async def test_a_lower_case_role_swap_goes_to_jev_and_leaves_the_approved_fact_queued(make_app):
    app = make_app()
    await downtime(app)
    fact, reversed_line = "mom owes dad for the bicycle", "dad owes mom for the bicycle"
    put(app.home, "private/NOTES.md", f"- {reversed_line}")
    app.dispatch.jev = jev = JudgeJev()
    await stage_all(app, fact)
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": reversed_line}]})]

    await app.memory_import.tick()

    assert jev.calls == [[(fact, reversed_line)]]
    (item,) = await app.memory_import.staged()
    assert (item["text"], item["disputed"]) == (fact, f"- {reversed_line}")


async def test_an_owner_role_swap_goes_to_jev_and_leaves_the_approved_fact_queued(make_app):
    app = make_app()
    await downtime(app)
    first_fact, first_line = "The bank owes me $500", "I owe the bank $500"
    second_fact, second_line = "Owes Mom $200", "Mom owes $200"
    put(app.home, "private/NOTES.md", f"- {first_line}\n- {second_line}")
    app.dispatch.jev = jev = JudgeJev()
    await stage_all(app, first_fact, second_fact)
    app.script.contents = [json.dumps({
        "known": [{"fact": 1, "line": first_line}, {"fact": 2, "line": second_line}],
    })]

    await app.memory_import.tick()

    assert jev.calls == [[(first_fact, first_line), (second_fact, second_line)]]
    assert [(item["text"], item["disputed"]) for item in await app.memory_import.staged()] == [
        (first_fact, f"- {first_line}"),
        (second_fact, f"- {second_line}"),
    ]


async def test_a_cross_clause_swap_goes_to_jev_and_settles_only_on_a_confident_yes(make_app):
    fact = "Lives in Berlin and works in Munich"
    swapped = "Lives in Munich and works in Berlin"

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {swapped}")
    app.dispatch.jev = jev = JudgeJev()
    await stage_all(app, fact)
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": swapped}]})]

    await app.memory_import.tick()

    assert jev.calls == [[(fact, swapped)]]
    (item,) = await app.memory_import.staged()
    assert (item["text"], item["disputed"]) == (fact, f"- {swapped}")

    await app.store.kv_set(STAGED_KEY, "[]")
    app.dispatch.jev = yes_jev = JudgeJev(yes={swapped})
    await stage_all(app, fact)
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": swapped}]})]

    await app.memory_import.tick()

    assert yes_jev.calls == [[(fact, swapped)]]
    assert await app.memory_import.staged() == []
    assert "1 was already in your notes" in organized_notices(app)[-1]


def test_carried_rejects_a_cross_clause_swap_split_over_two_organizer_lines(make_app):
    from dom import memory_import

    app = make_app()
    fact = "Sister Mia lives in Paris; brother Leo lives in Rome"
    plan = memory_import._Plan([{"text": fact}], private(app))
    swapped = [
        plan.line("private/NOTES.md", "Sister Mia lives in Rome", ids={0}),
        plan.line("private/NOTES.md", "Brother Leo lives in Paris", ids={0}),
    ]
    assert not plan._carried(0, swapped)

    matching = [
        plan.line("private/NOTES.md", "Sister Mia lives in Paris", ids={0}),
        plan.line("private/NOTES.md", "Brother Leo lives in Rome", ids={0}),
    ]
    assert plan._carried(0, matching)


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
    # Full even with room made: a core memory never moves to the archive.
    put(app.home, "memory/projects/pottery.md", "- " + "p" * 2795 + " {core owner 2026-11-01}")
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


async def test_the_upgrade_retries_held_and_stuck_facts_and_never_rejudges_a_disputed_one(make_app):
    # Review of PR #164: a lower-case reversal reads to the word check like its line, and Jev may say yes. The owner
    # decides a disputed fact; the upgrade only gives the facts held for room a fresh try.
    app = make_app()
    await downtime(app)
    owes = ("anna owes ben for the bicycle", "ben owes anna for the bicycle")
    put(app.home, "private/NOTES.md", f"- {owes[1]}\n- {WALKS_REWORDED}")
    app.dispatch.jev = jev = JudgeJev(yes={owes[1], WALKS_REWORDED})
    queue = [
        {"text": owes[0], "source": "import:claude", "staged_at": "", "disputed": f"- {owes[1]}",
         "disputed_file": "private/NOTES.md"},
        {"text": WALKS, "source": "import:claude", "staged_at": "", "disputed": f"- {WALKS_REWORDED}",
         "disputed_file": "private/NOTES.md"},
        {"text": "Plays chess", "source": "import:claude", "staged_at": "", "attempts": 3,
         "retry_at": "2026-11-28T11:00:00+00:00", "reason": "the organizer did not place it"},
        {"text": "Swims on Fridays", "source": "import:claude", "staged_at": "", "held": "private/NOTES.md",
         "held_version": content_version(private(app).read("private/NOTES.md")), "replanned": "yes",
         "reason": "private/NOTES.md is full"},
    ]
    await app.store.kv_set(STAGED_KEY, json.dumps(queue))
    app.script.contents = [json.dumps({"notes_add": [{"text": "Swims on Fridays", "facts": [1]}]})]
    await app.memory_import.tick()

    assert jev.calls == []  # nothing judged again: no paid call
    prompt = app.script.requests[0]["messages"][1]["content"]
    assert "Swims on Fridays" in prompt
    # The stuck fact gets its fresh try too, told why the last one failed.
    assert "Plays chess (last try: the organizer did not place it)" in prompt
    staged = {item["text"]: item for item in await app.memory_import.staged()}
    assert set(staged) == {owes[0], WALKS, "Plays chess"}
    assert staged[owes[0]]["disputed"] == f"- {owes[1]}" and "disputed" in staged[WALKS]  # still the owner's
    assert staged["Plays chess"]["attempts"] == 1  # counted afresh from this try
    assert await app.store.kv_get(REJUDGE_KEY) == REJUDGE_VERSION
    (notice,) = organized_notices(app)
    assert "After the update, Dom looked at the waiting facts again: 2 waiting facts got a fresh try." in notice

    # Once per upgrade.
    items = await app.memory_import.staged()
    items.append({**queue[3], "held_version": content_version(private(app).read("private/NOTES.md"))})
    await app.store.kv_set(STAGED_KEY, json.dumps(items))
    await app.memory_import.tick()
    assert len(app.script.requests) == 1


async def test_a_known_fact_stays_queued_when_its_line_goes_while_jev_judges(make_app):
    # Review of PR #164: the judging reads the notes before its Jev call; the owner may remove the line meanwhile.
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    home = private(app)

    class RemovesTheLine(JudgeJev):
        async def decide(self, state, questions):
            current = home.read("private/NOTES.md")
            home.save_memory("private/NOTES.md", "", content_version(current), pin=False)
            return await super().decide(state, questions)

    app.dispatch.jev = RemovesTheLine(yes={WALKS_REWORDED})
    await stage_all(app, WALKS)
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": WALKS_REWORDED}]})]
    await app.memory_import.tick()
    assert [item["text"] for item in await app.memory_import.staged()] == [WALKS]  # tried again, never dropped
    assert WALKS.lower() not in json.loads(await app.store.kv_get(DONE_KEY) or "[]")


# Review of PR #140.

DOWN = JevUnavailable("down", transport=True)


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




async def test_a_dashboard_save_never_slips_between_the_line_check_and_the_known_facts_settle(make_app):
    """Second review of PR #164: a dashboard save after the supporting-line check, while settlement read the done set,
    dropped the fact. The check and the settle are one step: a save that arrives then waits until the queue is written,
    so the fact is taken off the queue only while its line is there."""
    import threading

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", f"- {WALKS_REWORDED}")
    home = private(app)
    app.dispatch.jev = JudgeJev(yes={WALKS_REWORDED})
    await stage_all(app, WALKS)
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": WALKS_REWORDED}]})]

    store = app.store
    read, write = store._kv_get, store._write_kv
    saves: list = []
    at_done: list[bool] = []

    def save() -> None:  # the owner's dashboard save, emptying NOTES.md, from another thread
        current = home.read("private/NOTES.md")
        saves.append(home.save_memory("private/NOTES.md", "", content_version(current), pin=False))

    def kv_get(key):
        if key == DONE_KEY and not saves and not hasattr(kv_get, "thread"):
            kv_get.thread = threading.Thread(target=save)
            kv_get.thread.start()
            kv_get.thread.join(timeout=0.3)  # held while the settle runs; done at once when nothing holds it
        return read(key)

    def write_kv(conn, values):
        if DONE_KEY in values and WALKS.lower() in json.loads(values[DONE_KEY]):
            at_done.append(WALKS_REWORDED in home.read("private/NOTES.md"))
        return write(conn, values)

    store._kv_get, store._write_kv = kv_get, write_kv
    await app.memory_import.tick()
    kv_get.thread.join(timeout=5)
    assert saves and saves[0].ok  # the save went through, after the settle
    assert at_done == [True]  # taken off the queue as known while its line was there; the owner's removal came after
