<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import type { Component } from "svelte";
  import { cn } from "$lib/utils";

  // A shelf: one collection to browse (all notes, your DM, groups), as a tinted tile with a faint spine down its left.
  // Picking one filters what's below, so it's a toggle (aria-pressed), not a link. Selected is a restrained inset
  // border in the shelf's own ink plus a check at the end of the icon row: it stays clear of the decorative spine, and of the focus
  // ring, which is the new look's blue outside the tile. The label is the full name; `short` is what fits on a phone.
  let {
    icon: Icon,
    title,
    short,
    detail,
    tone = "green",
    pressed = false,
    onclick,
  }: {
    icon: Component;
    title: string;
    short?: string;
    detail: string;
    tone?: "green" | "attention" | "access";
    pressed?: boolean;
    onclick?: () => void;
  } = $props();

  const tones = {
    green: "bg-raised text-signal-strong",
    attention: "bg-look-attention-tint text-look-attention-ink",
    access: "bg-look-access-tint text-look-access-ink",
  };
</script>

<!-- The tile is its own container: a narrow one (three across a phone) takes compact padding, so a short label fits on
     one line. Only the icon row keeps room for the check; the label and detail use the full width beneath it. -->
<button
  type="button"
  aria-pressed={pressed}
  {onclick}
  class={cn(
    "@container relative flex min-h-11 w-full min-w-0 overflow-hidden rounded-2xl text-left transition-[filter,box-shadow] duration-(--motion-quick)",
    "before:absolute before:inset-y-0 before:left-1.5 before:w-0.5 before:bg-current before:opacity-25",
    "look-hover:brightness-[0.97] look-active:brightness-[0.94] dark:look-hover:brightness-110 dark:look-active:brightness-125",
    "aria-pressed:shadow-[inset_0_0_0_2px_currentColor]",
    tones[tone],
  )}
>
  <span class="flex w-full min-w-0 flex-col items-start gap-0.5 py-4 pr-4 pl-6 @max-[10rem]:py-3.5 @max-[10rem]:pr-2 @max-[10rem]:pl-3.5">
    <span class="flex w-full items-start justify-between gap-2">
      <Icon class="size-5 shrink-0" aria-hidden="true" />
      {#if pressed}<CircleCheck class="size-5 shrink-0" aria-hidden="true" />{/if}
    </span>
    <span data-shelf-label class="mt-2 max-w-full text-[1.0625rem] font-semibold tracking-[-0.02em] [overflow-wrap:anywhere] @max-[10rem]:text-base">
      {#if short}<span class="sm:hidden" aria-hidden="true">{short}</span><span class="max-sm:sr-only">{title}</span>{:else}{title}{/if}
    </span>
    <span class="text-caption">{detail}</span>
  </span>
</button>
