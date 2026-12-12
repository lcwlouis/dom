<script lang="ts">
  import type { Snippet } from "svelte";
  import Mark from "$lib/components/kit/Mark.svelte";
  import { destinations } from "$lib/nav";
  import { cn } from "$lib/utils";

  // The new look's top bar: the brand, the four destinations from nav.ts (which stays the one source of where things
  // live) as links, and the utilities (search, theme, account) at its end. Wide: the destinations sit centred between
  // them. At 690 px of room or less they take their own row, four equal places with the icon over the label. The one
  // you're on (`current`, a destination id) keeps a fill, a bar under its label and a heavier weight; hovering another
  // only tints it, so the two never look alike.
  let { current, utilities }: { current?: string; utilities?: Snippet } = $props();

  const link = cn(
    "relative flex min-h-11 items-center justify-center gap-2 rounded-xl px-3.5 text-sm font-medium text-muted-foreground transition-colors duration-(--motion-quick)",
    "look-hover:bg-look-hover look-hover:text-foreground look-active:bg-tint",
    "aria-[current=page]:bg-look-selected aria-[current=page]:font-semibold aria-[current=page]:text-signal-strong aria-[current=page]:look-hover:bg-look-selected",
    "after:absolute after:bottom-1 after:left-1/2 after:hidden after:h-[3px] after:w-4 after:-translate-x-1/2 after:rounded-full after:bg-look-selected-edge aria-[current=page]:after:block",
    "@max-[690px]:flex-col @max-[690px]:gap-0.5 @max-[690px]:px-1 @max-[690px]:pt-1.5 @max-[690px]:pb-2.5 @max-[690px]:text-xs",
  );
</script>

<header class="@container">
  <div class="flex flex-wrap items-center gap-x-2 gap-y-1 py-2">
    <a href="/app" class="flex min-h-11 items-center gap-2 rounded-xl pr-2 text-[1.625rem] font-bold tracking-[-0.06em]">
      <Mark size={36} />
      <span>dom<span class="text-look-attention">.</span></span>
    </a>
    <nav aria-label="Destinations" class="order-last w-full @min-[691px]:order-none @min-[691px]:mx-auto @min-[691px]:w-auto">
      <ul class="grid grid-cols-4 gap-1 @min-[691px]:flex">
        {#each destinations as destination (destination.id)}
          <li>
            <a href={destination.href} aria-current={destination.id === current ? "page" : undefined} class={link}>
              <destination.icon class="size-4" aria-hidden="true" />
              {destination.label}
            </a>
          </li>
        {/each}
      </ul>
    </nav>
    <div class="ml-auto flex items-center gap-1 @min-[691px]:ml-0">{@render utilities?.()}</div>
  </div>
</header>
