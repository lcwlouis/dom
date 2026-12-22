/** A path router for /app: links to /app/... change the page in place; everything else is a normal link. */
export const BASE = "/app";

class Route {
  path = $state(normalise(location.pathname));
  search = $state(location.search);
}

function normalise(path: string): string {
  const trimmed = path.replace(/\/+$/, "");
  return trimmed === "" ? BASE : trimmed;
}

export const route = new Route();

// popstate arrives after the address changes. Keep the rendered entry's position
// so cancelling Back or Forward can return to it without losing forward history.
let position = history.state?.routeIndex ?? 0;
history.replaceState({ ...history.state, routeIndex: position }, "");
const guards = new Set<() => boolean>();
export function guardHistory(allow: () => boolean) {
  guards.add(allow);
  return () => { guards.delete(allow); };
}
/** Ask the guards before a move no link click or Back covers. */
export function mayLeave() {
  return [...guards].every(allow => allow());
}

let confirmed = false;
/** Back, for a page that has already asked what there is to ask: the guards don't ask again. */
export function backConfirmed() {
  confirmed = true;
  history.back();
}

type Move = { replace?: boolean; state?: Record<string, unknown> };

/** Change the address in place, keeping scroll and focus. Every new history entry goes through here, so it is numbered. */
export function visit(href: string, { replace = false, state }: Move = {}) {
  const url = new URL(href, location.href);
  if (replace) history.replaceState({ ...state, routeIndex: position }, "", url);
  else history.pushState({ ...state, routeIndex: ++position }, "", url);
  route.path = normalise(url.pathname);
  route.search = url.search;
}

/** Go to an /app page in place. `replace` swaps the current history entry (a link that only forwards). */
export function navigate(href: string, move: Move = {}) {
  visit(href, move);
  window.scrollTo({ top: 0 });
  // Move focus to the new page's heading so keyboard and screen-reader users land on it.
  queueMicrotask(() => {
    const main = document.getElementById("main");
    (main?.querySelector<HTMLElement>("h1") ?? main)?.focus({ preventScroll: true });
  });
}

export function isAppLink(anchor: HTMLAnchorElement): boolean {
  const url = new URL(anchor.href, location.href);
  return url.origin === location.origin && (url.pathname === BASE || url.pathname.startsWith(BASE + "/"));
}

export function interceptLinks(event: MouseEvent) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
    return;
  }
  const anchor = (event.target as Element | null)?.closest?.("a");
  if (anchor && !anchor.getAttribute("href")?.startsWith("#") && !anchor.target && !anchor.hasAttribute("download") && isAppLink(anchor)) {
    event.preventDefault();
    navigate(anchor.href);
  }
}

addEventListener("popstate", (event) => {
  const target = event.state?.routeIndex ?? 0;
  const asked = confirmed;
  confirmed = false;
  if (!asked && target !== position && !mayLeave()) {
    history.go(position - target);
    return;
  }
  position = target;
  route.path = normalise(location.pathname);
  route.search = location.search;
});
