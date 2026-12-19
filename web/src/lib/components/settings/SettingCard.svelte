<script lang="ts">
  import MobileSetting from "./MobileSetting.svelte";
  import type { Component, Snippet } from "svelte";
  import type { HTMLFormAttributes } from "svelte/elements";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import * as Card from "$lib/components/ui/card";
  import { cn } from "$lib/utils.js";

  // One settings panel in the shape every card on Settings shares: a header (title, its (i), a line on what it does,
  // and the section's glyph tile), the fields, and an action bar at the bottom for Save and its status. With `form`
  // the whole card is one form, so the bar's Save submits it.
  let {
    id,
    title,
    description,
    info,
    icon: Icon,
    form,
    children,
    footer,
    class: className,
  }: {
    id: string;
    title: string;
    description?: string | Snippet;
    info?: string;
    icon?: Component;
    form?: HTMLFormAttributes;
    children: Snippet;
    footer?: Snippet;
    class?: string;
  } = $props();
</script>

{#snippet body()}
  <Card.Header>
    <div class="flex items-center gap-1.5">
      <Card.Title id={`${id}-title`} class="text-base font-semibold">{title}</Card.Title>
      {#if info}<InfoGlyph label={`About ${title.toLowerCase()}`}>{info}</InfoGlyph>{/if}
    </div>
    {#if description}
      <Card.Description>{#if typeof description === "string"}{description}{:else}{@render description()}{/if}</Card.Description>
    {/if}
    {#if Icon}
      <Card.Action>
        <span class="grid size-9 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><Icon class="size-4" /></span>
      </Card.Action>
    {/if}
  </Card.Header>
  <Card.Content class="grid gap-4">{@render children()}</Card.Content>
  {#if footer}
    <Card.Footer class="flex-wrap gap-x-3 gap-y-2">{@render footer()}</Card.Footer>
  {/if}
{/snippet}

<MobileSetting {title} icon={Icon}>
<Card.Root role="region" aria-labelledby={`${id}-title`} class={cn("min-w-0", className)}>
  {#if form}
    <form class="contents" {...form}>{@render body()}</form>
  {:else}
    {@render body()}
  {/if}
</Card.Root>
</MobileSetting>
