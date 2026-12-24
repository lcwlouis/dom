<script lang="ts">
  import type { Snippet } from "svelte";
  import ZoomIn from "@lucide/svelte/icons/zoom-in";
  import ZoomOut from "@lucide/svelte/icons/zoom-out";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import Segmented from "$lib/components/kit/Segmented.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { getJSON } from "$lib/api";
  import { hasPages, type Area, type Pages } from "./files";

  // A document as pictures of its pages. `children` is what the Files page shows for any other file (and for a
  // document's text): it stands in while there are no pictures, and behind the Text switch once there are.
  let { area, path, hasText, children }: { area: Area; path: string; hasText: boolean; children: Snippet } = $props();

  const ZOOMS = [1, 1.5, 2, 3];
  const uid = $props.id();
  const name = $derived(path.split("/").at(-1) ?? "");
  const query = $derived(`area=${area}&path=${encodeURIComponent(path)}`);
  let pages = $state<Pages | null>(null);
  let view = $state<"pages" | "text">("pages");
  let zoom = $state(0);
  let broken = $state(false);

  // Asked until the pictures are there or there won't be any: quickly while they are made, slowly while Dom sets up.
  $effect(() => {
    const asked = `/api/files/pages?${query}`;
    pages = hasPages(name) ? null : { state: "none" };
    view = "pages";
    zoom = 0;
    broken = false;
    if (!hasPages(name)) return;
    let timer: ReturnType<typeof setTimeout>;
    let left = false;
    const ask = async () => {
      let next: Pages;
      try {
        next = await getJSON<Pages>(asked);
      } catch {
        next = { state: "none" };
      }
      if (left) return;
      pages = next;
      if (next.state === "working" || next.state === "preparing") timer = setTimeout(ask, next.state === "working" ? 2000 : 10000);
    };
    void ask();
    return () => {
      left = true;
      clearTimeout(timer);
    };
  });
</script>

{#if pages === null}
  <Skeleton shape="block" class="m-3 h-40 rounded-lg" label="Looking for the pages" />
{:else if pages.state === "ready" && !broken}
  <div class="flex flex-wrap items-center gap-2 px-3 py-2">
    {#if hasText}
      <Segmented name={"view-" + uid} label="Show as" value={view} size="sm" class="w-40" onchange={(next) => (view = next)}
        options={[{ value: "pages", label: "Pages" }, { value: "text", label: "Text" }]} />
    {/if}
    {#if view === "pages"}
      <div class="ml-auto flex items-center gap-1">
        <IconButton label="Zoom out" icon={ZoomOut} disabled={zoom === 0} onclick={() => zoom--} />
        <span class="w-12 text-center text-xs text-muted-foreground" role="status">{ZOOMS[zoom] * 100}%</span>
        <IconButton label="Zoom in" icon={ZoomIn} disabled={zoom === ZOOMS.length - 1} onclick={() => zoom++} />
      </div>
    {/if}
  </div>
  {#if view === "pages"}
    <!-- Focusable so a keyboard can scroll a zoomed page sideways. -->
    <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
    <div class="overflow-x-auto px-3 pb-3" role="region" aria-label={`Pages of ${name}`} tabindex="0">
      <ol class="mx-auto grid gap-3" style:width={`${ZOOMS[zoom] * 100}%`} style:max-width={zoom === 0 ? "52rem" : "none"}>
        {#each { length: pages.pages } as _, index (pages.key + index)}
          <li>
            <img src={`/api/files/pages/${index + 1}?${query}&key=${pages.key}`} alt={`Page ${index + 1} of ${pages.pages}`}
              loading="lazy" class="block w-full rounded-md border bg-white shadow-xs" onerror={() => (broken = true)} />
          </li>
        {/each}
      </ol>
      {#if pages.more}<p class="pt-3 text-center text-sm text-muted-foreground">Only the first {pages.pages} pages are shown.</p>{/if}
    </div>
  {:else}
    {@render children()}
  {/if}
{:else}
  {#if broken}
    <p class="px-4 pt-3 text-sm text-muted-foreground" role="alert">The pages couldn't be displayed. Download the file to open it.</p>
  {:else if pages.state !== "none" && pages.state !== "ready"}
    <p class="px-4 pt-3 text-sm text-muted-foreground" role="status">{pages.message}</p>
  {/if}
  <!-- A file with no text of its own has nothing to add under that line. -->
  {#if hasText || pages.state === "none" || pages.state === "unavailable"}{@render children()}{:else}<div class="pb-3"></div>{/if}
{/if}
