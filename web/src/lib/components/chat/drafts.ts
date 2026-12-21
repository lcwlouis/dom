// What the owner is writing in Chat, kept while the page is open so switching rooms and panes never loses it.
//
// A draft belongs to one destination: the signed-in owner, the chat, the topic, the side thread (or the message a new
// one starts from) and what the field is for (a message to Dom, a private note in another chat, a side-thread reply).
// Drafts live in this module's memory only, never in localStorage, sessionStorage or IndexedDB: a reload, a sign-out
// or an expired session drops them all (`clearDrafts`).
//
// Sending locks the destination: `submit` takes a snapshot of the text and the attachment with the key they were
// written for, and the answer settles that snapshot only. An acknowledgement clears the submitted text, and only for
// that destination, keeping anything typed after it. A failure keeps the draft and says where it was going. A send
// whose answer was lost (`lost`) is never sent again by itself: the owner checks the conversation and decides.

import type { Card } from "$lib/components/artifacts/artifacts";

export type Purpose = "message" | "note" | "side";

export type Destination = {
  /** The signed-in owner: their own DM's id. */
  owner: number;
  /** The chat: the owner's DM is its own id. */
  chat: number;
  /** A forum topic of the chat, when the thread is one. */
  topic?: number | null;
  /** The side thread written in. */
  thread?: number | null;
  /** The message a new side thread starts from (before its first message makes it). */
  anchor?: number | null;
  purpose: Purpose;
};

export type Attachment = { kind: "photo" | "file"; name: string; data: string; mime: string };

/** A send in flight: what was submitted, and where to. Nothing about it changes once taken. */
export type Submission = Readonly<{ key: string; text: string; attachment: Attachment | null; revision: Card | null; to: string; requestId?: string; seq: number }>;

export type SendError = { message: string; lost: boolean; to: string };

type Entry = { retryId?: string; text: string; attachment: Attachment | null; revision: Card | null; pending: Submission | null; error: SendError | null };

const part = (value: number | null | undefined) => (value === null || value === undefined ? "-" : String(value));

/** One string for a destination. Every field is part of it, so two destinations never share a draft. */
export function draftKey(to: Destination): string {
  return `o${to.owner}|c${to.chat}|tp${part(to.topic)}|th${part(to.thread)}|a${part(to.anchor)}|${to.purpose}`;
}

/** The key a composer writes under. The new look knows the owner; the classic page keys by chat and side thread. */
export function composerKey(
  owner: number | undefined,
  chat: number | null,
  side: { thread: number | null; from: number | null } | null,
  purpose: Purpose,
): string {
  if (owner !== undefined) return draftKey({ owner, chat: chat ?? owner, thread: side?.thread, anchor: side?.from, purpose });
  const where = side ? `:side${side.thread ?? `from${side.from}`}` : "";
  return `${chat ?? "dm"}${where}:${purpose === "note" ? "note" : "message"}`;
}

const sameRevision = (a: Card | null, b: Card | null) => a?.id === b?.id && a?.version === b?.version;

/** Where a draft goes, in words, for the composer's status and errors. */
export function destinationLabel(purpose: Purpose, title: string): string {
  if (purpose === "note") return `a private note for Dom in ${title}`;
  if (purpose === "side") return "this side thread in your DM";
  return "your Telegram DM with Dom";
}

export class DraftBook {
  #entries = new Map<string, Entry>();
  #seq = 0;
  // Base64 is ASCII. Bound retained payloads across rooms, apart from files still being sent.
  #attachmentLimit: number;
  constructor(attachmentLimit = 40_000_000) {
    this.#attachmentLimit = attachmentLimit;
  }

  #prune(key: string) {
    const entry = this.#entries.get(key);
    if (entry && !entry.text && !entry.attachment && !entry.revision && !entry.pending && !entry.error) this.#entries.delete(key);
  }

  #trimAttachments() {
    let bytes = 0;
    // Newest picks first. Never evict a file that is part of a pending submission.
    for (const [key, entry] of [...this.#entries].reverse()) {
      if (!entry.attachment || entry.pending?.attachment === entry.attachment) continue;
      if (bytes + entry.attachment.data.length <= this.#attachmentLimit) {
        bytes += entry.attachment.data.length;
        continue;
      }
      entry.attachment = null;
      entry.retryId = undefined;
      this.#prune(key);
      this.#tell(key);
    }
  }

  /** The first reply made a thread. Tell even a newly mounted copy of the anchor composer. */
  move(fromKey: string, toKey: string, thread?: number) {
    if (fromKey === toKey) return;
    const entry = this.#entries.get(fromKey);
    if (entry?.pending) return;
    if (entry) {
      this.#entries.delete(fromKey);
      this.#entries.set(toKey, entry);
      this.#tell(toKey);
    }
    this.#tell(fromKey, thread);
  }
  #listeners = new Set<(key: string | null, thread?: number) => void>();

  /** Told when an answer settles a destination's draft (its key), or every draft goes (null). Returns the unsubscribe. */
  listen(listener: (key: string | null, thread?: number) => void): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }
  #tell(key: string | null, thread?: number) {
    for (const listener of this.#listeners) listener(key, thread);
  }

  #entry(key: string): Entry {
    let entry = this.#entries.get(key);
    if (!entry) {
      entry = { text: "", attachment: null, revision: null, pending: null, error: null };
      this.#entries.set(key, entry);
    }
    return entry;
  }

  text(key: string): string {
    return this.#entries.get(key)?.text ?? "";
  }
  setText(key: string, text: string) {
    const entry = this.#entry(key);
    if (entry.text.trim() !== text.trim()) entry.retryId = undefined;
    entry.text = text;
    this.#prune(key);
  }
  attachment(key: string): Attachment | null {
    return this.#entries.get(key)?.attachment ?? null;
  }
  setAttachment(key: string, attachment: Attachment | null) {
    const entry = this.#entry(key);
    if (entry.attachment !== attachment) entry.retryId = undefined;
    entry.attachment = attachment;
    if (attachment) {
      this.#entries.delete(key);
      this.#entries.set(key, entry);
      this.#trimAttachments();
    } else this.#prune(key);
  }
  /** The artifact version this draft asks Dom to revise. */
  revision(key: string): Card | null {
    return this.#entries.get(key)?.revision ?? null;
  }
  setRevision(key: string, revision: Card | null) {
    const entry = this.#entry(key);
    // Picking the version already pinned changes nothing, so a lost send's retry keeps its request id.
    if (!sameRevision(entry.revision, revision)) {
      entry.retryId = undefined;
      entry.revision = revision && Object.freeze({ id: revision.id, version: revision.version, title: revision.title });
    }
    this.#prune(key);
    this.#tell(key);
  }
  pending(key: string): Submission | null {
    return this.#entries.get(key)?.pending ?? null;
  }
  error(key: string): SendError | null {
    return this.#entries.get(key)?.error ?? null;
  }
  dismiss(key: string) {
    const entry = this.#entries.get(key);
    if (entry) entry.error = null;
    this.#prune(key);
  }

  /** Lock what goes and where: null when there is nothing to send, or a send to this destination is still out. */
  submit(key: string, to: string, firstReply = false): Submission | null {
    const entry = this.#entries.get(key);
    if (!entry) return null;
    const text = entry.text.trim();
    if (entry.pending || (!text && !entry.attachment)) return null;
    const requestId = firstReply ? entry.retryId ?? Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, "0")).join("") : undefined;
    const submission: Submission = Object.freeze({ key, text, attachment: entry.attachment, revision: entry.revision, to, requestId, seq: ++this.#seq });
    entry.retryId = undefined;
    entry.pending = submission;
    entry.error = null;
    return submission;
  }

  /** Dom took it: clear the submitted text, attachment and pinned version from that destination's draft, and nothing else. */
  acknowledge(submission: Submission) {
    const entry = this.#entries.get(submission.key);
    if (!entry || entry.pending?.seq !== submission.seq) return;
    entry.pending = null;
    entry.error = null;
    entry.text = remainder(entry.text, submission.text);
    if (entry.attachment === submission.attachment) entry.attachment = null;
    if (entry.revision === submission.revision) entry.revision = null;
    this.#prune(submission.key);
    this.#tell(submission.key);
  }

  /** It didn't go, or nobody knows whether it did (`lost`): the draft stays, and the error says where it was going. */
  fail(submission: Submission, message: string, lost: boolean) {
    const entry = this.#entries.get(submission.key);
    if (!entry || entry.pending?.seq !== submission.seq) return;
    entry.pending = null;
    entry.error = { message, lost, to: submission.to };
    if (lost && entry.text.trim() === submission.text && entry.attachment === submission.attachment
      && sameRevision(entry.revision, submission.revision)) {
      entry.retryId = submission.requestId;
    }
    this.#trimAttachments();
    this.#tell(submission.key);
  }

  /** Every draft goes: a sign-out, an expired session, another owner. */
  clear() {
    this.#entries.clear();
    this.#tell(null);
  }

  get size() {
    return this.#entries.size;
  }
}

/** What is left of a draft once `sent` went: the text typed after it, when the owner kept writing. */
export function remainder(draft: string, sent: string): string {
  const now = draft.trim();
  if (now === sent) return "";
  if (sent && now.startsWith(sent)) return now.slice(sent.length).trimStart();
  return draft;
}

/** The page's one book. */
export const drafts = new DraftBook();
export function clearDrafts() {
  drafts.clear();
  scrolls.clear();
}

/** Where each view of a chat was scrolled to: `bottom` when the owner was reading the newest messages. */
export type ScrollMark = { top: number; bottom: boolean };
export const scrolls = new Map<string, ScrollMark>();

/** A side thread or the main chat of one chat, for scroll positions. */
export const viewKey = (owner: number, chat: number, thread: number | null, anchor: number | null) =>
  `o${owner}|c${chat}|th${part(thread)}|a${part(anchor)}`;

/** What a turn's summary may say: only its recorded outcome. Nothing is guessed from the turn having run. */
export function recordedOutcome(outcome: string | null | undefined): string {
  return outcome?.trim() ? outcome.trim() : "No outcome recorded";
}
