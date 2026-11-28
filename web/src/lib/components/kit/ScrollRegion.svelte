<script lang="ts">
  import type { Snippet } from "svelte";
  import { cn } from "$lib/utils";

  // A block with a capped height that scrolls on its own (a long diff, an import's facts), so one long item never
  // pushes the rest of a list away. It is a named region in the tab order, so a keyboard can scroll it too.
  let { label, class: className, children }: { label: string; class?: string; children: Snippet } = $props();
</script>

<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<div
  role="region"
  aria-label={label}
  tabindex="0"
  class={cn("max-h-80 overflow-y-auto overscroll-contain rounded-lg outline-none focus-visible:ring-3 focus-visible:ring-ring/50", className)}
>
  {@render children()}
</div>
