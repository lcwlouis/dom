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
  // shows whole links, always including the selected one. Only hidden links belong in the overflow menu.
  type Item = { value: string; label: string; href?: string; count?: number };
  let { items, more = [], current, compact = false, label = "Sections" }: { items: Item[]; more?: Item[]; current?: string; compact?: boolean; label?: string } = $props();

  const secondary = $derived(more.find(item => item.value === current));
  const menuLabel = $derived((secondary ? secondary.label + " · " : "") + "More " + label.toLowerCase());
  let strip = $state<HTMLUListElement | null>(null);
  let overflowing = $state(false);
  let first = $state(0);
  let last = $state(Infinity);
  const hidden = $derived(items.filter((_, i) => i < first || i > last));
  const extra = $derived(more.filter(item => item.value !== current));
  $effect(() => {
    const active = items.findIndex(item => item.value === current);
    const row = strip;
    if (!row) return;
    const links = Array.from(row.querySelectorAll("li"));
    // Hidden links stay measurable outside the flex layout. Measure the full
    // nav separately so the appearance of the menu cannot cause a resize loop.
    const fit = () => {
      const style = getComputedStyle(row);
      const gap = parseFloat(style.columnGap);
      const padding = parseFloat(style.paddingLeft) + parseFloat(style.paddingRight);
      const widths = links.map(link => link.getBoundingClientRect().width);
      const total = widths.reduce((sum, w) => sum + w + gap, padding - gap);
      overflowing = total > (more.length ? row.clientWidth : row.parentElement!.clientWidth);
      let available = row.clientWidth - padding;
      let start = Math.max(0, active);
      let end = start;
      available -= widths[start] ?? 0;
      while (start && available >= widths[start-1] + gap) available -= widths[--start] + gap;
      while (end + 1 < widths.length && available >= widths[end+1] + gap) available -= widths[++end] + gap;
      first = start;
      last = end;
    };
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(row);
    observer.observe(row.parentElement!);
    for (const link of links) observer.observe(link);
    return () => observer.disconnect();
  });

  const link =
    "relative flex min-h-11 items-center gap-2 rounded-xl px-3.5 text-sm font-medium whitespace-nowrap text-muted-foreground transition-colors duration-(--motion-quick) " +
    "look-hover:bg-look-hover look-hover:text-foreground look-active:bg-tint " +
    "aria-[current=page]:bg-look-selected aria-[current=page]:font-semibold aria-[current=page]:text-signal-strong aria-[current=page]:look-hover:bg-look-selected " +
    "after:absolute after:bottom-1 after:left-1/2 after:hidden after:h-[3px] after:w-4 after:-translate-x-1/2 after:rounded-full after:bg-look-selected-edge aria-[current=page]:after:block";
</script>

{#if current !== undefined}
  <nav aria-label={label} class={cn("flex min-w-0 items-center gap-1 border-b", compact ? "mb-3 pb-1" : "mb-5 pb-2")}>
    <ul bind:this={strip} class="relative flex min-w-0 flex-1 gap-1 overflow-hidden p-1">
      {#each items as item, i (item.value)}
        <li class={cn("w-max shrink-0", (i < first || i > last) && "invisible absolute left-0")}>
          <a href={item.href} aria-current={item.value === current ? "page" : undefined} class={link}>
            {item.label}
            {#if item.count}<CountBadge count={item.count} />{/if}
          </a>
        </li>
      {/each}
    </ul>
    {#if secondary && !hidden.length && !extra.length}
      <a href={secondary.href} aria-current="page" class={link}>{secondary.label}</a>
    {:else if overflowing || more.length}
      <DropdownMenu.Root>
        <DropdownMenu.Trigger
          aria-label={menuLabel}
          class={cn("inline-flex h-11 min-w-11 shrink-0 items-center justify-center gap-2 rounded-xl px-3 text-sm font-medium text-muted-foreground hover:bg-raised hover:text-foreground", secondary && "bg-tint text-signal-strong")}
        >
          {#if secondary}<span>{secondary.label}</span>{:else if more.length}<span class="max-sm:hidden">More</span>{/if}
          <Ellipsis class="size-4" aria-hidden="true" />
        </DropdownMenu.Trigger>
        <DropdownMenu.Content align="end" aria-label={menuLabel} class="max-w-[min(18rem,calc(100vw-2rem))]">
          {#each [...hidden, ...extra] as item (item.value)}
            {#if hidden.length && item === extra[0]}<DropdownMenu.Separator />{/if}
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
