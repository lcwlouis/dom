import { getJSON, onExpired, onSessionEnd, type MemoryIndex, type ShellData, type ShellStatus } from "$lib/api";
import { clearDrafts } from "$lib/components/chat/drafts";
import { memoryReviewCount } from "$lib/components/waiting/review";
import { toast } from "$lib/toast.svelte";

/** What the navigation shows on every page: the count of things waiting for the owner, Dom's status (the pill and
 * the Orbit's pose), and Dom's version. */
class Shell {
  waiting = $state(0);
  decisions = $state(0);
  automaticSends = $state(0);
  version = $state("");
  /** Dom right now, in his words; null until the first answer, and before Dom is claimed. */
  status = $state<ShellStatus | null>(null);
  /** Settings → Carried history is in the navigation: activity sharing isn't off, or the record holds a status. */
  carried = $state(false);
  /** What Library → Review holds for the owner, shown as its tab's badge on every Memory page. */
  review = $state(0);
  /** Layered memory is on and the notes have moved: Library shows pages, the Inbox and Dom's own life. */
  layered = $state(false);
  /** The shell has answered at least once, so `layered` is known rather than its starting value. */
  known = $state(false);
  /** Layered memory's Inbox cards waiting for the owner, its tab's badge. */
  inbox = $state(0);
  /** Signed in here with the sign-in link's cookie, which Sign out ends (a token or Access sign-in has nothing to end). */
  session = $state(false);
  /** The sign-in ran out (api.ts, on the middleware's `X-Dom-Session: expired`): App.svelte shows only the sign-in prompt
   * until a reload signs in again. Nothing sets it back. */
  expired = $state(false);

  async refresh(): Promise<void> {
    try {
      const answer = await getJSON<ShellData>("/api/shell");
      this.waiting = answer.waiting;
      this.decisions = answer.queue?.decisions ?? answer.waiting;
      this.automaticSends = answer.queue?.automatic_sends ?? 0;
      this.version = answer.version;
      this.status = answer.status;
      this.layered = answer.memory_layered ?? false;
      this.session = answer.session ?? false;
      this.known = true;
    } catch {
      // the pages say when Dom can't be reached; the dot just keeps its last answer
    }
  }

  /** The sign-in ran out: forget what the shell showed (Dom's status line, the counts) along with the page. */
  expire(): void {
    this.expired = true;
    this.waiting = this.review = this.inbox = 0;
    this.status = null;
    toast.current = null;
  }

  /** Library → Review's count, for the Memory pages that don't load the memory index themselves (the Memory page sets it as it loads). */
  async refreshReview(): Promise<void> {
    try {
      this.review = memoryReviewCount(await getJSON<MemoryIndex>("/api/memory"));
    } catch {
      // the badge keeps its last count
    }
  }

  /** Whether Carried history shows, from the Activities page model (its pages also set it as they load). */
  async refreshCarried(): Promise<void> {
    try {
      const answer = await getJSON<{ has_history: boolean; settings: { mode: string } }>("/api/memory/activities");
      this.carried = answer.has_history || answer.settings.mode !== "off";
    } catch {
      // the tab keeps its last state
    }
  }
}

export const shell = new Shell();
onExpired(() => shell.expire());
onSessionEnd(clearDrafts);
