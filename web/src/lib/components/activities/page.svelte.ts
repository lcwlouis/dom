import { ApiError, getJSON, remembered, send, type ActivitiesData } from "$lib/api";
import { shell } from "$lib/shell.svelte";
import { toast } from "$lib/toast.svelte";

const BASE = "/api/memory/activities";

export type Outcome = { ok: boolean; error?: string };

/**
 * Settings → Activities' data: the whole page model from one GET, replaced by every write's answer (each POST answers
 * { ok, message, ...page }). One write at a time. A 409 means something moved under the page (a newer change, a stale
 * level): the page reloads so the next tap acts on what is there now. `quiet` writes return the refusal's reason for
 * the caller to show beside the field instead of a toast (the checks' plain words, such as "copies your words").
 */
export class ActivitiesPage {
  data = $state<ActivitiesData | null>(remembered<ActivitiesData>(BASE)); // the last read, shown while a fresh one loads
  failed = $state("");
  busy = $state(false);

  async load(): Promise<void> {
    try {
      this.take(await getJSON<ActivitiesData>(BASE, undefined, { keep: true }));
      this.failed = "";
    } catch (error) {
      this.failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  private take(page: ActivitiesData) {
    this.data = page;
    shell.carried = page.has_history || page.settings.mode !== "off";
  }

  /** POST one write under /api/memory/activities (`path` is the part after it, such as "clear"). */
  async act(path: string, body: object = {}, { quiet = false, done }: { quiet?: boolean; done?: string } = {}): Promise<Outcome> {
    if (this.busy) return { ok: false };
    this.busy = true;
    try {
      const answer = await send<ActivitiesData & { ok: boolean; message: string }>(`${BASE}/${path}`, body, { quiet });
      const { ok, message, ...page } = answer;
      this.take(page as ActivitiesData);
      toast.show(ok ? "ok" : "error", done ?? message);
      void shell.refresh();
      return { ok };
    } catch (error) {
      if (quiet && !(error instanceof ApiError && error.status === 422)) toast.show("error", error instanceof Error ? error.message : "Something went wrong");
      if (error instanceof ApiError && error.status === 409) await this.load();
      // Only a check's refusal (422) is the field's to show; anything else was toasted or reloaded.
      return { ok: false, error: error instanceof ApiError && error.status === 422 ? error.message : undefined };
    } finally {
      this.busy = false;
    }
  }

  /** Several writes in order as one action (Reset to defaults): busy throughout, one toast at the end. */
  async series(writes: [string, object][], done: string): Promise<boolean> {
    if (this.busy || !writes.length) return false;
    this.busy = true;
    try {
      for (const [path, body] of writes) {
        const { ok: _ok, message: _message, ...page } = await send<ActivitiesData & { ok: boolean; message: string }>(`${BASE}/${path}`, body);
        this.take(page as ActivitiesData);
      }
      toast.show("ok", done);
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) await this.load();
      return false;
    } finally {
      this.busy = false;
    }
  }
}
