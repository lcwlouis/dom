// Reviewing a fact's correction in its drawer: what it says now, what it will say once saved, and what saving keeps.
// A correction changes the words only: who can see the fact, where it sits and how Dom may move it stay as they are,
// and an edit is the owner's own, so it counts as confirmed. History lists events newest first; each live "correct"
// event's summary is "Corrected: <new wording>", so the newest live one is the wording in force and the rest are
// earlier wordings. Pure, so it can be tested without the drawer.

type FactLike = { text: string; audience: string; audience_label: string; confirmed: boolean };
type HistoryLike = { inverse?: boolean; op: string; undone: boolean; event: number };

export type CorrectionReview = {
  /** Something unsaved that differs from what is saved. */
  pending: boolean;
  /** The draft can be saved as it stands (not empty, not the same words). */
  savable: boolean;
  before: string;
  after: string;
  /** What saving does besides the words, in plain words, always naming who can see it. */
  notes: string[];
};

export function reviewCorrection(fact: FactLike, draft: string): CorrectionReview {
  // Mirror dom.memory.db.normalise_text. The server still receives the original draft
  // and decides what to store. Tags in the wording never change the audience.
  const after = draft.trim()
    .replace(/\{(?:any|chat -?\p{Nd}+|core (?:owner|dom) [^{}\n]*|entities [^{}\n]*)\}/gu, " ")
    .replace(/[\p{White_Space}\x1c-\x1f]+/gu, " ")
    .replace(/^ | $/g, "")
    .replace(/^(?:[-*+] |[•·◦▪‣●] ?|\p{Nd}{1,3}[.)] )+/u, "");
  const pending = draft !== fact.text;
  const savable = after !== "" && after !== fact.text;
  const audience = fact.audience_label?.trim() || "Audience unavailable";
  const notes = [`Same audience · ${audience}`];
  if (savable && !fact.confirmed) notes.push("Saving marks it confirmed");
  if (pending && after === "") notes.push("Empty wording can't be saved");
  return { pending, savable, before: fact.text, after, notes };
}

export type HistoryMark = "current" | "earlier" | "undone" | null;

/** How each History entry relates to the fact's wording, by event id. */
export function historyMarks(history: HistoryLike[]): Map<number, HistoryMark> {
  const marks = new Map<number, HistoryMark>();
  let seenCurrent = false;
  for (const entry of history) {
    if (entry.inverse || entry.op !== "correct") {
      marks.set(entry.event, entry.undone ? "undone" : null);
    } else if (entry.undone) {
      marks.set(entry.event, "undone");
    } else {
      marks.set(entry.event, seenCurrent ? "earlier" : "current");
      seenCurrent = true;
    }
  }
  return marks;
}

export const HISTORY_MARK_LABELS: Record<Exclude<HistoryMark, null>, string> = {
  current: "Current wording",
  earlier: "Earlier wording",
  undone: "Undone",
};
