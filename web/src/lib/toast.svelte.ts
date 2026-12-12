/** One toast at a time, shown by Toaster.svelte (mounted once in App.svelte) in a polite live region. */
/** `look` is the look of the surface that raised it (lib/look.svelte.ts), so a new-look page's toast is new-look. */
export type Toast = { tone: "ok" | "error"; text: string; look?: "new" };

// The control the owner used last: the focused one, or else the one last pressed (Safari doesn't focus a clicked
// button). A toast takes the look of the scope that control sits in, so no caller has to pass it.
let pressed: Element | null = null;
addEventListener("pointerdown", (event) => (pressed = event.target instanceof Element ? event.target : null), true);
function activeLook(): Toast["look"] {
  const focused = document.activeElement;
  const from = focused && focused !== document.body ? focused : pressed;
  return from?.closest('[data-look="new"]') ? "new" : undefined;
}

class Toasts {
  current = $state<Toast | null>(null);
  #timer: ReturnType<typeof setTimeout> | undefined;

  show(tone: Toast["tone"], text: string, look: Toast["look"] = activeLook()) {
    this.current = { tone, text, look };
    clearTimeout(this.#timer);
    this.#timer = setTimeout(() => (this.current = null), tone === "error" ? 7000 : 4000);
  }
}

export const toast = new Toasts();
