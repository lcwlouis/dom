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

/** Go to an /app page in place. `replace` swaps the current history entry (a link that only forwards). */
export function navigate(href: string, { replace = false }: { replace?: boolean } = {}) {
  const url = new URL(href, location.href);
  if (replace) history.replaceState({routeIndex: position}, "", url);
  else history.pushState({routeIndex: ++position}, "", url);
  route.path = normalise(url.pathname);
  route.search = url.search;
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
  if (target !== position && [...guards].some(allow => !allow())) {
    history.go(position - target);
    return;
  }
  position = target;
  route.path = normalise(location.pathname);
  route.search = location.search;
});
