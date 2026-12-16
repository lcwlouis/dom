<script lang="ts">
  import type { Snippet } from "svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { look } from "$lib/look.svelte";
  import { gallery } from "$lib/nav";
  import { route } from "$lib/router.svelte";

  // The dashboard already names the section in its navigation. Keep help behind the info button.
  const compact = $derived(look.on && route.path !== gallery.href);
  let { kicker, title, subtitle, aside }: { kicker: string; title: string; subtitle?: string; aside?: Snippet } = $props();
</script>

<div data-page-head class={compact
  ? "mb-2 flex min-h-10 items-center gap-2 sm:mb-3"
  : "mb-4 flex items-center gap-2 sm:mb-7 sm:flex-wrap sm:items-end sm:gap-4 lg:mb-8"}>
  <div class="min-w-0 flex-1">
    {#if !compact}<p class="kicker max-sm:hidden">{kicker}</p>{/if}
    <div class="flex min-w-0 items-center gap-1">
      <!-- tabindex lets the router move focus here after a page change. -->
      <h1 tabindex="-1" class={compact
        ? "min-w-0 text-heading font-semibold tracking-tight outline-none sm:text-[1.875rem] sm:leading-tight"
        : "min-w-8 truncate text-heading font-semibold tracking-tight outline-none sm:mt-2 sm:overflow-visible sm:text-[2.5rem] sm:leading-tight sm:whitespace-normal"}>{title}</h1>
      {#if subtitle}<InfoGlyph label={`About ${title}`} class={compact ? "" : "sm:hidden"}>{subtitle}</InfoGlyph>{/if}
    </div>
    {#if subtitle && !compact}<p class="mt-2 max-w-2xl text-[0.95rem] text-muted-foreground max-sm:hidden">{subtitle}</p>{/if}
  </div>
  {#if aside}<div class="flex shrink-0 items-center gap-2 empty:hidden sm:flex-wrap">{@render aside()}</div>{/if}
</div>
