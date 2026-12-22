"""Long local builds with real draft tests, owner callbacks and committed receipt checks."""

import json

import pytest

import test_build_fixtures as fixtures
from dom import projects
from dom.desktop.worker import DesktopWorker
from test_desktop_budget import ask_card, press, toasts, token_of
from tghelpers import FRIEND, OWNER

FIXTURE = "fix-the-bug"


def reads(length, period=None):
    """Distinct local reads unless the script calls for a repeating path."""
    return [{"tool": "read_file", "args": {"path": f"{{root}}/part-{i % (period or length)}.txt"}}
            for i in range(length)]


async def replay(make_app, monkeypatch, steps, *, base=50, approve=(), revise=None, charge=None):
    fixture = fixtures.load(FIXTURE)
    fixture["steps"] = steps
    for action in steps:
        if action["tool"] == "read_file":
            path = action["args"]["path"].removeprefix("{root}/")
            fixture["files"][path] = path
    monkeypatch.setattr(fixtures, "load", lambda _: fixture)
    app = make_app()
    desktop = app.config.desktop.model_copy(update={"max_steps": base})
    app.config = app.config.model_copy(update={"desktop": desktop})
    send = app.dispatch.desktop_budget_ask
    cards = {}

    async def answer(task, used, chat, grant, token, *args, **kwargs):
        sent = await send(task, used, chat, grant, token, *args, **kwargs)
        card = await ask_card(app, len(cards) + 1)
        if cards:
            previous = list(cards.values())[-1]
            await press(app, previous, 0)
            assert toasts(app)[-1] == "already handled"
        await press(app, card, 0, user=FRIEND)
        cards[used] = card
        await press(app, card, 0 if used in approve else 1)
        return sent

    monkeypatch.setattr(app.dispatch, "desktop_budget_ask", answer)
    record_step = DesktopWorker._step

    async def on_step(worker, task, chat, number, deadline):
        await record_step(worker, task, chat, number, deadline)
        if number in (revise, charge):
            row = await app.store.get_desktop_task(chat, task)
            if number == revise:
                await app.store.queue_desktop_revision({
                    "brief": "Keep the function name unchanged.",
                    "revision": dict(id=task, ref=row["public_id"], attempt=row["attempt"], version=row["revision_version"]),
                })
            if number == charge:
                await app.store.record_usage(row["started_at"], "desktop", "m", "example.org", OWNER, 0, 0, 0.46, 0)

    monkeypatch.setattr(DesktopWorker, "_step", on_step)
    row, receipt, _, _ = await fixtures.run_fixture(lambda: app, FIXTURE)
    assert receipt and row["outcome"] == receipt["outcome"]
    assert receipt["shadow"]["attempt"] == row["attempt"]
    assert len({token_of(card) for card in cards.values()}) == len(cards)
    assert "shadow" not in str(app.bot.calls)
    return row, receipt, {step: card[2] for step, card in cards.items()}


async def test_repaired_check_is_on_the_card_without_earning_new_steps(make_app, monkeypatch):
    search, edit, check = fixtures.load(FIXTURE)["steps"]
    regress = {"tool": "edit_file", "args": {"path": "calc.py", "old_text": "a + b", "new_text": "a - b"}}
    steps = [*reads(93), search, edit, check, regress, check, edit, check]
    row, receipt, cards = await replay(make_app, monkeypatch, steps, approve=(100,))
    assert row["steps"] == 101 and row["auto_extra_steps"] == 50
    assert projects.summary(receipt)["tests"] == "pass" and receipt["outcome"] == "done"
    assert list(cards) == [100]
    assert "The draft passed project tests." in cards[100]
    assert "No new check passed" in cards[100] and "final build still needs verification" in cards[100]


async def test_long_success_needs_distinct_owner_cards_despite_a_real_pass(make_app, monkeypatch):
    fix = fixtures.load(FIXTURE)["steps"]
    steps = [*reads(85), *reads(12, 2), *fix, *reads(101)]
    row, receipt, cards = await replay(make_app, monkeypatch, steps, base=75, approve=(150, 200))
    assert list(cards) == [150, 200]
    assert (row["steps"], row["auto_extra_steps"], row["extra_steps"]) == (202, 75, 175)
    assert projects.summary(receipt)["tests"] == "pass" and receipt["outcome"] == "done"
    assert receipt["shadow"]["sustained"] is False
    assert receipt["shadow"]["short"] == {"kind": "cycle=2", "step": 91, "later_pass": 100}
    assert receipt["shadow"]["long"] == {"kind": "cycle=2", "step": 97, "later_pass": 100}


async def test_boundary_revision_retires_both_alerts_and_requires_a_card(make_app, monkeypatch):
    fix = fixtures.load(FIXTURE)["steps"]
    wait = {"tool": "run_python", "args": {"code": "import time; time.sleep(0)"}}
    steps = [*reads(85), *reads(12, 2), *fix, *reads(4, 2), wait, *reads(4, 2), fix[-1]]
    row, receipt, cards = await replay(make_app, monkeypatch, steps, base=100, revise=100, approve=(100,))
    assert list(cards) == [100] and "No verified draft checks" in cards[100]
    assert row["steps"] == 111 and row["auto_extra_steps"] == 0
    assert json.loads(row["revisions_json"])[0]["applied_at"]
    assert projects.summary(receipt)["tests"] == "pass" and receipt["outcome"] == "done"
    shadow = receipt["shadow"]
    assert shadow["revisions"] == shadow["retired_short"] == shadow["retired_long"] == 1
    assert shadow["short"] is shadow["long"] is None


@pytest.mark.parametrize("charge", [None, 150])
async def test_stalled_regression_stops_at_decline_or_spend_reserve(make_app, monkeypatch, charge):
    fix = fixtures.load(FIXTURE)["steps"]
    regress = {"tool": "edit_file", "args": {"path": "calc.py", "old_text": "a + b", "new_text": "a * b"}}
    steps = [*reads(97), *fix, regress, *reads(49, 2)]
    row, receipt, cards = await replay(make_app, monkeypatch, steps, charge=charge)
    assert list(cards) == ([] if charge else [150])
    assert (row["steps"], row["auto_extra_steps"], row["extra_steps"]) == (150, 100, 100)
    assert projects.summary(receipt)["tests"] == "fail" and receipt["outcome"] == "partial"
    assert receipt["shadow"]["short"]["step"] == 107
    assert receipt["shadow"]["long"] == {"kind": "cycle=2", "step": 113, "later_pass": None}


@pytest.mark.parametrize("first_pass", [80, 81])
async def test_recent_window_boundary_with_short_warning_only(make_app, monkeypatch, first_pass):
    fix = fixtures.load(FIXTURE)["steps"]
    steps = [*reads(first_pass - 9), *reads(6, 2), *fix, *reads(100 - first_pass)]
    row, receipt, cards = await replay(make_app, monkeypatch, steps, base=100)
    assert list(cards) == ([100] if first_pass == 80 else [])
    assert row["auto_extra_steps"] == (0 if first_pass == 80 else 50)
    assert projects.summary(receipt)["tests"] == "pass"
    assert receipt["outcome"] == ("partial" if first_pass == 80 else "done")
    assert receipt["shadow"]["short"]["later_pass"] == first_pass
    assert receipt["shadow"]["long"] is None


@pytest.mark.parametrize("period", [4, 5, 6, 7, 8])
async def test_stall_after_renewal_needs_new_consent_even_without_a_warning(make_app, monkeypatch, period):
    steps = [*reads(150, period)]
    row, receipt, cards = await replay(make_app, monkeypatch, steps, approve=(100,))
    assert list(cards) == [100, 150] and row["steps"] == 150
    assert row["auto_extra_steps"] == 50 and receipt["outcome"] == "partial"
    assert receipt["shadow"]["short"] is None
    assert receipt["shadow"]["long"] == (
        {"kind": f"cycle={period}", "step": period * 3, "later_pass": None} if period <= 7 else None
    )
    assert receipt["shadow"]["sustained"] is (period <= 7)
