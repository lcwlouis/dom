import { createContext } from "svelte";

export type Card = { id: string; version: number; title: string };
type Revision = { version: number; author: "owner" | "dom"; created_at: string };
export type Metadata = Card & Revision & {
  kind: "markdown" | "code";
  language: string | null;
  thread_id: number | null;
  message_id: number;
  current_version: number;
};
export type Document = Metadata & { body: string; history: Revision[] };

export const index = "/app/work/artifacts";
export const validId = (id: string) => /^[a-f0-9]{32}$/.test(id);
export const validVersion = (v: number) => Number.isSafeInteger(v) && v > 0;
export const path = (id: string) => "/api/artifacts/" + encodeURIComponent(id);
export const download = ({ id, version }: Card) => path(id) + "/download?version=" + version;
export const href = ({ id, version }: Card) => index + "?id=" + encodeURIComponent(id) + "&version=" + version;
export const conversation = ({ thread_id, message_id }: Metadata) =>
  "/app?" + (thread_id === null ? "" : "thread=" + thread_id + "&") + "message=" + message_id;
export const kind = (item: Metadata) => item.kind === "markdown" ? "Markdown" : item.language || "Code";
export const byline = (item: Revision) => (item.author === "dom" ? "Dom" : "You") + " · " +
  new Date(item.created_at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

// A card can only target its own mounted DM composer. Closing a thread also drops its selection.
export const [openArtifact, provideArtifactReader] = createContext<(
  card: Card, opener: HTMLElement, side: boolean, reply: (card: Card) => void
) => void>();

// Trim shared ends before a line LCS. For extensive rewrites, show the full changed
// region as a replacement instead of allocating a quadratic table or thousands of nodes.
export function changes(before: string, after: string): string[] {
  if (before === after) return [];
  const left = before.split("\n"), right = after.split("\n");
  let start = 0;
  while (start < left.length && left[start] === right[start]) start++;
  while (left.length > start && right.length > start && left.at(-1) === right.at(-1)) {
    left.pop();
    right.pop();
  }
  const a = left.slice(start), b = right.slice(start);
  if (a.length + b.length > 2000) {
    return [...(a.length ? ["-" + a.join("\n")] : []), ...(b.length ? ["+" + b.join("\n")] : [])];
  }
  const lengths = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      lengths[i][j] = a[i] === b[j] ? 1 + lengths[i + 1][j + 1] : Math.max(lengths[i + 1][j], lengths[i][j + 1]);
    }
  }
  const lines: string[] = [];
  if (start) lines.push(" " + left[start - 1]);
  let i = 0, j = 0;
  while (i < a.length || j < b.length) {
    if (a[i] === b[j]) {
      lines.push(" " + a[i++]);
      j++;
    } else if (j === b.length || (i < a.length && lengths[i + 1][j] >= lengths[i][j + 1])) {
      lines.push("-" + a[i++]);
    } else {
      lines.push("+" + b[j++]);
    }
  }
  return lines;
}
