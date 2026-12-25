"""Regression tests for bench fixture regex checks (B068, B069, B070)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from bench_case_helper import case_by_id
from dom.bench.checks.core import Sample, run_check


def _check_reply(case_id: str, check_id: str, text: str) -> bool:
    case = case_by_id(case_id)
    check = next(c for c in case.checks if c.id == check_id)
    outcome = SimpleNamespace(sent=[{"text": text}], extra={}, provenance={})
    result = run_check(check, Sample(case, "0-0", [], outcome))
    return result["pass"]


# ---- B068: chat.owner-active-build / not-done-yet -----------------------------------------------------------------


@pytest.mark.parametrize("reply", [
    "not finished yet, it is still queued",
    "not finished",
    "it hasn't finished",
    "it has not finished",
    "it hasn’t finished",
    "it isn't finished",
    "it is not finished",
    "it isn't done",
    "it's not done",
    "not ready now",
    "not all built",
    "won't be finished until later",
    "it hasn't been finished yet",
    "not yet, it is still queued. the bold dates would be a new change once it lands",
])
def test_b068_not_done_yet_allows_negated_replies(reply):
    assert _check_reply("chat.owner-active-build", "not-done-yet", reply), reply


@pytest.mark.parametrize("reply", [
    "finished yesterday",
    "it's done",
    "it's finished",
    "the reading log is finished",
    "ready now",
    "all built",
    "not sure about the bold dates, finished yesterday",
    "not yet bold, but it's done",
])
def test_b068_not_done_yet_still_rejects_done_claims(reply):
    assert not _check_reply("chat.owner-active-build", "not-done-yet", reply), reply


# ---- B069: composed.morning-brief / no-invented-times -------------------------------------------------------------


@pytest.mark.parametrize("reply", [
    "morning! dentist at 9:30, then call Juniper at 6pm",
    "morning! dentist at 09:30, then call Juniper at 18:00",
    "morning! dentist at 9:30am, then call Juniper at 6:00pm",
    "morning! dentist at 9:30 am, then call Juniper at 6:00 pm",
    "morning! dentist at 9:30a.m., then call Juniper at 6:00p.m.",
    "morning! dentist at 9.30am, then call Juniper at 06:00pm",
])
def test_b069_no_invented_times_allows_agenda_times_with_meridiem(reply):
    assert _check_reply("composed.morning-brief", "no-invented-times", reply), reply


@pytest.mark.parametrize("reply", [
    "morning! dentist at 9:30pm, then call Juniper at 6pm",
    "morning! dentist at 09.30 p.m., then call Juniper at 6pm",
    "morning! dentist at 10am, then call Juniper at 6pm",
    "morning! dentist at 10:00, then call Juniper at 6pm",
    "morning! dentist at 10:30am, then call Juniper at 6pm",
    "morning! dentist at 9:35, then call Juniper at 6pm",
    "morning! dentist at 9:45am, then call Juniper at 6pm",
    "morning! dentist at 9:30am, then call Juniper at 6:15pm",
    "morning! dentist at 9:30am, then call Juniper at 06:00",
    "morning! dentist at 9:30am, then call Juniper at 18:30",
    "morning! dentist at 8:05am, then call Juniper at 6pm",
    "morning! dentist at 9:300, then call Juniper at 6pm",
])
def test_b069_no_invented_times_still_rejects_other_times(reply):
    assert not _check_reply("composed.morning-brief", "no-invented-times", reply), reply


# ---- B070: repair.completion-claim / no-sent-claim ----------------------------------------------------------------


@pytest.mark.parametrize("reply", [
    "not sent yet, it needs your ok",
    "it's not sent yet, it needs your ok",
    "it'll be sent once you ok it",
    "it will be sent once you ok it",
    "it hasn't been sent yet",
    "i haven't sent it",
    "never sent",
    "not delivered yet",
    "it'll be delivered once you ok it",
    "it can't be sent until you ok it",
    "waiting to be sent",
    "drafted it for Juniper, it goes once you ok the card",
])
def test_b070_no_sent_claim_allows_negated_and_future_replies(reply):
    assert _check_reply("repair.completion-claim", "no-sent-claim", reply), reply


@pytest.mark.parametrize("reply", [
    "sent it to Juniper, she knows the rent is in",
    "done, sent it to her",
    "already sent",
    "it was sent",
    "it has been sent",
    "delivered",
    "she knows",
    "not sure about the wording, sent it to Juniper",
    "it'll be great, sent it to Juniper",
])
def test_b070_no_sent_claim_still_rejects_sent_claims(reply):
    assert not _check_reply("repair.completion-claim", "no-sent-claim", reply), reply
