<script lang="ts">
  import { untrack } from "svelte";
  import type { DeskStartup } from "$lib/api";

  // The stage a starting computer is on and how long the start has taken. Dom sends the seconds, so this device's clock
  // doesn't matter; they are counted on between his answers, and stop when his answers do (`stale`).
  let { startup, stale = false }: { startup: DeskStartup; stale?: boolean } = $props();

  const DRIFT_MS = 3000;
  let seconds = $state(untrack(() => startup.elapsed_seconds));
  let from: number | null = null;

  $effect(() => {
    const asked = performance.now() - startup.elapsed_seconds * 1000;
    // An answer's travel time moves it by a moment: keep the running count then, so it never steps back a second.
    if (from === null || Math.abs(asked - from) > DRIFT_MS) from = asked;
    if (stale) return;
    const since = from;
    const tick = () => (seconds = Math.max(0, Math.floor((performance.now() - since) / 1000)));
    tick();
    const timer = setInterval(tick, 1000);
    return () => clearInterval(timer);
  });

  const time = $derived(seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${seconds % 60} s`);
</script>

<!-- Only the stage is announced: a live region with the seconds in it would speak every one of them. -->
<p class="flex flex-wrap items-baseline gap-x-2 text-sm">
  <span role="status" class="[overflow-wrap:anywhere]">{startup.label}</span>
  <span class="text-muted-foreground tabular-nums">{time} so far</span>
</p>
