import assert from "node:assert/strict";
import { describe, it } from "node:test";
import type { DeskData, DeskHistory, DeskTask, TaskInspect } from "../src/lib/api.ts";
import {
  compactInspectLine,
  currentScreen,
  inspectorTabs,
  deskTaskDeepLink,
  formatObservationAge,
  formatStepBudget,
  guardDeskData,
  inspectHeadlineSentence,
  markDisconnected,
  parseAttemptParam,
  reconcileDeskSnapshot,
  selectScopedObservations,
} from "../src/lib/components/work/build-inspector.ts";

function makeInspect(overrides: Partial<TaskInspect> = {}): TaskInspect {
  return {
    attempt: 1,
    active_attempt: 1,
    is_active_attempt: true,
    headline: "Testing group sync · Window A changed",
    summary: "Testing group sync: window a changed.",
    last_action: "Testing group sync",
    last_outcome: "changed",
    last_result: "Window A changed",
    last_at: "2026-11-22T20:29:45+00:00",
    age_seconds: 15,
    age_label: "15s ago",
    observations: [
      {
        attempt: 1,
        seq: 2,
        kind: "accept",
        phase: "group_sync",
        outcome: "changed",
        artifact_kind: "window_a",
        reason: null,
        at: "2026-11-22T20:29:45+00:00",
        action_label: "Testing group sync",
        outcome_label: "Window A changed",
        summary: "Testing group sync · Window A changed",
        reason_label: null,
      },
      {
        attempt: 1,
        seq: 1,
        kind: "run_check",
        phase: "unit_tests",
        outcome: "failed",
        artifact_kind: "tests",
        reason: "tests",
        at: "2026-11-22T20:29:10+00:00",
        action_label: "Running project tests",
        outcome_label: "Tests failed",
        summary: "Running project tests · Tests failed",
        reason_label: "Project tests failed",
      },
    ],
    ...overrides,
  };
}

function makeDesk(overrides: Partial<DeskData> = {}): DeskData {
  return {
    enabled: true,
    status: "ready",
    container: "default",
    on_this_machine: true,
    error: null,
    handoff_host: null,
    task: null,
    viewer: "",
    containers: [],
    hosts: [],
    history: [],
    ...overrides,
  };
}

function makeTask(overrides: Partial<DeskTask> = {}): DeskTask {
  return {
    id: "d000000000000001",
    status: "running",
    attempt: 1,
    steps: 12,
    steps_budget: 50,
    extra_steps: 0,
    auto_extra_steps: 0,
    total_steps_budget: 50,
    brief: "Build tally plugin",
    error: null,
    created_at: "2026-11-22T20:25:00+00:00",
    inspect: makeInspect(),
    ...overrides,
  };
}

describe("build-inspector copy derivation", () => {
  it("falls back to No activity reported yet when no telemetry exists", () => {
    assert.equal(compactInspectLine(null), "No activity reported yet");
    assert.equal(compactInspectLine({ inspect: undefined }), "No activity reported yet");
    assert.equal(inspectHeadlineSentence(undefined), "No activity reported yet.");
  });

  it("derives compact line, sentence, age, and budget copy from allowlisted telemetry", () => {
    const task = makeTask({
      steps: 41,
      steps_budget: 30,
      extra_steps: 30,
      auto_extra_steps: 15,
      total_steps_budget: 60,
    });
    assert.equal(compactInspectLine(task), "Testing group sync · Window A changed");
    assert.equal(inspectHeadlineSentence(task.inspect), "Testing group sync: window a changed.");
    assert.equal(formatStepBudget(task), "41 of 60 steps (15 auto-added, 15 added)");
    assert.equal(
      formatObservationAge(task.inspect, new Date("2026-11-22T20:30:00Z")),
      "15s ago",
    );
  });

  it("builds and parses task deep links with attempt", () => {
    assert.equal(deskTaskDeepLink("d000000000000001", 2), "/app/work?task=d000000000000001&attempt=2");
    assert.equal(parseAttemptParam("2"), 2);
    assert.equal(parseAttemptParam("0"), null);
    assert.equal(parseAttemptParam("abc"), null);
  });
});

describe("build-inspector stale-response and isolation guards", () => {
  it("terminal result arriving before an older active poll wins", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const terminalDesk = makeDesk({
      history: [
        {
          id: "d000000000000001",
          status: "done",
          container: "default",
          steps: 18,
          attempt: 1,
          steps_budget: 50,
          extra_steps: 0,
          total_steps_budget: 50,
          brief: "Build tally plugin",
          result: "Done.",
          error: "",
          finished: "Sun 22 Nov 20:30",
          created_at: "2026-11-22T20:25:00+00:00",
          finished_at: "2026-11-22T20:30:00+00:00",
          receipt_lines: ["Tests: pass"],
        },
      ],
    });
    const settled = reconcileDeskSnapshot(null, terminalDesk, target);
    assert.ok(settled);
    assert.equal(settled.status, "done");

    const stalePoll = makeDesk({
      task: makeTask({ status: "running", steps: 10 }),
    });
    const afterStale = reconcileDeskSnapshot(settled, stalePoll, target);
    assert.ok(afterStale);
    assert.equal(afterStale.status, "done");
    assert.equal(afterStale.steps, 18);

    const guarded = guardDeskData(terminalDesk, stalePoll);
    assert.equal(guarded.task, null);
  });

  it("ignores lower seq independently even when steps increased", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const newer = reconcileDeskSnapshot(null, makeDesk({ task: makeTask({ steps: 10 }) }), target);
    assert.ok(newer);
    const lowerSeqHigherSteps = makeInspect({
      observations: [makeInspect().observations[1]], // seq 1 < seq 2
      headline: "Running project tests · Tests failed",
    });
    const out = reconcileDeskSnapshot(
      newer,
      makeDesk({ task: makeTask({ steps: 15, inspect: lowerSeqHigherSteps }) }),
      target,
    );
    assert.ok(out);
    assert.equal(out.inspect?.observations[0]?.seq, 2);
    assert.equal(out.steps, 10);
  });

  it("ignores lower steps independently when observation seq is equal", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const newer = reconcileDeskSnapshot(null, makeDesk({ task: makeTask({ steps: 14 }) }), target);
    assert.ok(newer);
    const out = reconcileDeskSnapshot(
      newer,
      makeDesk({ task: makeTask({ steps: 9, inspect: makeInspect() }) }), // same seq 2, lower steps
      target,
    );
    assert.ok(out);
    assert.equal(out.steps, 14);
  });

  it("filters mixed attempts inside one inspect payload in selectScopedObservations", () => {
    const mixed = makeInspect({
      attempt: 1,
      observations: [
        ...makeInspect().observations,
        {
          attempt: 2,
          seq: 1,
          kind: "browse",
          phase: "explore",
          outcome: "ok",
          artifact_kind: "page",
          reason: null,
          at: "2026-11-22T20:29:50+00:00",
          action_label: "Opening page",
          outcome_label: "Page confirmed",
          summary: "Opening page · Page confirmed",
          reason_label: null,
        },
      ],
    });
    const scoped = selectScopedObservations(mixed, { taskId: "d000000000000001", attempt: 1 });
    assert.equal(scoped.length, 2);
    assert.ok(scoped.every((obs) => obs.attempt === 1));
    assert.deepEqual(selectScopedObservations(makeInspect({ attempt: 2 }), { taskId: "d000000000000001", attempt: 1 }), []);
  });

  it("rejects mismatched inspect attempts in buildSnapshotFromActive and buildSnapshotFromHistory", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const wrongActive = reconcileDeskSnapshot(
      null,
      makeDesk({ task: makeTask({ attempt: 2, inspect: makeInspect({ attempt: 2 }) }) }),
      target,
    );
    assert.ok(wrongActive);
    assert.equal(wrongActive.inspect, null);

    const wrongHistory = reconcileDeskSnapshot(
      null,
      makeDesk({
        history: [
          {
            id: "d000000000000001",
            status: "done",
            container: "default",
            steps: 18,
            attempt: 2,
            steps_budget: 50,
            extra_steps: 0,
            total_steps_budget: 50,
            brief: "Build tally plugin",
            result: "Done.",
            error: "",
            finished: "Sun 22 Nov 20:30",
            created_at: "2026-11-22T20:25:00+00:00",
            finished_at: "2026-11-22T20:30:00+00:00",
            receipt_lines: ["Tests: pass"],
            inspect: makeInspect({ attempt: 2 }),
          },
        ],
      }),
      target,
    );
    assert.ok(wrongHistory);
    assert.equal(wrongHistory.inspect, null);
  });

  it("keeps pinned older attempt inspect frozen even when active attempt advances", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const pinned = reconcileDeskSnapshot(null, makeDesk({ task: makeTask({ attempt: 1, steps: 12 }) }), target);
    assert.ok(pinned);

    const nextActive = reconcileDeskSnapshot(
      pinned,
      makeDesk({
        task: makeTask({
          attempt: 2,
          steps: 40,
          inspect: makeInspect({ attempt: 2, active_attempt: 2, headline: "Opening page · Page confirmed" }),
        }),
      }),
      target,
    );
    assert.ok(nextActive);
    assert.equal(nextActive.attempt, 1);
    assert.equal(nextActive.steps, 12);
    assert.equal(nextActive.inspect?.headline, "Testing group sync · Window A changed");

    // The poll carries the pinned attempt's own observations (same seq): steps stay frozen, the current attempt updates.
    const withFocused = reconcileDeskSnapshot(
      pinned,
      makeDesk({
        task: makeTask({ attempt: 2, steps: 40, inspect: makeInspect({ attempt: 2, active_attempt: 2 }) }),
        focused_inspect: makeInspect({ attempt: 1, active_attempt: 2, is_active_attempt: false }),
      }),
      target,
    );
    assert.ok(withFocused);
    assert.equal(withFocused.steps, 12);
    assert.equal(withFocused.activeAttempt, 2);
    assert.equal(withFocused.inspect?.attempt, 1);

    // A final observation the pinned attempt made before the retry is taken, without taking the new attempt's steps.
    const base = makeInspect();
    const finalObs = { ...base.observations[0], seq: 3, outcome_label: "Window B changed" };
    const withFinal = reconcileDeskSnapshot(
      withFocused,
      makeDesk({
        task: makeTask({ attempt: 2, steps: 41, inspect: makeInspect({ attempt: 2, active_attempt: 2 }) }),
        focused_inspect: makeInspect({
          attempt: 1,
          active_attempt: 2,
          is_active_attempt: false,
          observations: [finalObs, ...base.observations],
        }),
      }),
      target,
    );
    assert.ok(withFinal);
    assert.equal(withFinal.steps, 12);
    assert.equal(withFinal.inspect?.observations[0]?.seq, 3);
  });

  it("ignores a focused_inspect for another attempt on the active row", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const snap = reconcileDeskSnapshot(
      null,
      makeDesk({
        task: makeTask({ attempt: 1, inspect: makeInspect({ attempt: 1 }) }),
        focused_inspect: makeInspect({ attempt: 3, active_attempt: 1, headline: "Other attempt" }),
      }),
      target,
    );
    assert.ok(snap);
    assert.equal(snap.inspect?.attempt, 1);
    assert.notEqual(snap.inspect?.headline, "Other attempt");
  });

  it("guardDeskData keeps the newer poll only when it is ahead on the same inspect attempt", () => {
    // Equal seq, fewer steps: stale.
    const prev = makeDesk({ task: makeTask({ attempt: 1, steps: 12 }) });
    const fewerSteps = makeDesk({ task: makeTask({ attempt: 1, steps: 9 }) });
    assert.equal(guardDeskData(prev, fewerSteps).task?.steps, 12);
    // Same task attempt but the inspect payload is for another attempt: not compared, the incoming poll wins.
    const otherInspect = makeDesk({
      task: makeTask({
        attempt: 1,
        steps: 9,
        inspect: makeInspect({ attempt: 2, observations: [makeInspect().observations[1]] }),
      }),
    });
    assert.equal(guardDeskData(prev, otherInspect).task?.steps, 9);
  });

  it("uses focused_inspect when requesting an older attempt while a newer attempt is active", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const snap = reconcileDeskSnapshot(
      null,
      makeDesk({
        task: makeTask({
          attempt: 2,
          steps: 3,
          inspect: makeInspect({ attempt: 2, active_attempt: 2, headline: "No activity reported yet", observations: [] }),
        }),
        focused_inspect: makeInspect({ attempt: 1, active_attempt: 2, is_active_attempt: false }),
      }),
      target,
    );
    assert.ok(snap);
    assert.equal(snap.attempt, 1);
    assert.equal(snap.activeAttempt, 2);
    assert.equal(snap.inspect?.attempt, 1);
    assert.equal(snap.inspect?.headline, "Testing group sync · Window A changed");
  });

  it("guards active-task stale responses and compares inspect attempts in guardDeskData", () => {
    const prev = makeDesk({ task: makeTask({ attempt: 1, steps: 12 }) });
    const staleLowerSeq = makeDesk({
      task: makeTask({
        attempt: 1,
        steps: 15,
        inspect: makeInspect({ attempt: 1, observations: [makeInspect().observations[1]] }),
      }),
    });
    assert.equal(guardDeskData(prev, staleLowerSeq).task?.inspect?.observations[0]?.seq, 2);

    const terminalPrev = makeDesk({ task: makeTask({ status: "done", steps: 20 }) });
    const staleRunning = makeDesk({ task: makeTask({ status: "running", steps: 10 }) });
    assert.equal(guardDeskData(terminalPrev, staleRunning).task?.status, "done");

    // Newer attempt starting at seq 1 / steps 1 must NOT be dropped by attempt 1's higher seq/steps.
    const olderAttempt = makeDesk({ task: makeTask({ attempt: 1, steps: 20 }) });
    const newerAttempt = makeDesk({
      task: makeTask({
        attempt: 2,
        steps: 1,
        inspect: makeInspect({ attempt: 2, active_attempt: 2, observations: [makeInspect().observations[1]] }),
      }),
    });
    const accepted = guardDeskData(olderAttempt, newerAttempt);
    assert.equal(accepted.task?.attempt, 2);
    assert.equal(accepted.task?.steps, 1);

    // Stale older-attempt poll must not overwrite newer attempt.
    assert.equal(guardDeskData(newerAttempt, olderAttempt).task?.attempt, 2);
  });

  it("isolates reused containers and clears disconnected when the task is gone", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const snap1 = reconcileDeskSnapshot(null, makeDesk({ task: makeTask() }), target);
    assert.ok(snap1);

    // Reused container starts task 2: task 1's snapshot never takes task 2's data.
    const reused = reconcileDeskSnapshot(
      snap1,
      makeDesk({
        task: makeTask({
          id: "d000000000000002",
          brief: "Another task",
          inspect: makeInspect({ headline: "Opening page · Page confirmed" }),
        }),
      }),
      target,
    );
    assert.ok(reused);
    assert.equal(reused.taskId, "d000000000000001");
    assert.equal(reused.inspect?.headline, "Testing group sync · Window A changed");

    // Disconnected keeps the dated safe observations, and clears once the task is gone on a fresh response.
    const disc = markDisconnected(snap1);
    assert.ok(disc);
    assert.equal(disc.disconnected, true);
    assert.equal(disc.inspect?.observations.length, 2);

    const recoveredGone = reconcileDeskSnapshot(disc, makeDesk({ task: null, history: [] }), target);
    assert.ok(recoveredGone);
    assert.equal(recoveredGone.disconnected, false);
  });
});

it("keeps a finished subscription build headless in history", () => {
  const taskId = "d000000000000001";
  const historyRow: DeskHistory = {
    id: taskId,
    status: "done",
    container: "default",
    steps: 18,
    steps_budget: 50,
    extra_steps: 0,
    attempt: 1,
    brief: "Build tally plugin",
    result: "Done",
    error: "",
    finished: "",
    created_at: "2026-11-22T20:25:00+00:00",
    finished_at: "2026-11-22T20:30:00+00:00",
    headless: true,
  };
  const snapshot = reconcileDeskSnapshot(null, makeDesk({ history: [historyRow] }), { taskId, attempt: 1 });
  assert.equal(snapshot?.headless, true);
});

it("keeps the new attempt isolated when an old terminal response arrives late", () => {
  const task = makeTask({ attempt: 2, inspect: makeInspect({ attempt: 2, active_attempt: 2 }) });
  const target = { taskId: task.id, attempt: 2 };
  const fresh = makeDesk({ task });
  const delayed = makeDesk({ history: [{ ...makeTask(), status: "done", receipt_lines: ["Old receipt"] } as DeskHistory] });
  const snapshot = reconcileDeskSnapshot(null, fresh, target);
  assert.equal(reconcileDeskSnapshot(snapshot, delayed, target)?.status, "running");
  assert.equal(guardDeskData(fresh, delayed).task?.attempt, 2);
});

it("only displays fresh, connected evidence for this running task and attempt", () => {
  const task = makeTask();
  const snapshot = reconcileDeskSnapshot(null, makeDesk({ task }), { taskId: task.id, attempt: 1 })!;
  const screen = { taskId: task.id, attempt: 1, at: "2026-11-22T20:29:45Z", host: "example.org", png: "png" };
  const now = Date.parse(screen.at);
  const desk = { ...makeDesk({ task }), screen };
  assert.deepEqual(inspectorTabs(snapshot).map(tab => tab.id), ["activity", "screen", "changes"]);
  assert.equal(currentScreen(desk, snapshot, now), screen);
  assert.equal(currentScreen(desk, snapshot, now + 60_000), undefined);
  for (const changed of [{ headless: true }, { disconnected: true }, { status: "done" }, { activeAttempt: 2 },
    { taskId: "another" }, { attempt: 2 }]) {
    assert.equal(currentScreen(desk, { ...snapshot, ...changed }, now), undefined);
  }
  assert.equal(currentScreen(makeDesk({ task }), snapshot, now), undefined);
  const previous = { ...screen, key: "a".repeat(32) };
  const { png, ...capture } = previous;
  const rechecked = { ...desk, screen: { ...capture, unchanged: true as const } };
  assert.equal(currentScreen(rechecked, snapshot, now, previous), previous);
  assert.equal(currentScreen(rechecked, snapshot, now), undefined);
  assert.equal(currentScreen(rechecked, snapshot, now + 60_000, previous), undefined);
  for (const changed of [{ key: "b".repeat(32) }, { at: "later" }, { taskId: "other" }, { attempt: 2 }, { host: "old" }]) {
    assert.equal(currentScreen(rechecked, snapshot, now, { ...previous, ...changed }), undefined);
  }
});
