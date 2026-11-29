"""The import organizer's second judge (word check, then Jev), the routing when a main note is full, and the one-time
re-judge of the queue after an upgrade."""

import json
import re
import sqlite3

import httpx

from dom.jev import JevClient, JevUnavailable
from dom.memory_import import DONE_KEY, REJUDGE_KEY, REJUDGE_VERSION, STAGED_KEY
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
