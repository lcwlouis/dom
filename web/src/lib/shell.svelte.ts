import { getJSON, type MemoryIndex } from "$lib/api";
import { memoryReviewCount } from "$lib/components/waiting/review";

/** What the navigation shows on every page: the count of things waiting for the owner, and Dom's version. */
class Shell {
  waiting = $state(0);
  version = $state("");
  /** Settings → Carried history is in the navigation: activity sharing isn't off, or the record holds a status. */
  carried = $state(false);
  /** What Library → Review holds for the owner, shown as its tab's badge on every Memory page. */
  review = $state(0);

  async refresh(): Promise<void> {
    try {
      const answer = await getJSON<{ waiting: number; version: string }>("/api/shell");
      this.waiting = answer.waiting;
      this.version = answer.version;
    } catch {
      // the pages say when Dom can't be reached; the dot just keeps its last answer
    }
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
