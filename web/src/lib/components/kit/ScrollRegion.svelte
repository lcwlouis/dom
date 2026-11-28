<script lang="ts">
  import type { Snippet } from "svelte";
  import { cn } from "$lib/utils";

  // A block with a capped height that scrolls on its own (a long diff, an import's facts), so one long item never
  // pushes the rest of a list away. While its content overflows it is in the tab order, so a keyboard can scroll it
  // too; when everything fits it is not, so a list of short diffs isn't a row of empty tab stops.
  let { label, class: className, children }: { label: string; class?: string; children: Snippet } = $props();

  let box = $state<HTMLDivElement | null>(null);
  let content = $state<HTMLDivElement | null>(null);
  let overflows = $state(false);

  $effect(() => {
    if (!box || !content) return;
    const outer = box;
    const measure = () => (overflows = outer.scrollHeight > outer.clientHeight + 1);
    // The box keeps its capped height while its content grows, so both are watched.
    const observer = new ResizeObserver(measure);
    observer.observe(outer);
    observer.observe(content);
    measure();
    return () => observer.disconnect();
  });
</script>

<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<div
  bind:this={box}
  role="region"
  aria-label={label}
  tabindex={overflows ? 0 : undefined}
  class={cn("max-h-80 overflow-y-auto overscroll-contain rounded-lg outline-none focus-visible:ring-3 focus-visible:ring-ring/50", className)}
>
  <div bind:this={content}>{@render children()}</div>
</div>
