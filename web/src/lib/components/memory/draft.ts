import { guardHistory, isAppLink } from "$lib/router.svelte";

/** A Library section is an in-app link, so beforeunload alone would silently drop edits. */
export function guardDraft() {
  const allow = () => window.confirm("Leave this page and discard unsaved changes?");
  const release = guardHistory(allow);
  const leave = (event: MouseEvent) => {
    if (event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = (event.target as Element | null)?.closest("a");
    if (!link || link.target || link.hasAttribute("download") || !isAppLink(link)) return;
    if (!allow()) {
      event.preventDefault();
      event.stopPropagation();
    }
  };
  const unload = (event: BeforeUnloadEvent) => event.preventDefault();
  window.addEventListener("click", leave, true);
  window.addEventListener("beforeunload", unload);
  return () => {
    release();
    window.removeEventListener("click", leave, true);
    window.removeEventListener("beforeunload", unload);
  };
}
