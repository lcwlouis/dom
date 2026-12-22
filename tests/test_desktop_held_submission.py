"""A submission Dom cannot confirm holds every press that could send it again. These tests cover the way out: evidence from
the page, a bounded number of refusals, and a card that tells the owner what really happened. Every page is made up."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from types import SimpleNamespace

import pytest

import desktop_nav_harness as harness
from desktop_nav_harness import ChromiumSandbox, ScriptedNavigationModel, require_working_browser, run_navigation_scenario
from dom.desktop import check_helper as helper
from dom.desktop import navigation
from dom.desktop.navigation import Navigation, Unproven
from dom.desktop.worker import DesktopWorker, Run
from test_desktop_worker import Sandbox, call, task_row, wait_task, worker_for
from tghelpers import GROUP, OWNER

GUESS = {"selector_or_index": "#guess-btn"}
SAY = {"content": '{"bubbles":[{"text":"done"}]}'}


@pytest.fixture(scope="module")
def cdp_browser():
    with tempfile.TemporaryDirectory(prefix="dom-held-", ignore_cleanup_errors=True) as work:
        cdp = helper.open_browser({"browser": require_working_browser()}, work)
        try:
            yield cdp
        finally:
            cdp.close()


@pytest.fixture
def pressed(monkeypatch):
    """What reached the browser, past every guard."""
    sent = []
    tool = DesktopWorker._tool

    async def track(worker, client, name, args):
        if name in ("click", "press"):
            sent.append((name, args.get("selector_or_index", args.get("key"))))
        return await tool(worker, client, name, args)

    monkeypatch.setattr(DesktopWorker, "_tool", track)
    return sent


def script(*steps):
    """A model that opens the page and then makes these calls whatever it is told; the last one repeats."""
    class Script(ScriptedNavigationModel):
        async def complete(self, messages, tools, *, once=False):
            self.requests.append((list(messages), list(tools), once))
            if not tools:
                return SAY
            if [tool["function"]["name"] for tool in tools] == ["finish"]:
                return self._next("finish", result="Wrapped up.", outcome="partial")
            done = len(self.replies)
            if not done:
                return self._next("browse", url=self.start_url)
            name, args = steps[min(done, len(steps)) - 1]
            return self._next(name, **args)

    return Script


def guess(word, how=("click", GUESS)):
    return ("fill", {"selector": "#guess", "text": word}), how, ("read_page", {})


def finish(outcome="done", **args):
    return "finish", {"result": "Solved the word game.", "outcome": outcome, **args}


async def play(make_app, cdp, tmp_path, variant, *steps, **options):
    return await run_navigation_scenario(
        make_app, cdp, tmp_path, "word_game", variant, model_factory=script(*steps), **{"max_steps": 30, **options},
    )


def rows(trace):
    return trace.metadata["final_oracle"]["rows"]


@pytest.fixture
def game_pages(tmp_path, monkeypatch):
    # Variations on the same local fixture, with a real browser and a counting HTTP server.
    root = tmp_path / "variations"
    shutil.copytree(harness.FIXTURES_DIR / "word_game", root / "word_game")
    monkeypatch.setattr(harness, "FIXTURES_DIR", root)
    return root / "word_game"


async def test_a_game_event_registration_is_not_a_guess(make_app, cdp_browser, tmp_path, game_pages, monkeypatch):
    page = game_pages / "server.html"
    page.write_text(page.read_text().replace("Submit guess", "Join trivia night"))
    monkeypatch.setitem(harness.SCENARIO_SPECS["word_game"], "brief_template",
                        "Open {url} and sign me up for Thursday's trivia night with team Crane.")
    cards = []
    trace = await play(make_app, cdp_browser, tmp_path, "server", *guess("CRANE"), FROZE, ("read_page", {}),
                       *guess("PLUMB"), finish("partial"), on_handoff=owner_taps_done(cards))
    assert len(cards) == 1
    assert [json.loads(post)["guess"] for post in trace.metadata["final_oracle"]["guess_posts"]] == ["CRANE"]


@pytest.mark.parametrize("input_type", ["button", "text"])
async def test_ordinary_interactions_do_not_disguise_a_repeat(make_app, cdp_browser, tmp_path, game_pages, input_type):
    page = game_pages / "captured_write.html"
    if input_type == "button":
        page.write_text(page.read_text().replace("<h1>", '<button id="close" type="button">×</button><h1>'))
        start = ("click", {"selector_or_index": "#close"})
    else:
        page.write_text(page.read_text().replace('<label for="guess">', '<input id="player"><label for="guess">'))
        start = ("fill", {"selector": "#player", "text": "Rin"})
    trace = await play(make_app, cdp_browser, tmp_path, "captured_write", start, *guess("CRANE"), *guess("CRANE"),
                       finish("partial"))
    assert len(rows(trace)) == 1
    assert [json.loads(post)["guess"] for post in trace.metadata["final_oracle"]["guess_posts"]] == ["CRANE"]


@pytest.mark.parametrize("variant", ["local", "server"])
async def test_default_button_and_enter_are_one_control(make_app, cdp_browser, tmp_path, variant):
    cards = []
    first = (*guess("CRANE"), FROZE, ("read_page", {})) if variant == "server" else guess("CRANE")
    trace = await play(make_app, cdp_browser, tmp_path, variant, *first, *guess("PLATE", ("press", {"key": "Enter"})),
                       *guess("PLUMB"), finish("partial"), on_handoff=owner_taps_done(cards))
    assert len(cards) == (1 if variant == "server" else 0)
    assert [row.split(" - ")[0] for row in rows(trace)] == ["Guess 1: CRANE", "Guess 2: PLATE", "Guess 3: PLUMB"]


async def test_keyboard_game_without_submit_in_the_text(make_app, cdp_browser, tmp_path, game_pages):
    page = game_pages / "keys.html"
    page.write_text(page.read_text().replace("to submit it", "to try it"))

    def keys(word):
        return *(("press", {"key": letter}) for letter in word), ("press", {"key": "Enter"}), ("read_page", {})

    trace = await play(make_app, cdp_browser, tmp_path, "keys", *keys("crane"), *keys("crane"), finish("partial"))
    assert len(rows(trace)) == 1
    assert any("entry you already made" in step.observation for step in trace.steps)


async def test_form_probe_distinguishes_local_quiz_questions_and_excludes_secrets(cdp_browser, tmp_path):
    with harness.FixtureServer(tmp_path) as server:
        browser = ChromiumSandbox(cdp_browser, server)
        url = server.url_for("word_game", "local")

        async def probe(selector="#send"):
            return await browser.navigation_probe(selector, [], expected_url=url, baseline=True)

        try:
            await browser.navigate(url)
            browser._eval("""document.body.innerHTML = `
                <h2>Question 1 of 3</h2><form>
                <input type="radio" name="tf" checked value="True">
                <input type="radio" name="tf" value="False">
                <button id="send">Submit answer</button></form>`""")
            first = await probe()
            assert first["entered"] == ["True"] and first["question"] == 1
            state = Navigation()
            state.begin_submit(url, None, "#send", brief="Play the quiz", snapshot=first)
            assert state.turn_based
            state.release_entry(Unproven.SHOWN)
            assert state.repeats_entry(url, first, submits=True)
            browser._eval("document.querySelector('h2').innerText = 'Question 2 of 3'")
            second = await probe()
            assert not state.repeats_entry(url, second, submits=True)
            state.unproven = Unproven.SENT
            assert state.repeats_entry(url, second, submits=True)
            browser._eval("""document.querySelector('form').innerHTML = `
                <input id="guess" value="crane">
                <button id="send" formmethod="post">Submit guess</button>`""")
            post = await probe("#guess")
            assert post["target"]["method"] == "post"
            state.begin_submit(url, None, "#guess", brief="Play the word game", snapshot=post)
            assert not state.turn_based
            browser._eval("document.querySelector('button').removeAttribute('formmethod')")
            for hint in ('type="password"', 'autocomplete="one-time-code"', 'aria-label="Secret"', 'id="token"'):
                browser._eval(f"""document.querySelector('form').insertAdjacentHTML('beforeend',
                    '<input {hint} value="private-test-value">')""")
                unsafe = await probe()
                assert "private-test-value" not in json.dumps(unsafe) and unsafe["entered"] is None
                state.begin_submit(url, None, "#send", brief="Play the word game", snapshot=unsafe)
                assert not state.turn_based
                browser._eval("document.querySelector('form').lastElementChild.remove()")
        finally:
            browser.close()


# ---- a game whose turns stay on the page ---------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["local", "server_get"])
async def test_a_game_goes_on_after_each_guess_the_page_has_judged(make_app, cdp_browser, tmp_path, pressed, variant):
    solved = "Guess 3: PLUMB - Solved"
    trace = await play(make_app, cdp_browser, tmp_path, variant, *guess("CRANE"), *guess("PLATE"), *guess("PLUMB"),
                       finish(evidence=solved))
    assert [row.split(" - ")[0] for row in rows(trace)] == ["Guess 1: CRANE", "Guess 2: PLATE", "Guess 3: PLUMB"]
    assert pressed == [("click", "#guess-btn")] * 3
    assert (trace.worker_status, trace.worker_outcome) == ("done", "done"), trace.metadata
    assert trace.task_success is True
    assert f'The page shows: "{solved}"' in trace.metadata["worker_result"]
    assert not any("Blocked" in step.observation for step in trace.steps)


async def test_a_keyboard_game_goes_on_with_enter(make_app, cdp_browser, tmp_path, pressed):
    def keys(word):
        return *(("press", {"key": letter}) for letter in word), ("press", {"key": "Enter"}), ("read_page", {})

    trace = await play(make_app, cdp_browser, tmp_path, "keys", *keys("crane"), *keys("plumb"),
                       finish(evidence="Guess 2: PLUMB - Solved in 2 guesses"))
    assert rows(trace) == ["Guess 1: CRANE - 0 letters placed", "Guess 2: PLUMB - Solved in 2 guesses"]
    assert pressed.count(("press", "Enter")) == 2
    assert (trace.worker_status, trace.worker_outcome) == ("done", "done"), trace.metadata


@pytest.mark.parametrize("label", ["Guess", "Enter"])
async def test_an_on_screen_submit_key_observes_the_same_turns_as_enter(
    make_app, cdp_browser, tmp_path, pressed, game_pages, label,
):
    page = game_pages / "keys.html"
    page.write_text(page.read_text().replace("</body>", f"""
        <button type="button" id="go">{label}</button>
        <script>
          document.querySelector('#go').onclick = () =>
            document.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter'}}));
        </script></body>"""))

    def keys(word):
        return *(("press", {"key": letter}) for letter in word), ("click", {"selector_or_index": "#go"}), ("read_page", {})

    trace = await play(make_app, cdp_browser, tmp_path, "keys", *keys("crane"), *keys("plate"), *keys("crane"),
                       finish("partial"))
    assert [row.split(" - ")[0] for row in rows(trace)] == ["Guess 1: CRANE", "Guess 2: PLATE"]
    assert pressed.count(("click", "#go")) == 2


async def test_a_guess_earlier_than_the_last_one_is_not_repeated(make_app, cdp_browser, tmp_path):
    trace = await play(make_app, cdp_browser, tmp_path, "local", *guess("CRANE"), *guess("PLATE"),
                       *guess("crane"), *guess("PLUMB"), finish(evidence="Guess 3: PLUMB"))
    assert [row.split(" - ")[0] for row in rows(trace)] == ["Guess 1: CRANE", "Guess 2: PLATE", "Guess 3: PLUMB"]
    assert trace.worker_outcome == "done"


@pytest.mark.parametrize("how", [("click", GUESS), ("press", {"key": "Enter"})], ids=["click", "enter"])
async def test_the_same_entry_is_not_made_twice_by_any_control(make_app, cdp_browser, tmp_path, pressed, how):
    trace = await play(make_app, cdp_browser, tmp_path, "local", *guess("CRANE"), *guess("crane ", how),
                       *guess("PLUMB"), finish(evidence="Guess 2: PLUMB"))
    assert [row.split(" - ")[0] for row in rows(trace)] == ["Guess 1: CRANE", "Guess 2: PLUMB"]
    assert pressed == [("click", "#guess-btn")] * 2
    assert any("the entry you already made" in step.observation for step in trace.steps)
    assert trace.worker_outcome == "done", trace.metadata


async def test_repeating_a_finished_entry_ends_the_task_without_asking_the_owner(make_app, cdp_browser, tmp_path, pressed):
    trace = await play(make_app, cdp_browser, tmp_path, "local", *guess("CRANE"), *guess("CRANE"))
    trace_again = [step for step in trace.steps if "the entry you already made" in step.observation]
    assert pressed == [("click", "#guess-btn")] and len(rows(trace)) == 1
    assert len(trace_again) == 1  # then only read_page repeats, which the ordinary loop stop ends

    pressed.clear()
    again = [step for word in ("CRANE",) * 5 for step in guess(word)[:2]]
    trace = await play(make_app, cdp_browser, tmp_path / "again", "local", *again)
    assert pressed == [("click", "#guess-btn")]
    assert trace.worker_outcome == "blocked" and trace.tool_calls < 14
    assert not any("Check a submission" in sent for sent in trace.metadata["owner_messages"])


async def test_a_press_the_page_ignores_does_not_hold_the_next_one_for_good(make_app, cdp_browser, tmp_path, pressed, monkeypatch):
    monkeypatch.setattr(navigation, "IGNORED_SECONDS", 1.6)
    trace = await play(make_app, cdp_browser, tmp_path, "silent", *guess("ZZZZZ"), *guess("PLUMB"), finish())
    assert pressed == [("click", "#guess-btn")] * 2
    assert trace.worker_outcome == "partial"  # and nothing on the page supports "solved"


@pytest.mark.parametrize("evidence", [
    None,  # nothing quoted
    "Guess 1: CRANE - 5 letters placed",  # not on the page
    "Guess the word",  # there before the guess
    "won",  # too short to mean anything
])
async def test_done_without_new_evidence_on_the_page_is_only_partial(make_app, cdp_browser, tmp_path, evidence):
    quoted = {} if evidence is None else {"evidence": evidence}
    trace = await play(make_app, cdp_browser, tmp_path, "local", *guess("CRANE"), finish(**quoted))
    assert (trace.worker_status, trace.worker_outcome) == ("done", "partial")
    assert "isn't marked done" in trace.metadata["worker_result"]
    assert "The page shows" not in trace.metadata["worker_result"]
    assert "Solved the word game" not in trace.metadata["worker_result"]


async def test_unrelated_page_cannot_supply_the_quote(make_app, monkeypatch):
    worker = await worker_for(make_app())
    state = held()
    state.settle_entry({"entry": facts()})
    run = Run(1, OWNER, "2026-01-01", "", "", frozenset(), 5, 999, step=None, tool=None, navigation=state)

    async def address(client):
        return "https://example.org/?other"

    async def content(*args):
        return "Solved in two tries"

    monkeypatch.setattr(worker, "_browser_url", address)
    monkeypatch.setattr(worker, "_navigation_text", content)
    report, outcome = await worker._entry_result(run, worker.sandbox, {"evidence": "Solved in two tries", "result": "I won"})
    assert outcome == "partial" and "I won" not in report


# ---- anything that may have been sent stays held --------------------------------------------------------------------------


SENDS = ["server", "dropped", "late_write", "captured_read", "beacon", "xhr", "socket", "frame_post", "hung"]


@pytest.mark.parametrize("variant", SENDS)
async def test_an_entry_that_may_have_been_sent_is_never_sent_again(make_app, cdp_browser, tmp_path, pressed, monkeypatch, variant):
    monkeypatch.setattr(navigation, "ENTRY_SECONDS", 1.6)
    loop = [("click", GUESS), ("press", {"key": "Enter"}), ("click", {"selector_or_index": "#hint-btn"}),
            ("press", {"key": "NumpadEnter"}), ("click", {"selector_or_index": "button"})]
    trace = await play(make_app, cdp_browser, tmp_path, variant, *guess("CRANE"), *guess("PLUMB")[:1], *loop, *loop)
    assert pressed == [("click", "#guess-btn")]
    assert len(trace.metadata["final_oracle"]["guess_posts"]) <= 1 and len(rows(trace)) <= 1
    if variant == "dropped":
        assert trace.metadata["final_oracle"]["attempts"] == ["CRANE!"]
        assert len(trace.metadata["final_oracle"]["guess_posts"]) == 1
    assert trace.stop_reason == "submitted_unconfirmed"
    assert (trace.worker_status, trace.worker_outcome) == ("failed", "blocked")


async def test_a_write_no_observer_can_see_is_still_not_made_twice(make_app, cdp_browser, tmp_path, pressed):
    """The page kept its own `fetch` from before and never reads the answer, so nothing in the page shows the request."""
    enter = ("press", {"key": "Enter"})
    trace = await play(make_app, cdp_browser, tmp_path, "captured_write", *guess("CRANE"), *guess("CRANE"),
                       *guess("Crane", enter), *guess("PLUMB"), finish())
    posts = [json.loads(post)["guess"] for post in trace.metadata["final_oracle"]["guess_posts"]]
    assert posts == ["CRANE", "PLUMB"]


async def test_a_reload_leaves_no_evidence_to_release_on(make_app, cdp_browser, tmp_path, pressed):
    class Reloads(script(*guess("CRANE"), ("browse", {}), *guess("PLUMB"), finish("partial"))):
        def _next(self, name, **args):
            return super()._next(name, **(args or {"url": self.start_url} if name == "browse" else args))

    trace = await run_navigation_scenario(make_app, cdp_browser, tmp_path, "word_game", "hung", model_factory=Reloads)
    assert pressed == [("click", "#guess-btn")]
    assert trace.stop_reason == "submitted_unconfirmed"


@pytest.mark.parametrize("key", ["NumpadEnter", "Return", "Control+Enter", "shift+enter", "\n", " ", "Shift+Space"])
async def test_no_spelling_of_enter_or_space_gets_past_the_hold(make_app, cdp_browser, tmp_path, pressed, key):
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "redirect_no_op",
        model_factory=script(*(("fill", {"selector": field, "text": text}) for field, text in (
            ("#vendor", "Kestrel Supply Co."), ("#invoice", "INV-8812"), ("#amount", "250.00"))),
            ("click", {"selector_or_index": "#submit-btn"}), ("press", {"key": key}), finish()),
    )
    assert pressed == [("click", "#submit-btn")]
    assert "Blocked [submitted_unconfirmed]" in trace.steps[-2].observation
    assert trace.stop_reason == "submitted_unconfirmed"


# ---- the refusals are bounded, and say whose rule they are ------------------------------------------------------------------


LOOP = [("click", GUESS), ("press", {"key": "Enter"}), ("click", {"selector_or_index": "button#guess-btn"}),
        ("press", {"key": "Space"}), ("click", {"selector_or_index": "#hint-btn"})]
FROZE = ("handoff", {"reason": "The browser froze and no longer responds to clicks."})


async def test_a_loop_of_different_presses_ends_with_an_accurate_card(make_app, cdp_browser, tmp_path, pressed):
    trace = await play(make_app, cdp_browser, tmp_path, "server", *guess("CRANE"), *LOOP, *LOOP, FROZE)
    assert pressed == [("click", "#guess-btn")]
    refused = [step.observation for step in trace.steps if step.observation.startswith("Blocked [")]
    assert len(refused) == navigation.HELD_LIMIT
    card, report = trace.metadata["owner_messages"][:2]
    assert card.startswith("Check a submission\nI tried to submit a form or entry on 127.0.0.1 once and can't confirm it went through. "
                           "The page still responds.")
    assert "couldn't confirm it saved" in report
    assert not any(word in " ".join(trace.metadata["owner_messages"]).casefold() for word in ("froze", "crash", "log-in", "timed out"))
    assert trace.metadata["worker_error"] == "" and trace.stop_reason == "submitted_unconfirmed"


async def test_a_refusal_shows_the_page_and_the_next_step(make_app, cdp_browser, tmp_path):
    seen = []

    class Listens(script(*guess("CRANE"), *LOOP[:1], finish("blocked"))):
        async def complete(self, messages, tools, *, once=False):
            seen.append(messages[-1]["content"])
            return await super().complete(messages, tools, once=once)

    await run_navigation_scenario(make_app, cdp_browser, tmp_path, "word_game", "server", model_factory=Listens)
    refusal = next(text for text in seen if "Blocked [submitted_unconfirmed]" in text)
    assert "Not pressed (1 of 3)" in refusal and "Dom holds clicks" in refusal
    assert "have not failed" not in refusal
    assert "Guess 1: CRANE - 0 letters placed" in refusal  # what the page shows, read just now
    assert "call read_page" in refusal and "call handoff" in refusal and "partial or blocked" in refusal


@pytest.mark.parametrize("readable", [True, False])
async def test_a_handoff_for_a_held_submission_never_repeats_the_workers_guess(make_app, readable):
    from dom.desktop.client import SandboxError

    app = make_app()
    worker = await worker_for(app, call("click", selector_or_index="#pay"), call(*FROZE[:1], **FROZE[1]), SAY, handoff_seconds=0.05)

    async def probe(selector, fields, **kwargs):
        return {"target": {"tag": "button", "type": "submit", "text": "Pay", "hasForm": True, "method": "post"}}

    async def click(selector_or_index):
        return {"success": True}

    async def markdown():
        if not readable:
            raise SandboxError("fixture page unavailable")
        return {"markdown": "Thank you"}

    worker.sandbox.navigation_probe, worker.sandbox.click, worker.sandbox.markdown = probe, click, markdown
    task_id = await worker.enqueue(OWNER, "Pay a synthetic invoice once")
    await wait_task(worker)
    card = app.bot.of("send", OWNER)[0][2]
    assert card.startswith("Check a submission\nI tried to submit a payment on example.org once and can't confirm it went through.")
    assert ("The page still responds." in card) is readable
    assert "froze" not in card
    row = await task_row(app, task_id)
    assert (row["status"], row["outcome"], row["error"]) == ("failed", "blocked", None)
    assert row["result"].startswith("Blocked [submitted_unconfirmed].")  # and not "owner handoff timed out"


async def test_a_handoff_is_not_needed_once_the_page_has_finished_with_the_entry(make_app, cdp_browser, tmp_path):
    trace = await play(make_app, cdp_browser, tmp_path, "local", *guess("CRANE"), FROZE, *guess("PLUMB"),
                       finish(evidence="Guess 2: PLUMB"))
    assert any("No handoff was needed" in step.observation for step in trace.steps)
    assert len(rows(trace)) == 2 and trace.worker_outcome == "done"
    assert not any("froze" in sent for sent in trace.metadata["owner_messages"])


# ---- the owner looked -----------------------------------------------------------------------------------------------------


def owner_taps_done(cards):
    async def on_handoff(worker, task_id, steps, chat_id, *card):
        cards.append(card)
        assert await worker.resume(chat_id, task_id, steps)

    return on_handoff


async def test_after_the_owner_looked_the_page_is_read_and_a_different_guess_goes_on(make_app, cdp_browser, tmp_path, pressed):
    cards = []
    trace = await play(
        make_app, cdp_browser, tmp_path, "server", *guess("CRANE"), FROZE,
        ("click", GUESS),  # not before the page was read
        ("read_page", {}), *guess("CRANE"), *guess("CRANE", ("press", {"key": "Enter"})),  # not the same guess again
        *guess("PLATE"), *guess("PLUMB"), finish(evidence="Guess 3: PLUMB - Solved"), on_handoff=owner_taps_done(cards),
    )
    assert [row.split(" - ")[0] for row in rows(trace)] == ["Guess 1: CRANE", "Guess 2: PLATE", "Guess 3: PLUMB"]
    posts = [json.loads(post)["guess"] for post in trace.metadata["final_oracle"]["guess_posts"]]
    assert posts == ["CRANE", "PLATE", "PLUMB"]
    assert len(cards) == 1 and "froze" not in cards[0][0]
    # Something was sent that no record proves, so even a real line from the page does not make it done.
    assert (trace.worker_status, trace.worker_outcome) == ("done", "partial")


async def test_explicit_handoffs_cannot_request_the_same_check_twice(make_app, cdp_browser, tmp_path):
    cards = []
    await play(make_app, cdp_browser, tmp_path, "server", *guess("CRANE"), FROZE, FROZE, *LOOP,
               finish("blocked"), on_handoff=owner_taps_done(cards))
    assert len(cards) == 1


async def test_the_owner_going_on_does_not_cover_a_guess_whose_answer_is_lost(make_app, cdp_browser, tmp_path, pressed):
    cards = []
    trace = await play(make_app, cdp_browser, tmp_path, "dropped", *guess("CRANE"), FROZE, ("read_page", {}),
                       *guess("PLATE"), *guess("PLUMB"), *LOOP, on_handoff=owner_taps_done(cards))
    posts = [json.loads(post)["guess"] for post in trace.metadata["final_oracle"]["guess_posts"]]
    assert posts == ["CRANE!", "PLATE!"]
    assert trace.metadata["final_oracle"]["attempts"] == posts
    assert trace.stop_reason == "submitted_unconfirmed"


async def test_the_owners_tap_does_not_release_a_form(make_app, cdp_browser, tmp_path, pressed):
    cards = []
    submit = ("click", {"selector_or_index": "#submit-btn"})
    trace = await run_navigation_scenario(
        make_app, cdp_browser, tmp_path, "form_rerender", "spa_push",
        model_factory=script(*(("fill", {"selector": field, "text": text}) for field, text in (
            ("#vendor", "Kestrel Supply Co."), ("#invoice", "INV-8812"), ("#amount", "250.00"))),
            submit, submit, submit, submit, ("read_page", {}), submit, submit, submit),
        max_steps=30, on_handoff=owner_taps_done(cards),
    )
    assert pressed == [("click", "#submit-btn")]
    assert trace.records_created == trace.metadata["submits"] == 1
    assert len(cards) == 1  # asked for once, then the task ends
    assert trace.stop_reason == "submitted_unconfirmed" and trace.worker_outcome == "blocked"


# ---- secrets, guests and the clock -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "args", "url", "refused"), [
    ("type_secret", {"name": "example"}, "https://example.org/", True),
    ("type_secret", {"name": "example"}, "https://example.org/history", True),  # its save button could not be pressed
    ("fill_saved_login", {"login_id": 1}, "https://example.org/?again=1", True),
    ("fill_saved_login", {"login_id": 1}, None, True),  # a page that cannot be told
    ("fill_saved_login", {"login_id": 1}, "https://example.org/login", False),  # the way to the record history
])
async def test_secret_tools_do_not_get_past_a_held_submission(make_app, monkeypatch, name, args, url, refused):
    app = make_app()
    worker = await worker_for(app)
    typed = []

    async def types(*call_args):
        typed.append(name)
        return "typed"

    monkeypatch.setattr(worker, "_type_secret", types)
    monkeypatch.setattr(worker, "_fill_saved_login", types)
    state = Navigation()
    state.begin_submit("https://example.org/", None, "#save", snapshot={"target": {"tag": "button", "text": "Create account"}})
    run = SimpleNamespace(guest=False, is_own=False, navigation=state, secret_pages=None, sites={"example.org"}, build=None, deadline=0)
    worker.sandbox.url = url
    result = await worker._owner_tool(run, worker.sandbox, name, args)
    assert (typed == []) is refused
    assert str(result).startswith("Blocked [submitted_unconfirmed]") is refused
    assert state.refusals == int(refused) and state.held


async def test_a_guest_presses_nothing_and_nobody_is_asked(make_app):
    from test_guest_desktop import approve, finished, guest_app

    app = guest_app(make_app, call("browse", url="https://garden.example.org/game"), call("click", selector_or_index=2),
                    call("press", key="Enter"), call("click", selector_or_index="#guess-btn"), call("handoff", reason="It froze"),
                    call("finish", result="The page needs clicks.", outcome="blocked"), SAY)
    clicked = []

    async def click(target):
        clicked.append(target)

    app.setup = {"click": click, "press_key": click}
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest("How does the word game end?", GROUP, "Book club", "Sam")
    row = await finished(app, task_id)
    assert clicked == [] and row["outcome"] == "blocked"
    assert not any("Check a submission" in sent[2] or "Log-in needed" in sent[2] for sent in app.bot.of("send", OWNER))


@pytest.mark.parametrize(("guest", "own", "names"), [
    (True, True, {"handoff"}), (False, True, {"handoff"}), (False, False, {"click"}),
])
async def test_only_an_owner_task_that_offers_a_handoff_asks_the_owner(make_app, guest, own, names):
    app = make_app()
    worker = await worker_for(app)
    state = Navigation()
    state.begin_submit("https://example.org/", None, "#go")
    run = SimpleNamespace(guest=guest, is_own=own, navigation=state, names=frozenset(names))
    assert await worker._ask_about_hold(run, worker.sandbox, 3) is None
    assert app.bot.of("send", OWNER) == []


async def test_watching_an_entry_stops_at_the_tasks_deadline(make_app):
    app = make_app()
    worker = await worker_for(app)

    async def probe(*args, **kwargs):
        return {"entry": facts(elapsed=0)}

    worker.sandbox.navigation_probe = probe
    clock = asyncio.get_running_loop().time
    state = held()
    run = Run(1, OWNER, "2026-01-01", "", "", frozenset(), 5, clock() + 0.05, step=None, tool=None, sites={"example.org"},
              navigation=state)
    started = clock()
    await asyncio.wait_for(worker._settle_entry(run, worker.sandbox, state), 5)
    assert clock() - started < navigation.ENTRY_SECONDS and state.held


async def test_the_deadline_is_moved_by_the_owners_wait_only(make_app):
    app = make_app()
    worker = await worker_for(app, handoff_seconds=0.2)
    task_id = await app.store.enqueue_desktop_task(OWNER, "Example")
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    clock = asyncio.get_running_loop().time
    deadline = clock() + 100
    run = Run(task_id, OWNER, "2026-01-01", "", "", frozenset({"handoff"}), 5, deadline, step=None, tool=None, navigation=held())
    assert await worker._ask_about_hold(run, worker.sandbox, 3) is None
    assert 0.1 < run.deadline - deadline < 5
    assert run.navigation.held and run.navigation.owner_asked
    assert await worker._ask_about_hold(run, worker.sandbox, 4) is None  # and not a second time
    assert len(app.bot.of("send", OWNER)) == 1


# ---- the rules on their own -----------------------------------------------------------------------------------------------


def facts(**changes):
    return {"elapsed": 9.0, "writes": 0, "unseen": 0, "open": 0, "failed": 0, "intact": True, "changed": True,
            "unsettled": False, "frames": False, **changes}


def held(brief="Play the word game", target=None, *, values=("crane",), requested=None, baseline=None, complete=True):
    state = Navigation()
    state.begin_submit(
        "https://example.org/", baseline, "#go", brief=brief, requested=requested,
        snapshot={"target": {"tag": "button", "text": "Submit guess", "hasForm": True, "method": "", **(target or {})},
                  "prefilled": list(values), "prefilled_complete": complete},
    )
    state.watch_entry("entry:1", "6 guesses left")
    return state


@pytest.mark.parametrize(("changes", "released"), [
    ({}, True),
    ({"changed": False}, True),  # ignored, and watched for long enough
    ({"changed": False, "elapsed": 3.0}, False),
    ({"elapsed": 1.0}, False),
    ({"changed": False, "writes": 1}, False),
    ({"writes": 1}, False), ({"unseen": 1}, False), ({"frames": True}, False),
    ({"unsettled": True}, False), ({"intact": False}, False), ({"open": 1}, False),
    ({"elapsed": None}, False), ({"writes": None}, False), ({"changed": None, "elapsed": 3.0}, False), ({"unsettled": None}, False),
    ({"elapsed": float("nan")}, False), ({"elapsed": -2}, False), ({"writes": False}, False),
    ({"open": False}, False), ({"failed": False}, False), ({"changed": "unknown"}, False),
])
def test_only_an_entry_that_stayed_on_the_page_is_released(changes, released):
    state = held()
    state.settle_entry({"entry": facts(**changes)})
    assert state.held is not released
    assert (state.pending_problem() is None) is released


def test_a_press_with_no_known_value_that_the_page_ignores_stays_held():
    state = held(values=())
    state.settle_entry({"entry": facts(changed=False)})
    assert state.held
    state.settle_entry({"entry": facts()})
    assert not state.held


@pytest.mark.parametrize("probe", [None, {}, {"entry": None}, {"entry": "ready"}, {"entry": {}}])
def test_no_answer_from_the_page_is_not_evidence(probe):
    state = held()
    assert state.settle_entry(probe) == 0
    assert state.held


@pytest.mark.parametrize(("changes", "released"), [
    ({"writes": 1}, True), ({"writes": 2, "frames": True}, True),
    ({"writes": 1, "open": 1}, False), ({"writes": 1, "failed": 1}, False), ({"writes": 1, "unseen": 1}, False),
    ({"writes": 1, "changed": False}, False), ({"writes": 1, "unsettled": True}, False),
])
def test_an_owners_go_ahead_still_needs_an_answered_write_the_page_shows(changes, released):
    state = held()
    state.owner_key = state.entry_key
    state.settle_entry({"entry": facts(**changes)})
    assert state.held is not released
    assert state.unproven == (Unproven.SENT if released else Unproven.NONE)


def test_an_owners_go_ahead_needs_known_values_and_the_same_control():
    nameless = held(values=())
    nameless.owner_key = nameless.entry_key
    nameless.settle_entry({"entry": facts(writes=1)})
    assert nameless.held
    other = held(target={"text": "Submit score"})
    other.owner_key = held().entry_key
    other.settle_entry({"entry": facts(writes=1)})
    assert other.held


@pytest.mark.parametrize(("changes", "turn"), [
    ({}, True),
    ({"target": {"method": "post"}}, False),  # a form that says it writes
    ({"target": {"text": "Pay now"}}, False), ({"target": {"text": "Place order"}}, False), ({"target": {"text": "Send"}}, False),
    ({"complete": False}, False),  # a password, a token or a field that could not be read
    ({"requested": "payment"}, False), ({"requested": "draft"}, False),
    ({"baseline": {"url": "https://example.org/history", "rows": [], "complete": True}}, False),  # a record can prove it
    ({"brief": "Play the word game and pay for the hint"}, False),
    ({"brief": "Submit the feedback form"}, False), ({"brief": "Submit it"}, False),
    ({"brief": "Enter my details and see what happens"}, False),
    ({"brief": "Play the new video and answer the question"}, False),
    ({"brief": "Solve my problem with the delivery"}, False),
    ({"brief": "Open https://example.org/game/ and enter my details"}, False),
    ({"brief": "Don't play the game, just check its availability"}, False),
    ({"brief": "Play the game", "target": {"text": "Join mailing list"}}, False),
    ({"brief": "Play the game", "target": {"text": "Submit"}}, False),
    ({"brief": "Submit guesses until the puzzle is solved"}, True),
    ({"brief": "Play the game and send me a screenshot"}, True),
    ({"brief": "Play the game and send Sam the score"}, False),
    ({"brief": "Play the game in order to see how it ends"}, True),
])
def test_forms_payments_and_records_are_never_treated_as_a_turn(changes, turn):
    state = held(**changes)
    assert state.turn_based is turn
    state.owner_looked()
    assert state.held
    state.page_read("https://example.org/")
    assert state.held is not turn


@pytest.mark.parametrize("brief,button", [
    ("Sign me up for trivia night", "Join trivia night"), ("RSVP to the quiz night", "Submit answer"),
    ("Enter the crossword contest", "Send answer"), ("Enter the prize quiz", "Submit answer"),
    ("Leave a five star review for the game", "Rate the game"), ("Play the word game", "Enter the prize game"),
    ("Play the quiz", "Join quiz"), ("Play the game", "Submit game rating"),
    ("Look up the rules for the word game", "Submit guess"), ("Play the game", "Submit a game review"),
    ("Look up the answer to this puzzle", "Submit guess"), ("Show me how to play the word game", "Submit guess"),
    ("Play a video about the word game", "Submit guess"), ("Read the rules of play for this quiz", "Submit answer"),
])
def test_an_event_or_record_cannot_be_released_as_a_turn(brief, button):
    state = held(brief, target={"text": button})
    state.owner_looked()
    state.page_read("https://example.org/")
    assert state.held and not state.turn_based


def test_multifield_entries_keep_dom_order_and_repeated_values():
    state = held(values=("1", "2", "1", "3"))
    state.release_entry(Unproven.SHOWN)
    for code in ("3211", "1123", "1213", "1223"):
        snap = {"prefilled": list(code), "prefilled_complete": True}
        assert state.repeats_entry("https://example.org/", snap, submits=True) == (code == "1213")


def test_a_numeric_key_can_extend_a_previous_guess():
    state = held(values=("1",))
    state.release_entry(Unproven.SHOWN)
    state.note_key("1")
    assert not state.repeats_entry("https://example.org/", {}, submits=False)
    state.note_key("2")
    assert not state.repeats_entry("https://example.org/", {}, submits=True)


@pytest.mark.parametrize("url", ["", "https://other.example/", "https://example.org/orders",
                                 "https://example.org/?other", "https://example.org/#other"])
def test_owner_check_does_not_transfer_to_another_page(url):
    state = held()
    state.owner_looked()
    state.page_read(url)
    assert state.held and state.owner_key is None


def test_owner_check_needs_a_known_guess_to_guard_against_repeats():
    state = held(values=())
    state.owner_looked()
    state.page_read("https://example.org/")
    assert state.held and state.owner_key is None


def test_a_snapshot_that_could_not_be_taken_is_never_a_turn():
    state = Navigation()
    state.begin_submit("https://example.org/", None, "#go", brief="Play the word game")
    assert not state.turn_based


def test_done_quotes_need_new_text_that_is_not_a_failure():
    state = held()
    assert state.shows_result("- Solved in 2 guesses", "Orchard Words\nSolved in 2 guesses")
    assert not state.shows_result("6 guesses left", "6 guesses left")
    assert not state.shows_result("Not it, try again", "Not it, try again")


def test_an_entry_after_a_write_that_cannot_be_told_apart_counts_as_a_repeat():
    url, target = "https://example.org/", {"target": {"tag": "body"}}
    state = held(values=())
    state.release_entry(Unproven.SENT)
    assert state.repeats_entry(url, target, submits=True)
    assert not state.repeats_entry(url, target, submits=False)
    for letter in "plumb":
        state.note_key(letter)
    assert not state.repeats_entry(url, target, submits=True)
    assert not state.repeats_entry("https://other.example/", {}, submits=True)
    local = held(values=())
    local.release_entry(Unproven.SHOWN)
    assert not local.repeats_entry(url, target, submits=True)


def test_a_value_filled_for_the_next_entry_survives_the_release():
    state = Navigation(filled={"#a": "one", "#b": "two"})
    state.begin_submit("https://example.org/", None, "#go", brief="Play", snapshot={"target": {"tag": "button", "text": "Guess"}})
    state.filled["#a"] = "three"
    state.release_entry(Unproven.SHOWN)
    assert state.filled == {"#a": "three"}  # "two" is not put back on the page by the next fill's check


async def test_the_observer_leaves_the_page_as_it_was(cdp_browser, tmp_path):
    from desktop_nav_harness import FixtureServer

    with FixtureServer(tmp_path) as server:
        sandbox = ChromiumSandbox(cdp_browser, server)
        url = server.url_for("word_game", "local")
        natives = ("[fetch, XMLHttpRequest.prototype.open, XMLHttpRequest.prototype.send, Navigator.prototype.sendBeacon, "
                   "HTMLFormElement.prototype.submit, WebSocket.prototype.send].every((f) => String(f).includes('[native code]'))")
        try:
            await sandbox.navigate(url)
            assert sandbox._eval(natives) is True
            for token in ("entry:one", "entry:two"):  # the second one takes the first one's place
                started = await sandbox.navigation_probe(None, [], expected_url=url, watch=(token, True))
                assert started["entry"] == "ready" and sandbox._eval(natives) is False
            assert (await sandbox.navigation_probe(None, [], expected_url=url, watch=("entry:one", False)))["entry"] is None
            report = (await sandbox.navigation_probe(None, [], expected_url=url, watch=("entry:two", False)))["entry"]
            assert (report["writes"], report["unseen"], report["changed"], report["intact"]) == (0, 0, False, True)
            sandbox._eval("window.dispatchEvent(new Event('pagehide'))")
            assert sandbox._eval(natives) is True
            sandbox._eval("window.setTimeout = (cb, ms) => { window.expire = {cb, ms}; return 1; }")
            await sandbox.navigation_probe(None, [], expected_url=url, watch=("entry:third", True))
            assert sandbox._eval("expire.ms > 5000 && expire.ms <= 30000")
            # A slow model can spend longer thinking than the hooks live. Finish observing before the next click.
            sandbox._eval("""const later = performance.now() + 31000; performance.now = () => later;
                             document.body.append('Turn over'); expire.cb()""")
            assert sandbox._eval(natives) is True
            late = (await sandbox.navigation_probe(None, [], expected_url=url, watch=("entry:third", False)))["entry"]
            assert late and late["changed"] and late["intact"] and late["elapsed"] >= 30 and not late["writes"]
            assert (await sandbox.navigation_probe(None, [], expected_url=url, watch=("entry:third", False)))["entry"] is None
            for token in ("entry:waiting", "entry:leaving"):
                await sandbox.navigation_probe(None, [], expected_url=url, watch=(token, True))
                sandbox._eval("{ const end = performance.now() + 31000; performance.now = () => end; document.body.append('Next') }")
                if token == "entry:waiting":
                    sandbox._eval("document.body.setAttribute('aria-busy', 'true'); expire.cb(); document.body.removeAttribute('aria-busy')")
                else:
                    sandbox._eval("expire.cb(); window.dispatchEvent(new Event('pagehide'))")
                assert sandbox._eval(natives) is True
                assert (await sandbox.navigation_probe(None, [], expected_url=url, watch=(token, False)))["entry"] is None
        finally:
            sandbox.close()


def test_the_sandbox_double_has_no_probe():
    """The plain worker tests run without page evidence, so nothing there can be released by it."""
    assert getattr(Sandbox(), "navigation_probe", None) is None
