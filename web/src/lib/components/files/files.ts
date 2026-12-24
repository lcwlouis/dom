// GET /api/files/list, /preview, /pages (dom/web/api_files.py).
// "guest" is not a folder of the workspace's API: tasks for groups and friends keep their own (GuestFiles).
export type Area = "workspace" | "projects" | "home" | "guest";
export type Entry = { name: string; kind: "dir" | "file"; size: number | null; modified: string };
type Commit = { sha: string; subject: string; at: string };
// What Dom's code checked on the latest build of a project (dom/projects.py summary), never the build's own claim.
type Checks = { built: boolean; tests: "pass" | "fail" | "none"; runs: "yes" | "no" | "none"; outcome: string; required: string };
type ProjectHistory = { commits: Commit[]; build: string | null; checks: Checks | null; checked_at: string | null };
export type Listing = {
  area: Area; path: string; writable: boolean; entries: Entry[]; truncated: boolean; mount_problem: string | null; full: boolean;
  project: ProjectHistory | null;
};
export type Preview =
  | { kind: "text"; name: string; text: string; offset: number; next_offset: number | null }
  | { kind: "image" | "none"; name: string; size: number; modified: string };

// Where the pictures of a document's pages stand. `key` names the bytes they were drawn from.
export type Pages =
  | { state: "none" }
  | { state: "working" | "preparing" | "unavailable" | "failed"; message: string }
  | { state: "ready"; key: string; pages: number; more: boolean };
// The kinds Dom can draw (dom/previews SUFFIXES).
export const hasPages = (name: string) => /\.(docx|docm|doc|odt|xlsx|xlsm|xls|ods|pptx|pptm|ppt|odp|pdf)$/i.test(name);

export const AREAS: { id: Area; label: string; blurb: string }[] = [
  { id: "workspace", label: "Workspace", blurb: "Shared with Dom and his desktop (it is /workspace there)." },
  { id: "projects", label: "Projects", blurb: "What Dom builds, one git repo each. A build has its project on his desktop while it runs. Read-only here." },
  { id: "home", label: "Dom's files", blurb: "What Dom may read: memory, media, briefs and skills. Read-only." },
  { id: "guest", label: "Guest desktop", blurb: "Screenshots that tasks for groups and friends sent to their chats. Apart from the workspace." },
];

export const size = (bytes: number | null) =>
  bytes === null ? "" : bytes < 1000 ? `${bytes} B` : bytes < 1_000_000 ? `${Math.round(bytes / 1000)} KB` : `${(bytes / 1_000_000).toFixed(1)} MB`;
export const when = (iso: string) => new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
