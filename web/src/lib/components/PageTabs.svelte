<script lang="ts" module>
  // Where each destination's strip was scrolled to, so the next tab's page starts it there: the tab tapped was in
  // view, so it stays put instead of snapping back to the left and sliding over.
  const kept = new Map<string, number>();
</script>

<script lang="ts">
  import { look } from "$lib/look.svelte";
  import LibraryTabs from "./memory/LibraryTabs.svelte";
  import SettingsSections from "./settings/SettingsSections.svelte";
  import SectionTabs from "./kit/SectionTabs.svelte";
  import CountBadge from "$lib/components/kit/CountBadge.svelte";
  import { visibleTabs, type Destination, type Tab } from "$lib/nav";
  import { cn } from "$lib/utils";

  // A destination's pages (System: Settings, Plugins, Usage, Turn log), as links under the page header, from a small
  // tablet up. A phone has none: its menu lists every destination's pages and marks the one you are on, and the
  // header's title says where you are, so the menu is the one way between them.
  // `class` replaces the strip's own bottom margin, for a strip that sits in a bar (Memory's pinned bar).
  let { destination, tab, class: className = "mb-6" }: { destination: Destination; tab?: Tab; class?: string } = $props();
  const tabs = $derived(visibleTabs(destination));
  const tabClass = (here: boolean) =>
    cn(
      "flex h-9 items-center gap-2 rounded-[0.6rem] px-3 text-sm font-medium text-muted-foreground transition-colors hover:bg-raised hover:text-foreground",
      here && "bg-tint text-signal-strong hover:bg-tint hover:text-signal-strong",
    );

  // Each page mounts its own strip. Before it paints, start it where the last one was and bring the current tab
  // into view if it isn't: set directly, so it never animates or shifts after the page appears.
  let pill = $state<HTMLUListElement | null>(null);
  $effect(() => {
    void tab?.id;
    void tabs; // a tab shown late (Review's count, Carried history) can push the current one out of view
    const strip = pill;
    const current = strip?.querySelector<HTMLElement>('[aria-current="page"]');
    if (!strip || !current) return;
    const reveal = (from: number) => {
      let scroll = from;
      const left = current.offsetLeft; // the strip is the tab's offset parent
      const right = left + current.offsetWidth;
      if (left < scroll) scroll = left - 4;
      else if (right > scroll + strip.clientWidth) scroll = right - strip.clientWidth + 4;
      if (scroll !== strip.scrollLeft) strip.scrollLeft = scroll;
      kept.set(destination.id, strip.scrollLeft);
    };
    reveal(kept.get(destination.id) ?? 0);
    // The strip can narrow or its tabs widen after this first placement (a late font, a window resized past a
    // breakpoint): bring the tab back into view then too, from where the strip is.
    const resized = new ResizeObserver(() => reveal(strip.scrollLeft));
    resized.observe(strip);
    for (const link of strip.querySelectorAll("a")) resized.observe(link);
    return () => resized.disconnect();
  });

  function remember() {
    if (pill) kept.set(destination.id, pill.scrollLeft);
  }
</script>

{#if look.on && destination.id === "settings"}
  <SettingsSections {destination} current={tab?.id ?? "models"} />
{:else if look.on && destination.id === "library"}
  <LibraryTabs {destination} {tab} />
{:else if look.on && (destination.id === "today" || destination.id === "chat")}
  <div class="max-sm:hidden">
    <SectionTabs items={tabs.map(({ id, label, href }) => ({ value: id, label, href }))} current={tab?.id ?? tabs[0]?.id} label={`${destination.label} pages`} />
  </div>
{:else if destination.tabs}
  <nav aria-label={`${destination.label} pages`} class={cn("max-sm:hidden", className)}>
    <!-- The pill itself scrolls on a narrow screen, so no scrollbar shows outside it. -->
    <ul bind:this={pill} onscroll={remember} class="no-scrollbar relative [scroll-behavior:auto] flex w-fit max-w-full gap-1 overflow-x-auto rounded-xl border bg-surface p-1 [&>li]:shrink-0">
      {#each tabs as item (item.id)}
        {@const here = item.id === tab?.id}
        <li>
          <a href={item.href} aria-current={here ? "page" : undefined} class={tabClass(here)}>
            <item.icon class="size-4" aria-hidden="true" />
            {item.label}
            {#if item.badge}<CountBadge count={item.badge()} />{/if}
          </a>
        </li>
      {/each}
    </ul>
  </nav>
{/if}
