import { getJSON, remembered, send } from "$lib/api";
import { toast } from "$lib/toast.svelte";

/**
 * One Work tab's data: loaded with a GET, replaced by the answer of every write. A page opened again starts from what
 * its last load read (`remembered`), shown while the fresh load runs.
 * A write answers { ok, message, ...fresh data }; `ok: false` is a refusal Dom explains (shown as an error toast).
 * A refused request (4xx) toasts its reason through send() and leaves the data as it was.
 */
export class WorkPage<T extends object> {
  data = $state<T | null>(null);
  failed = $state("");
  busy = $state(false); // one write at a time: each answer replaces the data

  constructor(readonly path: string) {
    this.data = remembered<T>(path);
  }

  async load(query = ""): Promise<void> {
    try {
      this.data = await getJSON<T>(this.path + query, undefined, { keep: !query });
      this.failed = "";
    } catch (error) {
      this.failed = error instanceof Error ? error.message : "Unknown error";
    }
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
    try {
      return await work(async <R extends object>(path: string, body: object) => {
        const answer = await send<{ ok: boolean; message: string } & T & R>(path, body);
        const { message: _message, ok: _ok, ...fresh } = answer;
        this.data = fresh as unknown as T;
        return answer;
      });
    } finally {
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
    } catch {
      return null; // the toast says why
    } finally {
      this.busy = false;
    }
  }
}
