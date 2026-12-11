<script lang="ts">
  import type { Snippet } from "svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";

  // Every page's header. From a small tablet up: the kicker, the title, the line on what the page is for and its
  // actions. On a phone it is one compact row so the page's own content starts high on the screen: the title on one
  // line, the line behind an (i) (the glyph rule), and the actions as icon buttons beside it (kit/PageAction). The menu
  // says where the page sits, so the kicker goes.
  let { kicker, title, subtitle, aside }: { kicker: string; title: string; subtitle?: string; aside?: Snippet } = $props();
</script>

<div data-page-head class="mb-4 flex items-center gap-2 sm:mb-7 sm:flex-wrap sm:items-end sm:gap-4 lg:mb-8">
  <div class="min-w-0 flex-1">
    <p class="kicker max-sm:hidden">{kicker}</p>
    <div class="flex min-w-0 items-center gap-1">
      <!-- tabindex lets the router move focus here after a page change. -->
      <h1 tabindex="-1" class="min-w-8 truncate text-heading font-semibold tracking-tight outline-none sm:mt-2 sm:overflow-visible sm:text-[2.5rem] sm:leading-tight sm:whitespace-normal">{title}</h1>
      {#if subtitle}<InfoGlyph label={`About ${title}`} class="sm:hidden">{subtitle}</InfoGlyph>{/if}
    </div>
    {#if subtitle}<p class="mt-2 max-w-2xl text-[0.95rem] text-muted-foreground max-sm:hidden">{subtitle}</p>{/if}
  </div>
  {#if aside}<div class="flex shrink-0 items-center gap-2 empty:hidden sm:flex-wrap">{@render aside()}</div>{/if}
</div>
