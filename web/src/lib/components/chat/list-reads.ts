/** How many reads may be out at once: a slow one, and the timer's next. */
export const MAX_READS = 2;
/** A read with no answer by now is cut off, so reads that never answer can't hold up the ones after them. Well past the
 * page's 15 s timer: a slow answer is still a good one. */
export const READ_MS = 60_000;

/**
 * The chat list's reads (Chat.svelte), which overlap when Dom answers slowly. Answers are shown in the order their reads
 * began: one that lands while a later read is still out is shown, and one that lands after a later read's answer is
 * dropped, so it never brings back a chat the owner no longer has.
 */
export class ListReads<T> {
  private last = 0;
  /** Neither this read nor any before it may show anything more: a later answer is on screen, or replaced them. */
  private closed = 0;
  private out = new Map<number, AbortController>();
  private stopped = false;
  private read: (signal: AbortSignal) => Promise<T>;
  private show: (data: T) => void;
  private fail: () => void;

  constructor(read: (signal: AbortSignal) => Promise<T>, show: (data: T) => void, fail: () => void) {
    this.read = read;
    this.show = show;
    this.fail = fail;
  }

  /** The timer, or the tab coming back: read again, unless enough reads are out already. They keep their turn. */
  poll(): void {
    if (this.out.size < MAX_READS) void this.begin();
  }

  /** Something changed, or the owner asked: only a read that begins now will do, so the ones still out are cut off. */
  refresh(): void {
    this.cut();
    void this.begin();
  }

  /** The page is gone: nothing is shown or read after this. */
  stop(): void {
    this.cut();
    this.stopped = true;
  }

  private cut(): void {
    this.closed = this.last;
    for (const abort of this.out.values()) abort.abort();
    this.out.clear();
  }

  private async begin(): Promise<void> {
    if (this.stopped) return;
    const id = ++this.last;
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), READ_MS);
    this.out.set(id, abort);
    // getJSON waits for a write under way without watching its signal, so the cut-off is raced, not left to the read.
    const cutOff = new Promise<never>((_, reject) => abort.signal.addEventListener("abort", () => reject(abort.signal.reason), { once: true }));
    try {
      const data = await Promise.race([this.read(abort.signal), cutOff]);
      if (id <= this.closed) return;
      this.closed = id;
      this.show(data);
    } catch {
      if (id > this.closed) this.fail();
    } finally {
      clearTimeout(timer);
      this.out.delete(id);
    }
  }
}
