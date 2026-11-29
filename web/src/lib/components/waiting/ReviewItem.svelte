<script lang="ts">
  import CircleX from "@lucide/svelte/icons/circle-x";
  import type { Component, Snippet } from "svelte";
  import * as Card from "$lib/components/ui/card";
  import { cn } from "$lib/utils";

  // One thing waiting for the owner, the Settings card's way: what kind it is over its title with the kind's glyph
  // in the corner, what it would do, then one action bar at the bottom. In a single column every bar starts at the
  // same left edge, so Approve and Reject are always in the same place. `problem` is why Approve all left it pending.
  let {
    kind,
    title,
    icon: Icon,
    id,
    problem = "",
    tone = "default",
    class: className,
    children,
    actions,
  }: {
    kind: string;
    title: string;
    icon: Component;
    /** The proposal's number, as Dom names it in Telegram ("#642"). */
    id?: number | string;
    problem?: string;
    /** `urgent`: it holds up a task until it is answered. */
    tone?: "default" | "urgent";
    class?: string;
    children?: Snippet;
    actions: Snippet;
  } = $props();
  const uid = $props.id();
</script>

<Card.Root role="group" aria-labelledby={`${uid}-title`} class={cn(tone === "urgent" && "ring-signal/45", className)}>
  <Card.Header>
    <p class="kicker">{kind}{id !== undefined ? ` · #${id}` : ""}</p>
    <h3 id={`${uid}-title`} class="text-base leading-snug font-medium break-words">{title}</h3>
    <Card.Action>
      <span class="grid size-9 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><Icon class="size-4" /></span>
    </Card.Action>
  </Card.Header>
  {#if children || problem}
    <Card.Content class="grid gap-3 text-sm">
      {#if children}{@render children()}{/if}
      {#if problem}
        <p role="alert" class="flex items-start gap-2 rounded-lg border border-coral/45 bg-coral-tint px-3 py-2 text-coral">
          <CircleX class="mt-0.5 size-4 shrink-0" aria-hidden="true" /> Still pending: {problem}
        </p>
      {/if}
    </Card.Content>
  {/if}
  <Card.Footer class="flex-wrap gap-2">{@render actions()}</Card.Footer>
</Card.Root>
