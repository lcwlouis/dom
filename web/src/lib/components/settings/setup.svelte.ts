import CircleAlert from "@lucide/svelte/icons/circle-alert";
import CircleCheck from "@lucide/svelte/icons/circle-check";
import CircleDashed from "@lucide/svelte/icons/circle-dashed";
import CircleSlash from "@lucide/svelte/icons/circle-slash";
import { onMount } from "svelte";
import { getJSON, remembered, send, type ClaimState, type SetupCheck, type SetupData, type SetupRow } from "$lib/api";

// What the Setup page of both looks reads and does.

export const TIERS = [
  ["required", "Required", "Dom can't run without these."],
  ["recommended", "Recommended", "Worth doing early."],
  ["optional", "Optional", "When you want them."],
] as const;
export const GLYPH = {
  done: { icon: CircleCheck, tone: "text-status-done", label: "Set up" },
  attention: { icon: CircleAlert, tone: "text-status-failed", label: "Needs attention" },
  not_set_up: { icon: CircleDashed, tone: "text-muted-foreground", label: "Not set up" },
  unavailable: { icon: CircleSlash, tone: "text-muted-foreground", label: "Not on this machine" },
} as const;

// Only a row that needs the owner stays open with its words: one needing attention, or a required or recommended part
// not set up yet. The rest (set up, optional, not on this machine) are one line; a tap on the name opens the rest.
export const needsYou = (row: SetupRow) => row.status === "attention" || (row.status === "not_set_up" && row.tier !== "optional");

// A row's help is the guide's section on GitHub, a link rather than a path to read (F-11).
export const DOCS = "https://github.com/lcwlouis/dom/blob/main";

// What the last visit read shows at once while a fresh read runs (stale-while-revalidate, $lib/api).
const quick = "/api/setup?quick=true";

export class SetupPage {
  data = $state<SetupData | null>(null);
  claim = $state<ClaimState | null>(null);
  failed = $state("");
  checking = $state<string>("");
  saves = $state(0); // bumped when a step saves, so what depends on it (the job starters) is read again
  checks = $state<Record<string, SetupCheck[]>>({});
  opened = $state<string[]>([]);

  constructor(module: () => string | undefined) {
    const previous = remembered<SetupData>(quick);
    this.data = previous?.plugins_pending ? remembered("/api/setup") : previous;
    this.claim = remembered("/api/onboarding/state");
    onMount(() => void (module() ? undefined : this.load()));
  }

  async load() {
    try {
      this.data = await getJSON<SetupData>(quick, undefined, { keep: true });
      this.failed = "";
      this.claim = await getJSON<ClaimState>("/api/onboarding/state", undefined, { keep: true }).catch(() => null);
    } catch (error) {
      this.failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  async check(row: SetupRow) {
    this.checking = row.id;
    try {
      this.checks[row.id] = (await send<{ checks: SetupCheck[] }>("/api/setup/test", { module: row.id })).checks;
    } catch {
      // the toast says why
    } finally {
      this.checking = "";
    }
  }

  toggle(id: string) {
    this.opened = this.opened.includes(id) ? this.opened.filter((other) => other !== id) : [...this.opened, id];
  }
}
