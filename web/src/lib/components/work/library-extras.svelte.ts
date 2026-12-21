import { getJSON, type BriefsData, type OwnData } from "$lib/api";

/** Shared by both Media layouts. Wait for the media grid to settle and the links below it to approach the viewport. */
export class LibraryExtras {
  own = $state<OwnData | null>();
  briefCount = $state<number | null>(null);
  #requested = false;

  observe(node: HTMLElement) {
    if (this.#requested) return;
    const load = () => {
      this.#requested = true;
      getJSON<OwnData>("/api/work/own").then(value => this.own = value, () => this.own = null);
      getJSON<BriefsData>("/api/work/briefs").then(value => this.briefCount = value.briefs.length, () => this.briefCount = null);
    };
    if (typeof IntersectionObserver === "undefined") return load();
    const observer = new IntersectionObserver(entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      observer.disconnect();
      load();
    }, { rootMargin: "160px" });
    observer.observe(node);
    return () => observer.disconnect();
  }
}
