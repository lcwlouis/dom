<script lang="ts" module>
  import type { Component } from "svelte";

  /** One thing in a new-look list, as a source's typed adapter makes it. `ref` is the item's stable public reference
   * from the server: lists key their rows by it, never by title or position, so a row keeps its identity across
   * sorting and refreshes. `href` makes the row navigation (a link); without it, the row is an action that opens the
   * item's details. `time` leads with a clock time instead of the icon's tile. */
  export type RowItem = {
    ref: string;
    title: string;
    context?: string;
    icon: Component;
    tone?: "green" | "attention" | "access";
    time?: string;
    href?: string;
  };
</script>

<script lang="ts">
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import { cn } from "$lib/utils";

  // A row: a time or a category tile, a title, its context and a chevron, all one hit target. Nothing inside it is
  // its own button. "divided" rows sit in a panel's list between hairlines; "item" rows are a side list's entries (the
  // chat rooms), where the selected one carries an edge bar and a stronger fill that both survive the dark theme.
  // Selected (`aria-current`) is kept apart from hover by more than colour: the bar, the fill and the title's weight.
  let {
    item,
    onopen,
    selected = false,
    disabled = false,
    variant = "divided",
    class: className,
  }: {
    item: RowItem;
    onopen?: (item: RowItem) => void;
    selected?: boolean;
    disabled?: boolean;
    variant?: "divided" | "item";
    class?: string;
  } = $props();

  const tones = {
    green: "bg-raised text-signal",
    attention: "bg-look-attention-tint text-look-attention-ink",
    access: "bg-look-access-tint text-look-access-ink",
  };
  const classes = $derived(
    cn(
      "group relative flex w-full min-w-0 items-center gap-3.5 text-left transition-colors duration-(--motion-quick)",
      "look-hover:bg-look-hover look-active:bg-tint aria-[current]:bg-look-selected aria-[current]:look-hover:bg-look-selected",
      "aria-disabled:cursor-not-allowed aria-disabled:opacity-55",
      "before:absolute before:hidden before:rounded-full before:bg-look-selected-edge aria-[current]:before:block",
      variant === "divided"
        ? "-mx-3 min-h-[4.5rem] w-[calc(100%+1.5rem)] rounded-xl px-3 py-3 before:inset-y-3 before:left-0 before:w-[3px] @max-[22rem]:gap-2.5"
        : "min-h-[4.125rem] rounded-xl px-3 py-2.5 before:inset-y-2.5 before:left-1 before:w-[3px]",
      className,
    ),
  );
</script>

{#snippet body()}
  {#if item.time}
    <time class="w-12 shrink-0 font-semibold tabular-nums">{item.time}</time>
    <item.icon class="-ml-1 size-4 shrink-0 text-signal" aria-hidden="true" />
  {:else}
    <span class={cn("grid size-10 shrink-0 place-items-center rounded-[0.8rem]", tones[item.tone ?? "green"], variant === "item" && "size-9")}>
      <item.icon class="size-[1.125rem]" aria-hidden="true" />
    </span>
  {/if}
  <span class="min-w-0 flex-1 [overflow-wrap:anywhere]">
    <span class="block text-[0.9375rem] font-semibold tracking-[-0.015em] group-aria-[current]:text-signal-strong">{item.title}</span>
    {#if item.context}<span class="block text-meta text-muted-foreground">{item.context}</span>{/if}
  </span>
  {#if variant === "divided"}<ChevronRight class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />{/if}
{/snippet}

{#if item.href && !disabled}
  <a href={item.href} aria-current={selected ? "page" : undefined} class={classes}>{@render body()}</a>
{:else}
  <button
    type="button"
    class={classes}
    aria-current={selected ? "true" : undefined}
    aria-disabled={disabled || undefined}
    onclick={() => !disabled && onopen?.(item)}
  >
    {@render body()}
  </button>
{/if}
