import { ApiError, getJSON, remembered, send } from "$lib/api";
import { toast } from "$lib/toast.svelte";

/**
 * One Work tab's data: loaded with a GET, replaced by the answer of every write. A page opened again starts from what
 * its last load read (`remembered`), shown while the fresh load runs.
 * A write answers { ok, message, ...fresh data }; `ok: false` is a refusal Dom explains (shown as an error toast).
 * A refused request (4xx) toasts its reason through send() and leaves the data as it was.
 *
 * Only the newest load is shown: one begun before another (a filter changed, a link named another item) is dropped
 * when it answers, and getJSON never answers with a list from before a write (api.ts). A write whose answer is lost
 * (the connection dropped) may or may not have happened, so the page reads again to show what Dom has: never a retry.
 */
export class WorkPage<T extends object> {
  data = $state<T | null>(null);
  failed = $state("");
  busy = $state(false); // one write at a time: each answer replaces the data
  lastError = $state<{ message: string; lost: boolean } | null>(null);

  constructor(readonly path: string, readonly readTimeoutMs?: number) {
    this.data = remembered<T>(path);
  }

  #loads = 0;
  #query = "";
  #reading = false;

  /** Timers can skip a read in progress. New filters and explicit refreshes still take precedence. */
  poll(query = "") {
    if (!this.#reading || query !== this.#query) void this.load(query);
  }

  /** Read the page (with `query`, its filter). False when the read failed. */
  async load(query = ""): Promise<boolean> {
    const mine = ++this.#loads;
    this.#query = query;
    this.#reading = true;
    try {
      const signal = this.readTimeoutMs ? AbortSignal.timeout(this.readTimeoutMs) : undefined;
      const data = await getJSON<T>(this.path + query, signal, { keep: !query });
      if (mine !== this.#loads) return true; // a later load has the say
      this.data = data;
      this.failed = "";
      return true;
    } catch (error) {
      if (mine === this.#loads) this.failed = error instanceof Error ? error.message : "Unknown error";
      return false;
    } finally {
      if (mine === this.#loads) this.#reading = false;
    }
  }

  /** After a write whose answer was lost (`ApiError.lost`): read the page again, with its filter, to show what happened. */
  async #reconcile(): Promise<void> {
    const read = await this.load(this.#query);
    toast.show("error", read ? "No answer came back from Dom, so the page now shows where things stand." : "No answer came back from Dom, and the page couldn't confirm what happened. Reload to check.");
  }

  async write(path: string, body: object): Promise<boolean> {
    return (await this.answer(path, body))?.ok ?? false;
  }

  /**
   * Several writes as one (an Approve all past the server's cap): busy throughout, each answer replaces the data, and
   * no toast, since the caller sums them up. `write` throws when a request is refused (send() toasts why). Null when
   * another write is under way.
   */
  async batch<A>(work: (write: <R extends object>(path: string, body: object) => Promise<{ ok: boolean; message: string } & T & R>) => Promise<A>): Promise<A | null> {
    if (this.busy) return null;
    this.busy = true;
    let lost = false;
    try {
      return await work(async <R extends object>(path: string, body: object) => {
        try {
          const answer = await send<{ ok: boolean; message: string } & T & R>(path, body);
          const { message: _message, ok: _ok, ...fresh } = answer;
          this.data = fresh as unknown as T;
          return answer;
        } catch (error) {
          lost ||= error instanceof ApiError && error.lost;
          throw error;
        }
      });
    } finally {
      if (lost) await this.load(this.#query);
      this.busy = false;
    }
  }

  /** A write whose answer carries more than the fresh data (approve-all's outcomes): the whole answer, or null. */
  async answer<R extends object = object>(path: string, body: object): Promise<({ ok: boolean; message: string } & T & R) | null> {
    if (this.busy) return null;
    this.busy = true;
    this.lastError = null;
    try {
      // quiet: a lost answer's toast says what the page found once it has read again, rather than stacking on send()'s
      const answer = await send<{ ok: boolean; message: string } & T & R>(path, body, { quiet: true });
      const { message, ok, ...fresh } = answer;
      this.data = fresh as unknown as T;
      toast.show(ok ? "ok" : "error", message);
      return answer;
    } catch (error) {
      const lost = error instanceof ApiError && error.lost;
      const message = error instanceof Error ? error.message : "Unknown error";
      this.lastError = { message, lost };
      if (lost) await this.#reconcile();
      else toast.show("error", message);
      return null; // the toast says why
    } finally {
      this.busy = false;
    }
  }
}
