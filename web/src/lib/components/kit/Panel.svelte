<script lang="ts" module>
  /** What a panel's data is doing, each told apart in words, never by colour alone:
   *  loading  — nothing known yet: the shape of what's coming;
   *  empty    — loaded, and there is nothing: say what isn't there;
   *  stale    — a refresh failed: keep what was shown, with the time it was true (`asOf`), and the panel's own children
   *             still render, so the page can block new approvals while keeping cancel;
   *  error    — the first load failed: why, and a retry when there is one;
   *  denied   — not this viewer's to see: the content is hidden, never shown faded. */
  export type PanelState =
    | { kind: "loading" }
    | { kind: "empty"; title: string; detail?: string }
    | { kind: "stale"; asOf: string; detail?: string }
    | { kind: "error"; title: string; detail?: string; retry?: () => void }
    | { kind: "denied"; title: string; detail?: string };
</script>

<script lang="ts">
  import ArrowRight from "@lucide/svelte/icons/arrow-right";
  import Clock from "@lucide/svelte/icons/clock";
  import Inbox from "@lucide/svelte/icons/inbox";
  import Lock from "@lucide/svelte/icons/lock";
  import TriangleAlert from "@lucide/svelte/icons/triangle-alert";
  import type { Snippet } from "svelte";
  import CountBadge from "$lib/components/kit/CountBadge.svelte";
  import SectionHeading from "$lib/components/kit/SectionHeading.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { cn } from "$lib/utils";

  // One task's panel in the new look: a title, an optional count (zero included, when zero is news), an optional link
  // to the page that holds the rest, and its content. With no page to go to there is no link: never a dead button.
  // The link is navigation, so it is an <a>; actions belong to the rows inside. Built on SectionHeading, Card and
  // CountBadge, so it keeps the kit's hierarchy.
  let {
    id,
    title,
    count,
    what = "waiting",
    action,
    state,
    children,
    class: className,
  }: {
    id: string;
    title: string;
    count?: number;
    what?: string;
    action?: { label: string; href: string };
    state?: PanelState;
    children?: Snippet;
    class?: string;
  } = $props();

  // The same rules as StatusNote (an error is an alert, an empty state is plain text, each with its own glyph), drawn as
  // a line inside the panel instead of StatusNote's own centred, dashed card, which would be a card inside a card.
  const note = "flex items-start gap-3 py-5 text-sm";
</script>

<section aria-labelledby={id} aria-busy={state?.kind === "loading" || undefined} class={cn("@container min-w-0", className)}>
  <Card.Root class="gap-0 rounded-[var(--radius)] bg-surface px-5 py-1.5 shadow-none @max-[22rem]:px-3.5">
    <SectionHeading {id} {title} class="mb-0 min-h-14 items-center border-b py-1.5 [&_h2]:text-[1.1875rem] [&_h2]:tracking-[-0.03em]">
      {#snippet badge()}
        {#if count !== undefined}
          <CountBadge {count} {what} zero class="rounded-lg bg-look-attention-tint px-2 py-0.5 font-sans text-[0.8125rem] font-semibold text-look-attention-ink" />
        {/if}
      {/snippet}
      {#snippet aside()}
        {#if action}
          <a
            href={action.href}
            class="-mr-2 inline-flex min-h-11 items-center gap-1 rounded-lg px-2 text-[0.8125rem] font-semibold text-signal look-hover:bg-look-hover look-hover:text-signal-strong look-active:bg-tint"
          >
            {action.label}<ArrowRight class="size-3.5" aria-hidden="true" />
          </a>
        {/if}
      {/snippet}
    </SectionHeading>

    {#if state?.kind === "loading"}
      <Skeleton shape="lines" count={3} label={`Loading ${title}…`} class="py-4" />
    {:else if state?.kind === "empty"}
      <div class={note}>
        <Inbox class="mt-0.5 size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
        <div><p class="font-medium">{state.title}</p>{#if state.detail}<p class="text-muted-foreground">{state.detail}</p>{/if}</div>
      </div>
    {:else if state?.kind === "error"}
      <div class={note} role="alert">
        <TriangleAlert class="mt-0.5 size-5 shrink-0 text-coral" aria-hidden="true" />
        <div class="min-w-0 flex-1">
          <p class="font-medium">{state.title}</p>
          {#if state.detail}<p class="text-muted-foreground [overflow-wrap:anywhere]">{state.detail}</p>{/if}
        </div>
        {#if state.retry}<Button variant="outline" class="min-h-11 shrink-0" onclick={state.retry}>Try again</Button>{/if}
      </div>
    {:else if state?.kind === "denied"}
      <div class={note}>
        <Lock class="mt-0.5 size-5 shrink-0 text-look-access-ink" aria-hidden="true" />
        <div><p class="font-medium">{state.title}</p>{#if state.detail}<p class="text-muted-foreground">{state.detail}</p>{/if}</div>
      </div>
    {:else}
      {#if state?.kind === "stale"}
        <p role="status" class="mt-3 flex items-start gap-2 rounded-xl bg-look-attention-tint px-3 py-2 text-[0.8125rem] text-look-attention-ink">
          <Clock class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <span>Couldn't refresh. Showing what was true at {state.asOf}.{#if state.detail}{" "}{state.detail}{/if}</span>
        </p>
      {/if}
      {@render children?.()}
    {/if}
  </Card.Root>
</section>
