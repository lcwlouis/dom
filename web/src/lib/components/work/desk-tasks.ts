import type { DeskData, OwnData, StepBudget } from "$lib/api";
import type { WorkPage } from "$lib/work.svelte";
import type { WorkItem } from "$lib/work-items";

// What both looks of the desk say about a task and do to it.

// "12 of 50 steps", and who added steps: the task itself (its first extension) or the owner with Keep going. Tasks
// from before v0.8.3 show only the count.
export const stepsLabel = (task: StepBudget & { steps: number }) => {
  if (task.steps_budget == null) return `${task.steps} steps`;
  const itself = task.auto_extra_steps ?? 0;
  const you = task.extra_steps - itself;
  return `${task.steps} of ${task.steps_budget + task.extra_steps} steps` + (itself ? `, ${itself} added by itself` : "") + (you ? `, ${you} added by you` : "");
};
export const words = (text: string) => text.replaceAll("_", " ");
export const tones = { waiting: "secondary", running: "secondary", starting: "outline", refused: "destructive", error: "destructive", off: "outline" } as const;
export const guest = (item: WorkItem) => item.kind === "desk" && item.task.guest_chat !== undefined;
export const kindOf = (item: WorkItem) => (item.kind === "own" ? "Own work" : guest(item) ? "Guest task" : "Desktop task");
export const nameOf = (item: WorkItem) => `${item.kind === "own" ? "own work task" : guest(item) ? "guest task" : "desktop task"} ${item.task.id}`;

export function cancelTask(desk: WorkPage<DeskData>, own: WorkPage<OwnData>, item: WorkItem) {
  if (item.kind === "desk") desk.write("/api/work/desk/cancel", { id: item.task.id });
  else own.write("/api/work/own/cancel", { id: item.task.id });
}

export async function deleteTask(desk: WorkPage<DeskData>, own: WorkPage<OwnData>, item: WorkItem) {
  if (item.kind === "desk") await desk.write("/api/work/desk/delete", { id: item.task.id, expected: item.task.created_at });
  else await own.write("/api/work/own/delete", { id: item.task.id, expected: item.task.announced_at });
}
