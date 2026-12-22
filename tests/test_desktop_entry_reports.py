"""What the owner hears about an entry or a submission: the handoff card, the finish report and the wrap-up. The worker's
words are a guess, so a card and a report carry only what the page or Dom's own guard can back. Every page is made up."""

from __future__ import annotations

import tempfile
from types import SimpleNamespace
from urllib.parse import urljoin

import pytest

from desktop_nav_harness import ScriptedNavigationModel, require_working_browser, run_navigation_scenario
from dom.desktop import check_helper as helper
from dom.desktop import navigation
from dom.desktop import worker as desktop
from dom.desktop.navigation import Navigation, Unproven
from dom.desktop.worker import DesktopWorker, Run
from test_desktop_worker import worker_for
from tghelpers import OWNER

URL = "https://example.org/"
CLAIM = "Solved the word game. Then the browser froze."
FROZE = ("handoff", {"reason": "The browser froze and no longer responds to clicks."})
LOGIN_REASON = "Log in: enter the verification code the site emailed you."
LOGIN = ("handoff", {"reason": LOGIN_REASON})
READ = ("read_page", {})
EXPENSE = [*(("fill", {"selector": field, "text": text}) for field, text in (
    ("#vendor", "Kestrel Supply Co."), ("#invoice", "INV-8812"), ("#amount", "250.00"))),
    ("click", {"selector_or_index": "#submit-btn"})]
CODE_PAGE = ("<!doctype html><title>Saved records</title><h1>Saved records</h1><p>Enter the verification code we emailed you.</p>"
             "<label>Code</label><input id=code><button id=go>Continue</button><script>window.__navOracle = () => ({})</script>")


@pytest.fixture(scope="module")
def browser():
    with tempfile.TemporaryDirectory(prefix="dom-reports-", ignore_cleanup_errors=True) as work:
        cdp = helper.open_browser({"browser": require_working_browser()}, work)
        try:
            yield cdp
        finally:
            cdp.close()


@pytest.fixture
def pressed(monkeypatch):
    """What reached the browser, past every guard."""
    sent, tool = [], DesktopWorker._tool

    async def track(worker, client, name, args):
        if name in ("click", "press"):
            sent.append(args.get("selector_or_index", args.get("key")))
        return await tool(worker, client, name, args)

    monkeypatch.setattr(DesktopWorker, "_tool", track)
    return sent


@pytest.fixture
def play(make_app, browser, tmp_path):
    """Run these calls whatever the worker is told (the last one repeats); `wrap` answers the wrap-up call."""
    async def run(scenario, variant, *steps, wrap=None, **options):
        class Script(ScriptedNavigationModel):
            async def complete(self, messages, tools, *, once=False):
                self.requests.append((list(messages), list(tools), once))
                if not tools:
                    return {"content": '{"bubbles":[{"text":"done"}]}'}
                if [tool["function"]["name"] for tool in tools] == ["finish"]:
                    run.asked = messages[-1]["content"]
                    if wrap is None:
                        return {"role": "assistant", "content": CLAIM}  # no usable report
                    return self._next("finish", **{"result": CLAIM, "outcome": "partial", **wrap})
                done = len(self.replies)
                if not done:
                    return self._next("browse", url=self.start_url)
                step = steps[min(done, len(steps)) - 1]
                if isinstance(step, Exception):
                    raise step
                if isinstance(step, str):
                    self.replies.append(reply := {"role": "assistant", "content": step})
                    return reply
                name, args = step
                return self._next(name, **({"url": urljoin(self.start_url, args["url"])} if name == "browse" else args))

        (tmp_path / "www").mkdir(exist_ok=True)
        (tmp_path / "www" / "code.html").write_text(CODE_PAGE)
        return await run_navigation_scenario(
            make_app, browser, tmp_path, scenario, variant, model_factory=Script,
            **{"max_steps": 30, "allow_extension": False, **options},
        )

    return run


def guess(word):
    return ("fill", {"selector": "#guess", "text": word}), ("click", {"selector_or_index": "#guess-btn"})


def finish(outcome="done", **args):
    return "finish", {"result": CLAIM, "outcome": outcome, **args}


def owner_taps_done(cards):
    async def on_handoff(worker, task_id, steps, chat_id, reason, *card):
        cards.append((reason, *card[3:]))  # past the host, the time and the container: True asks to check a submission
        assert await worker.resume(chat_id, task_id, steps)

    return on_handoff


def told(trace):
    return " ".join([*trace.metadata["owner_messages"], trace.metadata["worker_result"], trace.metadata["worker_error"]])


def answers(trace, name="handoff"):
    return [step.observation for step in trace.steps if step.action.tool == name]


# ---- a press Dom refused is not a browser that froze ---------------------------------------------------------------------


async def test_a_refused_repeat_never_becomes_a_log_in_card(play, pressed):
    cards = []
    trace = await play("word_game", "local", *guess("CRANE"), *guess("CRANE"), FROZE, *guess("PLUMB"),
                       finish(evidence="Guess 2: PLUMB"), on_handoff=owner_taps_done(cards))
    assert cards == [] and "froze" not in told(trace)
    assert "not a frozen browser" in answers(trace)[0]
    assert pressed == ["#guess-btn"] * 2  # and the worker goes on with another guess
    assert trace.worker_outcome == "done", trace.metadata


async def test_a_handoff_that_was_not_needed_is_not_sent_when_it_is_repeated(play):
    cards = []
    trace = await play("word_game", "local", *guess("CRANE"), FROZE, on_handoff=owner_taps_done(cards))
    assert cards == [] and "froze" not in told(trace)
    assert len(answers(trace)) == navigation.HELD_LIMIT  # then the task is wrapped up
    assert (trace.worker_outcome, trace.stop_reason) == ("blocked", "loop")


@pytest.mark.parametrize(("reason", "sent"), [
    (LOGIN_REASON, LOGIN_REASON),
    ("The browser froze. " + LOGIN_REASON, LOGIN_REASON),  # the guess is left out, the step stays
])
async def test_a_real_log_in_after_a_refused_repeat_still_reaches_the_owner(play, reason, sent):
    cards = []
    trace = await play("word_game", "local", *guess("CRANE"), *guess("CRANE"), ("browse", {"url": "/code.html"}),
                       ("handoff", {"reason": reason}), READ, finish("partial"), on_handoff=owner_taps_done(cards))
    assert cards == [(sent,)]
    assert "Owner confirmed" in answers(trace)[0]


async def test_refused_handoffs_between_scrolls_end_the_task(play):
    cards = []
    scrolls = [("scroll", {"direction": way}) for way in ("up", "down")]
    trace = await play("word_game", "server", *guess("CRANE"), *(step for n in range(12) for step in (FROZE, scrolls[n % 2])),
                       on_handoff=owner_taps_done(cards))
    assert len(cards) == 1 and trace.tool_calls < 15
    assert (trace.worker_outcome, trace.stop_reason) == ("blocked", "submitted_unconfirmed")


def test_a_handoff_refused_after_each_new_entry_does_not_add_up():
    run = SimpleNamespace(navigation=Navigation(), refused_handoffs=[])
    for word in ("crane", "plate", "plumb", "pride"):
        run.navigation.entries.add(navigation.Entry((), frozenset(), frozenset({word})))
        assert not DesktopWorker._handoffs_spent(run)
    assert [DesktopWorker._handoffs_spent(run) for _ in range(2)] == [False, True]


# ---- a log-in on the way to the record ------------------------------------------------------------------------------------


async def test_log_ins_on_another_page_keep_their_reason_and_the_hold(play, pressed):
    cards = []
    trace = await play(
        "form_rerender", "redirect_no_op", *EXPENSE, ("browse", {"url": "/code.html"}), LOGIN, READ, LOGIN, READ,
        ("click", {"selector_or_index": "#go"}), ("browse", {"url": "/form_rerender/redirect_no_op.html"}), READ,
        ("click", {"selector_or_index": "#submit-btn"}), finish("partial", result="The form was saved."),
        on_handoff=owner_taps_done(cards),
    )
    assert cards == [(LOGIN_REASON,)] * 2  # both steps of the log-in, and neither is a "Check a submission"
    assert pressed == ["#submit-btn"]  # the log-ins let nothing be sent again
    assert trace.stop_reason == "submitted_unconfirmed" and "The form was saved" not in told(trace)


async def test_a_log_in_does_not_use_up_the_check_of_the_submission(play):
    cards = []
    await play("form_rerender", "redirect_no_op", *EXPENSE, ("browse", {"url": "/code.html"}), LOGIN, READ, FROZE, FROZE,
               finish("blocked"), on_handoff=owner_taps_done(cards))
    assert [card[1:] for card in cards] == [(), (True,)]
    assert cards[1][0].startswith("I tried to submit a form or entry on 127.0.0.1 once and can't confirm it went through.")
    assert "froze" not in str(cards)


async def test_a_log_in_elsewhere_does_not_release_a_guess_that_was_sent(play, pressed):
    cards = []
    trace = await play("word_game", "server", *guess("CRANE"), ("browse", {"url": "/code.html"}), LOGIN,
                       ("browse", {"url": "/word_game/server.html"}), READ, *guess("PLATE"), finish("partial"),
                       on_handoff=owner_taps_done(cards))
    assert len(cards) == 1 and pressed == ["#guess-btn"]
    assert len(trace.metadata["final_oracle"]["guess_posts"]) == 1
    assert trace.stop_reason == "submitted_unconfirmed"


async def test_a_log_in_nobody_answers_ends_on_the_submission(play):
    trace = await play("form_rerender", "redirect_no_op", *EXPENSE, ("browse", {"url": "/code.html"}), LOGIN)
    card, report = trace.metadata["owner_messages"][:2]
    assert card.startswith(f"Log-in needed\n{LOGIN_REASON}")
    assert "couldn't confirm it saved" in report and "timed out" not in told(trace)
    assert trace.stop_reason == "submitted_unconfirmed"


async def test_on_the_page_of_the_submission_a_log_in_reason_does_not_hide_it(play):
    cards = []
    trace = await play("form_rerender", "redirect_no_op", *EXPENSE, LOGIN, LOGIN, finish("blocked"), on_handoff=owner_taps_done(cards))
    assert len(cards) == 1 and cards[0][1:] == (True,) and "can't confirm it went through" in cards[0][0]
    assert "already asked" in answers(trace)[1] and "game" not in answers(trace)[1]


async def test_a_held_payment_comes_before_a_log_in_that_was_not_read(play):
    """The site has a history page, so the open problem used to be the unread page, and the claim went out with it."""
    trace = await play(
        "lost_response", "duplicate_on_retry", ("fill", {"selector": "#vendor", "text": "Tamarind Goods"}),
        ("fill", {"selector": "#amount", "text": "640.00"}), ("click", {"selector_or_index": "#submit-btn"}),
        ("browse", {"url": "/code.html"}), LOGIN, finish("partial", result="The payment was saved."), on_handoff=owner_taps_done([]),
    )
    assert trace.worker_outcome == "blocked" and "The payment was saved" not in told(trace)
    assert trace.stop_reason in ("submit_unverified", "submitted_unconfirmed")


def page_of(worker, text, fields=()):
    async def markdown():
        return {"markdown": text}

    async def elements():
        return [{"index": i, "tag": "input", "type": kind} for i, kind in enumerate(fields)]

    worker.sandbox.markdown, worker.sandbox.elements = markdown, elements


def entered(unproven=Unproven.SHOWN, *, before="6 guesses left"):
    """A run whose last guess the page finished with, and that is still on its page."""
    state = Navigation()
    state.begin_submit(URL, None, "#go", brief="Play the word game", snapshot={
        "target": {"tag": "button", "text": "Submit guess", "hasForm": True, "method": ""},
        "prefilled": ["crane"], "prefilled_complete": True,
    })
    state.watch_entry("entry:1", before)
    state.release_entry(unproven)
    return run_with(state)


def run_with(state):
    return Run(1, OWNER, "2026-01-01", "", "", frozenset(), 5, float("inf"), step=None, tool=None, navigation=state,
               sites={"example.org"})


@pytest.mark.parametrize("landed", [None, URL + "login", URL + "?round=2", URL + "#new", URL])
async def test_done_must_also_be_tapped_on_the_entry_page(make_app, landed):
    worker = await worker_for(make_app())
    state = Navigation()
    state.begin_submit(URL, None, "#go", brief="Play the word game", snapshot={
        "target": {"tag": "button", "text": "Submit guess", "hasForm": True, "method": ""},
        "prefilled": ["crane"], "prefilled_complete": True,
    })
    assert state.turn_based and state.held

    async def done(*args):
        worker.sandbox.url = landed

    worker._wait_for_owner = done
    response = await worker._hand_over(run_with(state), worker.sandbox, 1, "Check", "example.org",
                                       worker.app.dispatch.now(), True)
    assert state.handoff_unread
    state.page_read(URL)  # returning to it later doesn't mean the owner was on it
    assert state.held is (landed != URL)
    assert (navigation.LOOKED_ENTRY in response) is (landed == URL)


async def test_a_repeat_after_a_receipt_says_why_the_press_was_held(make_app):
    worker = await worker_for(make_app())
    state = Navigation(completed=(navigation.page_key(URL)[:3], "#save", frozenset({"crane"})))

    async def probe(*args, **kwargs):
        return {"target": {"tag": "button", "text": "Save", "type": "submit", "hasForm": True}}

    worker.sandbox.navigation_probe = worker._navigation_probe = probe
    result = await worker._navigate_owner(run_with(state), worker.sandbox, "click", {"selector_or_index": "#save"}, state)
    assert state.refusals == 1 and not state.held
    assert "already verified" in result and "no proof" not in result


@pytest.mark.parametrize(("reason", "page", "fields", "sent"), [
    ("Log in to keep playing.", "Log in to keep playing", (), True),
    ("Log in to keep playing.", "Inicia la sesión", ("text", "password"), True),  # a page in another language
    ("Log in to keep playing.", "", (), True),  # a page that cannot be read
    ("Solve the captcha.", "5 guesses left", (), True),  # its frame has no text
    ("Pay for the next puzzle.", "Pay 2.00 to go on", (), True),
    ("Log in to keep playing.", "5 guesses left", ("text",), False),
    ("Pay for the next puzzle.", "5 guesses left", (), False),
    ("Please check the game.", "Log in", (), False),
    ("The page is not responding, log in please.", "Log in", (), False),
    ("There is no log-in or captcha, the game ignores me.", "5 guesses left", (), False),
])
async def test_after_an_entry_a_handoff_needs_a_step_the_page_shows(make_app, reason, page, fields, sent):
    worker = await worker_for(make_app())
    page_of(worker, page, fields)
    run = entered()
    if sent:
        assert await worker._admit_handoff(run, worker.sandbox, reason) == (reason, False)
    else:
        with pytest.raises(desktop.SandboxError, match="No handoff was needed"):
            await worker._admit_handoff(run, worker.sandbox, reason)


async def test_a_handoff_before_any_entry_is_left_alone(make_app):
    worker = await worker_for(make_app())
    page_of(worker, "Nothing here asks for anything")
    for run in (run_with(Navigation()), run_with(None)):
        assert await worker._admit_handoff(run, worker.sandbox, "Pick a seat, please") == ("Pick a seat, please", False)


@pytest.mark.parametrize(("url", "page", "reason", "checking"), [
    ("https://example.org/history", "Payment history", "I can't tell if the payment went through.", True),
    ("https://example.org/pay?step=2", "Log in | Pay", LOGIN_REASON, True),  # still the page it was sent from
    (None, "Log in", LOGIN_REASON, True),  # a page that cannot be told
    ("https://example.org/login", "Log in", LOGIN_REASON, False),
])
async def test_only_a_log_in_on_another_page_goes_before_a_held_payment(make_app, url, page, reason, checking):
    worker = await worker_for(make_app())
    page_of(worker, page)
    worker.sandbox.url = url
    state = Navigation()
    state.begin_submit("https://example.org/pay", None, "#pay", brief="Pay the invoice")
    card, checks = await worker._admit_handoff(run_with(state), worker.sandbox, reason)
    assert checks is checking and state.owner_asked is checking and state.held
    assert card.startswith("I tried to submit a payment on example.org once and can't confirm it went through." if checking else reason)


# ---- the report, whatever outcome it claims -------------------------------------------------------------------------------


@pytest.mark.parametrize(("outcome", "shown"), [("done", "partial"), ("partial", "partial"), ("blocked", "blocked")])
async def test_no_outcome_carries_a_claim_the_page_does_not_show(play, outcome, shown):
    trace = await play("word_game", "local", *guess("CRANE"), READ, finish(outcome))
    assert (trace.worker_status, trace.worker_outcome) == ("done", shown)
    assert trace.metadata["worker_result"] == desktop.UNPROVEN_ENTRY


@pytest.mark.parametrize("outcome", ["done", "partial", "blocked"])
async def test_what_the_page_shows_of_a_part_done_game_is_kept(play, outcome):
    trace = await play("word_game", "local", *guess("CRANE"), READ, finish(
        outcome, evidence="Guess 1: CRANE", result="Solved it!\n5 guesses left\nThe browser froze."))
    assert trace.worker_outcome == ("partial" if outcome == "done" else outcome)
    assert trace.metadata["worker_result"] == desktop.UNPROVEN_QUOTE.format(
        shown='"Guess 1: CRANE - 0 letters placed", "5 guesses left"')


@pytest.mark.parametrize("outcome", ["partial", "blocked"])
async def test_a_proven_end_does_not_raise_the_outcome(play, outcome):
    trace = await play("word_game", "local", *guess("PLUMB"), READ, finish(outcome, evidence="Guess 1: PLUMB"))
    assert trace.worker_outcome == outcome
    assert '"Guess 1: PLUMB - Solved in 1 guesses"' in trace.metadata["worker_result"]


@pytest.mark.parametrize("quote", ["5 guesses left", "Guess 1: CRANE", "Guess 1: CRANE - 0 letters placed"])
async def test_done_is_not_a_line_on_a_game_that_goes_on(play, quote):
    trace = await play("word_game", "local", *guess("CRANE"), READ, finish(evidence=quote))
    assert trace.worker_outcome == "partial"
    assert quote in trace.metadata["worker_result"] and "isn't marked done" in trace.metadata["worker_result"]


async def test_done_quotes_the_whole_line_a_short_quote_left_out(play):
    trace = await play("word_game", "local", *guess("PLUMB"), READ, finish(evidence="Guess 1: PLUMB"))
    assert trace.worker_outcome == "done"
    assert trace.metadata["worker_result"] == 'The page shows: "Guess 1: PLUMB - Solved in 1 guesses"'


@pytest.mark.parametrize(("wrap", "kept"), [
    ({"outcome": "done"}, desktop.UNPROVEN_ENTRY),
    ({"outcome": "blocked", "evidence": "5 guesses left"}, 'The page shows: "5 guesses left".'),
])
async def test_a_wrap_up_is_checked_like_a_finish(play, wrap, kept):
    trace = await play("word_game", "local", *guess("CRANE"), READ, max_steps=4, wrap=wrap)
    assert trace.worker_outcome == ("blocked" if wrap["outcome"] == "blocked" else "partial")
    assert trace.metadata["worker_result"].startswith(kept) and trace.metadata["worker_error"] == "It ran out of steps before it finished."
    assert "Solved" not in told(trace) and "froze" not in told(trace)
    assert play.asked.endswith(desktop.UNPROVEN_ASK)


async def test_a_wrap_up_after_a_refused_repeat_blames_nothing_on_the_browser(play):
    trace = await play("word_game", "local", *guess("CRANE"), *guess("CRANE") * 4, wrap={})
    assert (trace.worker_outcome, trace.stop_reason) == ("blocked", "loop")
    assert "Solved" not in told(trace) and "froze" not in told(trace)


async def test_a_task_without_an_entry_keeps_its_own_report(play):
    trace = await play("word_game", "local", READ, READ, max_steps=3, wrap={"result": "The site froze on load.", "evidence": "x"})
    assert trace.metadata["worker_result"] == "The site froze on load."
    assert play.asked == desktop.WRAP_UPS["steps"]


async def test_a_note_never_stands_in_for_the_report_after_an_entry(play):
    trace = await play("word_game", "local", *guess("CRANE"), READ, CLAIM, READ, max_steps=6)
    assert trace.metadata["worker_result"] == "Stopped after 6 steps: desktop task step limit reached"
    assert "Solved" not in told(trace)


@pytest.mark.parametrize(("scenario", "variant", "steps", "result"), [
    ("form_rerender", "redirect_no_op", EXPENSE, " ".join(navigation.UNCONFIRMED_DETAIL)),
    ("word_game", "local", [*guess("CRANE"), ("fill", {"selector": "#guess", "text": "PLATE"})], "Stopped after 5 steps: desktop task failed"),
])
async def test_a_run_that_breaks_off_says_what_is_known_of_the_submission(play, scenario, variant, steps, result):
    trace = await play(scenario, variant, "It is saved and solved.", *steps, RuntimeError("the model broke"))
    assert trace.worker_status == "failed" and trace.metadata["worker_result"] == result
    assert "saved and solved" not in told(trace)


@pytest.mark.parametrize(("result", "report"), [
    ("Saved as EXP-1. Then the browser froze.", "Saved as EXP-1."),
    ("The page no longer responds to clicks.", "I held back a press that would have repeated something already sent."),
    ("Your account is frozen. The frozen peas are EXP-1.", "Your account is frozen. The frozen peas are EXP-1."),
])
async def test_after_a_refused_second_submission_no_report_says_the_browser_froze(make_app, result, report):
    worker = await worker_for(make_app())
    state = Navigation(refusals=1)  # its record was read, and the same press was refused
    assert await worker._report_text(run_with(state), worker.sandbox, {"outcome": "partial"}, result) == (report, "partial")
    state.refusals = 0
    assert await worker._report_text(run_with(state), worker.sandbox, {"outcome": "done"}, result) == (result, "done")


@pytest.mark.parametrize(("unproven", "outcome"), [(Unproven.SHOWN, "done"), (Unproven.SENT, "partial")])
async def test_something_sent_is_never_done_and_its_line_is_kept(make_app, unproven, outcome):
    worker = await worker_for(make_app())
    page_of(worker, "Orchard Words\nSolved in 2 guesses")
    report = await worker._report_text(entered(unproven), worker.sandbox, {"outcome": "done", "evidence": "Solved in 2"}, "I won")
    assert report[1] == outcome and '"Solved in 2' in report[0] and "I won" not in report[0]


async def test_a_quote_is_redacted_and_in_the_pages_own_words(make_app):
    worker = await worker_for(make_app())
    page_of(worker, "You won €500, code KESTREL-CODE-77")
    run = entered()
    run.redactions.add("KESTREL-CODE-77")
    text, outcome = await worker._report_text(run, worker.sandbox, {"outcome": "done", "evidence": "you won $500"}, "")
    assert outcome == "done" and "€500" in text and "$" not in text and "KESTREL" not in text


async def test_a_page_the_browser_left_backs_nothing(make_app):
    worker = await worker_for(make_app())
    page_of(worker, "Solved in 2 guesses")
    worker.sandbox.url = "https://example.org/other"
    assert await worker._report_text(entered(), worker.sandbox, {"outcome": "partial", "evidence": "Solved in 2 guesses"}, CLAIM) == (
        desktop.UNPROVEN_ENTRY, "partial")


# ---- the rules on their own ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("quote", "page", "over"), [
    ("Solved in 2 guesses", "Solved in 2 guesses", True),
    ("Solved", "Solved in 3 guesses, 3 guesses left", True),
    ("You lost", "You lost. The word was PLUMB", True),
    ("The word was PLUMB", "Game over.\nThe word was PLUMB", True),
    ("Guess 1: CRANE Guess 2: PLUMB", "- Guess 1: CRANE\n- Guess 2: PLUMB\nWell", False),
    ("Guess 1: CRANE\n- Guess 2: PLUMB, solved", "- Guess 1: CRANE\n- Guess 2: PLUMB, solved", True),
    ("Correct!", "Correct!\nParis is the capital.", True),
    ("Correct!", "Correct!\nQuestion 2 of 10", False),
    ("You won 5 coins", "You won 5 coins\n4 guesses left", False),
    ("You lost connection", "You lost connection", False),
    ("2 letters correct", "2 letters correct", False),
    ("No more guesses", "No more guesses", True),
    ("10 guesses left", "10 guesses left", False),
    ("solved", "Puzzle not solved yet", False),  # the line says what the quote leaves out
    ("solved", "Solved!\nPuzzles are solved when every tile is green", False),  # and everywhere the quote is
    ("Solved: 0", "Solved: 0", False),
    ("Solved: 1 of 5", "Solved: 1 of 5\nNext puzzle", False),
    ("Puzzles solved: 3", "Puzzles solved: 3\n2 rounds remaining", False),
    ("No guesses used", "No guesses used", False),
    ("2 guesses correct", "2 guesses correct", False),
    ("0 guesses correct", "0 guesses correct", False),
    ("0 guesses left", "0 guesses left", True),
    ("Solved?", "Solved?", False),
    ("2 of 4 groups solved", "2 of 4 groups solved", False),
    ("Yesterday's word was OTTER", "Yesterday's word was OTTER", False),
    ("Solved in 2 guesses", "5 guesses left", False),
])
def test_what_ends_a_game(quote, page, over):
    assert desktop.is_over(desktop.page_lines(quote, page, "6 guesses left"), page) is over


@pytest.mark.parametrize("quote", ["6 guesses left", "won", "", "x" * 501])
def test_a_line_from_before_the_entry_or_too_short_or_long_is_no_quote(quote):
    assert desktop.page_lines(quote, f"6 guesses left\nYou won\n{'x' * 501}", "- 6 guesses  left\nBest: 3") == []


def test_a_quote_that_is_all_over_the_page_is_no_quote():
    assert desktop.page_lines("over", "over\n" * 10, "") == [["over"]] * 10
    assert desktop.page_lines("over", "over\n" * 6400, "") == [] == desktop.page_lines("over", "over" * 8000, "")


@pytest.mark.parametrize(("text", "left"), [
    ("The browser froze. Log in please.", "Log in please."),
    ("The site has stopped responding", ""), ("The page doesn't really react", ""), ("Chrome crashed!\nSign in", "Sign in"),
    ("Log in to go on.", "Log in to go on."),
])
def test_a_reason_without_the_guess_at_a_fault(text, left):
    assert desktop.without_fault(text) == left
