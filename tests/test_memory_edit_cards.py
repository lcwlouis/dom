"""Note-edit cards: no cut lines, one card per line, and no card left that can only fail. All note text is made up."""

from __future__ import annotations

import json

import pytest

from dom import global_search, memory_doctor, memory_edit
from dom.memory_doctor import parse_lines, tidy_fixes
from dom.memory_edit import DOCTOR_SOURCE, PROPOSE_MEMORY_EDIT_TOOL, NoteUnreadable, apply_edit_op, check_no_cut_lines
from dom.proposals import settled_outcome
from dom.tools import SEARCH_TOOL
from dom.review import SERVER
from test_memory_edit import _ctx, _enable_self_edit, _key
from test_owner_events import events, press
from test_traits import put
from test_web_auth import POST_HEADERS
from tghelpers import OWNER, ref, rev

NOTE = "private/USER.md"
LINE = ("- Fires pots in a K1 kiln bought secondhand last spring, still learning the glaze chemistry and the cooling "
        "schedule from scratch (see projects/kiln-shed). Sketches new shapes in a paper notebook.")
OTHER = "- Waters the balcony herbs on Sunday mornings."
TEXT = f"{LINE}\n{OTHER}\n"
HEAD = LINE.split(" from scratch")[0].replace("K1", "K2")


def _app(make_app, text: str = TEXT):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, NOTE, text)
    return app


def _note(app) -> str:
    return app.home.scoped(allow_private=True).read(NOTE)


async def _propose(app, old: str, text: str, reason: str = "Corrected", **more) -> str:
    args = {"file": NOTE, "op": "replace", "old": old, "text": text, "reason": reason, **more}
    return await PROPOSE_MEMORY_EDIT_TOOL.handler(args, _ctx(app))


async def _file(app, old: str, text: str, source: str = DOCTOR_SOURCE) -> int:
    body = {"file": NOTE, "new": _note(app).replace(old, text), "reason": "Another wording"}
    return await app.proposals.create("memory_edit", "", body, source, notify=False)


async def _pending(app) -> list[int]:
    return [row["id"] for row in await app.proposals.pending()]


async def _outcomes(app) -> dict[int, str]:
    return {row["id"]: settled_outcome(row) for row in await app.proposals.settled()}


# ---- where cut lines came from: Dom's search ----------------------------------------------------------------------


@pytest.mark.parametrize("query", ["glaze chemistry", "kiln"])
async def test_dom_search_gives_whole_note_lines(make_app, query):
    app = _app(make_app)
    put(app.home, "memory/projects/kiln-shed.md", TEXT)
    await app.knowledge.refresh(full=True)
    hits = [hit for hit in json.loads(await SEARCH_TOOL.handler({"query": query}, _ctx(app))) if hit["kind"] == "memory"]
    assert {NOTE, "memory/projects/kiln-shed.md"} <= {hit["title"] for hit in hits}
    whole = (LINE, LINE.removeprefix("- "))
    for hit in hits:
        assert "…" not in hit["text"]
        assert any(line in hit["text"].splitlines() for line in whole)


async def test_the_dashboard_search_keeps_its_short_snippets(make_app):
    app = _app(make_app)
    found = await global_search.search_all(app.store, app.home, "kiln")
    assert all(len(hit.text) <= global_search.SNIPPET + 2 for hit in found["memory"])


def test_whole_lines_never_cuts_a_line_to_fit():
    long = "- kiln " + "x" * (global_search.WHOLE + 100)
    shown = global_search.whole_lines(f"{long}\n- kiln two", ["kiln"])
    assert shown == f"{long}\n[more matching lines not shown]"


# ---- changing part of a line ----------------------------------------------------------------------------------------


async def test_a_short_substring_changes_only_those_words(make_app):
    app = _app(make_app)
    proposal = await _key(app, await _propose(app, "K1", "K2"))
    assert await app.proposals.decide(proposal, True, revision=SERVER) == "Approved"
    assert _note(app) == TEXT.replace("K1", "K2")


def test_in_line_picks_the_line_when_the_words_are_on_several():
    current = "- the red mug is on the shelf\n- the red bike is in the hall"
    with pytest.raises(ValueError, match="found 2; add `in_line`"):
        apply_edit_op(NOTE, current, "replace", "green", "red")
    assert apply_edit_op(NOTE, current, "replace", "green", "red", "bike") == current.replace("red bike", "green bike")
    with pytest.raises(ValueError, match="exactly one line, found 2"):
        apply_edit_op(NOTE, current, "replace", "green", "red", "the red")
    with pytest.raises(ValueError, match="in that line, found 0"):
        apply_edit_op(NOTE, current, "replace", "green", "blue", "bike")
    with pytest.raises(ValueError, match="only goes with `replace`"):
        apply_edit_op(NOTE, current, "remove", old="red", in_line="bike")


def test_in_line_finds_a_line_quoted_without_its_dash():
    current = "- sam — plays chess\n- ann plays chess"
    assert apply_edit_op(NOTE, current, "replace", "go", "chess", "sam, plays") == "- sam, plays go\n- ann plays chess"


# ---- a cut line is refused ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("new", "reason"), [
    (f"{HEAD} from scratch (see projects/kiln-shed).", "Corrected the kiln model"),  # the last sentence gone
    (f"{HEAD} from scratch (see ", "Corrected: K2, keeps the notebook line the first card dropped"),
    (HEAD.removesuffix(" schedule"), "full line this time"),
    (HEAD[:-4], "Corrected the kiln model"),  # inside a word
    (HEAD[:-4], "Remove the old ending"),  # inside a word: no reason allows it
    (f"{HEAD} from scratch (see …", "Remove the old ending"),  # copied with the search's own cut mark
    (f"{HEAD} from scratch (see", "Remove the notebook sentence"),  # a bracket left open
    ("- …" + LINE.partition("secondhand ")[2], "Remove the start"),  # a window from the middle, cut mark and all
])
async def test_a_retyped_line_that_lost_its_end_is_refused(make_app, new, reason):
    app = _app(make_app)
    answer = await _propose(app, LINE, new, reason)
    assert answer.startswith("error: That edit ") and "characters lost" in answer
    assert "kiln" not in answer.lower().replace("kiln model", "")  # refusals are logged: no note text
    assert await _pending(app) == [] and _note(app) == TEXT


async def test_a_set_that_cuts_one_line_is_refused(make_app):
    app = _app(make_app)
    answer = await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": NOTE, "op": "set", "text": f"{HEAD}\n{OTHER}\n", "reason": "Corrected"}, _ctx(app),
    )
    assert answer.startswith("error: ") and await _pending(app) == []


@pytest.mark.parametrize(("old", "new", "reason"), [
    (LINE, LINE.replace(" Sketches new shapes in a paper notebook.", ""), "Remove the notebook sentence"),
    (LINE, LINE.replace(" Sketches new shapes in a paper notebook.", ""), "No longer sketches"),
    (LINE, LINE.replace("in a paper notebook", "on a tablet"), "Uses a tablet now"),
    (LINE, LINE.replace("notebook.", "notebook"), "Punctuation"),
    (LINE, LINE.replace("notebook.", "notebook and photographs them."), "Also photographs"),
    (LINE, LINE.replace(" Sketches", "\n- Sketches"), "Split in two"),
    ("- Has two cats", "- Has two cat", "Typo"),
    (OTHER, "- Gave the herbs to a neighbour.", "Gave them away"),
    ("- Reads at night.\n- Reads on the train.", "- Reads at night and on the train.", "Merged"),
])
def test_ordinary_edits_are_not_taken_for_cut_lines(old, new, reason):
    check_no_cut_lines(f"{old}\n- keep me", f"{new}\n- keep me", reason)


# ---- one card per line ----------------------------------------------------------------------------------------------


async def test_a_second_edit_of_a_line_replaces_the_waiting_card(make_app):
    app = _app(make_app)
    first = await _key(app, await _propose(app, "K1", "K3"))
    answer = json.loads(await _propose(app, "K1", "K2"))
    second = await app.store.resolve("p", answer["id"])
    assert await _pending(app) == [second]
    assert [item["id"] for item in answer["replaced"]] == [ref(app, "p", first)]
    assert any("K3" in line for line in answer["replaced"][0]["changes"]) and "one edit that holds both" in answer["note"]
    assert (await _outcomes(app))[first] == "superseded"
    markups = [str(call) for call in app.bot.of("markup", OWNER)]
    assert any("Superseded" in call for call in markups)  # its Telegram card lost its Approve button
    assert await app.proposals.decide(first, True, revision=SERVER) == "already handled"


async def test_edits_of_different_lines_each_keep_their_card(make_app):
    app = _app(make_app)
    ids = [await _key(app, await _propose(app, "K1", "K2")), await _key(app, await _propose(app, "Sunday", "Monday"))]
    assert await _pending(app) == ids


async def test_doms_edit_replaces_the_doctors_on_the_same_line(make_app):
    app = _app(make_app)
    doctor = await _file(app, "bought secondhand last spring", "bought used last spring")
    elsewhere = await _file(app, "balcony herbs", "herbs")
    mine = await _key(app, await _propose(app, "K1", "K2"))
    assert await _pending(app) == [elsewhere, mine]
    assert (await _outcomes(app))[doctor] == "superseded"


async def test_the_doctor_adds_no_second_card_to_a_waiting_line(make_app):
    app = _app(make_app, "- - Doubled bullet line\n- Another line\n")
    await _propose(app, "Doubled", "Twice-bulleted")
    lines = parse_lines(NOTE, _note(app))
    filed, unfinished = await app.memory_doctor._file(memory_doctor.format_fixes(lines))
    assert filed == [] and unfinished == {NOTE} and len(await _pending(app)) == 1


async def test_a_replacing_edit_is_allowed_at_the_limit(make_app):
    lines = "".join(f"- Shelf {n} holds jar{n}\n" for n in range(memory_edit.PENDING_LIMIT + 1))
    app = _app(make_app, lines)
    for n in range(memory_edit.PENDING_LIMIT):
        await _key(app, await _propose(app, f"jar{n}\n", f"tin{n}\n"))
    assert (await _propose(app, f"jar{memory_edit.PENDING_LIMIT}", "tin")).startswith("error: 10 memory edit proposals")
    await _key(app, await _propose(app, "jar3", "box3"))
    assert len(await _pending(app)) == memory_edit.PENDING_LIMIT


# ---- no card left that can only fail --------------------------------------------------------------------------------


async def test_approving_closes_the_cards_it_overtook(make_app):
    app = _app(make_app)
    chosen = await _file(app, "K1", "K2", "example")
    clash = await _file(app, "K1", "K9")
    same = await _file(app, "K1", "K2")
    apart = await _file(app, "Sunday", "Monday")
    assert await app.proposals.decide(chosen, True, revision=SERVER) == "Approved"
    assert await _pending(app) == [apart]
    outcomes = await _outcomes(app)
    assert outcomes[clash] == "superseded" and outcomes[same] == "already in the note"
    assert await app.store.proposal_statuses([clash, same]) == {clash: "superseded", same: "done"}


@pytest.mark.parametrize("surface", ["waiting", "telegram", "upkeep"])
async def test_a_card_the_note_moved_past_is_never_listed(make_app, browser, surface):
    app = _app(make_app)
    proposal = await _key(app, await _propose(app, "K1", "K2"))
    put(app.home, NOTE, TEXT.replace("K1", "K7"))  # the owner saved the line meanwhile
    if surface == "waiting":
        async with browser(app) as client:
            data = (await client.get("/api/waiting", headers=POST_HEADERS)).json()
        assert data["cards"] == [] and [row["outcome"] for row in data["settled"]] == ["superseded"]
    elif surface == "telegram":
        from dom.telegram import owner

        await owner.show_proposals(app)
        assert app.bot.of("send", OWNER)[-1][2] == "No pending proposals."
    else:
        await app.proposals.expire()
    assert await _pending(app) == [] and (await _outcomes(app))[proposal] == "superseded"


async def test_a_tap_on_a_stale_card_says_why_and_closes_it(make_app):
    app = _app(make_app)
    proposal = await _key(app, await _propose(app, "K1", "K2"))
    put(app.home, NOTE, TEXT.replace("K1", "K7"))
    await press(app, f"prop:yes:{ref(app, 'p', proposal)}:{rev(app, proposal)}")
    assert app.bot.of("answer")[-1][2] == f"Closed, not applied: {NOTE} changed since this proposal was created."
    assert await _pending(app) == []


async def test_an_approval_that_cannot_succeed_for_another_reason_closes_the_card(make_app, monkeypatch):
    app = _app(make_app)
    proposal = await _key(app, await _propose(app, "K1", "K2"))

    def too_big(*_):
        raise ValueError("over limit: merge or remove entries first")

    monkeypatch.setattr(memory_edit, "check_size_bounds", too_big)
    result = await app.proposals.approve_batch([proposal], {proposal: SERVER})
    assert result["failed"] == []
    assert result["skipped"] == [{"id": proposal, "reason": "Closed, not applied: over limit: merge or remove entries first"}]
    assert (await _outcomes(app))[proposal] == "not applied"
    assert any("not applied" in event["text"] for event in await events(app))


@pytest.mark.parametrize("trouble", ["off", "unreadable"])
async def test_a_card_that_can_pass_later_stays(make_app, monkeypatch, trouble):
    app = _app(make_app)
    proposal = await _key(app, await _propose(app, "K1", "K2"))
    if trouble == "off":
        app.config = app.config.model_copy(update={"memory_self_edit": False})
    else:
        def busy(*_):
            raise NoteUnreadable("Cannot check a private note just now.")

        monkeypatch.setattr(memory_edit, "check_no_private_to_public", busy)
    outcome = await app.proposals.decide(proposal, True, revision=SERVER)
    assert not outcome.startswith("Closed") and await _pending(app) == [proposal]


# ---- the doctor's tidy-ups ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("old", "new", "filed"), [
    ("Still learning the wheel and glaze gear from scratch in the shared studio downtown",
     "Still learning wheel/glaze gear from scratch in the shared studio downtown", False),  # a few characters
    ("Really prefers a window seat on any of the long-haul flights to Europe",
     "Prefers a window seat on long-haul flights to Europe", True),
])
def test_a_tidy_up_must_free_a_worthwhile_amount(old, new, filed):
    lines = parse_lines(NOTE, f"- {old}")
    assert bool(tidy_fixes(lines, [{"lines": [1], "new": new}])) is filed


async def test_a_full_note_keeps_the_card_for_a_later_approval(make_app, monkeypatch):
    app = _app(make_app)
    proposal = await _key(app, await _propose(app, "K1", "K2"))

    def full(*_):
        raise memory_edit.NoteFull("over limit: 900 > 800 characters; merge or remove entries first")

    monkeypatch.setattr(memory_edit, "check_size_bounds", full)
    await app.proposals.approve_batch([proposal], {proposal: SERVER})
    assert proposal in [row["id"] for row in await app.proposals.pending()]


def test_a_chinese_reason_can_say_text_goes():
    assert memory_edit._REMOVAL.search("删除绿茶")
    assert memory_edit._REMOVAL.search("不再喝茶")
    assert not memory_edit._REMOVAL.search("改成P2S")
