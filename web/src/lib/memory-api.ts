/** Layered memory's pages (dom/web/api_layered.py): the overview, a page, a fact's drawer, the Inbox and Dom's own life. */
import { getJSON, send } from "$lib/api";

export const LAYERED = "/api/memory/layered";

export type Layer = "hot" | "warm" | "cold";
export const LAYER_LABELS: Record<Layer, string> = { hot: "Always in mind", warm: "Recalled when needed", cold: "Archive only" };

export type Fact = {
  id: number; text: string; layer: Layer; status: "current" | "replaced" | "past" | "disputed";
  voice: "said" | "inferred"; kind: string; page_id: number; page_label: string; page_kind: string;
  audience: string; audience_label: string; confirmed: boolean; policy: "auto" | "ask" | "locked";
  valid_until: string | null; said_by: string | null; source_kind: string; created_at: string; last_used_at: string | null;
};

export type Change = {
  id: number; op: string; summary: string; reason: string; fact_id: number | null; undone: boolean; page: string | null;
};
export type Unit = {
  id: number; actor: string; who: string; label: string; reason: string; at: string; undone: boolean; events: number;
  can_undo: boolean; changes: Change[];
};
export type PageSummary = { id: number; kind: string; label: string; default_visibility: string; facts: number; always_in_mind: number };
export type Overview = { budget: number; used: number; always_in_mind: Fact[]; pages: PageSummary[]; inbox: number; recent: Unit[] };

// `stays`: merging this page in keeps it and folds the current page into it (it is tied to a Telegram account)
export type PageRef = { id: number; label: string; stays: boolean };
export type PageView = {
  page: {
    id: number; kind: string; label: string; default_visibility: string; defaults: { value: string; label: string }[];
    /** Pages this one can take in (same kind), and the near-twins among them ("Harbour Café", "The harbour cafe"). */
    merge: { pages: PageRef[]; suggested: PageRef[] };
  };
  layers: Record<Layer, Fact[]>; past: Fact[]; replaced: Fact[]; linked: Fact[];
};

export type Source = {
  excerpt: string; import: string | null; noted_at: string;
  message: { chat: string; text: string; at: string; from: string } | null;
};
export type HistoryEntry = { unit: number; op: string; summary: string; reason: string; at: string; who: string; undone: boolean; event: number };
export type FactDetail = {
  fact: Fact; sources: Source[]; history: HistoryEntry[];
  audiences: { value: string; label: string; wider: boolean }[]; pages: { id: number; label: string }[];
  forget: { history: number; pages: string[]; messages: number };
};

export type InboxItem = {
  id: number; kind: "disputed" | "unfiled" | "import_fact" | "demote_ask" | "journal_check"; kind_label: string;
  state: "needs_owner" | "waiting" | "refused"; text: string; reason: string; created_at: string;
  fact: Fact | null; page_id: number | null; page_label: string | null;
};
export type Inbox = { items: InboxItem[]; pages: { id: number; label: string }[] };

export type DomLife = {
  reflections: { id: number; text: string; page_label: string | null; journal_date: string }[];
  interests: string[]; // "## " section headings, then that section's "- " lines
  journal: { date: string; mood: string; entry: string }[]; // newest first, one item per entry
};

export const memory = {
  overview: () => getJSON<Overview>(LAYERED),
  page: (id: number) => getJSON<PageView>(`${LAYERED}/page?id=${id}`),
  fact: (id: number) => getJSON<FactDetail>(`${LAYERED}/fact?id=${id}`),
  inbox: () => getJSON<Inbox>(`${LAYERED}/inbox`),
  dom: () => getJSON<DomLife>(`${LAYERED}/dom`),
  act: (id: number, action: string, value: string | number | null = null) => send<{ unit: number }>(`${LAYERED}/fact`, { id, action, value }),
  addFact: (id: number, text: string, layer: Layer) => send<{ unit: number }>(`${LAYERED}/page/add`, { id, text, layer }),
  merge: (id: number, other: number) => send<{ unit: number; page: number }>(`${LAYERED}/page/merge`, { id, other }),
  pageDefault: (id: number, value: string) => send<{ unit: number }>(`${LAYERED}/page`, { id, default_visibility: value }),
  forget: (id: number, excludeMessages: boolean) => send<{ unit: number }>(`${LAYERED}/forget`, { id, exclude_messages: excludeMessages }),
  undo: (unit: number, partial = false) => send<{ unit: number }>(`${LAYERED}/undo`, { unit, partial }),
  keep: (event: number) => send<{ unit: number }>(`${LAYERED}/keep`, { event }),
  answer: (id: number, action: string, page: number | null = null) => send<{ unit: number }>(`${LAYERED}/inbox`, { id, action, page }),
  domAction: (action: string, body: { id?: number; text?: string }) => send<{ message: string }>(`${LAYERED}/dom`, { action, ...body }),
};

/** "2026-11-22T20:30:00+00:00" -> "22 Nov, 20:30", on the viewer's clock. */
export function when(stamp: string | null | undefined): string {
  if (!stamp) return "";
  const at = new Date(stamp);
  if (Number.isNaN(at.getTime())) return stamp;
  return at.toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}
