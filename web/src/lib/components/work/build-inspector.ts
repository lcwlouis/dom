import type {
  DeskData,
  DeskHistory,
  DeskTask,
  InspectObservation,
  InspectOutcome,
  StepBudget,
  TaskInspect,
} from "$lib/api";

export type InspectTarget = { taskId: string; attempt: number };
export type InspectorTabId = "activity" | "screen" | "changes" | "receipt";
export type InspectorTabDef = { id: InspectorTabId; label: string };

type Capture = InspectTarget & { host: string; at: string };
export type InspectScreen = Capture & { key?: string; png: string };
export type InspectDesk = DeskData & { screen?: InspectScreen | (Capture & { key: string; unchanged: true }) };
type Evidence = TaskInspect & {
  changes?: { name: string; state: string }[];
  prior_failures?: InspectObservation[];
};

export type InspectSnapshot = {
  taskId: string;
  attempt: number;
  activeAttempt: number;
  status: string;
  steps: number;
  brief: string;
  project?: string | null;
  isBuild: boolean;
  headless: boolean;
  receiptLines: string[];
  finalChecks?: string[];
  budget: StepBudget;
  inspect: Evidence | null;
  screen?: InspectScreen;
  disconnected: boolean;
};

const TERMINAL_STATUSES = new Set(["done", "partial", "blocked", "failed", "cancelled"]);
const LIFECYCLE_LABELS: Record<string, string> = {
  queued: "Queued",
  running: "Running",
  waiting_owner: "Waiting for you",
  done: "Done",
  partial: "Partly done",
  blocked: "Blocked",
  failed: "Failed",
  cancelled: "Cancelled",
};
const OUTCOME_LABELS: Record<InspectOutcome, string> = {
  ok: "Confirmed",
  changed: "Changed",
  no_change: "No change",
  failed: "Failed",
  blocked: "Blocked",
  waiting_owner: "Waiting for you",
  unknown: "Unconfirmed",
};

export const NO_ACTIVITY_COPY = "No activity reported yet";

export function isTerminalTaskStatus(status: string): boolean {
  return TERMINAL_STATUSES.has(status);
}

export function parseAttemptParam(raw: string | null): number | null {
  if (!raw || !/^\d+$/.test(raw)) return null;
  const parsed = Number(raw);
  return Number.isSafeInteger(parsed) && parsed >= 1 && parsed < 2 ** 31 ? parsed : null;
}

export function deskTaskDeepLink(taskId: string, attempt = 1): string {
  const safeAttempt = Number.isInteger(attempt) && attempt >= 1 ? attempt : 1;
  return `/app/work?task=${encodeURIComponent(taskId)}&attempt=${safeAttempt}`;
}

export function lifecycleLabel(status: string): string {
  return LIFECYCLE_LABELS[status] ?? status.replaceAll("_", " ");
}

export function outcomeBadgeLabel(outcome: InspectOutcome): string {
  return OUTCOME_LABELS[outcome] ?? outcome;
}

/** Compact single-line status for the active row: "<Action> · <Observed result>" or "No activity reported yet". */
export function compactInspectLine(task: Pick<DeskTask, "inspect"> | null | undefined): string {
  const headline = task?.inspect?.headline?.trim();
  return headline || NO_ACTIVITY_COPY;
}

/** Header sentence derived purely from the last confirmed observation (never invented stage/ETA/percentage). */
export function inspectHeadlineSentence(inspect: TaskInspect | null | undefined): string {
  const summary = inspect?.summary?.trim();
  return summary || `${NO_ACTIVITY_COPY}.`;
}

export function formatStepBudget(task: StepBudget & { steps: number }): string {
  if (task.steps_budget == null && task.total_steps_budget == null) {
    return `${task.steps} steps`;
  }
  const total = task.total_steps_budget ?? ((task.steps_budget ?? 0) + (task.extra_steps ?? 0));
  const itself = task.auto_extra_steps ?? 0;
  const you = Math.max(0, (task.extra_steps ?? 0) - itself);
  const notes: string[] = [];
  if (itself > 0) notes.push(`${itself} auto-added`);
  if (you > 0) notes.push(`${you} added`);
  return `${task.steps} of ${total} steps${notes.length ? ` (${notes.join(", ")})` : ""}`;
}

export function formatObservationAge(inspect: TaskInspect | null | undefined, now: Date = new Date()): string {
  if (!inspect?.last_at) return "";
  const atMs = Date.parse(inspect.last_at);
  if (Number.isNaN(atMs)) return inspect.age_label ?? "";
  const seconds = Math.max(0, Math.floor((now.getTime() - atMs) / 1000));
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

/** Strictly filter observations to the requested `(taskId, attempt)`. Never leaks another attempt's events. */
export function selectScopedObservations(
  inspect: TaskInspect | null | undefined,
  target: InspectTarget,
): InspectObservation[] {
  if (!inspect || inspect.attempt !== target.attempt) return [];
  return (inspect.observations ?? []).filter((obs) => obs.attempt === target.attempt);
}

function topSeq(inspect: TaskInspect | null | undefined): number {
  return inspect?.observations?.[0]?.seq ?? 0;
}

function buildSnapshotFromActive(
  task: DeskTask,
  target: InspectTarget,
  focusedInspect?: TaskInspect | null,
): InspectSnapshot {
  const activeAttempt = task.attempt ?? 1;
  const scopedInspect =
    focusedInspect && focusedInspect.attempt === target.attempt
      ? focusedInspect
      : task.inspect && task.inspect.attempt === target.attempt
        ? task.inspect
        : null;
  return {
    taskId: task.id,
    attempt: target.attempt,
    activeAttempt,
    status: task.status,
    steps: task.steps,
    brief: task.brief,
    project: task.project ?? null,
    isBuild: Boolean(task.is_build || task.project),
    headless: Boolean(task.headless),
    receiptLines: [],
    budget: {
      steps_budget: task.steps_budget,
      extra_steps: task.extra_steps,
      auto_extra_steps: task.auto_extra_steps,
      total_steps_budget: task.total_steps_budget,
    },
    inspect: scopedInspect,
    disconnected: false,
  };
}

function buildSnapshotFromHistory(row: DeskHistory, target: InspectTarget): InspectSnapshot {
  const activeAttempt = row.attempt ?? 1;
  const scopedInspect = row.inspect && row.inspect.attempt === target.attempt ? row.inspect : null;
  return {
    taskId: row.id,
    attempt: target.attempt,
    activeAttempt,
    status: row.status,
    steps: row.steps,
    brief: row.brief,
    project: row.project ?? null,
    isBuild: Boolean(row.is_build || row.project),
    headless: Boolean(row.headless),
    finalChecks: activeAttempt === target.attempt ? row.final_checks : undefined,
    receiptLines: activeAttempt === target.attempt ? row.receipt_lines ?? [] : [],
    budget: {
      steps_budget: row.steps_budget,
      extra_steps: row.extra_steps,
      auto_extra_steps: row.auto_extra_steps,
      total_steps_budget: row.total_steps_budget,
    },
    inspect: scopedInspect,
    disconnected: false,
  };
}

/**
 * Reconcile a fresh Desk response against the currently inspected `(taskId, attempt)`.
 *
 * Enforces:
 * - Reused container isolation: another task starting on the same container never replaces this task.
 * - Attempt isolation: mismatched attempts never leak observations.
 * - Stale-response guard: once a terminal state is observed for `(taskId, attempt)`, an older non-terminal poll
 *   cannot overwrite it; within an active attempt, an older `seq` (or lower steps with equal `seq`) is ignored.
 */
export function reconcileDeskSnapshot(
  previous: InspectSnapshot | null,
  desk: DeskData,
  target: InspectTarget,
): InspectSnapshot | null {
  const activeCandidate = desk.task && desk.task.id === target.taskId ? desk.task : null;
  const historyCandidate = desk.history.find((row) => row.id === target.taskId) ?? null;

  let next: InspectSnapshot | null = null;
  if (historyCandidate) {
    next = buildSnapshotFromHistory(historyCandidate, target);
    // If history lacks `inspect` on a regular refresh, keep any matching observations already fetched for this attempt.
    if (!next.inspect && previous && previous.taskId === target.taskId && previous.attempt === target.attempt) {
      next = { ...next, inspect: previous.inspect };
    }
  } else if (activeCandidate) {
    next = buildSnapshotFromActive(activeCandidate, target, desk.focused_inspect);
  }

  if (!next) {
    return previous && previous.taskId === target.taskId && previous.attempt === target.attempt
      ? { ...previous, disconnected: false }
      : null;
  }

  if (previous && previous.taskId === target.taskId && previous.attempt === target.attempt) {
    if (next.activeAttempt < previous.activeAttempt) return previous;
    // Terminal result arriving before an old poll must win.
    if (isTerminalTaskStatus(previous.status) && !isTerminalTaskStatus(next.status)) {
      return { ...previous, disconnected: false };
    }
    if (!isTerminalTaskStatus(previous.status) && !isTerminalTaskStatus(next.status)) {
      const prevSeq = topSeq(previous.inspect);
      const nextSeq = topSeq(next.inspect);
      // Pinned to an older attempt: keep its steps, status and budget (the live ones belong to the newer attempt),
      // but learn which attempt is current and take any later observation of the pinned attempt.
      if (target.attempt !== next.activeAttempt) {
        return {
          ...previous,
          activeAttempt: next.activeAttempt,
          inspect: nextSeq > prevSeq ? next.inspect : previous.inspect,
          disconnected: false,
        };
      }
      // Never move backwards in observation sequence or steps on the active attempt.
      if (nextSeq < prevSeq || (nextSeq === prevSeq && next.steps < previous.steps)) {
        return { ...previous, disconnected: false };
      }
    }
  }

  return next;
}

/** Protect `desk.data` itself against an out-of-order active poll arriving after a terminal result. */
export function guardDeskData(previous: DeskData | null, incoming: DeskData): DeskData {
  if (!previous) return incoming;
  if (previous.task && incoming.history.some((row) =>
    row.id === previous.task?.id && (row.attempt ?? 1) < (previous.task.attempt ?? 1)
  )) return previous;
  if (incoming.task) {
    const endedBefore = previous.history.find((row) => row.id === incoming.task!.id && (row.attempt ?? 1) >= (incoming.task!.attempt ?? 1) && isTerminalTaskStatus(row.status));
    if (endedBefore) {
      return { ...incoming, task: null, history: previous.history };
    }
    if (previous.task && previous.task.id === incoming.task.id) {
      const prevAttempt = previous.task.attempt ?? 1;
      const nextAttempt = incoming.task.attempt ?? 1;
      if (nextAttempt < prevAttempt) {
        return { ...incoming, task: previous.task };
      }
      if (prevAttempt === nextAttempt && isTerminalTaskStatus(previous.task.status) && !isTerminalTaskStatus(incoming.task.status)) {
        return { ...incoming, task: previous.task };
      }
      const prevInspectAttempt = previous.task.inspect?.attempt ?? prevAttempt;
      const nextInspectAttempt = incoming.task.inspect?.attempt ?? nextAttempt;
      if (
        prevAttempt === nextAttempt &&
        prevInspectAttempt === nextInspectAttempt &&
        !isTerminalTaskStatus(incoming.task.status) &&
        (topSeq(incoming.task.inspect) < topSeq(previous.task.inspect) ||
          (topSeq(incoming.task.inspect) === topSeq(previous.task.inspect) && incoming.task.steps < previous.task.steps))
      ) {
        return { ...incoming, task: previous.task };
      }
    }
  }
  return incoming;
}

export function markDisconnected(previous: InspectSnapshot | null): InspectSnapshot | null {
  return previous ? { ...previous, disconnected: true } : null;
}

export function inspectorTabs(snapshot: InspectSnapshot): InspectorTabDef[] {
  const tabs: InspectorTabDef[] = [
    { id: "activity", label: "Activity" },
    { id: "screen", label: "Screen" },
    { id: "changes", label: "Changes" },
  ];
  if (snapshot.attempt === snapshot.activeAttempt && (isTerminalTaskStatus(snapshot.status) || snapshot.receiptLines.length > 0)) {
    tabs.push({ id: "receipt", label: "Receipt" });
  }
  return tabs;
}

/** Pixels are transient. Never inherit them from a retained or reconciled snapshot. */
export function currentScreen(desk: InspectDesk, snapshot: InspectSnapshot, now = Date.now(), previous?: InspectScreen): InspectScreen | undefined {
  const shot = desk.screen;
  if (!shot || snapshot.disconnected || snapshot.headless || snapshot.status !== "running" ||
      shot.taskId !== snapshot.taskId || shot.attempt !== snapshot.attempt || shot.attempt !== snapshot.activeAttempt ||
      desk.task?.id !== shot.taskId || desk.task.attempt !== shot.attempt || desk.task.status !== "running") return;
  const age = now - Date.parse(shot.at);
  if (!(age >= 0 && age < 60_000)) return;
  if ("png" in shot) return shot;
  if (shot.unchanged && shot.key && previous?.key === shot.key &&
      previous.taskId === shot.taskId && previous.attempt === shot.attempt &&
      previous.host === shot.host && previous.at === shot.at) return previous;
}
