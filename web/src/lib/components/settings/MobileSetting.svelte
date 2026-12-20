<script lang="ts">
  import type { Component, Snippet } from "svelte";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import Sliders from "@lucide/svelte/icons/sliders-horizontal";
  import { useLookScope } from "$lib/look.svelte";

  let { title, summary, icon: Icon = Sliders, warn = false, inset = false, children }: {
    title: string;
    summary?: string;
    icon?: Component;
    warn?: boolean;
    inset?: boolean;
    children: Snippet;
  } = $props();

  const scope = useLookScope();
  const id = $props.id();
  let open = $state(false);
</script>

{#if scope()}
  <!-- Keep forms mounted across collapse and rotation. Desktop cards remain grid items. -->
  <div class={["min-w-0 xl:contents", !inset && "rounded-2xl border bg-card"]} data-mobile-row>
    <button type="button" class="flex min-h-14 w-full items-center gap-3 rounded-2xl px-4 py-3 text-left hover:bg-raised/50 xl:hidden"
      aria-expanded={open} aria-controls={id} onclick={() => (open = !open)}>
      <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><Icon class="size-4" /></span>
      <span class="min-w-0 flex-1">
        <span class="block font-medium [overflow-wrap:anywhere]">{title}</span>
        {#if summary}<span class={["block text-xs [overflow-wrap:anywhere]", warn ? "text-coral" : "text-muted-foreground"]}>{summary}</span>{/if}
      </span>
      <ChevronDown class={["size-4 shrink-0 text-muted-foreground", open && "rotate-180"]} aria-hidden="true" />
    </button>
    <div {id} class={open ? "contents" : "hidden xl:contents"}>{@render children()}</div>
  </div>
{:else}
  {@render children()}
{/if}

<style>
  @media (width < 80rem) {
    [data-mobile-row] > div > :global([data-slot="card"]) {
      border: 0;
      border-top: 1px solid var(--border);
      border-radius: 0 0 1rem 1rem;
      box-shadow: none;
    }
  }
</style>
