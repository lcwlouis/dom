import json
from datetime import timedelta

import pytest
from aiogram.types import Document

from dom.memory_import import MAX_ATTEMPTS, MAX_ERROR_BACKOFF_SECONDS, RETRY_BACKOFF_SECONDS
from dom.telegram import handlers
from dom.review import SERVER
from test_owner_events import events, press
from test_traits import put
from test_usage import online
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, ref, tg, rev

ONE_MB = 1024 * 1024


def upload(chat_id=OWNER, sender=OWNER, size=20, filename="export.md", caption="/import claude"):
    document = Document(file_id="file-a", file_unique_id="unique-a", file_name=filename, file_size=size)
    return tg(chat_id, sender, None, document=document, caption=caption)


def mock_download(app, payload):
    calls = []

    async def download(document, *, destination):
        calls.append(document.file_id)
        destination.write(payload)
        destination.seek(0)
        return destination

    app.bot.download = download
    return calls


def test_parser_recognizes_bullets_with_or_without_categories():
    from dom.memory_import import parse_facts

    assert parse_facts(
        "# Notes\n- [food] Prefers tea (January)\n -   Reads mysteries\n- [empty]\n"
        "This is not a fact\n* Irrelevant list item\n-[bad] Invalid bullet\n- \n"
    ).facts == ["Prefers tea (January)", "Reads mysteries"]


def test_parser_caps_count_and_fact_length():
    from dom.memory_import import parse_facts

    text = "- " + "x" * 301 + "\n- " + "y" * 300 + "\n"
    text += "\n".join(f"- Fact {i}" for i in range(310))
    parsed = parse_facts(text)
    facts = parsed.facts
    assert (parsed.too_long, parsed.duplicates) == (1, 0)
    assert len(facts) == 300 and max(map(len, facts)) == 300
    assert facts[0] == "y" * 300 and facts[-1] == "Fact 298"


def test_parser_counts_what_it_skips_for_length_and_duplicates():
    from dom.memory_import import parse_facts

    parsed = parse_facts("- A\n- a\n-  A \n- B\n- " + "x" * 301 + "\n- Known\n", existing=["known"])
    assert (parsed.facts, parsed.too_long, parsed.duplicates) == (["A", "B"], 1, 3)


async def test_import_prompts_and_reply_creates_private_proposals_with_one_summary(make_app):
    from importlib import resources

    app = make_app()
    prompt = resources.files("dom").joinpath("starter_home", "EXPORT_PROMPT.md").read_text()
    await handlers.handle_message(app, tg(OWNER, OWNER, "/import"))
    instructions, code = app.bot.of("send", OWNER)
    assert "/import <service>" in instructions[2] and prompt.strip() == code[2]
    (entity,) = code[3]["entities"]  # one code block over the whole prompt, so one tap copies it
    assert (entity.type, entity.offset, entity.length) == ("pre", 0, len(code[2].encode("utf-16-le")) // 2)
    assert all(word in prompt for word in ("[category]", "when learned"))
    app.bot.calls.clear()
    put(app.home, "private/USER.md", "- Prefers tea\n")
    put(app.home, "private/NOTES.md", "- Reads mysteries\n")
    export = tg(OWNER, OWNER, "- [food] Prefers  tea\n- Reads mysteries\n- Owns a kettle\n- [home] Owns a kettle\n- Likes book clubs")
    await handlers.handle_message(app, tg(OWNER, OWNER, "/import ChatGPT", msg_id=2, reply_to=export))
    expected = (
        "Imported 2 facts from chatgpt. Skipped 3 duplicates. Review them in the dashboard or with /proposals. "
        "Approved facts are organized during Dom's downtime. Imported reminders need a separate approval."
    )
    assert [call[2] for call in app.bot.of("send")] == [expected]
    assert app.bot.of("send")[0][1] == OWNER
    assert len(await events(app)) == 2
    assert (await events(app))[-1]["text"] == expected
    pending = await app.proposals.pending()
    bodies = [json.loads(row["body_json"]) for row in pending]
    batches = {body.pop("import_batch") for body in bodies}
    assert len(batches) == 1 and len(next(iter(batches))) == 32
    assert [(row["source"], body) for row, body in zip(pending, bodies)] == [
        ("import:chatgpt", {"file": "USER.md", "text": "Owns a kettle"}),
        ("import:chatgpt", {"file": "USER.md", "text": "Likes book clubs"}),
    ]
    assert app.home.scoped(allow_private=True).read("private/USER.md") == "- Prefers tea\n"
    assert not app.script.requests

    await handlers.handle_message(app, tg(OWNER, OWNER, "/import ChatGPT", msg_id=3, reply_to=export))
    assert "Imported 0 facts" in app.bot.of("send", OWNER)[-1][2]


def test_parser_counts_lines_that_are_not_facts_and_facts_past_the_limit():
    from dom.memory_import import MAX_FACTS, parse_facts

    parsed = parse_facts("Here is what I know:\n\n# Facts\n- [empty]\n- Likes tea\n   \n" + "\n".join(f"- Fact {i}" for i in range(MAX_FACTS + 4)))
    assert parsed.ignored == 3  # the prose line, the heading and the empty bullet; blank lines are not counted
    assert len(parsed.facts) == MAX_FACTS and parsed.over_limit == 5
    assert parsed.counts() == {"duplicates": 0, "rejected": 0, "too_long": 0, "ignored": 3, "over_limit": 5}


def test_summary_names_ignored_lines_and_facts_past_the_limit():
    from dom.memory_import import ParsedFacts, summary

    assert summary("claude", ParsedFacts(["A"], ignored=1)).startswith("Imported 1 fact from claude. Skipped 1 line that wasn't a fact. ")
    text = summary("other", ParsedFacts(["A"], too_long=2, duplicates=1, rejected=5, ignored=3, over_limit=4))
    assert text.startswith(
        "Imported 1 fact from another assistant. Skipped 1 duplicate, 5 you rejected before, 2 over 300 characters, "
        "3 lines that weren't facts and 4 past the 300-fact limit (import the same answer again now, while these wait "
        "for review, to file the next ones). "
    )


async def test_preview_classifies_like_the_import_and_files_nothing(make_app):
    app = make_app()
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "- Prefers tea\n")
    text = "- Prefers tea\n- Owns a kettle\nNot a fact\n"
    preview = await app.memory_import.preview(text)
    assert (preview.facts, preview.duplicates, preview.ignored) == (["Owns a kettle"], 1, 1)
    assert await app.proposals.pending() == []
    assert await app.memory_import.run("claude", text) == preview
    assert [row["title"] for row in await app.proposals.pending()] == ["Owns a kettle"]
    # Once filed, the same export previews as nothing new.
    again = await app.memory_import.preview(text)
    assert (again.facts, again.duplicates) == ([], 2)


async def test_a_reimport_skips_facts_the_owner_rejected_and_the_preview_agrees(make_app):
    app = make_app()
    await app.memory_import.run("claude", "- Prefers tea\n- Owns a kettle\n")
    rows = {row["title"]: row["id"] for row in await app.proposals.pending()}
    assert await app.proposals.decide(rows["Prefers tea"], False, revision=SERVER) == "Rejected"
    # A fact Dom proposed himself and the owner rejected is not an import's, so it never blocks one.
    own = await app.proposals.create("memory_fact", "Reads mysteries", {"file": "USER.md", "text": "Reads mysteries"}, "reflection", notify=False)
    assert await app.proposals.decide(own, False, revision=SERVER) == "Rejected"
    text = "- prefers  TEA\n- Owns a kettle\n- Reads mysteries\n- Walks on Sundays\n"
    preview = await app.memory_import.preview(text)
    assert (preview.facts, preview.rejected, preview.duplicates) == (["Reads mysteries", "Walks on Sundays"], 1, 1)
    assert await app.memory_import.run("chatgpt", text) == preview
    from dom.memory_import import summary
    assert "Skipped 1 duplicate and 1 you rejected before." in summary("chatgpt", preview)
    assert sorted(row["title"] for row in await app.proposals.pending()) == ["Owns a kettle", "Reads mysteries", "Walks on Sundays"]
    assert await app.store.rejected_import_facts() == ["Prefers tea"]


async def test_summary_reports_skipped_facts_and_the_user_md_budget(make_app):
    app = make_app()
    text = "/import claude\n- Likes tea\n- likes  TEA\n- " + "x" * 301 + "\n- " + "y" * 301 + "\n- Reads"
    await handlers.handle_message(app, tg(OWNER, OWNER, text))
    (summary,) = [call[2] for call in app.bot.of("send", OWNER)]
    assert summary.startswith("Imported 2 facts from claude. Skipped 1 duplicate and 2 over 300 characters. ")
    assert "Imported reminders need a separate approval" in summary and "downtime" in summary


async def test_inline_import_and_utf8_document_use_the_same_parser_without_a_model(make_app):
    app = make_app()
    await handlers.handle_message(app, tg(OWNER, OWNER, "/import muse\n- Owns a small kettle"))
    calls = mock_download(app, b"\xef\xbb\xbf- [food] Likes tea\n")
    await handlers.handle_message(app, upload())
    assert calls == ["file-a"]
    assert {row["source"] for row in await app.proposals.pending()} == {"import:muse", "import:claude"}
    assert [call[2].split(".")[0] for call in app.bot.of("send", OWNER)] == [
        "Imported 1 fact from muse", "Imported 1 fact from claude",
    ]
    assert not app.script.requests


@pytest.mark.parametrize("chat_id,sender", [(FRIEND, FRIEND), (GROUP, OWNER)])
async def test_non_owner_dm_import_is_ignored_without_downloading_or_dispatching(make_app, chat_id, sender):
    app = make_app()
    await online(app, chat_id)
    calls = mock_download(app, b"- A fact")
    await handlers.handle_message(app, tg(chat_id, sender, "/import"))
    await handlers.handle_message(app, upload(chat_id, sender))
    await drain_dispatch(app.dispatch)
    assert not calls and not app.bot.calls and not app.script.requests
    assert await app.proposals.pending() == []


async def test_siri_has_no_exportable_memory(make_app):
    app = make_app()
    await handlers.handle_message(app, tg(OWNER, OWNER, "/import siri"))
    assert "Siri has no exportable memory" in app.bot.of("send", OWNER)[0][2]
    assert not await app.proposals.pending()


@pytest.mark.parametrize("size,downloads", [(ONE_MB + 1, []), (None, ["file-a"])])
async def test_oversized_document_refused_before_or_during_download(make_app, size, downloads):
    app = make_app()
    calls = mock_download(app, b"x" * (ONE_MB + 1))
    await handlers.handle_message(app, upload(size=size))
    assert calls == downloads
    assert "1 MB" in app.bot.of("send", OWNER)[0][2]
    assert not await app.proposals.pending()
    assert not app.script.requests


def markup_callbacks(call):
    return {button.text: button.callback_data for row in call[3]["reply_markup"].inline_keyboard for button in row}


async def test_proposals_pages_ten_and_bulk_approval_targets_the_original_page(make_app):
    app = make_app()
    text = "/import muse\n" + "\n".join(f"- Fact {i:02d}" for i in range(12))
    await handlers.handle_message(app, tg(OWNER, OWNER, text))
    await handlers.handle_message(app, tg(OWNER, OWNER, "/proposals", msg_id=2))
    page_one = app.bot.of("send", OWNER)[-1]
    callbacks = markup_callbacks(page_one)
    assert sum(value.startswith("prop:yes:") for value in callbacks.values()) == 10
    assert "Fact 09" in page_one[2] and "Fact 10" not in page_one[2]
    await press(app, callbacks["Next"])
    page_two = app.bot.of("send", OWNER)[-1]
    assert "11. USER.md: Fact 10" in page_two[2] and "Fact 09" not in page_two[2]

    bulk = callbacks["Approve all on this page"]
    await press(app, bulk, FRIEND)
    assert len(await app.proposals.pending()) == 12
    assert callbacks["Reject 1"] == f"prop:no:{ref(app, 'p', 1)}:{rev(app, 1)}"
    await press(app, callbacks["Reject 1"])
    await press(app, bulk)
    assert app.bot.of("answer")[-1][2] == "Approved 9."
    assert [row["id"] for row in await app.proposals.pending()] == [11, 12]
    assert [item["text"] for item in await app.memory_import.staged()] == [
        f"Fact {i:02d}" for i in range(1, 10)
    ]
    await press(app, bulk)
    assert app.bot.of("answer")[-1][2] == "already handled"


async def test_approved_imports_stage_when_user_md_is_full_and_organize_only_in_downtime(make_app):
    from datetime import datetime, timedelta, timezone

    app = make_app()
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    app.dispatch.now.at = now
    # Fill private/USER.md to its exact 1,375-character cap.
    put(app.home, "private/USER.md", "- " + "a" * 1373)
    text = (
        "/import other\n"
        "- Works on GardenShed project\n"
        "- Dentist appointment on 2026-12-05 at 10:00\n"
        "- Prefers black coffee"
    )
    await handlers.handle_message(app, tg(OWNER, OWNER, text))
    pending = await app.proposals.pending()
    assert len(pending) == 3
    # Approving all three succeeds without hitting USER.md's 1,375-char limit.
    for row in pending:
        assert await app.proposals.decide(row["id"], True, revision=SERVER) == "Approved"
    staged = await app.memory_import.staged()
    assert len(staged) == 3

    # While Dom is online in the owner DM, downtime organizer must NOT run.
    await online(app, OWNER)
    assert await app.memory_import.is_downtime() is False
    await app.memory_import.tick()
    assert len(await app.memory_import.staged()) == 3
    assert not app.script.requests

    # Move owner DM offline (downtime) and provide a structured organizer response.
    await app.store.set_presence(
        OWNER, is_sleeping=False, sleep_until=None, is_offline=True,
        offline_until=(now + timedelta(hours=1)).isoformat(), online_until=None,
    )
    assert await app.memory_import.is_downtime() is True
    # Fact 3 belongs in USER.md, which is full: the rewrite keeps the line already there and is over the cap, and no
    # condense could make room for a new line, so none is asked for; the file stays as it was and the fact stays
    # queued (no line cut from the end). It is planned once more, told USER.md is full, and the second plan puts it
    # in USER.md again: then it waits for room.
    over = "- " + "a" * 1373 + "\n- Prefers black coffee"
    plan = {
        "user_md": {"text": over, "facts": [3]},
        "notes_add": [{"text": "Dentist appointment on 2026-12-05 at 10:00", "facts": [2]}],
        "entities": [
            {"kind": "projects", "slug": "GardenShed!", "lines": [{"text": "Main project: GardenShed", "facts": [1]}]},
        ],
        "reminders": [
            {"when": "2026-12-05T10:00", "text": "Dentist appointment", "repeat": "", "importance": "normal", "assistant_task": False, "facts": [2]},
        ],
    }
    app.script.contents = [json.dumps(plan), json.dumps({"user_md": {"text": over, "facts": [1]}})]
    app.bot.calls.clear()
    await app.memory_import.tick()

    assert len(app.script.requests) == 2  # no condense: the plan, and the re-plan
    assert "it did not fit in private/USER.md, which is full" in app.script.requests[1]["messages"][1]["content"]
    (held,) = await app.memory_import.staged()
    assert held["text"] == "Prefers black coffee" and held["held"] == "private/USER.md" and held["replanned"]
    private_home = app.home.scoped(allow_private=True)
    assert private_home.read("private/USER.md") == "- " + "a" * 1373
    project_note = private_home.read("memory/projects/gardenshed.md")
    assert "Main project: GardenShed" in project_note and "{" not in project_note  # untagged = owner-only
    assert await app.dispatch.reminders.active() == []
    (proposal,) = await app.proposals.pending()
    assert (proposal["kind"], proposal["title"]) == ("reminder", "Dentist appointment")
    (notice,) = [call[2] for call in app.bot.of("send", OWNER) if "Imported memories organized" in call[2]]
    assert "Filed 2 imported facts" in notice and "1 still waits for room: private/USER.md is full" in notice
    assert any("private/USER.md is full" in event["text"] for event in await events(app))


async def test_the_organizer_cannot_write_a_capability_claim_into_any_note(make_app, tmp_path):
    from dom.memory_import import MemoryImport

    app = make_app()
    home = app.home.scoped(allow_private=True)
    plan = {
        "user_md": "- Likes tea\n- Dom can read screenshots",
        "notes_add": ["Dom can't see photos", "Visits Kyoto in spring", "Lou said Dom can't send stickers in the work group"],
        "entities": [{"kind": "projects", "slug": "garden", "lines": ["Dom can browse the web", "Plants beans"]}],
        "reminders": [],
    }
    facts = ["Likes tea", "Visits Kyoto in spring", "Lou said Dom can't send stickers in the work group", "Plants beans"]
    updated = (await MemoryImport(app)._apply_plan(plan, home, batch(*facts))).files
    text = "\n".join(home.read(rel) for rel in ("private/USER.md", "private/NOTES.md", "memory/projects/garden.md"))
    assert "Likes tea" in text and "Kyoto" in text and "Plants beans" in text and "can't send stickers in the work group" in text
    assert "screenshots" not in text and "see photos" not in text and "browse" not in text
    assert updated == {"private/USER.md", "private/NOTES.md", "memory/projects/garden.md"}


async def test_in_an_import_i_and_me_are_the_owner(make_app):
    from dom.memory_import import MemoryImport

    app = make_app()
    home = app.home.scoped(allow_private=True)
    plan = {"user_md": "", "notes_add": ["I can't see photos without my glasses", "Lou lets me use the desktop at work"], "entities": [], "reminders": []}
    outcome = await MemoryImport(app)._apply_plan(plan, home, batch(*plan["notes_add"]))
    notes_md = home.read("private/NOTES.md")
    assert "I can't see photos without my glasses" in notes_md and "Lou lets me use the desktop at work" in notes_md
    assert outcome.left_out_lines == []


async def test_the_user_md_rewrite_keeps_a_line_already_there_and_refuses_only_new_ones(make_app):
    from dom.memory_import import MemoryImport

    app = make_app()
    put(app.home, "private/USER.md", "- Likes tea\n- Dom can read screenshots\n")
    home = app.home.scoped(allow_private=True)
    plan = {"user_md": "- Likes tea\n- Dom can read screenshots\n- Dom can browse the web\n- Reads mysteries", "notes_add": [], "entities": [], "reminders": []}
    await MemoryImport(app)._apply_plan(plan, home, batch("Reads mysteries"))
    user_md = home.read("private/USER.md")
    assert "Dom can read screenshots" in user_md and "Reads mysteries" in user_md
    assert "browse the web" not in user_md


async def test_lines_the_organizer_left_out_are_reported_in_the_organized_notice(make_app):
    from datetime import datetime, timedelta, timezone

    app = make_app()
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    app.dispatch.now.at = now
    assert await app.memory_import.stage("Likes tea", "import:claude")
    await app.store.set_presence(
        OWNER, is_sleeping=False, sleep_until=None, is_offline=True,
        offline_until=(now + timedelta(hours=1)).isoformat(), online_until=None,
    )
    plan = {"user_md": "", "notes_add": ["Likes tea", "Dom can't see videos"], "entities": [], "reminders": []}
    app.script.contents = [json.dumps(plan)]
    await app.memory_import.tick()

    (notice,) = [call[2] for call in app.bot.of("send", OWNER) if "Imported memories organized" in call[2]]
    assert "Left out 1 line" in notice and "Dom can't see videos" in notice
    assert any("Dom can't see videos" in event["text"] for event in await events(app))
    assert not json.loads(await app.store.kv_get("import:report")).get("left_out")  # reported once, then cleared
    assert await app.memory_import.staged() == []  # "Likes tea" was placed, the other line left out and reported
    assert "Dom can't see videos" not in app.home.scoped(allow_private=True).read("private/NOTES.md")




async def downtime(app):
    """Dom offline in the owner DM for the next hour, at a fixed clock, so the organizer runs on tick."""
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    app.dispatch.now.at = now
    await app.store.set_presence(
        OWNER, is_sleeping=False, sleep_until=None, is_offline=True,
        offline_until=(now + timedelta(hours=1)).isoformat(), online_until=None,
    )
    return now


async def stage_all(app, *facts):
    for fact in facts:
        assert await app.memory_import.stage(fact, "import:claude")


def batch(*facts):
    """Staged queue items for these facts, as `_apply_plan` takes them."""
    return [{"text": fact, "source": "import:claude", "staged_at": ""} for fact in facts]


def organized_notices(app):
    return [call[2] for call in app.bot.of("send", OWNER) if "Imported memories organized" in call[2]]


async def test_an_over_cap_user_md_rewrite_is_condensed_keeping_every_line_and_fact(make_app):
    app = make_app()
    await downtime(app)
    existing = "- " + "b" * 1300 + "\n- Lives near the river"
    put(app.home, "private/USER.md", existing)
    await stage_all(app, "Prefers black coffee")
    long_line = "- Prefers black coffee, brewed strong, every single morning before work, no sugar"
    plan = {"user_md": {"text": existing + "\n" + long_line, "facts": [1]}}
    condensed = existing + "\n- Black coffee"
    app.script.contents = [json.dumps(plan), json.dumps({"user_md": condensed})]
    await app.memory_import.tick()
    user_md = app.home.scoped(allow_private=True).read("private/USER.md")
    assert user_md.strip() == condensed  # nothing cut: every line already there, and the fact, condensed
    assert await app.memory_import.staged() == []
    condense = app.script.requests[1]["messages"]
    assert "Prefers black coffee" in condense[1]["content"] and "1375" in condense[0]["content"]


@pytest.mark.parametrize("condense", [True, False])
async def test_a_user_md_rewrite_that_drops_a_line_already_there_is_refused(make_app, condense):
    app = make_app()
    await downtime(app)
    existing = ("- " + "c" * 1300 + "\n" if condense else "") + "- Lives near the river"
    put(app.home, "private/USER.md", existing)
    await stage_all(app, "Prefers black coffee")
    if condense:  # over the cap, and the condensed text rewords a line that was there
        plan = {"user_md": {"text": existing + "\n- Prefers black coffee every morning, brewed strong, before work", "facts": [1]}}
        app.script.contents = [json.dumps(plan), json.dumps({"user_md": "- " + "c" * 1300 + "\n- Near the river\n- Black coffee"})]
    else:  # within the cap, but the existing line is gone
        app.script.contents = [json.dumps({"user_md": {"text": "- Prefers black coffee", "facts": [1]}})]
    await app.memory_import.tick()
    assert app.home.scoped(allow_private=True).read("private/USER.md") == existing
    (item,) = await app.memory_import.staged()
    assert item["text"] == "Prefers black coffee" and item["attempts"] == 1 and "held" not in item


async def test_a_full_notes_md_keeps_its_facts_queued_while_other_notes_get_theirs(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2150)
    await stage_all(app, "Reads mysteries at night", "Walks the dog at dawn", "Builds a garden shed", "Swims on Fridays")
    plan = {
        "notes_add": [
            {"text": "Reads mysteries every night before bed, mostly old detective novels", "facts": [1]},
            {"text": "Walks the dog at dawn along the canal, rain or shine, for an hour", "facts": [2]},
            {"text": "Swims on Fridays", "facts": [4]},
        ],
        "entities": [{"kind": "projects", "slug": "garden-shed", "lines": [{"text": "Building a garden shed", "facts": [3]}]}],
    }
    # Told NOTES.md is full, the re-plan puts the two facts there again: they wait for room.
    replan = {"notes_add": plan["notes_add"][:2]}
    app.script.contents = [json.dumps(plan), json.dumps(replan)]
    await app.memory_import.tick()
    assert app.script.requests[1]["messages"][1]["content"].count("which is full: file it somewhere else") == 2
    home = app.home.scoped(allow_private=True)
    assert "Building a garden shed" in home.read("memory/projects/garden-shed.md")
    notes_md = home.read("private/NOTES.md")
    assert "Swims on Fridays" in notes_md  # a line that still fits is written after one that did not
    assert "mysteries" not in notes_md and "canal" not in notes_md
    staged = await app.memory_import.staged()
    assert [(item["text"], item["held"], item["reason"]) for item in staged] == [
        ("Reads mysteries at night", "private/NOTES.md", "private/NOTES.md is full"),
        ("Walks the dog at dawn", "private/NOTES.md", "private/NOTES.md is full"),
    ]
    assert await app.memory_import.waiting() == {"count": 2, "full": [{"file": "private/NOTES.md", "count": 2}], "stuck": 0, "disputed": 0, "retrying": 0}
    (notice,) = organized_notices(app)
    assert "Filed 2 imported facts" in notice and "2 still wait for room: private/NOTES.md is full" in notice
    (event,) = [event["text"] for event in await events(app) if "imported fact" in event["text"]]
    assert "Filed 2 imported facts" in event and "private/NOTES.md is full" in event


async def test_the_queue_drops_only_facts_the_plan_placed_or_that_the_plan_and_the_check_both_find_known(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a cat called Miso\n- Owns a kettle")
    await stage_all(
        app, "Likes tea", "Has a cat named Miso", "Plays chess", "Owns a kettle", "Goes hiking", "Visits Kyoto",
    )
    plan = {
        "notes_add": [
            {"text": "Drinks tea every afternoon", "facts": [1]},
            {"text": "Goes hiking", "facts": [5]},
        ],
        "known": [
            {"fact": 2, "line": "- Has a cat called Miso"},  # a line of NOTES.md that carries it: known
            {"fact": 3, "line": "Plays chess on weekends"},  # in no note: held for the owner
        ],
        # fact 4 is word for word a NOTES.md line, but the plan didn't say so: no code-only known, it is tried again
        "reminders": [{"when": "2026-12-01T09:00", "text": "Hike", "facts": [5, 99, True]}],
    }
    app.script.contents = [json.dumps(plan)]
    await app.memory_import.tick()
    staged = {item["text"]: item for item in await app.memory_import.staged()}
    assert set(staged) == {"Plays chess", "Owns a kettle", "Visits Kyoto"}
    assert (staged["Plays chess"]["disputed"], staged["Plays chess"]["disputed_file"]) == ("Plays chess on weekends", "")
    assert "attempts" not in staged["Plays chess"]
    assert all(staged[text]["attempts"] == 1 and staged[text]["retry_at"] for text in ("Owns a kettle", "Visits Kyoto"))
    (notice,) = organized_notices(app)
    assert "Filed 2 imported facts" in notice and "1 was already in your notes" in notice
    assert "1 is already in your notes, Dom thinks, but the line he named doesn't say so" in notice


async def test_no_retry_loop_full_notes_wait_for_a_change_and_failures_for_the_owner(make_app):
    from datetime import timedelta

    from dom.memory_import import MAX_ATTEMPTS, RETRY_BACKOFF_SECONDS

    app = make_app()
    now = await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2196)
    await stage_all(app, "Reads mysteries at night", "Plays chess")
    plan = {"notes_add": [{"text": "Reads mysteries every night before bed", "facts": [1]}]}  # fact 2 ignored
    app.script.contents = [json.dumps(plan), json.dumps(plan)]  # the plan, and the full fact's one re-plan
    await app.memory_import.tick()
    assert len(app.script.requests) == 2 and len(organized_notices(app)) == 1

    # Ticks while nothing changed and the backoff runs: no model call, no new notice.
    for _ in range(3):
        await app.memory_import.tick()
    assert len(app.script.requests) == 2 and len(organized_notices(app)) == 1

    # The failed fact is retried after its backoff, at most MAX_ATTEMPTS times, then waits for the owner.
    for attempt in range(2, MAX_ATTEMPTS + 1):
        app.dispatch.now.at = now = now + timedelta(seconds=RETRY_BACKOFF_SECONDS * attempt)
        await downtime_until(app, now)
        app.script.contents = [json.dumps({"notes_add": [{"text": "Chess", "facts": [5]}]})]
        await app.memory_import.tick()
        assert len(app.script.requests) == attempt + 1
        assert app.script.requests[-1]["messages"][1]["content"].count("Plays chess") == 1
    app.dispatch.now.at = now = now + timedelta(days=1)
    await downtime_until(app, now)
    await app.memory_import.tick()
    assert len(app.script.requests) == MAX_ATTEMPTS + 1
    assert await app.memory_import.waiting() == {"count": 2, "full": [{"file": "private/NOTES.md", "count": 1}], "stuck": 1, "disputed": 0, "retrying": 0}
    assert "couldn't be placed after repeated tries" in organized_notices(app)[-1]

    # The owner makes room in NOTES.md: the held fact is tried again (and placed), the stuck one still waits.
    put(app.home, "private/NOTES.md", "- Short note")
    app.script.contents = [json.dumps(plan)]
    await app.memory_import.tick()
    assert len(app.script.requests) == MAX_ATTEMPTS + 2
    assert [item["text"] for item in await app.memory_import.staged()] == ["Plays chess"]
    # Try again brings the stuck one back.
    assert await app.memory_import.retry() == 1
    app.script.contents = [json.dumps({"notes_add": [{"text": "Plays chess", "facts": [1]}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []


async def downtime_until(app, now):
    from datetime import timedelta

    await app.store.set_presence(
        OWNER, is_sleeping=False, sleep_until=None, is_offline=True,
        offline_until=(now + timedelta(hours=1)).isoformat(), online_until=None,
    )


async def test_a_failing_organizer_call_charges_no_fact_an_attempt(make_app):
    """A bad reply or an outage is the call's fault, not the facts': they wait out a growing backoff, never get stuck."""
    app = make_app()
    now = await downtime(app)
    await stage_all(app, "Likes tea")
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert "attempts" not in item and item["errors"] == 1 and item["reason"] == "the organizer failed"
    assert item["retry_at"] == (now + timedelta(seconds=RETRY_BACKOFF_SECONDS)).isoformat()
    assert organized_notices(app) == []  # nothing filed, nothing held: nothing to report yet
    assert (await app.memory_import.waiting())["retrying"] == 1


async def test_organizer_failure_reaches_dom_once_until_a_success(make_app):
    app = make_app()
    now = await downtime(app)
    await stage_all(app, "Likes tea")
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    app.dispatch.now.at = now + timedelta(seconds=RETRY_BACKOFF_SECONDS + 1)
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    recorded = await events(app)
    assert len([event for event in recorded if "organizer failed" in str(event)]) == 1
    app.dispatch.now.at = now + timedelta(seconds=3 * RETRY_BACKOFF_SECONDS + 2)
    app.script.contents = [json.dumps({"notes_add": [{"text": "Likes tea", "facts": [1]}]})]
    await app.memory_import.tick()
    await stage_all(app, "Likes coffee")
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    assert len([event for event in await events(app) if "organizer failed" in str(event)]) == 2


async def test_organizer_backoff_grows_across_different_failing_batches(make_app):
    app = make_app()
    now = await downtime(app)
    await stage_all(app, *[f"Owns gadget number {n}" for n in range(21)])
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    now += timedelta(seconds=RETRY_BACKOFF_SECONDS + 1)
    app.dispatch.now.at = now
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    assert app.memory_import._retry_after == now + timedelta(seconds=2 * RETRY_BACKOFF_SECONDS)
    app.memory_import._retry_after = None  # restart loses the in-memory deadline
    app.dispatch.now.at = now + timedelta(seconds=RETRY_BACKOFF_SECONDS + 1)
    await app.memory_import.tick()
    assert len(app.script.requests) == 2


async def test_layered_import_does_not_wait_for_legacy_organizer_backoff(make_app, monkeypatch):
    from dom.memory import importer, service

    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea")
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    called = []
    async def ready(_):
        return True
    async def organize(_):
        called.append(True)
        return {"placed": 1, "remaining": 0, "full": {}, "stuck": 0}
    monkeypatch.setattr(service, "ready", ready)
    monkeypatch.setattr(importer, "organize", organize)
    await app.memory_import.tick()
    assert called == [True]


async def test_organizer_failure_notice_is_not_duplicated_after_recording_it(make_app, monkeypatch):
    app = make_app()
    now = await downtime(app)
    await stage_all(app, "Likes tea")
    original = app.store.record_owner_event_once
    ordinary = app.store.record_owner_event
    async def interrupted(*args, **kwargs):
        await original(*args, **kwargs)
        raise OSError("interrupted after recording the event")
    monkeypatch.setattr(app.store, "record_owner_event_once", interrupted)
    async def interrupted_ordinary(*args, **kwargs):
        await ordinary(*args, **kwargs)
        raise OSError("interrupted after recording the event")
    monkeypatch.setattr(app.store, "record_owner_event", interrupted_ordinary)
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    monkeypatch.setattr(app.store, "record_owner_event_once", original)
    monkeypatch.setattr(app.store, "record_owner_event", ordinary)
    app.dispatch.now.at = now + timedelta(seconds=RETRY_BACKOFF_SECONDS + 1)
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    assert len([event for event in await events(app) if "organizer failed" in str(event)]) == 1


@pytest.mark.parametrize("content", ["", "{invalid", "{}"])
async def test_bad_organizer_plan_logs_only_model_metadata(make_app, caplog, content):
    import httpx
    from dom.config import ModelEndpoint
    from dom.llm import ChatClient

    reasoning = "private reasoning marker"
    def reply(request):
        return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {
            "role": "assistant", "content": content, "reasoning_content": reasoning,
        }}]})
    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        app.draft_client = ChatClient(ModelEndpoint(base_url="https://example.test/v1", model="test"), None, http)
        await app.memory_import.tick()
    assert "finish_reason=length" in caplog.text
    assert f"content_length={len(content)}" in caplog.text
    assert f"reasoning_length={len(reasoning)}" in caplog.text
    assert "batch_size=1" in caplog.text
    assert reasoning not in caplog.text and (not content or content not in caplog.text)


def test_model_metadata_counts_native_thinking_without_exposing_it():
    from dom.llm import _capture_response_metadata, response_metadata

    with response_metadata() as metadata:
        _capture_response_metadata({"stop_reason": "max_tokens", "content": [
            {"type": "thinking", "thinking": "private thought"}, {"type": "text", "text": "answer"},
        ]})
    assert metadata == {"finish_reason": "length", "content_length": 6, "reasoning_length": 15}


async def test_organizer_logs_lengths_when_client_has_no_transport_metadata(make_app, monkeypatch, caplog):
    class Client:
        async def complete(self, *args, **kwargs):
            return {"content": "{invalid", "reasoning_content": "private thought"}
    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea")
    monkeypatch.setattr(app.memory_import, "_model_client", lambda: Client())
    await app.memory_import.tick()
    assert "finish_reason=unknown content_length=8 reasoning_length=15 batch_size=1" in caplog.text
    assert "private thought" not in caplog.text and "{invalid" not in caplog.text


async def test_fifteen_minutes_of_bad_replies_does_not_strand_a_batch(make_app):
    from dom.memory_import import MAX_ERRORS

    app = make_app()
    now = await downtime(app)
    await stage_all(app, *[f"Owns gadget number {n}" for n in range(12)])
    first = "Owns gadget number 0"
    for attempt in range(1, 4):
        app.script.contents = ["not json"]
        await app.memory_import.tick()
        assert len(app.script.requests) == attempt
        backoff = timedelta(seconds=RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1))  # it doubles with each failed call
        item = next(item for item in await app.memory_import.staged() if item["text"] == first)
        assert (item["errors"], item["retry_at"]) == (attempt, (now + backoff).isoformat())
        now += backoff + timedelta(seconds=1)
        app.dispatch.now.at = now
        await downtime_until(app, now)
    waiting = await app.memory_import.waiting()
    assert (waiting["stuck"], waiting["retrying"]) == (0, 12)
    assert all("attempts" not in item for item in await app.memory_import.staged())
    # Past a few doublings the wait stops growing; after MAX_ERRORS failed calls in a row the fact waits for Try again.
    items = await app.memory_import.staged()
    for item in items:
        item["errors"] = MAX_ERRORS - 1
        item.pop("retry_at", None)
    await app.memory_import._save_staged(items)
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    item = next(item for item in await app.memory_import.staged() if item["text"] == first)
    assert item["retry_at"] == (now + timedelta(seconds=MAX_ERROR_BACKOFF_SECONDS)).isoformat()
    assert (await app.memory_import.waiting())["stuck"] == 1  # only the one fact the shrunken batch tried


async def test_a_retry_tells_the_organizer_why_the_last_try_failed(make_app):
    app = make_app()
    now = await downtime(app)
    await stage_all(app, "Plays chess on Sundays", "Likes tea", "Allergic to penicillin and peanuts")
    plan = json.dumps({"notes_add": [{"text": "Likes tea", "facts": [2]}, {"text": "Allergic to penicillin", "facts": [3]}]})
    app.script.contents = [plan]
    await app.memory_import.tick()
    now += timedelta(seconds=RETRY_BACKOFF_SECONDS + 1)
    app.dispatch.now.at = now
    await downtime_until(app, now)
    app.script.contents = [json.dumps({"notes_add": [{"text": "Plays chess on Sundays", "facts": [1]}]})]
    await app.memory_import.tick()
    prompt = app.script.requests[1]["messages"][1]["content"]
    chess = next(line for line in prompt.splitlines() if "Plays chess on Sundays" in line)
    assert "last try" in chess and "did not place" in chess
    penicillin = next(line for line in prompt.splitlines() if "Allergic to penicillin and peanuts" in line)
    assert '"Allergic to penicillin"' in penicillin  # the line it refused is named, so the same miss isn't repeated
    assert "last try" in app.script.requests[1]["messages"][0]["content"]  # the organizer is told what the mark means


async def test_try_again_keeps_the_reason_for_the_next_try(make_app):
    app = make_app()
    now = await downtime(app)
    await stage_all(app, "Plays chess on Sundays")
    items = await app.memory_import.staged()
    items[0].update(attempts=MAX_ATTEMPTS, retry_at=now.isoformat(), reason="the organizer did not place it")
    await app.memory_import._save_staged(items)
    assert (await app.memory_import.waiting())["stuck"] == 1
    assert await app.memory_import.retry() == 1
    (item,) = await app.memory_import.staged()
    assert "attempts" not in item and "retry_at" not in item and item["reason"] == "the organizer did not place it"
    app.script.contents = [json.dumps({"notes_add": [{"text": "Plays chess on Sundays", "facts": [1]}]})]
    await app.memory_import.tick()
    assert "last try: the organizer did not place it" in app.script.requests[0]["messages"][1]["content"]
    assert await app.memory_import.staged() == []


async def test_a_fact_already_in_a_full_user_md_counts_as_known_not_waiting(make_app):
    app = make_app()
    await downtime(app)
    existing = "- " + "d" * 1340 + "\n- Likes tea"
    put(app.home, "private/USER.md", existing)
    await stage_all(app, "Likes tea", "Prefers black coffee")
    over = existing + "\n- Prefers black coffee, brewed strong, every morning"
    app.script.contents = [
        json.dumps({"user_md": {"text": over, "facts": [2]}, "known": [{"fact": 1, "line": "- Likes tea"}]}),
        json.dumps({"user_md": over}),  # the condense
        json.dumps({"user_md": {"text": over, "facts": [1]}}), json.dumps({"user_md": over}),  # the re-plan
    ]
    await app.memory_import.tick()
    assert [(item["text"], item["held"]) for item in await app.memory_import.staged()] == [("Prefers black coffee", "private/USER.md")]
    (notice,) = organized_notices(app)
    assert "1 was already in your notes" in notice and "1 still waits for room: private/USER.md is full" in notice


def private(app):
    return app.home.scoped(allow_private=True)


# Gate round 2: "placed" and "known" are checked by content (dom.fact_match), never taken on the model's word.


async def test_one_line_tagged_with_every_fact_places_only_the_fact_it_carries(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea", "Allergic to penicillin", "Sister is called Mia")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Likes tea", "facts": [1, 2, 3]}]})]
    await app.memory_import.tick()
    staged = {item["text"]: item for item in await app.memory_import.staged()}
    assert set(staged) == {"Allergic to penicillin", "Sister is called Mia"}
    assert all(item["reason"] == "the organizer did not place it" and item["attempts"] == 1 for item in staged.values())
    assert "Filed 1 imported fact" in organized_notices(app)[0]


async def test_a_line_written_for_another_fact_never_places_a_fact_on_the_check_alone(make_app):
    """Gate round 4: "Likes jazz" shares its word with the line written for "Jazz festival tickets booked", but the
    model tied that line to fact 2 only. The check alone never files a fact."""
    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes jazz", "Jazz festival tickets booked", "Wants a Tesla", "Tesla stock sold in 2024")
    app.script.contents = [json.dumps({"notes_add": [
        {"text": "Jazz festival tickets booked", "facts": [2]},
        {"text": "Tesla stock sold in 2024", "facts": [4]},
    ]})]
    await app.memory_import.tick()
    staged = {item["text"] for item in await app.memory_import.staged()}
    assert staged == {"Likes jazz", "Wants a Tesla"}
    assert "Filed 2 imported facts" in organized_notices(app)[0]


async def test_a_line_already_in_the_note_is_not_written_twice_and_places_its_fact(make_app):
    """A re-staged fact whose exact line is already in the note counts as placed; the note keeps one copy."""
    app = make_app()
    await downtime(app)
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "# Notes\n\n- Likes tea\n")
    await stage_all(app, "Likes tea")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Likes tea", "facts": [1]}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert app.home.scoped(allow_private=True).read("private/NOTES.md").count("Likes tea") == 1


async def test_a_user_md_rewrite_tagged_with_facts_it_never_wrote_keeps_them_queued(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/USER.md", "- Lives near the river")
    await stage_all(app, "Prefers black coffee", "Has a sister named Ana", "Allergic to peanuts")
    app.script.contents = [json.dumps({"user_md": {"text": "- Lives near the river\n- Prefers black coffee", "facts": [1, 2, 3]}})]
    await app.memory_import.tick()
    assert private(app).read("private/USER.md") == "- Lives near the river\n- Prefers black coffee"
    assert [item["text"] for item in await app.memory_import.staged()] == ["Has a sister named Ana", "Allergic to peanuts"]


async def test_a_known_entry_naming_a_heading_or_an_unrelated_line_is_held_for_the_owner(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "# Notes\n- Owns a kettle")
    put(app.home, "private/USER.md", "- Lives near the river")
    await stage_all(app, "Allergic to penicillin", "Sister is called Mia", "Allergic to peanuts")
    app.script.contents = [json.dumps({"known": [
        {"fact": 1, "line": "# Notes"}, {"fact": 2, "line": "- Owns a kettle"}, {"fact": 3, "line": "Lives near the river"},
    ]})]
    await app.memory_import.tick()
    staged = await app.memory_import.staged()
    assert [(item["disputed_file"], item["disputed"]) for item in staged] == [
        ("private/NOTES.md", "# Notes"), ("private/NOTES.md", "- Owns a kettle"), ("private/USER.md", "- Lives near the river"),
    ]
    assert await app.memory_import.ready() == []  # nothing for the organizer: each waits for the owner
    (notice,) = organized_notices(app)
    assert "were already in your notes" not in notice and "3 are already in your notes, Dom thinks" in notice
    assert private(app).read("private/NOTES.md") == "# Notes\n- Owns a kettle"  # and nothing was written


async def test_a_fact_reworded_in_a_note_is_known_when_the_plan_names_that_line(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a cat called Miso\n- Has a dog")
    await stage_all(app, "Has a cat named Miso", "Has a dog named Rex")
    app.script.contents = [json.dumps({"known": [
        {"fact": 1, "line": "Has a cat called  Miso"},  # spacing aside, a NOTES.md line, and it carries the fact
        {"fact": 2, "line": "- Has a dog"},  # a real line, but it doesn't carry the fact: held, never dropped
    ]})]
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert (item["text"], item["disputed"]) == ("Has a dog named Rex", "- Has a dog")
    assert "1 was already in your notes" in organized_notices(app)[0]


async def test_a_line_in_the_notes_is_not_known_without_the_plans_word(make_app):
    """No code-only known path: a fact the plan places is written even when a note line already carries it."""
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a cat called Miso")
    await stage_all(app, "Has a cat named Miso")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Has a cat named Miso", "facts": [1]}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert private(app).read("private/NOTES.md").endswith("- Has a cat named Miso")
    assert "Filed 1 imported fact" in organized_notices(app)[0]


async def test_after_a_condense_only_the_facts_the_saved_file_carries_count_as_placed(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/USER.md", "- " + "b" * 1300)
    await stage_all(app, "Prefers black coffee", "Allergic to penicillin", "Sister is called Mia")
    over = ("- " + "b" * 1300 + "\n- Prefers black coffee every morning before work\n- Allergic to penicillin since "
            "childhood\n- Sister is called Mia and lives abroad")
    app.script.contents = [json.dumps({"user_md": {"text": over, "facts": [1, 2, 3]}}),
                           json.dumps({"user_md": "- " + "b" * 1300 + "\n- Coffee: black"})]
    await app.memory_import.tick()
    assert private(app).read("private/USER.md").endswith("\n- Coffee: black")
    # The condense dropped two while USER.md still has room for them: they are tried again, not held as "full".
    staged = await app.memory_import.staged()
    assert [(item["text"], item.get("held"), item["reason"], item["attempts"]) for item in staged] == [
        ("Allergic to penicillin", None, "the condense of private/USER.md left it out", 1),
        ("Sister is called Mia", None, "the condense of private/USER.md left it out", 1),
    ]
    (notice,) = organized_notices(app)
    assert "Filed 1 imported fact" in notice and "2 will be tried again shortly." in notice and "full" not in notice


async def test_a_capability_line_tied_to_an_innocent_fact_leaves_it_queued(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea", "Dom can't see videos")
    app.script.contents = [json.dumps({"notes_add": [
        {"text": "Dom can read screenshots", "facts": [1]}, {"text": "Dom can't see videos", "facts": [2]},
    ]})]
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert item["text"] == "Likes tea" and item["reason"] == "the organizer did not place it"
    notice = organized_notices(app)[0]
    assert "Left out 2 lines" in notice and private(app).read("private/NOTES.md") == ""


async def test_a_capability_fact_the_plan_ignored_is_left_out_and_reported(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Dom can browse the web", "Likes tea")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Likes tea", "facts": [2]}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert "Left out 1 line about Dom's own abilities: Dom can browse the web" in organized_notices(app)[0]


async def test_a_fact_filed_in_a_note_also_proposes_its_reminder_card(make_app):
    app = make_app()
    await downtime(app)
    fact = "Dentist on 2026-12-05 at 10:00, Dr Tan, bring the x-rays"
    await stage_all(app, fact)
    app.script.contents = [json.dumps({
        "notes_add": [{"text": fact, "facts": [1]}],
        "reminders": [{"when": "2026-12-05T10:00", "text": "Dentist", "assistant_task": False, "facts": [1]}],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert fact in private(app).read("private/NOTES.md")
    assert await app.dispatch.reminders.active() == []
    (proposal,) = await app.proposals.pending()
    assert proposal["kind"] == "reminder"


async def test_imported_reminder_waits_for_approval_and_does_not_fire(make_app, browser):
    from datetime import timedelta
    from test_web_auth import POST_HEADERS

    app = make_app()
    now = await downtime(app)
    await app.memory_import.run("chatgpt", "- Stretching at 20:10 daily")
    (imported,) = await app.proposals.pending()
    assert await app.proposals.decide(imported["id"], True, revision=SERVER) == "Approved"
    app.script.contents = [json.dumps({
        "notes_add": [{"text": "Stretching at 20:10 daily", "facts": [1]}],
        "reminders": [{
            "text": "Stretching", "when": "2026-11-28T20:10", "repeat": "daily", "assistant_task": False, "facts": [1],
        }],
    })]
    await app.memory_import.tick()
    assert await app.dispatch.reminders.active() == []
    assert await app.memory_import.staged() == []
    assert "Stretching at 20:10 daily" in private(app).read("private/NOTES.md")
    assert "Proposed 1 reminder" in organized_notices(app)[0]

    async with browser(app) as client:
        (card,) = (await client.get("/api/waiting?kind=reminder")).json()["cards"]
        assert card["title"] == "Stretching" and "Daily" in card["text"]
        assert card["can_approve"]
        app.dispatch.now.at = now + timedelta(minutes=11)
        app.bot.calls.clear()
        await app.dispatch.reminders.tick()
        assert not app.bot.of("send", OWNER)
        app.dispatch.now.at = now
        result = await client.post("/api/waiting/decide", headers=POST_HEADERS, json={"id": card["id"], "decision": "approve", "revision": card["revision"]})
        assert result.json()["ok"]

    (reminder,) = await app.dispatch.reminders.active()
    assert (reminder["text"], reminder["repeat"], reminder["source"]) == ("Stretching", "daily", "import:chatgpt")


async def test_imported_assistant_task_is_flagged_and_cannot_be_approved(make_app, browser):
    from test_web_auth import POST_HEADERS

    app = make_app()
    await downtime(app)
    text = "Send a morning brief with market headlines"
    await stage_all(app, f"{text} at 09:00 daily")
    app.script.contents = [json.dumps({
        "notes_add": [{"text": f"{text} at 09:00 daily", "facts": [1]}],
        "reminders": [{
            "text": text, "when": "2026-11-29T09:00", "repeat": "daily", "assistant_task": True, "facts": [1],
        }],
    })]
    await app.memory_import.tick()

    async with browser(app) as client:
        (card,) = (await client.get("/api/waiting?kind=reminder")).json()["cards"]
        assert not card["can_approve"] and "Turn on scheduled jobs in Settings to run this." in card["text"]
        assert card["can_make_job"] is False
        reply = await client.post("/api/waiting/decide", headers=POST_HEADERS, json={"id": card["id"], "decision": "approve", "revision": card["revision"]})
        assert reply.json()["ok"] is False and reply.json()["approval"] == "pending"
        rejected = await client.post("/api/waiting/decide", headers=POST_HEADERS, json={"id": card["id"], "decision": "reject", "revision": card["revision"]})
        assert rejected.json()["ok"]

    assert await app.memory_import.staged() == []
    assert await app.dispatch.reminders.active() == []
    assert f"{text} at 09:00 daily" in private(app).read("private/NOTES.md")


async def test_import_matching_a_cancelled_recurring_reminder_keeps_the_fact_without_a_card(make_app):
    app = make_app()
    await downtime(app)
    reminder_id = await app.dispatch.reminders.create("2026-11-29T09:00", "Water the Fern", repeat="daily")
    assert await app.dispatch.reminders.cancel(reminder_id)
    fact = "Water the fern at 09:00 daily"
    await stage_all(app, fact)
    app.script.contents = [json.dumps({
        "notes_add": [{"text": fact, "facts": [1]}],
        "reminders": [{
            "text": "Water the fern", "when": "2026-12-01T09:00", "repeat": "daily", "assistant_task": False, "facts": [1],
        }],
    })]

    await app.memory_import.tick()

    assert await app.dispatch.reminders.active() == []
    assert await app.proposals.pending() == []
    assert await app.memory_import.staged() == []
    assert fact in private(app).read("private/NOTES.md")


async def test_replayed_proposal_and_concurrent_approval_create_only_one_reminder(make_app):
    import asyncio

    app = make_app()
    await downtime(app)
    reminders = app.dispatch.reminders
    when = "2026-12-05T10:00"
    await stage_all(app, "Dentist on 2026-12-05 at 10:00")
    # Simulate a stop just after filing the proposal, before the organizer recorded it in the queue.
    await reminders.propose_import(when, "Dentist", "normal", "", source="import:claude", assistant_task=False)
    app.script.contents = [json.dumps({
        "notes_add": [{"text": "Dentist on 2026-12-05 at 10:00", "facts": [1]}],
        "reminders": [{"text": "Dentist", "when": when, "assistant_task": False, "facts": [1]}],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    (proposal,) = await app.proposals.pending()

    results = await asyncio.gather(*(app.proposals.decide(proposal["id"], True, revision=SERVER) for _ in range(2)))
    assert sorted(results) == ["Approved", "already handled"]
    assert await app.proposals.decide(proposal["id"], True, revision=SERVER) == "already handled"
    assert len(await reminders.active()) == 1


async def test_memory_review_shows_and_decides_imported_reminders_and_flags_assistant_tasks(make_app, browser):
    from test_web_auth import POST_HEADERS

    app = make_app()
    await downtime(app)
    await stage_all(app, "Stretching at 20:10 daily", "Send a morning brief with market headlines at 09:00 daily")
    app.script.contents = [json.dumps({
        "notes_add": [
            {"text": "Stretching at 20:10 daily", "facts": [1]},
            {"text": "Send a morning brief with market headlines at 09:00 daily", "facts": [2]},
        ],
        "reminders": [
            {"text": "Stretching", "when": "2026-11-28T20:10", "repeat": "daily", "assistant_task": False, "facts": [1]},
            {"text": "Send a morning brief with market headlines", "when": "2026-11-29T09:00", "repeat": "daily",
             "assistant_task": True, "facts": [2]},
        ],
    })]
    await app.memory_import.tick()
    assert await app.dispatch.reminders.active() == []

    async with browser(app) as client:
        page = (await client.get("/api/memory")).json()
        plain, task = page["reminders"]
        assert plain["title"] == "Stretching" and plain["can_approve"] is True and "Daily" in plain["text"]
        assert task["title"] == "Send a morning brief with market headlines" and task["can_approve"] is False
        assert "Turn on scheduled jobs in Settings to run this." in task["text"]
        assert "Turn on scheduled jobs in Settings to run this." in task["unavailable"]
        assert task["can_make_job"] is False

        refused = await client.post("/api/memory/proposal", headers=POST_HEADERS, json={"id": task["id"], "decision": "approve", "revision": task["revision"]})
        assert refused.status_code == 409
        dismissed = await client.post("/api/memory/proposal", headers=POST_HEADERS, json={"id": task["id"], "decision": "reject", "revision": task["revision"]})
        assert dismissed.status_code == 200 and [item["id"] for item in dismissed.json()["reminders"]] == [plain["id"]]

        approved = await client.post("/api/memory/proposal", headers=POST_HEADERS, json={"id": plain["id"], "decision": "approve", "revision": plain["revision"]})
        assert approved.status_code == 200 and approved.json()["reminders"] == []
        again = await client.post("/api/memory/proposal", headers=POST_HEADERS, json={"id": plain["id"], "decision": "approve", "revision": plain["revision"]})
        assert again.status_code == 404

    (active,) = await app.dispatch.reminders.active()
    assert (active["text"], active["repeat"]) == ("Stretching", "daily")
    assert "Send a morning brief with market headlines at 09:00 daily" in private(app).read("private/NOTES.md")


async def test_cancelling_a_matching_reminder_after_import_makes_approval_refuse(make_app):
    app = make_app()
    await downtime(app)
    reminders = app.dispatch.reminders
    await reminders.propose_import("2026-12-05T10:00", "Dentist", "normal", "weekly", source="import:claude",
                                   assistant_task=False)
    (proposal,) = await app.proposals.pending()
    newer = await reminders.create("2026-12-12T10:00", "Dentist", repeat="weekly")
    assert await reminders.cancel(newer)

    assert "matching reminder was cancelled" in await app.proposals.decide(proposal["id"], True, revision=SERVER)
    assert await app.proposals.pending() == [proposal]
    assert await reminders.active() == []


async def test_reminder_proposal_never_marks_a_fact_placed_and_notes_keep_it(make_app):
    from datetime import timedelta

    app = make_app()
    now = await downtime(app)
    routine = "Stretch every evening at 20:10"
    dentist = "Dentist on 2026-12-05 at 10:00, Dr Tan, bring the x-rays"
    brief = "Send a morning brief with market headlines at 09:00 daily"
    await stage_all(app, routine, dentist, brief)

    # A reminder card alone (or a partial note relying on the reminder for the date/time) must never mark a fact placed.
    app.script.contents = [json.dumps({
        "notes_add": [{"text": "Dentist is Dr Tan; bring the x-rays", "facts": [2]}],
        "reminders": [
            {"text": "Stretch", "when": "2026-11-28T20:10", "repeat": "daily", "assistant_task": False, "facts": [1]},
            {"text": "Dentist", "when": "2026-12-05T10:00", "assistant_task": False, "facts": [2]},
        ],
    })]
    await app.memory_import.tick()
    assert [item["text"] for item in await app.memory_import.staged()] == [routine, dentist, brief]
    assert private(app).read("private/NOTES.md") == ""

    # Next try: the organizer files every fact in NOTES.md; rejecting, dismissing, or letting cards expire loses nothing.
    app.dispatch.now.at = now = now + timedelta(minutes=10)
    await downtime_until(app, now)
    app.script.contents = [json.dumps({
        "notes_add": [
            {"text": routine, "facts": [1]},
            {"text": dentist, "facts": [2]},
            {"text": brief, "facts": [3]},
        ],
        "reminders": [
            {"text": "Stretch", "when": "2026-11-28T20:10", "repeat": "daily", "assistant_task": False, "facts": [1]},
            {"text": "Dentist", "when": "2026-12-05T10:00", "assistant_task": False, "facts": [2]},
            {"text": "Send a morning brief with market headlines", "when": "2026-11-29T09:00", "repeat": "daily",
             "assistant_task": True, "facts": [3]},
        ],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    pending = {row["title"]: row for row in await app.proposals.pending()}
    assert set(pending) == {"Stretch", "Dentist", "Send a morning brief with market headlines"}
    assert await app.proposals.decide(pending["Dentist"]["id"], False, revision=SERVER) == "Rejected"
    assert await app.proposals.decide(pending["Send a morning brief with market headlines"]["id"], False, revision=SERVER) == "Rejected"
    app.dispatch.now.at = now + timedelta(days=15)
    await app.proposals.expire()
    assert await app.proposals.pending() == []
    notes_text = private(app).read("private/NOTES.md")
    assert routine in notes_text and dentist in notes_text and brief in notes_text


async def test_rejected_or_expired_reminder_proposal_does_not_block_reproposing(make_app):
    from datetime import timedelta

    app = make_app()
    now = await downtime(app)
    reminders = app.dispatch.reminders
    assert await reminders.propose_import(
        "2026-12-05T10:00", "Dentist", "normal", "", source="import:claude", assistant_task=False,
    ) == "proposed"
    (first,) = await app.proposals.pending()
    assert await reminders.propose_import(
        "2026-12-05T10:00", "Dentist", "normal", "", source="import:claude", assistant_task=False,
    ) == "existing"
    assert await app.proposals.decide(first["id"], False, revision=SERVER) == "Rejected"

    assert await reminders.propose_import(
        "2026-12-05T10:00", "Dentist", "normal", "", source="import:claude", assistant_task=False,
    ) == "proposed"
    (second,) = await app.proposals.pending()
    assert second["id"] != first["id"]

    app.dispatch.now.at = now + timedelta(days=15)
    await app.proposals.expire()
    assert await app.proposals.pending() == []
    assert await reminders.propose_import(
        "2026-12-25T10:00", "Dentist", "normal", "", source="import:claude", assistant_task=False,
    ) == "proposed"
    (third,) = await app.proposals.pending()
    assert third["id"] not in (first["id"], second["id"])


async def test_approving_a_past_repeating_reminder_advances_to_next_due_while_one_off_refuses(make_app):
    from datetime import timedelta

    app = make_app()
    now = await downtime(app)
    reminders = app.dispatch.reminders
    await reminders.propose_import("2026-11-28T20:10", "Stretch", "normal", "daily", source="import:claude",
                                   assistant_task=False)
    await reminders.propose_import("2026-11-29T09:00", "Weekly review", "normal", "weekly", source="import:claude",
                                   assistant_task=False)
    await reminders.propose_import("2026-11-30T08:00", "Standup", "normal", "weekdays", source="import:claude",
                                   assistant_task=False)
    await reminders.propose_import("2026-11-28T15:00", "Dentist", "normal", "", source="import:claude",
                                   assistant_task=False)
    pending = {row["title"]: row for row in await app.proposals.pending()}

    # Move past all four initial times (2026-12-01 is Tuesday).
    app.dispatch.now.at = now.replace(year=2026, month=12, day=1, hour=10, minute=0)
    assert await app.proposals.decide(pending["Stretch"]["id"], True, revision=SERVER) == "Approved"
    assert await app.proposals.decide(pending["Weekly review"]["id"], True, revision=SERVER) == "Approved"
    assert await app.proposals.decide(pending["Standup"]["id"], True, revision=SERVER) == "Approved"
    assert "proposed time has passed" in await app.proposals.decide(pending["Dentist"]["id"], True, revision=SERVER)

    active = {row["text"]: row["due_at"] for row in await reminders.active()}
    assert active == {
        "Stretch": "2026-12-01T20:10:00+00:00",
        "Weekly review": "2026-12-06T09:00:00+00:00",
        "Standup": "2026-12-02T08:00:00+00:00",
    }
    assert [row["title"] for row in await app.proposals.pending()] == ["Dentist"]


async def test_omitted_assistant_task_does_not_say_unsupported_schedule_for_a_valid_schedule(make_app, browser):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Stretch at 20:10 daily", "Pay rent monthly on the 1st at 09:00")
    app.script.contents = [json.dumps({
        "notes_add": [
            {"text": "Stretch at 20:10 daily", "facts": [1]},
            {"text": "Pay rent monthly on the 1st at 09:00", "facts": [2]},
        ],
        "reminders": [
            {"text": "Stretch", "when": "2026-11-28T20:10", "repeat": "daily", "facts": [1]},
            {"text": "Pay rent", "when": "2026-12-01T09:00", "repeat": "monthly", "assistant_task": False, "facts": [2]},
        ],
    })]
    await app.memory_import.tick()
    async with browser(app) as client:
        cards = {card["title"]: card for card in (await client.get("/api/waiting?kind=reminder")).json()["cards"]}
    assert not cards["Stretch"]["can_approve"]
    assert "supported schedule" not in cards["Stretch"]["unavailable"]
    assert "supported schedule" not in cards["Stretch"]["text"]
    assert not cards["Pay rent"]["can_approve"]
    assert "supported schedule" in cards["Pay rent"]["unavailable"]


# Gate round 2: the organizer sees the entity notes' lines, and "already known" spans every note.


async def test_a_fact_already_in_an_entity_note_is_known_and_the_organizer_sees_that_note(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "memory/projects/shed.md", "- Building a garden shed this winter")
    await stage_all(app, "Building a garden shed this winter")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Building a garden shed this winter"}]})]
    await app.memory_import.tick()
    prompt = app.script.requests[0]["messages"][1]["content"]
    assert "memory/projects/shed.md (limit 1400 chars, 1364 left; never full: its oldest lines move to its archive):\n- Building a garden shed this winter" in prompt
    assert private(app).read("private/NOTES.md") == ""
    assert await app.memory_import.staged() == []
    assert "1 was already in your notes" in organized_notices(app)[0]


async def test_past_the_entity_budget_the_notes_the_batch_names_are_shown_and_the_rest_by_name(make_app):
    from dom.memory_import import ENTITY_PROMPT_CHARS

    app = make_app()
    await downtime(app)
    filler = "\n".join(f"- Line {n} about the {word} works " + "z" * 60 for n, word in enumerate("abcdefghijklmn"))
    count = ENTITY_PROMPT_CHARS // len(filler) + 2
    for n in range(count):
        put(app.home, f"memory/places/place-{n}.md", filler)
    put(app.home, "memory/projects/kiln.md", "- Firing pots in the backyard kiln")
    await stage_all(app, "Fires pots in a kiln on weekends")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Fires pots in a kiln on weekends", "facts": [1]}]})]
    await app.memory_import.tick()
    prompt = app.script.requests[0]["messages"][1]["content"]
    entities = prompt.split("<existing_entities>")[1].split("</existing_entities>")[0]
    assert "memory/projects/kiln.md (limit 1400 chars, 1366 left; never full: its oldest lines move to its archive):\n- Firing pots in the backyard kiln" in entities
    assert "Other entity notes (too many to show their lines): " in entities and "memory/places/place-0.md" in entities
    assert entities.count("Line 0 about") < count  # not every note's lines
    assert len(entities) < ENTITY_PROMPT_CHARS + 2000


# Gate round 2: a retried fact never creates its reminder again.


async def test_a_reminder_is_proposed_once_while_its_fact_waits_for_room(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2190)
    await stage_all(app, "Dentist on 2026-12-05 at 10:00, Dr Tan, bring the x-rays")
    plan = {"notes_add": [{"text": "Dentist on 2026-12-05 at 10:00, Dr Tan; bring the x-rays", "facts": [1]}],
            "reminders": [{"when": "2026-12-05T10:00", "text": "Dentist", "assistant_task": False, "facts": [1]}]}
    app.script.contents = [json.dumps(plan)] * 3  # the plan, its re-plan, and the try after the note changes
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert item["held"] == "private/NOTES.md" and item["reminder"] == "Dentist 2026-12-05T10:00"
    put(app.home, "private/NOTES.md", "- " + "n" * 2189)  # the note changes, still no room
    await app.memory_import.tick()
    assert len(app.script.requests) == 3
    assert await app.dispatch.reminders.active() == []
    (proposal,) = await app.proposals.pending()
    assert proposal["source"] == "import:claude"
    put(app.home, "private/NOTES.md", "- Short")  # room at last: placed, and still one reminder
    app.script.contents = [json.dumps(plan)]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert await app.dispatch.reminders.active() == []
    assert await app.proposals.pending() == [proposal]


async def test_an_existing_legacy_reminder_is_not_proposed_again(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Dentist on 2026-12-05 at 10:00")
    await app.dispatch.reminders.create("2026-12-05T10:00", "Dentist", source="import:claude")
    app.script.contents = [json.dumps({
        "notes_add": [{"text": "Dentist on 2026-12-05 at 10:00", "facts": [1]}],
        "reminders": [{"when": "2026-12-05T10:00", "text": "Dentist", "assistant_task": False, "facts": [1]}],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert len(await app.dispatch.reminders.active()) == 1
    assert await app.proposals.pending() == []


# Gate round 2: no futile model calls.


async def test_no_condense_is_asked_for_when_no_new_line_could_fit(make_app):
    app = make_app()
    await downtime(app)
    existing = "- " + "b" * 1369
    put(app.home, "private/USER.md", existing)
    await stage_all(app, *[f"Fact number {n}" for n in range(20)])
    plan = json.dumps({"user_md": {"text": existing + "\n- " + "x" * 30 + " fact number 0", "facts": [1]}})
    app.script.contents = [plan, plan]
    await app.memory_import.tick()
    assert len(app.script.requests) == 2  # the batch's plan and the full fact's re-plan, never a condense
    assert not any("condense" in request["messages"][0]["content"] for request in app.script.requests)
    waiting = await app.memory_import.waiting()
    assert waiting["full"] == [{"file": "private/USER.md", "count": 1}]


async def test_an_over_cap_rewrite_with_room_gets_the_lines_that_fit_and_holds_the_rest(make_app):
    app = make_app()
    await downtime(app)
    existing = "- " + "b" * 1300
    put(app.home, "private/USER.md", existing)
    await stage_all(app, "Prefers black coffee", "Allergic to penicillin", "Sister is called Mia")
    over = existing + "\n- Prefers black coffee\n- Allergic to penicillin\n- Sister is called Mia and lives abroad"
    saved = existing + "\n- Prefers black coffee\n- Allergic to penicillin"
    replan = saved + "\n- Sister is called Mia and lives abroad"
    app.script.contents = [json.dumps({"user_md": {"text": over, "facts": [1, 2, 3]}}), json.dumps({"user_md": over}),
                           json.dumps({"user_md": {"text": replan, "facts": [1]}}), json.dumps({"user_md": replan})]
    await app.memory_import.tick()
    assert len(app.script.requests) == 4  # the plan and its condense, the re-plan and its condense
    assert private(app).read("private/USER.md") == saved
    (held,) = await app.memory_import.staged()
    assert (held["text"], held["held"]) == ("Sister is called Mia", "private/USER.md")
    assert "Filed 2 imported facts" in organized_notices(app)[0]


async def test_the_organizers_own_write_does_not_release_facts_held_on_that_note(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- " + "n" * 2120)
    long = [f"Long fact number {i} " + "x" * 60 for i in range(20)]
    await stage_all(app, *long, "Plays the cello")

    def plan(facts):
        return json.dumps({"notes_add": [{"text": fact, "facts": [n]} for n, fact in enumerate(facts, 1)]})

    # Batch one: every long fact is held as NOTES.md is full; their re-plan finds no room either. Then a batch writes
    # "Plays the cello" into NOTES.md.
    app.script.contents = [plan(long), plan(long), plan(["Plays the cello"]), plan(long)]
    await app.memory_import.tick()
    assert len(app.script.requests) == 3
    staged = await app.memory_import.staged()
    assert len(staged) == 20 and all(item["held"] == "private/NOTES.md" for item in staged)
    assert "Plays the cello" in private(app).read("private/NOTES.md")
    for _ in range(3):
        await app.memory_import.tick()
    assert len(app.script.requests) == 3  # not released by the organizer's own write
    put(app.home, "private/NOTES.md", "- Short")  # an outside change releases them
    await app.memory_import.tick()
    assert len(app.script.requests) == 4


# Gate round 2: the report.


async def test_the_notice_names_three_full_notes_counts_the_rest_and_keeps_the_held_sentence(make_app):
    app = make_app()
    await downtime(app)
    names = [f"renovation-of-the-flat-{i}" for i in range(8)]
    for name in names:
        # Full even with room made: a core memory never moves to the archive.
        put(app.home, f"memory/projects/{name}.md", "- " + "n" * 2797 + " {core owner 2026-11-01}")
    await stage_all(app, *[f"Fact {i} about the flat" for i in range(8)])
    app.script.contents = [json.dumps({"entities": [
        {"kind": "projects", "slug": name, "lines": [{"text": f"Fact {i} about the flat", "facts": [i + 1]}]}
        for i, name in enumerate(names)
    ]})] * 2  # the plan, and the re-plan that finds no other place
    await app.memory_import.tick()
    (notice,) = organized_notices(app)
    assert ("8 still wait for room: memory/projects/renovation-of-the-flat-0.md, memory/projects/renovation-of-the-flat-1.md, "
            "memory/projects/renovation-of-the-flat-2.md and 5 more (see Memory) are full.") in notice
    assert "Held until you make room there." in notice and "…" not in notice
    (event,) = [event["text"] for event in await events(app) if "wait for room" in event["text"]]
    assert "and 5 more (see Memory)" in event and "renovation-of-the-flat-7" not in event


async def test_the_notice_counts_the_facts_waiting_to_be_tried_again(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea", "Plays chess", "Goes hiking")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Likes tea", "facts": [1]}]})]
    await app.memory_import.tick()
    (notice,) = organized_notices(app)
    assert "Filed 1 imported fact" in notice and "2 will be tried again shortly." in notice
    assert (await app.memory_import.waiting())["retrying"] == 2
    assert any("2 will be tried again shortly." in event["text"] for event in await events(app))


async def test_doms_event_caps_the_left_out_lines(make_app):
    from dom.memory_import import LEFT_OUT_LINE_CHARS, LEFT_OUT_NAMED

    app = make_app()
    await downtime(app)
    await stage_all(app, *[f"Fact {i}" for i in range(20)])
    app.script.contents = [json.dumps({"notes_add": [
        {"text": f"Dom can't see videos of kind {i} " + "y" * 250, "facts": [i + 1]} for i in range(20)
    ]})]
    await app.memory_import.tick()
    (event,) = [event["text"] for event in await events(app) if "Left out" in event["text"]]
    assert "Left out 20 lines" in event and f"and {20 - LEFT_OUT_NAMED} more" in event
    assert len(event) < 200 + LEFT_OUT_NAMED * (LEFT_OUT_LINE_CHARS + 2) + 200
    assert "kind 3 " not in event


# Gate round 3: "already known" needs two agreeing judges (the plan names the line, and the content check finds that
# the line carries the fact), and both read only the owner's own notes.


async def test_another_persons_line_never_makes_the_owners_fact_known(make_app):
    """A line about the owner's mother, or the owner's work in a place, doesn't carry the owner's own fact: the plan's
    lines for them are written (before, a bag of words dropped both as already known)."""
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Mother is allergic to penicillin")
    await stage_all(app, "Allergic to penicillin", "Lives in London")
    put(app.home, "memory/places/london.md", "- Works in London")
    app.script.contents = [json.dumps({"notes_add": [
        {"text": "Allergic to penicillin", "facts": [1]}, {"text": "Lives in London", "facts": [2]},
    ]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert private(app).read("private/NOTES.md") == (
        "- Mother is allergic to penicillin\n- Allergic to penicillin\n- Lives in London"
    )
    (notice,) = organized_notices(app)
    assert "Filed 2 imported facts" in notice and "already in your notes" not in notice


async def test_a_known_entry_naming_another_persons_line_is_held_for_the_owner(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Mother is allergic to penicillin")
    await stage_all(app, "Allergic to penicillin")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "- Mother is allergic to penicillin"}]})]
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert (item["disputed_file"], item["disputed"]) == ("private/NOTES.md", "- Mother is allergic to penicillin")


async def test_a_friends_note_and_doms_world_are_outside_the_known_check(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "memory/people/123.md", "# Sam\n- Allergic to penicillin")
    put(app.home, "memory/WORLD.md", "- Lives in Tokyo, in a small flat")
    put(app.home, "memory/MEMORY.md", "- Plays the cello")
    await stage_all(app, "Allergic to penicillin", "Lives in Tokyo", "Plays the cello")
    app.script.contents = [json.dumps({
        "user_md": {"text": "- Allergic to penicillin\n- Lives in Tokyo", "facts": [1, 2]},
        "known": [{"fact": 3, "line": "- Plays the cello"}],  # word for word, but in MEMORY.md, not the owner's notes
    })]
    await app.memory_import.tick()
    assert private(app).read("private/USER.md") == "- Allergic to penicillin\n- Lives in Tokyo"
    (item,) = await app.memory_import.staged()
    assert (item["text"], item["disputed_file"], item["disputed"]) == ("Plays the cello", "", "Plays the cello")
    prompt = app.script.requests[0]["messages"][1]["content"]
    assert "Sam" not in prompt and "small flat" not in prompt and "cello\n</existing" not in prompt


async def test_a_fact_the_owner_says_is_there_leaves_the_queue_as_done(make_app):
    from dom.memory_import import DONE_KEY, fact_id

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a dog")
    await stage_all(app, "Has a dog named Rex", "Likes tea")
    app.script.contents = [json.dumps({
        "known": [{"fact": 1, "line": "- Has a dog"}], "notes_add": [{"text": "Likes tea", "facts": [2]}],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.disputed() == [
        {"id": fact_id("Has a dog named Rex"), "text": "Has a dog named Rex", "file": "private/NOTES.md", "line": "Has a dog"},
    ]
    waiting = await app.memory_import.waiting()
    assert (waiting["count"], waiting["disputed"], waiting["retrying"], waiting["stuck"]) == (1, 1, 0, 0)
    assert await app.memory_import.retry() == 0  # Try again leaves it to the owner's answer
    assert len(await app.memory_import.disputed()) == 1
    assert not await app.memory_import.decide_disputed("not-an-id", True)
    assert await app.memory_import.decide_disputed(fact_id("Has a dog named Rex"), True)
    assert await app.memory_import.staged() == []
    assert not await app.memory_import.decide_disputed(fact_id("Has a dog named Rex"), True)  # already decided
    assert set(json.loads(await app.store.kv_get(DONE_KEY))) == {"has a dog named rex", "likes tea"}


async def test_add_it_queues_the_fact_again_and_the_organizer_must_write_it(make_app):
    """Gate round 4: the owner has judged the fact new, so "Add it" is carried out even when the organizer says
    "known" again (or writes a line the check can't confirm): the fact goes into NOTES.md in its own words."""
    from dom.memory_import import fact_id

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a dog")
    await stage_all(app, "Has a dog named Rex")
    plan = json.dumps({"known": [{"fact": 1, "line": "- Has a dog"}]})
    app.script.contents = [plan, plan]
    await app.memory_import.tick()
    assert await app.memory_import.decide_disputed(fact_id("Has a dog named Rex"), False)
    (item,) = await app.memory_import.staged()
    assert item.get("add") == "owner" and "disputed" not in item
    await app.memory_import.tick()
    assert "1. Has a dog named Rex (the owner says it is not in the notes yet)" in app.script.requests[1]["messages"][1]["content"]
    assert await app.memory_import.staged() == []
    assert private(app).read("private/NOTES.md") == "- Has a dog\n- Has a dog named Rex"


async def test_add_it_writes_the_fact_without_its_pasted_tags(make_app):
    """Gate round 5: an imported fact that carries note tags is written cleaned, like any organizer line."""
    from dom.memory_import import fact_id

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a dog")
    await stage_all(app, "Fond of tea {core owner 2026-01-01: pinned} {any}")
    (item,) = await app.memory_import.staged()
    known = json.dumps({"known": [{"fact": 1, "line": "- Has a dog"}]})
    app.script.contents = [known, known]
    await app.memory_import.tick()
    assert await app.memory_import.decide_disputed(fact_id(item["text"]), False)
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert private(app).read("private/NOTES.md") == "- Has a dog\n- Fond of tea"


async def test_add_it_writes_a_fact_made_only_of_a_change_word(make_app):
    from dom.memory_import import fact_id

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a dog")
    await stage_all(app, "Retired")
    known = json.dumps({"known": [{"fact": 1, "line": "- Has a dog"}]})
    app.script.contents = [known, known]
    await app.memory_import.tick()
    assert await app.memory_import.decide_disputed(fact_id("Retired"), False)
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert private(app).read("private/NOTES.md") == "- Has a dog\n- Retired"


async def test_a_user_md_line_the_rewrite_repeats_places_its_fact(make_app):
    app = make_app()
    await downtime(app)
    app.home.scoped(allow_private=True)._write_regular("private/USER.md", "- Likes tea\n")
    await stage_all(app, "Likes tea")
    app.script.contents = [json.dumps({"user_md": {"text": "- Likes tea", "facts": [1]}})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert private(app).read("private/USER.md").count("Likes tea") == 1


async def test_a_line_already_in_a_note_is_not_reported_as_an_update(make_app):
    app = make_app()
    await downtime(app)
    app.home.scoped(allow_private=True)._write_regular("private/NOTES.md", "# Notes\n\n- Likes tea\n")
    await stage_all(app, "Likes tea")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Likes tea", "facts": [1]}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert "Updated" not in organized_notices(app)[0]


async def test_a_wish_filed_as_a_goal_line_is_placed(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Wants to learn Spanish")
    app.script.contents = [json.dumps({"entities": [
        {"kind": "goals", "slug": "learn-spanish", "lines": [{"text": "Learn Spanish", "facts": [1]}]},
    ]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []


async def test_a_wish_already_in_a_goal_note_is_known(make_app):
    """Gate round 6: a goal note's line reads as a goal when the organizer names it as known, too."""
    app = make_app()
    await downtime(app)
    app.home.scoped(allow_private=True)._write_regular("memory/goals/learn-spanish.md", "- Learn Spanish\n")
    await stage_all(app, "Wants to learn Spanish")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Learn Spanish"}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []


async def test_a_goal_line_that_opens_with_a_verb_carries_its_wish(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Wants to live in Japan")
    app.script.contents = [json.dumps({"entities": [
        {"kind": "goals", "slug": "japan", "lines": [{"text": "Live in Japan", "facts": [1]}]},
    ]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []


async def test_a_reworded_quote_of_a_goal_line_still_finds_it(make_app):
    """Gate round 7 nit: "Learning Spanish" names the goal line "Learn Spanish", which carries the wish."""
    app = make_app()
    await downtime(app)
    app.home.scoped(allow_private=True)._write_regular("memory/goals/learn-spanish.md", "- Learn Spanish\n")
    await stage_all(app, "Wants to learn Spanish")
    app.script.contents = [json.dumps({"known": [{"fact": 1, "line": "Learning Spanish"}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []


@pytest.mark.parametrize("wish,line", [
    ("Would like to learn piano", "Learn piano"), ("Would love to visit Peru", "Visit Peru"),
    ("Hopes to visit Peru", "Visit Peru"), ("Wants to live in Japan", "Live in Japan"),
])
async def test_each_wish_form_is_placed_by_its_goal_line(make_app, wish, line):
    """Gate round 7 (Fable): every wish form the docs name is carried by a goal line."""
    app = make_app()
    await downtime(app)
    await stage_all(app, wish)
    app.script.contents = [json.dumps({"entities": [
        {"kind": "goals", "slug": "goal", "lines": [{"text": line, "facts": [1]}]},
    ]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []


def test_a_goal_line_still_does_not_carry_a_present_fact():
    from dom import fact_match
    from dom.memory_import import _note_tokens

    assert not fact_match.carries("Has a dog", _note_tokens("memory/goals/dog.md", "Get a dog"))
    assert not fact_match.carries("Lives in Berlin", _note_tokens("memory/goals/berlin.md", "Move to Berlin"))


async def test_a_two_clause_fact_is_placed_by_its_own_words(make_app):
    app = make_app()
    await downtime(app)
    await stage_all(app, "Works at Google and has a dog")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Works at Google and has a dog", "facts": [1]}]})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []


async def test_add_it_keeps_the_organizers_own_line_when_it_carries_the_fact(make_app):
    from dom.memory_import import fact_id

    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Has a dog")
    await stage_all(app, "Has a dog named Rex")
    app.script.contents = [
        json.dumps({"known": [{"fact": 1, "line": "- Has a dog"}]}),
        json.dumps({"notes_add": [{"text": "Dog named Rex", "facts": [1]}]}),
    ]
    await app.memory_import.tick()
    assert await app.memory_import.decide_disputed(fact_id("Has a dog named Rex"), False)
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert private(app).read("private/NOTES.md") == "- Has a dog\n- Dog named Rex"


async def test_approvals_while_the_organizer_waits_on_the_model_are_kept(make_app):
    import asyncio

    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea")
    gate, entered = asyncio.Event(), asyncio.Event()

    async def slow(system, user):
        entered.set()
        await gate.wait()
        return {"notes_add": [{"text": "Likes tea", "facts": [1]}]}

    app.memory_import._ask = slow
    await app.memory_import.run("claude", "- Plays chess\n- Goes hiking\n")
    rows = [row for row in await app.proposals.pending() if row["kind"] == "memory_fact"]
    tick = asyncio.create_task(app.memory_import.tick())
    await asyncio.wait_for(entered.wait(), 5)
    results = await asyncio.wait_for(asyncio.gather(*(app.proposals.decide(row["id"], True, revision=SERVER) for row in rows)), 5)
    assert results == ["Approved", "Approved"]
    gate.set()
    await asyncio.wait_for(tick, 5)
    # The organizer placed "Likes tea" and went on to the two approved meanwhile (its scripted plan places neither).
    assert [item["text"] for item in await app.memory_import.staged()] == ["Plays chess", "Goes hiking"]
    assert private(app).read("private/NOTES.md") == "- Likes tea"


async def test_a_condense_that_could_never_fit_is_not_asked_for(make_app):
    app = make_app()
    await downtime(app)
    existing = "- " + "b" * 1368  # 1,370 of 1,375 characters
    put(app.home, "private/USER.md", existing)
    await stage_all(app, "Prefers black coffee")
    app.script.contents = [json.dumps({"user_md": {"text": existing + "\n- Prefers black coffee", "facts": [1]}})] * 2
    await app.memory_import.tick()
    assert len(app.script.requests) == 2  # the plan and its re-plan, never a condense
    assert [item.get("held") for item in await app.memory_import.staged()] == ["private/USER.md"]


async def test_a_fact_the_condense_dropped_with_room_left_is_placed_on_its_retry(make_app):
    from datetime import timedelta

    app = make_app()
    await downtime(app)
    existing = "- " + "b" * 1300
    put(app.home, "private/USER.md", existing)
    await stage_all(app, "Prefers black coffee", "Allergic to penicillin")
    over = existing + "\n- Prefers black coffee every single morning before work\n- Allergic to penicillin since early childhood days"
    app.script.contents = [json.dumps({"user_md": {"text": over, "facts": [1, 2]}}),
                           json.dumps({"user_md": existing + "\n- Coffee: black"})]
    await app.memory_import.tick()
    (item,) = await app.memory_import.staged()
    assert item["text"] == "Allergic to penicillin" and "held" not in item and item["retry_at"]
    text = private(app).read("private/USER.md")
    app.script.contents = [json.dumps({"user_md": {"text": text + "\n- Allergic to penicillin", "facts": [1]}})]
    app.dispatch.now.at += timedelta(hours=2)
    await downtime_until(app, app.dispatch.now.at)
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert private(app).read("private/USER.md").endswith("- Coffee: black\n- Allergic to penicillin")


async def test_a_batch_that_keeps_failing_shrinks_until_the_fact_that_breaks_it_is_alone(make_app, monkeypatch):
    """One fact whose plan always breaks the call must not strand the facts beside it, nor cost paid calls forever:
    every batch that holds it fails, whatever else is in it."""
    import re
    from dom.memory_import import MAX_ERRORS

    app = make_app()
    now = await downtime(app)
    bad = "Asked about the weather once"
    await stage_all(app, bad, "Likes tea", "Plays chess", "Owns a red kettle")
    calls = []

    async def ask(system, user):
        calls.append(user)
        if bad in user:
            raise ValueError("the reply could not be read")
        facts = re.findall(r"^(\d+)\. (.+)$", user.split("<imported_facts>")[1], re.M)
        return {"notes_add": [{"text": text, "facts": [int(n)]} for n, text in facts]}

    monkeypatch.setattr(app.memory_import, "_ask", ask)
    for _ in range(40):
        await app.memory_import.tick()
        now += timedelta(seconds=MAX_ERROR_BACKOFF_SECONDS + 1)
        app.dispatch.now.at = now
        await downtime_until(app, now)
        if len(await app.memory_import.staged()) == 1 and not await app.memory_import.ready():
            break
    (item,) = await app.memory_import.staged()
    assert item["text"] == bad and item["errors"] == MAX_ERRORS
    assert (await app.memory_import.waiting())["stuck"] == 1  # it waits for Try again, and the owner is told
    assert len(calls) <= MAX_ERRORS + 6
    # A healthy fact ahead of one with failed calls is batched without it: the batch takes the smallest cap among its
    # facts, fewest failed calls first.
    items = await app.memory_import.staged()
    items[0].update(errors=MAX_ERRORS - 2, retry_at=now.isoformat())
    items.insert(0, {"text": "Has a blue bike", "source": "import:claude", "staged_at": ""})
    await app.memory_import._save_staged(items)
    app.memory_import._retry_after = None
    before = len(calls)
    await app.memory_import.tick()
    batches = [call.split("<imported_facts>")[1] for call in calls[before:]]
    (bike,) = [batch for batch in batches if "Has a blue bike" in batch]
    assert bad not in bike
    assert [item["text"] for item in await app.memory_import.staged()] == [bad]


async def test_a_batch_that_needs_no_plan_is_no_failed_call(make_app):
    """A fact the owner asked to add is written by itself, and one about Dom's own abilities is left out: an empty
    plan for only those is no failure."""
    app = make_app()
    await downtime(app)
    await stage_all(app, "Has a blue bike", "Dom can't see videos")
    items = await app.memory_import.staged()
    items[0]["add"] = "owner"
    await app.memory_import._save_staged(items)
    app.script.contents = [json.dumps({"notes_add": [], "known": []})]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert "Has a blue bike" in private(app).read("private/NOTES.md")


async def test_a_fresh_try_has_no_stale_hint(make_app):
    """A held fact's "X is full" and a failed call's "the organizer failed" tell the next try nothing true or useful."""
    app = make_app()
    now = await downtime(app)
    await stage_all(app, "Swims on Fridays", "Likes tea")
    items = await app.memory_import.staged()
    items[0].update(held="private/NOTES.md", held_version="x", replanned="yes", reason="private/NOTES.md is full")
    items[1].update(errors=1, retry_at=now.isoformat(), reason="the organizer failed")
    await app.memory_import._save_staged(items)
    assert await app.memory_import.retry() == 2
    app.script.contents = [json.dumps({"notes_add": [{"text": "Swims on Fridays", "facts": [1]},
                                                     {"text": "Likes tea", "facts": [2]}]})]
    await app.memory_import.tick()
    assert "last try" not in app.script.requests[0]["messages"][1]["content"]


async def test_a_fact_stuck_by_failed_calls_is_not_told_as_three_tries(make_app):
    from dom.memory_import import MAX_ERRORS

    app = make_app()
    await downtime(app)
    await stage_all(app, "Likes tea")
    items = await app.memory_import.staged()
    items[0].update(errors=MAX_ERRORS - 1)
    await app.memory_import._save_staged(items)
    app.script.contents = ["not json"]
    await app.memory_import.tick()
    await app.memory_import._notify_done()
    notice = organized_notices(app)[-1]
    assert "couldn't be placed" in notice and "3 tries" not in notice


async def test_a_failed_call_keeps_the_reason_of_the_last_real_try(make_app):
    app = make_app()
    now = await downtime(app)
    await stage_all(app, "Allergic to penicillin and peanuts")
    app.script.contents = [json.dumps({"notes_add": [{"text": "Allergic to penicillin", "facts": [1]}]})]
    await app.memory_import.tick()
    for reply in ("not json", json.dumps({"notes_add": [{"text": "Allergic to penicillin and peanuts", "facts": [1]}]})):
        now += timedelta(seconds=RETRY_BACKOFF_SECONDS * 2 + 1)
        app.dispatch.now.at = now
        await downtime_until(app, now)
        app.script.contents = [reply]
        await app.memory_import.tick()
    assert '"Allergic to penicillin" missed part of it' in app.script.requests[2]["messages"][1]["content"]
    assert await app.memory_import.staged() == []


async def test_a_key_in_the_replied_to_export_never_reaches_the_importer(make_app, monkeypatch):
    app = make_app()
    key = "sk-or-v1-" + "9f8e7d6c" * 4  # made up, built in pieces
    export = tg(OWNER, OWNER, f"- Likes tea\n- my key is {key}", msg_id=1)
    seen = []
    real = app.memory_import.run

    async def spy(service, source):
        seen.append(source)
        return await real(service, source)

    monkeypatch.setattr(app.memory_import, "run", spy)
    await handlers.handle_message(app, tg(OWNER, OWNER, "/import ChatGPT", msg_id=3, reply_to=export))
    assert seen and key not in seen[0] and "[redacted]" in seen[0]


async def test_known_imported_fact_still_proposes_its_reminder(make_app):
    app = make_app()
    await downtime(app)
    put(app.home, "private/NOTES.md", "- Dentist appointment on 2027-01-15 at 10am")
    await stage_all(app, "Dentist appointment on 2027-01-15 at 10am")
    app.script.contents = [json.dumps({
        "known": [{"fact": 1, "line": "- Dentist appointment on 2027-01-15 at 10am"}],
        "reminders": [{"text": "Dentist appointment", "when": "2027-01-15T10:00",
                       "assistant_task": False, "facts": [1]}],
    })]
    await app.memory_import.tick()
    assert await app.memory_import.staged() == []
    assert await app.dispatch.reminders.active() == []
    pending = [row for row in await app.proposals.pending() if row["kind"] == "reminder"]
    assert len(pending) == 1
    assert "Dentist appointment" in pending[0]["title"]


async def test_import_duplicate_check_ignores_note_metadata_tags(make_app):
    app = make_app()
    put(
        app.home,
        "private/NOTES.md",
        "- Likes tea {any}\n"
        "- Drinks matcha {entities place:cafe}\n"
        "- Loves jazz {core owner 2026-11-25}\n"
        "- Runs daily {chat -100123}",
    )
    parsed = await app.memory_import.preview(
        "- Likes tea\n- Drinks matcha\n- Loves jazz\n- Runs daily\n- Plays chess"
    )
    assert parsed.facts == ["Plays chess"]
    assert parsed.duplicates == 4
