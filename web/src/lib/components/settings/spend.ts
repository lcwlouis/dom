import type { SpendArea, SpendView } from "$lib/api";

// The spend limits' form rules and the figures' wording, the same in both looks.

export const MAX = 100_000; // dom/web/spend_settings.py MAX_CAP_USD

// The editor's text, so a half-typed number stays as typed. Empty means off (or no area limit).
export type SpendDraft = { daily: string; monthly: string; ownerDm: boolean; areas: Record<SpendArea, string> };

const asText = (cap: number | null) => (cap ? String(cap) : "");

export const draftOf = (loaded: SpendView): SpendDraft => ({
  daily: asText(loaded.today.cap),
  monthly: asText(loaded.month.cap),
  ownerDm: loaded.cap_owner_dm,
  areas: Object.fromEntries(loaded.areas.map((area) => [area.area, asText(area.cap)])) as Record<SpendArea, string>,
});

export const money = (amount: number) => `$${amount.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

/** A typed amount: null when empty, NaN when it isn't a valid one. */
function amount(text: string): number | null {
  const trimmed = text.trim();
  if (trimmed === "") return null;
  const value = Number(trimmed);
  return Number.isFinite(value) && value >= 0 && value <= MAX ? value : NaN;
}

/** What is wrong with each field of the draft. */
export function capProblems(draft: SpendDraft | null): Record<string, string> {
  const out: Record<string, string> = {};
  if (!draft) return out;
  const range = `Enter an amount from 0 to ${MAX.toLocaleString("en-US")}, or leave it empty.`;
  const daily = amount(draft.daily);
  const monthly = amount(draft.monthly);
  if (Number.isNaN(daily)) out.daily = range;
  if (Number.isNaN(monthly)) out.monthly = range;
  else if (daily && monthly && daily > monthly) out.monthly = "The monthly cap must be at least the daily cap.";
  for (const [area, text] of Object.entries(draft.areas)) if (Number.isNaN(amount(text))) out[area] = range;
  return out;
}

/** What a save would send, or null while the draft can't be sent. */
export function capsBody(view: SpendView | null, draft: SpendDraft | null, valid: boolean) {
  if (!view || !draft || !valid) return null;
  return {
    revision: view.revision,
    daily_spend_cap_usd: amount(draft.daily) ?? 0,
    monthly_spend_cap_usd: amount(draft.monthly) ?? 0,
    cap_owner_dm: draft.ownerDm,
    area_caps: Object.fromEntries(Object.entries(draft.areas).map(([area, text]) => [area, amount(text) || null])),
  };
}

export function capsChanged(view: SpendView | null, body: ReturnType<typeof capsBody>): boolean {
  if (!view || !body) return false;
  const saved = {
    daily: view.today.cap ?? 0, monthly: view.month.cap ?? 0, owner: view.cap_owner_dm,
    areas: Object.fromEntries(view.areas.map((area) => [area.area, area.cap || null])),
  };
  return JSON.stringify(saved) !== JSON.stringify({
    daily: body.daily_spend_cap_usd, monthly: body.monthly_spend_cap_usd, owner: body.cap_owner_dm, areas: body.area_caps,
  });
}

// Each area keeps its colour wherever it shows (chart tokens, checked for colour-blind separation).
export const FILL: Record<SpendArea, string> = {
  chat: "fill-chart-1", media: "fill-chart-2", search: "fill-chart-3", desktop: "fill-chart-4", memory: "fill-chart-5",
};

export const dayLabel = (date: string) => new Date(`${date}T00:00:00Z`).toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
export const resets = (date: string) => new Date(`${date}T00:00:00Z`).toLocaleDateString("en-GB", { day: "numeric", month: "long", timeZone: "UTC" });
