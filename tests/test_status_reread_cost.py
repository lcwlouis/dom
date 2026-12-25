"""Count fresh status reads and check the exact reply the guard delivers."""

import pytest

from dom import projects, turn_ledger
from test_task_status_truth import (
    CARD,
    HELD,
    HELD_LINE,
    PROJECT,
    QUEUED,
    RUNNING_LINE,
    STARTED_LINE,
    WORKED,
    said,
)

RUNNING = QUEUED | {"status": "running"}
WAITING = {"project": PROJECT, "plugin_name": "score_board", "state": projects.BUILD_HELD}


@pytest.mark.parametrize("owner,draft", [
    ("how's your tea?", "all done!"),
    ("is dinner ready yet?", "it's ready"),
])
@pytest.mark.parametrize("tasks", [(), (RUNNING,)], ids=["idle", "running"])
async def test_social_reply_skips_work_reread(owner, draft, tasks):
    reads = []

    async def work_now():
        reads.append("work")
        return tasks, ()

    assert await said(draft, owner=owner, active_desktop_tasks=tasks, work_now=work_now) == [draft]
    # These asks have their own subject, and the drafts name no work.
    assert reads == []


@pytest.mark.parametrize("owner,draft,tasks,builds,expected", [
    ("is the plugin ready?", "yep it's ready", (RUNNING,), (), RUNNING_LINE),
    ("is the plugin ready?", "yep it's ready", (), (WAITING,), HELD_LINE),
    ("did the build finish?", "all done!", (), (), RUNNING_LINE),
    ("so?", "all done!", (RUNNING,), (), RUNNING_LINE),
    ("how's your tea?", "the build finished", (RUNNING,), (), RUNNING_LINE),
    ("how's your tea?", "the plugin is ready", (RUNNING,), (), RUNNING_LINE),
    ("how's your tea?", "the tests pass now", (RUNNING,), (), RUNNING_LINE),
])
async def test_work_claim_reads_fresh_state(owner, draft, tasks, builds, expected):
    reads = []

    async def work_now():
        reads.append("work")
        # Explicit work asks can catch work that appeared during composition.
        return tasks or (() if builds else (RUNNING,)), builds

    assert await said(draft, owner=owner, active_desktop_tasks=tasks, builds=builds, work_now=work_now) == [expected]
    assert reads == ["work"]


@pytest.mark.parametrize("owner,draft", [("ready yet?", "it's ready"), ("so?", "all done!")])
@pytest.mark.parametrize("builds", [(), (WORKED,)], ids=["empty", "finished"])
async def test_subjectless_status_ask_reads_work_that_started_during_composition(owner, draft, builds):
    reads = []

    async def work_now():
        reads.append("work")
        return (RUNNING,), builds

    delivered = await said(draft, owner=owner, builds=builds, work_now=work_now)
    assert (reads, delivered) == (["work"], [RUNNING_LINE])


async def test_approval_reads_the_specific_card_again():
    reads = []

    async def work_now():
        reads.append("work")
        return (), ()

    async def card_now(proposal_id):
        assert proposal_id == CARD[0]["proposal"]
        reads.append("card")
        return {"state": "started", "task": RUNNING}

    assert await said("it's waiting on your OK before I start", HELD, held_cards=CARD,
                      work_now=work_now, card_now=card_now) == [STARTED_LINE]
    assert reads == ["work", "card"]
