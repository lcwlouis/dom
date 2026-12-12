/** One toast at a time, shown by Toaster.svelte (mounted once in App.svelte) in a polite live region. */
/** `look` is the look of the surface that raised it (lib/look.svelte.ts: useLookScope), so a new-look page's toast is new-look. */
export type Toast = { tone: "ok" | "error"; text: string; look?: "new" };

class Toasts {
  current = $state<Toast | null>(null);
  #timer: ReturnType<typeof setTimeout> | undefined;

  show(tone: Toast["tone"], text: string, look?: Toast["look"]) {
    this.current = { tone, text, look };
    clearTimeout(this.#timer);
    this.#timer = setTimeout(() => (this.current = null), tone === "error" ? 7000 : 4000);
  }
}

export const toast = new Toasts();
