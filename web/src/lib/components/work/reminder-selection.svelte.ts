import type { Reminder, RemindersData } from "$lib/api";
import type { WorkPage } from "$lib/work.svelte";

// What both looks of Reminders share: the list being shown, the bulk selection, and what waits on a dialog.

export const plural = (count: number) => `${count} reminder${count === 1 ? "" : "s"}`;
// Ended ones newest first, by when they were due.
export const newest = (list: Reminder[]) => [...list].sort((a, b) => (b.due_at ?? b.due).localeCompare(a.due_at ?? a.due));

export class ReminderSelection {
  readonly page: WorkPage<RemindersData>;
  cancelling = $state<Reminder | null>(null);
  deleting = $state<Reminder | null>(null);
  // Which list shows: what is still to come, or what ended as done or cancelled.
  view = $state<"upcoming" | "done" | "cancelled">("upcoming");
  // Bulk: off until "Select", then the selected ids in this list, and which action waits on its one confirm.
  selecting = $state(false);
  selected = $state<string[]>([]);
  bulk = $state<"cancel" | "reinstate" | "delete" | null>(null);
  // A done or cancelled one-off whose time has passed comes back only with a new time, asked for in its own dialog.
  rescheduling = $state<Reminder | null>(null);
  newTime = $state("");

  constructor(page: WorkPage<RemindersData>) {
    this.page = page;
  }

  rows = $derived.by(() => this.page.data?.reminders ?? []);
  // A reminder that left the list (deleted elsewhere) drops out of the selection.
  chosen = $derived.by(() => this.rows.filter((row) => this.selected.includes(row.id)));
  active = $derived.by(() => this.chosen.filter((row) => row.status === "active"));
  settled = $derived.by(() => this.chosen.filter((row) => row.status !== "active"));
  revivable = $derived.by(() => this.settled.filter((row) => !row.needs_time)); // the bulk action leaves a one-off past its time to its own dialog

  toggle(id: string, on: boolean) {
    this.selected = on ? [...this.selected, id] : this.selected.filter((other) => other !== id);
  }

  // Selecting starts empty and ends with the list it was in.
  stopSelecting() {
    this.selecting = false;
    this.selected = [];
  }

  show(value: string) {
    this.view = value as typeof this.view;
    this.selected = [];
  }

  async runBulk(action: "cancel" | "reinstate" | "delete") {
    const targets = action === "cancel" ? this.active : action === "reinstate" ? this.revivable : this.chosen;
    const items = targets.map((row) => ({ id: row.id, expected: row.created_at }));
    if (items.length && (await this.page.write("/api/work/reminders/bulk", { action, items }))) this.selected = [];
    else this.selected = this.selected.filter((id) => this.rows.some((row) => row.id === id)); // keep what is still there to retry
  }

  // One back to active: at once when it can keep its time (or a repeating one's next), asking for a new time when it cannot.
  reinstate(row: Reminder) {
    if (row.needs_time) {
      this.newTime = "";
      this.rescheduling = row;
    } else this.page.write("/api/work/reminders/reinstate", { id: row.id, expected: row.created_at });
  }
}
