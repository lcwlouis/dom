<script lang="ts">
  import { onMount, type Snippet } from "svelte";
  import type { Destination, Tab } from "$lib/nav";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import SettingsSections from "./SettingsSections.svelte";

  let { destination, tab, current = tab.id, children }: {
    destination: Destination; tab: Tab; current?: string; children: Snippet;
  } = $props();
  let surface: HTMLElement;
  let inset = $state(0);
  onMount(() => {
    const viewport = window.visualViewport;
    if (!viewport) return;
    const resize = () => {
      inset = Math.max(0, window.innerHeight - viewport.height);
      const field = document.activeElement;
      if (field instanceof HTMLElement && surface.contains(field) && field.matches("input, textarea, select")) {
        requestAnimationFrame(() => field.scrollIntoView({ block: "center", inline: "nearest" }));
      }
    };
    resize();
    viewport.addEventListener("resize", resize);
    return () => viewport.removeEventListener("resize", resize);
  });
</script>

<LookScope>
  <div bind:this={surface} data-settings-surface class="min-w-0 [overflow-wrap:anywhere]"
    style:padding-bottom={`calc(5rem + env(safe-area-inset-bottom) + ${inset}px)`}>
    <SettingsSections {destination} {current} />
    {@render children()}
  </div>
</LookScope>
