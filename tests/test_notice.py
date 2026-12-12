"""The house style for Dom's system notices, and the notices that use it."""

import pytest

from dom import notice
from dom.config import WebConfig
from dom.telegram import handlers
from dom.actions import utf16_len
from test_cross_chat import approve_chat, process_ready
from test_desktop_fleet import fleet_for
from test_proposals import soul_edit
from dom.selfwork import parse_task
from dom.review import SERVER
from test_selfwork import NOTES, TASK, plan_reply, self_app
from test_web_auth import POST_HEADERS
from tghelpers import GROUP, OWNER, ref, tg, rev


def with_url(app, url="https://example.org"):
    app.config = app.config.model_copy(update={"web": WebConfig(public_url=url)})


# ---- the formatter ---------------------------------------------------------------------------------------

def test_shorten_cuts_at_a_word_boundary_and_never_mid_word():
    assert notice.shorten("short enough", 20) == "short enough"
    assert notice.shorten("  many   spaces\n here ", 40) == "many spaces here"
    text = "Open the Wikipedia page for Last mile and skim delivery cost"
    for limit in range(8, len(text)):
        cut = notice.shorten(text, limit)
        assert len(cut) <= limit
        if cut != text:
            assert cut.endswith("…") and cut[:-1] in text and text[len(cut) - 1] in " "  # ended on a whole word
    assert notice.shorten("a" * 100, 10) == "a" * 9 + "…"  # one unbroken word has no boundary to use
    assert notice.shorten("exactly ten", 11) == "exactly ten" and notice.shorten("word word", 5) == "word…"


def test_first_sentence_drops_a_leading_label_and_stops_at_the_sentence():
    assert notice.first_sentence("Done. Opened the page. Then read it.") == "Opened the page."
    assert notice.first_sentence("Summary: tides rise twice a day! More follows.") == "tides rise twice a day!"
    assert notice.first_sentence("") == ""
    assert len(notice.first_sentence("word " * 50)) <= notice.DETAIL_LIMIT


def test_compose_limits_lead_details_and_bullets():
    text, entities = notice.compose("L" * 30 + " " + "m" * 80, ["one " * 40, "two", "three"])
    lines = text.splitlines()
    assert len(lines) == 3 and len(lines[0]) <= notice.LEAD_LIMIT and all(len(line) <= notice.DETAIL_LIMIT for line in lines)
    assert [(e.type, e.offset, e.length) for e in entities] == [("bold", 0, len(lines[0]))]
    text, _ = notice.compose("Lead", ["a", "b", "c", "d"], bullets=True)
    assert text == "Lead\n• a\n• b\n• c"
    text, entities = notice.compose("Lead 😀", ["detail"], tag="web summary, unchecked")
    assert text == "Lead 😀\ndetail\nweb summary, unchecked"
    assert [(e.type, e.offset, e.length) for e in entities] == [
        ("bold", 0, utf16_len("Lead 😀")), ("italic", utf16_len("Lead 😀\ndetail\n"), len("web summary, unchecked")),
    ]


def test_compose_never_turns_text_into_markup():
    text, entities = notice.compose("**Done** <b>x</b>", ["[a](https://evil.example) `code` _it_"])
    assert "**Done** <b>x</b>" in text and "[a](https://evil.example)" in text
    assert [e.type for e in entities] == ["bold"]  # only the lead is formatted, as one span


@pytest.mark.parametrize("base", ["", "http://example.org", "https://user@example.org", "https://example.org/?x=1", "https://example.org#f"])
def test_dashboard_url_needs_a_plain_https_address(base):
    assert notice.dashboard_url(base, "/app/work") is None


def test_dashboard_url_joins_the_path():
    assert notice.dashboard_url("https://example.org/", "/app/work?task=7") == "https://example.org/app/work?task=7"


async def test_send_notice_has_a_link_button_only_with_a_public_url(make_app):
    app = make_app()
    await notice.send_notice(app, OWNER, "Done: it", ["detail"], path="/app/work?task=7")
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    assert text == "Done: it\ndetail" and kwargs["reply_markup"] is None
    assert kwargs["link_preview_options"].is_disabled is True
    app.bot.calls.clear()
    with_url(app)
    await notice.send_notice(app, OWNER, "Done: it", ["detail"], path="/app/work?task=7")
    [button] = app.bot.of("send", OWNER)[0][3]["reply_markup"].inline_keyboard[0]
    assert (button.text, button.url) == ("Details on the dashboard", "https://example.org/app/work?task=7")


# ---- the converted notices -------------------------------------------------------------------------------

async def test_the_plan_announcement_links_to_the_dashboard_and_has_no_per_task_buttons(make_app):
    app = self_app(make_app, plan_reply(TASK, NOTES), delay_hours=3)
    with_url(app)
    await app.self_work.plan()
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    markup = kwargs["reply_markup"]
    [[button]] = markup.inline_keyboard
    assert button.text == "Review on dashboard" and button.url == "https://example.org/app/work/own-work"
    assert not any(b.callback_data for row in markup.inline_keyboard for b in row)
    assert "cancel with /ownwork" in text


async def test_a_finished_task_links_to_its_own_dashboard_item(make_app):
    app = self_app(make_app, plan_reply(NOTES))
    with_url(app)
    [row] = await app.store.add_self_tasks([parse_task(NOTES, 20, 25)], app.dispatch.now(), app.dispatch.now())
    row = await app.store.update_self_task(row["id"], ("planned",), "done", result="Done. Tide pools hold anemones. More.")
    await app.self_work._report(row)
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    assert text.splitlines()[1:] == ["Tide pools hold anemones.", "web summary, unchecked"]
    assert [e.type for e in kwargs["entities"]] == ["bold", "italic"]
    assert kwargs["reply_markup"].inline_keyboard[0][0].url == f"https://example.org/app/work/own-work?own={row['public_id']}"


def keyboard(kwargs):
    return [[(b.text, b.callback_data or b.url) for b in row] for row in kwargs["reply_markup"].inline_keyboard]


def card_keyboard(ref_, revision=""):
    return [
        [("Approve", f"prop:yes:{ref_}:{revision}"), ("Reject", f"prop:no:{ref_}:{revision}")],
        [("Review on dashboard", f"https://example.org/app/waiting?proposal={ref_}")],
    ]


async def test_a_short_proposal_is_a_full_card_with_buttons_and_a_dashboard_link(make_app):
    app = make_app()
    with_url(app)
    proposal_id = await soul_edit(app)
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    ref_ = ref(app, "p", proposal_id)
    assert "curious" in text and "thoughtful" in text and kwargs["disable_notification"] is True
    assert keyboard(kwargs) == card_keyboard(ref_, rev(app, proposal_id)) and kwargs["link_preview_options"].is_disabled


async def test_a_cross_chat_card_reaches_telegram_with_buttons_and_the_dashboard_link(make_app, browser):
    app = make_app()
    with_url(app)
    await approve_chat(app, GROUP, "Book club")
    words = "lunch is at 2, see [the menu](https://evil.example)"
    await app.dispatch.cross_chat.message_chat(OWNER, "Book club", words, "Dom noticed")
    await process_ready(app)
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    [proposal] = await app.proposals.pending()
    assert words in text  # the exact draft, its link's destination included
    assert keyboard(kwargs) == card_keyboard(proposal["public_id"], proposal["revision"])

    async with browser(app) as client:
        decided = await client.post(
            "/api/waiting/decide", headers=POST_HEADERS, json={"id": proposal["public_id"], "decision": "reject", "revision": proposal["revision"]},
        )
    assert decided.status_code == 200
    [(_, _, _, markup)] = app.bot.of("markup", OWNER)  # no stale Approve once the dashboard decided it
    assert [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard] == [[("❌ Rejected", "noop")]]


async def test_a_desktop_task_card_reaches_telegram_with_buttons_and_the_dashboard_link(make_app):
    app = make_app()
    with_url(app)
    fleet_for(app)
    brief = "check the opening hours. " * 70  # a long brief still fits one message
    proposal_id = await app.proposals.create("desktop_task", "Start a desktop task", {"brief": brief}, "start_desktop_task")
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    assert brief.strip() in text and keyboard(kwargs) == card_keyboard(ref(app, "p", proposal_id), rev(app, proposal_id))
    await app.proposals.decide(proposal_id, False, revision=SERVER)
    [(_, _, _, markup)] = app.bot.of("markup", OWNER)
    assert [[b.text for b in row] for row in markup.inline_keyboard] == [["❌ Rejected"]]


async def test_a_card_too_long_for_one_message_stays_a_notice_with_a_link(make_app):
    app = make_app()
    with_url(app)
    body = {"file": "USER.md", "text": "likes long walks " * 300}
    proposal_id = await app.proposals.create("memory_fact", "A long fact", body, "example")
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    ref_ = ref(app, "p", proposal_id)
    assert text == "Proposal: A long fact\nSomething to remember"
    assert keyboard(kwargs) == [card_keyboard(ref_)[1]]
    # Asking for the details in Telegram still gives the whole card, its buttons on the last message.
    app.bot.calls.clear()
    await app.proposals.send((await app.proposals.pending())[0], full=True)
    sent = app.bot.of("send", OWNER)
    assert len(sent) > 1 and keyboard(sent[-1][3]) == card_keyboard(ref_, rev(app, proposal_id))


async def test_a_skill_stays_a_notice_since_its_procedure_is_not_in_the_card(make_app):
    app = make_app()
    with_url(app)
    skill = {"name": "tea", "description": "Brew tea", "body": "Boil water."}
    proposal_id = await app.proposals.create("skill", "Skill: tea", skill, "chat")
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    ref_ = ref(app, "p", proposal_id)
    assert text == "Proposal: Skill: tea\nA skill I drafted"
    assert keyboard(kwargs) == [card_keyboard(ref_)[1]] and app.bot.of("document") == []


async def test_without_a_public_url_a_proposal_keeps_its_full_card(make_app):
    app = make_app()
    proposal_id = await soul_edit(app)
    [(_, _, text, kwargs)] = app.bot.of("send", OWNER)
    assert "curious" in text and kwargs["reply_markup"].inline_keyboard[0][0].callback_data == f"prop:yes:{ref(app, 'p', proposal_id)}:{rev(app, proposal_id)}"


def test_a_body_is_quoted_as_it_is_after_the_details_and_before_the_tag():
    text, entities = notice.compose("Lead", ["A detail."], tag="unchecked", body="  Line one\nline two\n\nLine three  ")
    assert text == "Lead\nA detail.\n\nLine one\nline two\n\nLine three\nunchecked"
    assert [(entity.type, entity.offset) for entity in entities] == [("bold", 0), ("italic", text.index("unchecked"))]
