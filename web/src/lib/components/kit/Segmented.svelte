<script lang="ts" generics="T extends string">
  import type { Component } from "svelte";
  import * as Tooltip from "$lib/components/ui/tooltip";
  import { cn } from "$lib/utils";

  // A short single choice as one row of radio segments (the leak scan level's look): each option a word, an optional
  // glyph, and, when it can't be chosen now, a tooltip that says why (`why`), which also stands as its description.
  // `onchange` runs only for a different option; the caller saves and sets `value` from the answer.
  let {
    name,
    label,
    value,
    options,
    disabled = false,
    size = "default",
    onchange,
    class: className,
  }: {
    name: string;
    /** The group's accessible name. */
    label: string;
    value: T;
    options: { value: T; label: string; icon?: Component; why?: string }[];
    disabled?: boolean;
    size?: "default" | "sm";
    onchange: (value: T) => void;
    class?: string;
  } = $props();
  const uid = $props.id();
</script>

{#snippet segment(option: (typeof options)[number], props: Record<string, unknown> = {})}
  {@const off = disabled || !!option.why}
  <label
    {...props}
    class={cn(
      "flex min-w-0 items-center justify-center gap-1.5 rounded-lg text-center transition-colors duration-(--motion-quick) has-focus-visible:ring-3 has-focus-visible:ring-ring/50",
      size === "sm" ? "px-2 py-1 text-meta" : "px-3 py-2 text-sm",
      value === option.value ? "bg-surface font-medium text-signal-strong shadow-xs" : "text-muted-foreground",
      off ? "cursor-not-allowed opacity-55" : "cursor-pointer hover:text-foreground",
    )}
  >
    <input
      type="radio"
      {name}
      value={option.value}
      class="sr-only"
      checked={value === option.value}
      disabled={off}
      aria-describedby={option.why ? `${uid}-${option.value}-why` : undefined}
      onchange={() => option.value !== value && onchange(option.value)}
    />
    {#if option.icon}<option.icon class="size-3.5 shrink-0" aria-hidden="true" />{/if}
    <span class="truncate">{option.label}</span>
    {#if option.why}<span id={`${uid}-${option.value}-why`} class="sr-only">{option.why}</span>{/if}
  </label>
{/snippet}

<div
  role="radiogroup"
  aria-label={label}
  class={cn("grid auto-cols-fr grid-flow-col gap-1 rounded-xl border bg-raised/40 p-1", className)}
>
  {#each options as option (option.value)}
    {#if option.why}
      <Tooltip.Root>
        <Tooltip.Trigger>
          {#snippet child({ props })}{@render segment(option, props)}{/snippet}
        </Tooltip.Trigger>
        <Tooltip.Content class="max-w-64">{option.why}</Tooltip.Content>
      </Tooltip.Root>
    {:else}
      {@render segment(option)}
    {/if}
  {/each}
</div>
