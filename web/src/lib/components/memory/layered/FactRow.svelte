<script lang="ts">
  import Lock from "@lucide/svelte/icons/lock";
  import Pin from "@lucide/svelte/icons/pin";
  import Sparkle from "@lucide/svelte/icons/sparkle";
  import type { Fact } from "$lib/memory-api";

  // One fact as a row: its words, then who said it, where it can be seen, and its marks. The whole row opens the drawer.
  // What goes without saying stays off the line: your own page's name ("You"), and who can see a fact when it is its
  // page's default (`pageDefault`), so "You · Only your DM" shows nothing and a fact shared wider still says so.
  let {
    fact,
    showPage = false,
    pageDefault,
    onopen,
  }: { fact: Fact; showPage?: boolean; pageDefault?: string; onopen: (fact: Fact) => void } = $props();
  // The marks under the words, in order, with a dot only between two that are there.
  const marks = $derived([
    ...(showPage && fact.page_kind !== "owner" ? ["page"] : []),
    ...(fact.voice === "inferred" ? ["inferred"] : fact.said_by ? ["said"] : fact.source_kind === "import" ? ["import"] : []),
    ...(fact.audience === pageDefault ? [] : ["audience"]),
    ...(fact.confirmed ? ["confirmed"] : []),
    ...(fact.status === "disputed" ? ["disputed"] : []),
  ]);
</script>

<li>
  <button
    type="button"
    class="group flex w-full min-w-0 flex-col gap-1 rounded-lg px-3 py-2.5 text-left transition-colors hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
    onclick={() => onopen(fact)}
    data-fact={fact.id}
  >
    <span class="text-[0.95rem] leading-snug [overflow-wrap:anywhere]">
      {fact.text}{#if fact.valid_until}{" "}<span class="text-muted-foreground">(until {fact.valid_until})</span>{/if}
    </span>
    {#if marks.length}<span class="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-meta text-muted-foreground [overflow-wrap:anywhere]">
      {#each marks as mark, i (i)}
        {#if i > 0}<span aria-hidden="true">·</span>{/if}
        {#if mark === "page"}<span class="font-medium text-foreground/80">{fact.page_label}</span>
        {:else if mark === "inferred"}<span class="inline-flex items-center gap-1"><Sparkle class="size-3" aria-hidden="true" />Dom inferred</span>
        {:else if mark === "said"}<span>{fact.said_by === "You" ? "You said" : `${fact.said_by} said`}</span>
        {:else if mark === "import"}<span>Imported</span>
        {:else if mark === "audience"}<span class="inline-flex items-center gap-1">{#if fact.audience === "owner_dm"}<Lock class="size-3" aria-hidden="true" />{/if}{fact.audience_label}</span>
        {:else if mark === "confirmed"}<span class="inline-flex items-center gap-1 text-foreground/80"><Pin class="size-3" aria-hidden="true" />Confirmed</span>
        {:else if mark === "disputed"}<span class="rounded bg-coral-tint px-1.5 text-coral">Disputed</span>{/if}
      {/each}
    </span>{/if}
  </button>
</li>
