import assert from "node:assert/strict";
import { describe, it } from "node:test";
import type { DeskData, DeskTask, TaskInspect } from "../src/lib/api.ts";
import {
  compactInspectLine,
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
        task_id: 1,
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
        task_id: 1,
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

  it("ignores out-of-order older observation sequences on the active attempt", () => {
    const target = { taskId: "d000000000000001", attempt: 1 };
    const newer = reconcileDeskSnapshot(null, makeDesk({ task: makeTask({ steps: 14 }) }), target);
    assert.ok(newer);
    const olderInspect = makeInspect({
      observations: [makeInspect().observations[1]],
      headline: "Running project tests · Tests failed",
    });
    const older = reconcileDeskSnapshot(
      newer,
      makeDesk({ task: makeTask({ steps: 11, inspect: olderInspect }) }),
      target,
    );
    assert.ok(older);
    assert.equal(older.steps, 14);
    assert.equal(older.inspect?.observations[0]?.seq, 2);
  });

  it("isolates reused containers, mismatched attempts, and preserves dated observations when disconnected", () => {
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

    // Mismatched attempt returns no observations from another attempt.
    assert.deepEqual(selectScopedObservations(makeInspect({ attempt: 2 }), { taskId: "d000000000000001", attempt: 1 }), []);

    // Disconnected keeps the dated safe observations.
    const disc = markDisconnected(snap1);
    assert.ok(disc);
    assert.equal(disc.disconnected, true);
    assert.equal(disc.inspect?.observations.length, 2);
  });
});
