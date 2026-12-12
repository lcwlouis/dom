<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import type { Component } from "svelte";
  import { cn } from "$lib/utils";

  // A shelf: one collection to browse (all notes, your DM, groups), as a tinted tile with a faint spine down its left.
  // Picking one filters what's below, so it's a toggle (aria-pressed), not a link. Selected is a restrained inset
  // border in the shelf's own ink plus a check in the corner: it stays clear of the decorative spine, and of the focus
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

<button
  type="button"
  aria-pressed={pressed}
  {onclick}
  class={cn(
    "relative flex min-h-11 w-full min-w-0 flex-col items-start gap-0.5 overflow-hidden rounded-2xl py-4 pr-10 pl-6 text-left transition-[filter,box-shadow] duration-(--motion-quick)",
    "before:absolute before:inset-y-0 before:left-1.5 before:w-0.5 before:bg-current before:opacity-25",
    "look-hover:brightness-[0.97] look-active:brightness-[0.94] dark:look-hover:brightness-110 dark:look-active:brightness-125",
    "aria-pressed:shadow-[inset_0_0_0_2px_currentColor]",
    tones[tone],
  )}
>
  <Icon class="size-5" aria-hidden="true" />
  <span class="mt-2 text-[1.0625rem] font-semibold tracking-[-0.02em] [overflow-wrap:anywhere]">
    {#if short}<span class="sm:hidden" aria-hidden="true">{short}</span><span class="max-sm:sr-only">{title}</span>{:else}{title}{/if}
  </span>
  <span class="text-caption">{detail}</span>
  {#if pressed}
    <CircleCheck class="absolute top-3 right-3 size-5" aria-hidden="true" />
  {/if}
</button>
