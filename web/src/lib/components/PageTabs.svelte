<script lang="ts" module>
  // Where each destination's strip was scrolled to, so the next tab's page starts it there: the tab tapped was in
  // view, so it stays put instead of snapping back to the left and sliding over.
  const kept = new Map<string, number>();
</script>

<script lang="ts">
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import CountBadge from "$lib/components/kit/CountBadge.svelte";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import { visibleTabs, type Destination, type Tab } from "$lib/nav";
  import { cn } from "$lib/utils";

  // A destination's pages (System: Settings, Plugins, Usage, Turn log), as links under the page header.
  // `class` replaces the strip's own bottom margin, for a strip that sits in a bar (Memory's pinned bar). On a phone the
  // tabs marked `more` (Library's Briefs, Files and Media) fold into one More menu at the end, so the main tabs never
  // scroll off screen; it shows the folded tab's name while you are on it. Those strips drop their icons on a phone,
  // so Memory, Review and World (or Memory, Inbox and Dom's life) and More fit a 390px screen.
  let { destination, tab, class: className = "mb-6" }: { destination: Destination; tab?: Tab; class?: string } = $props();
  const tabs = $derived(visibleTabs(destination));
  const folded = $derived(tabs.filter((item) => item.more));
  const foldedHere = $derived(folded.find((item) => item.id === tab?.id) ?? null);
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
    // The current tab, or the More menu holding it (a folded tab's own link is hidden on a phone)
    const current = [...(strip?.querySelectorAll<HTMLElement>('[aria-current="page"], [data-current]') ?? [])]
      .find((item) => item.offsetParent !== null);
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
    // The strip can narrow or its tabs widen after this first placement (a classic scrollbar appearing once the page
    // grows taller, a late font): bring the tab back into view then too, from where the strip is.
    const resized = new ResizeObserver(() => reveal(strip.scrollLeft));
    resized.observe(strip);
    for (const link of strip.querySelectorAll("a")) resized.observe(link);
    return () => resized.disconnect();
  });

  function remember() {
    if (pill) kept.set(destination.id, pill.scrollLeft);
  }
</script>

{#if destination.tabs}
  <nav aria-label={`${destination.label} pages`} class={className}>
    <!-- The pill itself scrolls on a narrow screen, so no scrollbar shows outside it. -->
    <ul bind:this={pill} onscroll={remember} class="no-scrollbar relative [scroll-behavior:auto] flex w-fit max-w-full gap-1 overflow-x-auto rounded-xl border bg-surface p-1 [&>li]:shrink-0">
      {#each tabs as item (item.id)}
        {@const here = item.id === tab?.id}
        <li class={item.more ? "max-sm:hidden" : undefined}>
          <a href={item.href} aria-current={here ? "page" : undefined} class={tabClass(here)}>
            <item.icon class={cn("size-4", folded.length && "max-sm:hidden")} aria-hidden="true" />
            {item.label}
            {#if item.badge}<CountBadge count={item.badge()} />{/if}
          </a>
        </li>
      {/each}
      {#if folded.length}
        <li class="sm:hidden">
          <DropdownMenu.Root>
            <DropdownMenu.Trigger class={tabClass(foldedHere !== null)} data-current={foldedHere ? "" : undefined}
              aria-label={foldedHere ? `More: ${foldedHere.label}` : "More"}>
              {foldedHere ? foldedHere.label : "More"}
              <ChevronDown class="size-4" aria-hidden="true" />
            </DropdownMenu.Trigger>
            <DropdownMenu.Content align="end" class="bg-overlay">
              {#each folded as item (item.id)}
                <DropdownMenu.Item>
                  {#snippet child({ props })}
                    <a {...props} href={item.href} aria-current={item.id === tab?.id ? "page" : undefined}>
                      <item.icon aria-hidden="true" />{item.label}
                    </a>
                  {/snippet}
                </DropdownMenu.Item>
              {/each}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
        </li>
      {/if}
    </ul>
  </nav>
{/if}
