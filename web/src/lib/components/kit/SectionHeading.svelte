<script lang="ts">
  import type { Snippet } from "svelte";
  import { cn } from "$lib/utils.js";

  // A section's heading on a settings page, in the Settings page' hierarchy: the title (h2) on the left with an optional
  // one-line summary under it, and a mono kicker on the right that counts or names what the section holds ("05 jobs /
  // routing"). `badge` sits beside the title (a "Pilot" badge). `aside` takes the kicker's place on the right for something
  // to do there instead (a panel's link to its whole page, kit/Panel.svelte).
  let {
    id,
    title,
    kicker,
    summary,
    badge,
    aside,
    class: className,
  }: { id: string; title: string; kicker?: string; summary?: string; badge?: Snippet; aside?: Snippet; class?: string } = $props();
</script>

<div class={cn("mb-3 flex flex-wrap items-end justify-between gap-x-4 gap-y-1", className)}>
  <div class="min-w-0">
    <h2 {id} class="flex flex-wrap items-center gap-2 text-lg font-semibold">{title}{@render badge?.()}</h2>
    {#if summary}<p id={`${id}-summary`} class="text-sm text-muted-foreground">{summary}</p>{/if}
  </div>
  {#if aside}{@render aside()}{:else if kicker}<p class="kicker">{kicker}</p>{/if}
</div>
