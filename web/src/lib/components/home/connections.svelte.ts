import { ApiError, getJSON, onWrite, send, type DayFeed, type DaySource, type SourceKey } from "$lib/api";
import type { Feeds } from "./day";

const PATH = "/api/today/sources";
const REFRESH = 5 * 60_000;
const bounded = (read: AbortController) => AbortSignal.any([read.signal, AbortSignal.timeout(23_000)]);

/** Only the mounted, signed-in overview owns these answers. External data never enters the page cache. */
export class Connections {
  sources = $state.raw<DaySource[] | null>(null);
  feeds = $state<Feeds>({});
  saving = $state<SourceKey | null>(null);
  error = $state("");
  changed = $state("");
  private listing?: AbortController;
  private reads = new Map<SourceKey, AbortController>();
  private checked = new Map<SourceKey, number>();
  private stopped = false;

  start = () => {
    this.stopped = false;
    const visible = () => {
      if (document.visibilityState === "visible") void this.load();
    };
    const off = onWrite(() => {
      // Never show a last-known answer while access is being rechecked.
      this.clear();
      if (!this.saving) void this.load();
    });
    void this.load();
    const timer = setInterval(visible, 60_000);
    document.addEventListener("visibilitychange", visible);
    return () => {
      this.stopped = true;
      off();
      this.clear();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  };

  private forget(key: SourceKey) {
    this.reads.get(key)?.abort();
    this.reads.delete(key);
    this.checked.delete(key);
    delete this.feeds[key];
  }

  private clear() {
    this.listing?.abort();
    for (const source of this.sources ?? []) this.forget(source.key);
  }

  private async read(source: DaySource, reconcile: boolean) {
    const { key, revision } = source;
    this.forget(key);
    const request = new AbortController();
    this.reads.set(key, request);
    try {
      const path = "/api/today/feed?" + new URLSearchParams({ source: key, revision });
      const feed = await getJSON<DayFeed>(path, bounded(request));
      if (!request.signal.aborted) {
        this.feeds[key] = feed;
        this.checked.set(key, Date.now());
      }
    } catch (error) {
      if (request.signal.aborted) return;
      if (reconcile && error instanceof Error && /^409\b/.test(error.message)) {
        // One fresh listing covers simultaneous revocations. A second conflict waits for a manual refresh.
        this.forget(key);
        if (!this.listing) void this.load(false, false);
      } else {
        this.feeds[key] = { items: [], status: "failed", detail: "Couldn't refresh this connection." };
        this.checked.set(key, Date.now());
      }
    } finally {
      if (this.reads.get(key) === request) this.reads.delete(key);
    }
  }

  async load(force = false, reconcile = true) {
    if (this.stopped || this.saving) return;
    this.listing?.abort();
    const request = this.listing = new AbortController();
    try {
      const { sources } = await getJSON<{ sources: DaySource[] }>(PATH, bounded(request));
      if (request.signal.aborted) return;
      for (const old of this.sources ?? []) {
        if (!sources.some(s => s.key === old.key && s.enabled && s.configured && s.revision === old.revision)) {
          this.forget(old.key);
        }
      }
      this.sources = sources;
      this.error = "";
      for (const source of sources) {
        if (!source.configured || !source.enabled) continue;
        const age = Date.now() - (this.checked.get(source.key) ?? -Infinity);
        if (force || (!this.reads.has(source.key) && (age >= REFRESH || age < 0))) {
          void this.read(source, reconcile);
        }
      }
    } catch {
      if (request.signal.aborted) return;
      this.clear();
      this.sources = null;
      this.error = "Couldn't check your connections.";
    } finally {
      if (this.listing === request) this.listing = undefined;
    }
  }

  async toggle(source: DaySource) {
    if (this.saving || !source.configured || this.stopped) return;
    this.saving = source.key;
    this.changed = "";
    this.listing?.abort();
    this.forget(source.key);
    try {
      await send(PATH, { source: source.key, enabled: !source.enabled, revision: source.revision }, { quiet: true });
    } catch (error) {
      this.changed = error instanceof ApiError && error.status === 409
        ? "Your connections changed. Check the current setting before trying again."
        : "Couldn't confirm the change. Check the current setting.";
    } finally {
      this.saving = null;
      // Read the real state even when a write crossed another tab or its response never arrived.
      await this.load();
    }
  }
}
