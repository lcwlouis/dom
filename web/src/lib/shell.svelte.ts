import { getJSON, onExpired, onSessionEnd, type ShellData, type ShellStatus } from "$lib/api";
import { clearDrafts } from "$lib/components/chat/drafts";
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

  unavailable = $state(false);
  private generation = 0;
  private applied = 0;

  async refresh(): Promise<void> {
    const generation = ++this.generation;
    try {
      const answer = await getJSON<ShellData>("/api/shell");
      // A slow successful read can open Library while the next poll is still in flight.
      // Once a newer answer lands, an older one must never roll it back.
      if (generation <= this.applied || this.expired) return;
      this.applied = generation;
      this.unavailable = false;
      this.carried = answer.carried ?? false;
      this.waiting = answer.waiting;
      this.decisions = answer.queue?.decisions ?? answer.waiting;
      this.automaticSends = answer.queue?.automatic_sends ?? 0;
      this.version = answer.version;
      this.status = answer.status;
      this.layered = answer.memory_layered ?? false;
      this.session = answer.session ?? false;
      this.known = true;
    } catch {
      if (generation === this.generation) this.unavailable = true;
    }
  }

  /** The sign-in ran out: forget what the shell showed (Dom's status line, the counts) along with the page. */
  expire(): void {
    this.expired = true;
    this.waiting = this.review = this.inbox = 0;
    this.status = null;
    toast.current = null;
  }

  async refreshReview(signal: AbortSignal): Promise<void> {
    try {
      const counts = await getJSON<{ review: number; inbox: number }>("/api/memory/badges", signal);
      if (signal.aborted) return;
      this.review = counts.review;
      this.inbox = counts.inbox;
    } catch {
      // Keep the last counts on a transient failure.
    }
  }
}

export const shell = new Shell();
onExpired(() => shell.expire());
onSessionEnd(clearDrafts);
