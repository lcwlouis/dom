import { ApiError, type ApproveAllResult, type MemoryIndex } from "$lib/api";

/**
 * What waits for the owner, laid out for review (the Waiting page and Library → Review). Several approvable
 * edits and facts to one note read as one group, oldest first, which is the order Approve all applies them in. Ids are
 * opaque: the order is the one the server lists them in (oldest first), never one made from the ids.
 */
/** The kinds the review queue holds, as layered memory's Inbox filters them. */
export type ReviewKind = "memory_edit" | "soul_edit" | "imports" | "reminder";

export type Reviewable = { id: string; kind: string; title: string; file?: string };
export type Entry<T extends Reviewable> = { group: false; item: T } | { group: true; file: string; items: T[] };

/** The items in their order, with every approvable item whose note has another one folded into that note's group. */
export function groupByNote<T extends Reviewable>(items: T[], approvable: (item: T) => boolean): Entry<T>[] {
  const byNote = new Map<string, T[]>();
  for (const item of items) {
    if (item.file && approvable(item)) byNote.set(item.file, [...(byNote.get(item.file) ?? []), item]);
  }
  const entries: Entry<T>[] = [];
  const placed = new Set<string>();
  for (const item of items) {
    const same = item.file && approvable(item) ? byNote.get(item.file) : undefined;
    if (!same || same.length < 2) entries.push({ group: false, item });
    else if (!placed.has(item.file!)) {
      placed.add(item.file!);
      entries.push({ group: true, file: item.file!, items: same });
    }
  }
  return entries;
}

/** A proposal's title inside its note's group, without the note's path it starts with ("private/NOTES.md: Lou → Louis"). */
export function inGroup(title: string, file: string): string {
  return title.startsWith(`${file}: `) ? title.slice(file.length + 2) : title;
}

/** One line of Approve all's answer: what became of an item, and why when it was not approved. */
export type Outcome = { id: string; title: string; status: "approved" | "failed" | "skipped"; why: string };

/** Approve all for any number of ids: oldest first, in requests of at most `cap` (the server's limit), merged into one
 * answer. `post` sends one request and throws when it is refused (send() has toasted why): the ids not yet sent are
 * then reported as still pending. Null when the first request is refused, so nothing was decided. A request whose
 * answer was lost may have been carried out: its ids are reported as unknown, never as not sent, and the page reads
 * the list again (WorkPage.batch) to show what became of them. */
export async function approveInBatches(
  ids: string[],
  cap: number,
  post: (ids: string[]) => Promise<ApproveAllResult>,
): Promise<ApproveAllResult | null> {
  const order = [...new Set(ids)]; // as the page lists them: oldest first
  const size = Math.max(1, cap);
  const merged: ApproveAllResult = { approved: [], failed: [], skipped: [] };
  for (let at = 0; at < order.length; at += size) {
    let answer: ApproveAllResult;
    try {
      answer = await post(order.slice(at, at + size));
    } catch (error) {
      const lost = error instanceof ApiError && error.status === 0;
      if (at === 0 && !lost) return null;
      const message = lost ? "No answer came back. The list shows whether it was approved." : "Not sent: the request failed. Try Approve all again.";
      merged.failed.push(...order.slice(at).map((id) => ({ id, message })));
      break;
    }
    merged.approved.push(...answer.approved);
    merged.failed.push(...answer.failed);
    merged.skipped.push(...answer.skipped);
  }
  return merged;
}

/** The toast for a merged Approve all, worded as the server words one request's. */
export function approveAllMessage(result: ApproveAllResult): string {
  let message = `Approved ${result.approved.length}.`;
  if (result.skipped.length) message += ` ${result.skipped.length} skipped.`;
  if (result.failed.length) message += ` ${result.failed.length} still pending: ${result.failed[0].message}`;
  return message;
}

export function outcomes(result: ApproveAllResult, titles: Map<string, string>): Outcome[] {
  const title = (id: string) => titles.get(id) ?? "A change that left the page";
  const rank = [...titles.keys()]; // the page's order, oldest first
  const place = (id: string) => (rank.includes(id) ? rank.indexOf(id) : rank.length);
  return [
    ...result.approved.map((id) => ({ id, title: title(id), status: "approved" as const, why: "" })),
    ...result.failed.map(({ id, message }) => ({ id, title: title(id), status: "failed" as const, why: message })),
    ...result.skipped.map(({ id, reason }) => ({ id, title: title(id), status: "skipped" as const, why: reason })),
  ].sort((a, b) => place(a.id) - place(b.id));
}

/** The ids Approve all left pending, with why: shown on their own items until the results are dismissed. */
export function problems(result: ApproveAllResult): Record<string, string> {
  return Object.fromEntries(result.failed.map(({ id, message }) => [id, message]));
}

/**
 * What Library → Review holds for the owner, as its tab's badge: each memory edit, each import to review, each fact Dom
 * thinks is already in the notes, a Try again (facts that couldn't be placed), each note too full for the facts held
 * for it, and each note that needs a look after interrupted recovery. Reports such as almost-full warnings
 * and failed checks Dom retries on his own add nothing.
 */
export function memoryReviewCount(
  index: Pick<MemoryIndex, "imports" | "edits" | "reminders" | "organizing_disputed" | "organizing_stuck" | "organizing_full" | "doctor">,
): number {
  return (
    index.imports.length +
    index.edits.length +
    (index.reminders?.length ?? 0) +
    index.organizing_disputed.length +
    (index.organizing_stuck ? 1 : 0) +
    index.organizing_full.length +
    (index.doctor?.needs_look?.length ?? 0)
  );
}
