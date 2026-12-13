import { tick } from "svelte";

// Links from outside the page (a Telegram notice, a search hit) name one item by a query parameter. A page whose
// items are not in a strip list selects the item in place: scrolled to the middle of the screen, outlined, and
// focused, so a keyboard or screen reader starts there.

/** A row's id from a link: its public id (a kind letter and 15 hex characters), or the plain number a link sent
 * before v0.9.2 carried; "" when the text can't be either (the API would refuse it). */
export function parseId(value: string): string {
  if (/^[a-z][0-9a-f]{15}$/.test(value)) return value;
  return /^\d{1,19}$/.test(value) && BigInt(value) > 0n && BigInt(value) < 2n ** 63n ? value : "";
}

/**
 * What a link names in `?name=`: null with no such parameter, "" when it can't name a row (so the page says "gone"
 * without asking the API), or the id.
 */
export function linkedId(name: string, params = new URLSearchParams(location.search)): string | null {
  const value = params.get(name);
  return value === null ? null : parseId(value);
}

/** Bring the element with this id into view (in the middle, or at the top with `block: "start"`) and focus it, once
 * the page has drawn it. It moves at once under reduced motion. */
export async function reveal(id: string, block: ScrollLogicalPosition = "center"): Promise<void> {
  await tick();
  const element = document.getElementById(id);
  if (!element) return;
  element.scrollIntoView({ block, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  element.focus({ preventScroll: true });
}

/** The outline a linked item wears: a ring in the signal colour, from the tokens. */
export const LINKED = "rounded-xl outline-none ring-2 ring-signal/70 ring-offset-2 ring-offset-canvas";

export type WaitingTarget = { type: string; href?: string; publicId?: string; id?: number; proposalId?: string };

/** Where a Waiting queue summary item opens: the exact proposal when known, otherwise the Waiting page. */
export function waitingTargetHref(target: WaitingTarget | undefined, fallback = "/app/waiting"): string {
  if (!target) return fallback;
  if (target.type === "proposal" && target.publicId) {
    return `/app/waiting?proposal=${encodeURIComponent(target.publicId)}`;
  }
  if (target.type === "pendingSend" && target.proposalId) {
    return `/app/waiting?proposal=${encodeURIComponent(target.proposalId)}`;
  }
  return target.href || fallback;
}
