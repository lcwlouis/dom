<script lang="ts">
  import { cn } from "$lib/utils";

  // A page's (or a card's) loading state, in the shape of what is coming, so the page's frame is on screen at once
  // and the data fills it in instead of popping in under a "Loading…" line. One status line for screen readers; the
  // shapes are decoration. The sweep is the `.skeleton` class in app.css, still under reduced motion.
  //   cards:  settings cards side by side (a glyph tile, a title, a line, two fields, the action bar).
  //   panels: full-width cards stacked (a title, two lines, a button on the right).
  //   rows:   one card holding a list (a glyph, a title, a meta line and an action per row).
  //   lines:  a few lines of text, for a card's own body.
  //   block:  one box, sized by `class` (a chart, a preview).
  // `sections` puts a page's section tabs above it (kit/SectionTabs: Settings' Models, Providers…), so the content
  // starts where it will. An empty `label` leaves the status line to another skeleton beside it.
  let {
    shape = "panels",
    count,
    sections = 0,
    label = "Loading…",
    class: className,
  }: { shape?: "cards" | "panels" | "rows" | "lines" | "block"; count?: number; sections?: number; label?: string; class?: string } = $props();

  const items = $derived(Array.from({ length: count ?? { cards: 3, panels: 2, rows: 4, lines: 3, block: 1 }[shape] }, (_, index) => index));
  // Lines of a paragraph end ragged, as text does.
  const widths = ["w-11/12", "w-4/5", "w-2/3", "w-3/4"];
  const bone = "skeleton rounded-md";
</script>

{#if label}<p class="sr-only" role="status">{label}</p>{/if}
{#if sections}
  <div class="mb-5 flex gap-5 overflow-hidden border-b pb-1" aria-hidden="true" data-skeleton>
    {#each Array.from({ length: sections }, (_, index) => index) as index (index)}
      <div class={cn(bone, "my-2.5 h-4 shrink-0", index % 2 ? "w-24" : "w-16")}></div>
    {/each}
  </div>
{/if}
{#if shape === "cards"}
  <div class={cn("grid gap-4 md:grid-cols-2 xl:grid-cols-3", className)} aria-hidden="true" data-skeleton>
    {#each items as index (index)}
      <div class="grid content-start gap-4 rounded-xl border bg-surface p-5">
        <div class="flex items-start gap-3">
          <div class="grid flex-1 gap-2">
            <div class={cn(bone, "h-4 w-2/5")}></div>
            <div class={cn(bone, "h-3", widths[index % widths.length])}></div>
          </div>
          <div class="skeleton size-9 shrink-0 rounded-lg"></div>
        </div>
        {#each [0, 1] as field (field)}
          <div class="grid gap-1.5">
            <div class={cn(bone, "h-3 w-1/4")}></div>
            <div class="skeleton h-9 rounded-[0.65rem]"></div>
          </div>
        {/each}
        <div class="flex justify-end border-t pt-3"><div class="skeleton h-8 w-20 rounded-[0.65rem]"></div></div>
      </div>
    {/each}
  </div>
{:else if shape === "panels"}
  <div class={cn("grid gap-4", className)} aria-hidden="true" data-skeleton>
    {#each items as index (index)}
      <div class="flex items-start gap-4 rounded-xl border bg-surface p-5">
        <div class="grid flex-1 gap-2.5">
          <div class={cn(bone, "h-4 w-1/3 max-w-56")}></div>
          <div class={cn(bone, "h-3", widths[index % widths.length])}></div>
          <div class={cn(bone, "h-3 w-1/2")}></div>
        </div>
        <div class="skeleton h-8 w-24 shrink-0 rounded-[0.65rem] max-sm:w-9"></div>
      </div>
    {/each}
  </div>
{:else if shape === "rows"}
  <div class={cn("divide-y rounded-xl border bg-surface", className)} aria-hidden="true" data-skeleton>
    {#each items as index (index)}
      <div class="flex items-center gap-3 px-4 py-3.5">
        <div class="skeleton size-4 shrink-0 rounded-full"></div>
        <div class="grid flex-1 gap-2">
          <div class={cn(bone, "h-3.5", index % 2 ? "w-2/5" : "w-1/3")}></div>
          <div class={cn(bone, "h-3", index % 2 ? "w-3/5" : "w-1/2")}></div>
        </div>
        <div class="skeleton h-8 w-16 shrink-0 rounded-[0.65rem]"></div>
      </div>
    {/each}
  </div>
{:else if shape === "lines"}
  <div class={cn("grid gap-2 py-1", className)} aria-hidden="true" data-skeleton>
    {#each items as index (index)}<div class={cn(bone, "h-3", widths[index % widths.length])}></div>{/each}
  </div>
{:else}
  <div class={cn("skeleton h-40 rounded-xl", className)} aria-hidden="true" data-skeleton></div>
{/if}
