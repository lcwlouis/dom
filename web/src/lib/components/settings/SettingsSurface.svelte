<script lang="ts">
  import { onMount, type Snippet } from "svelte";
  import type { Destination, Tab } from "$lib/nav";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import SectionTabs from "$lib/components/kit/SectionTabs.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";

  let { destination, tab, current = tab.id, children }: {
    destination: Destination; tab: Tab; current?: string; children: Snippet;
  } = $props();
  const sections = [
    { label: "Models", value: "models", href: "/app/system" },
    { label: "Providers", value: "providers", href: "/app/system?section=providers" },
    { label: "Permissions", value: "permissions", href: "/app/system?section=permissions" },
    { label: "Services", value: "services", href: "/app/system?section=services" },
    { label: "Spend", value: "spend", href: "/app/system/spend" },
    { label: "Setup", value: "setup", href: "/app/system/setup" },
  ];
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

<PageTabs {destination} {tab} />
<LookScope class="-mx-4 rounded-none px-4 pt-3 sm:mx-0 sm:rounded-3xl sm:px-6 sm:pt-5">
  <div bind:this={surface} data-settings-surface class="min-w-0 [overflow-wrap:anywhere]"
    style:padding-bottom={`calc(5rem + env(safe-area-inset-bottom) + ${inset}px)`}>
    <SectionTabs items={sections} {current} label="Settings sections" />
    {@render children()}
  </div>
</LookScope>
