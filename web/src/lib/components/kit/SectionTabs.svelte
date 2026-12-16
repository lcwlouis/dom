<script lang="ts">
  import Ellipsis from "@lucide/svelte/icons/ellipsis";
  import CountBadge from "$lib/components/kit/CountBadge.svelte";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import * as Tabs from "$lib/components/ui/tabs";
  import { cn } from "$lib/utils";

  // The sections inside one page (Settings: Models, Providers…; Access: Saved logins…), as an underlined row
  // under the page's own tabs. Goes inside a Tabs.Root; scrolls sideways on a narrow screen with no scrollbar.
  //
  // With `current`, the same switcher is page navigation instead (the new look's Sections: Today, Agenda, Tasks…):
  // each item is a link to its own address, the one you're on is aria-current, and it needs no Tabs.Root. Its row
  // scrolls to keep the current one in view (after a deep link, a resize or a late label), and when the labels don't
  // fit, a named menu at its end lists every section. The current one is held apart from a hovered one by a fill, a
  // bar under its label and its weight, not by one shared tint. Its look is the new look's: use it inside a LookScope.
  type Item = { value: string; label: string; href?: string; count?: number };
  let { items, more = [], current, label = "Sections" }: { items: Item[]; more?: Item[]; current?: string; label?: string } = $props();

  const secondary = $derived(more.find(item => item.value === current));
  let strip = $state<HTMLUListElement | null>(null);
  let overflowing = $state(false);
  $effect(() => {
    void current;
    void items;
    const row = strip;
    if (!row) return;
    const reveal = () => {
      overflowing = row.scrollWidth > row.clientWidth + 1;
      const here = row.querySelector<HTMLElement>('[aria-current="page"]');
      if (!here) return;
      const left = here.offsetLeft;
      const right = left + here.offsetWidth;
      if (left < row.scrollLeft) row.scrollLeft = left - 4;
      else if (right > row.scrollLeft + row.clientWidth) row.scrollLeft = right - row.clientWidth + 4;
    };
    reveal();
    const resized = new ResizeObserver(reveal);
    resized.observe(row);
    for (const link of row.querySelectorAll("a")) resized.observe(link);
    return () => resized.disconnect();
  });

  const link =
    "relative flex min-h-11 items-center gap-2 rounded-xl px-3.5 text-sm font-medium whitespace-nowrap text-muted-foreground transition-colors duration-(--motion-quick) " +
    "look-hover:bg-look-hover look-hover:text-foreground look-active:bg-tint " +
    "aria-[current=page]:bg-look-selected aria-[current=page]:font-semibold aria-[current=page]:text-signal-strong aria-[current=page]:look-hover:bg-look-selected " +
    "after:absolute after:bottom-1 after:left-1/2 after:hidden after:h-[3px] after:w-4 after:-translate-x-1/2 after:rounded-full after:bg-look-selected-edge aria-[current=page]:after:block";
</script>

{#if current !== undefined}
  <nav aria-label={label} class="mb-5 flex min-w-0 items-center gap-1 border-b pb-2">
    <!-- The links' own focus ring sits inside the row, so the scrolling row never clips it. The row is the links'
         offset parent (relative), which the reveal above measures from. -->
    <ul bind:this={strip} class="no-scrollbar relative flex min-w-0 flex-1 gap-1 overflow-x-auto p-1 [scroll-behavior:auto]">
      {#each items as item (item.value)}
        <li class="shrink-0">
          <a href={item.href} aria-current={item.value === current ? "page" : undefined} class={link}>
            {item.label}
            {#if item.count}<CountBadge count={item.count} />{/if}
          </a>
        </li>
      {/each}
    </ul>
    {#if overflowing || more.length}
      <DropdownMenu.Root>
        <DropdownMenu.Trigger
          aria-label={`All ${label.toLowerCase()}`}
          class={cn("inline-flex h-11 min-w-11 shrink-0 items-center justify-center gap-2 rounded-xl px-3 text-sm font-medium text-muted-foreground hover:bg-raised hover:text-foreground", secondary && "bg-tint text-signal-strong")}
        >
          {#if more.length}<span class="max-sm:hidden">More</span>{/if}
          <Ellipsis class="size-4" aria-hidden="true" />
        </DropdownMenu.Trigger>
        <DropdownMenu.Content align="end" aria-label={`All ${label.toLowerCase()}`} class="max-w-[min(18rem,calc(100vw-2rem))]">
          {#each (overflowing ? [...items, ...more] : more) as item (item.value)}
            {#if overflowing && item === more[0]}<DropdownMenu.Separator />{/if}
            <DropdownMenu.Item class="min-h-11 whitespace-normal">
              {#snippet child({ props })}
                <a {...props} href={item.href} aria-current={item.value === current ? "page" : undefined} class={cn(props.class as string, "aria-[current=page]:font-semibold aria-[current=page]:text-signal-strong")}>
                  {item.label}
                </a>
              {/snippet}
            </DropdownMenu.Item>
          {/each}
        </DropdownMenu.Content>
      </DropdownMenu.Root>
    {/if}
  </nav>
{:else}
  <Tabs.List variant="line" class="no-scrollbar mb-5 h-auto! w-full justify-start gap-5 overflow-x-auto border-b pb-1">
    {#each items as item (item.value)}
      <Tabs.Trigger value={item.value} class="flex-none px-0 py-2 data-active:text-signal-strong">{item.label}</Tabs.Trigger>
    {/each}
  </Tabs.List>
{/if}
