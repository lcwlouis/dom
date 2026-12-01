<script lang="ts">
  import { cn } from "$lib/utils";

  // How many things need the owner, beside a tab's label: the sidebar's Waiting for you count in small. `what` is the
  // count's noun for screen readers ("3 need you"). Shows nothing at zero.
  let { count, what = "need you", class: className }: { count: number; what?: string; class?: string } = $props();
</script>

{#if count > 0}
  <span class={cn("rounded-full bg-signal px-1.5 py-px font-mono text-[0.7rem] leading-4 text-primary-foreground tabular-nums", className)}>
    {count}<span class="sr-only"> {what}</span>
  </span>
{/if}
