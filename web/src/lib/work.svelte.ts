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

  constructor(readonly path: string) {
    this.data = remembered<T>(path);
  }

  #loads = 0;
  #query = "";

  async load(query = ""): Promise<void> {
    const mine = ++this.#loads;
    this.#query = query;
    try {
      const data = await getJSON<T>(this.path + query, undefined, { keep: !query });
      if (mine !== this.#loads) return; // a later load has the say
      this.data = data;
      this.failed = "";
    } catch (error) {
      if (mine === this.#loads) this.failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  /** After a write whose answer never came: read the page again (with its filter), so it shows what happened. */
  async #reconcile(): Promise<void> {
    await this.load(this.#query);
    toast.show("error", "No answer came back from Dom, so the page now shows what he has.");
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
          lost ||= error instanceof ApiError && error.status === 0;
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
    try {
      const answer = await send<{ ok: boolean; message: string } & T & R>(path, body);
      const { message, ok, ...fresh } = answer;
      this.data = fresh as unknown as T;
      toast.show(ok ? "ok" : "error", message);
      return answer;
    } catch (error) {
      if (error instanceof ApiError && error.status === 0) await this.#reconcile();
      return null; // the toast says why
    } finally {
      this.busy = false;
    }
  }
}
