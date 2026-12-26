<script lang="ts">
  import ArrowUpRight from "@lucide/svelte/icons/arrow-up-right";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import type { FeedItem, SourceKey } from "$lib/api";
  import type { Connections } from "./connections.svelte";
  import type { dayClock } from "./day";
  let { connections, context, clock }: {
    connections: Connections; context: Partial<Record<SourceKey, FeedItem[]>>; clock: ReturnType<typeof dayClock>;
  } = $props();
  const groups = $derived((connections.sources ?? []).filter(source => context[source.key]?.length));
</script>

{#if groups.length}
  <section class="context border-t px-4 sm:px-6" aria-label="More from your connections">
    {#each groups as source (source.key)}
      {@const rows = context[source.key] ?? []}
      {@const first = rows.find(row => row.state === "attention") ?? rows[0]}
      {@const devices = source.key === "home_assistant" || source.key === "proxmox"}
      <details class="border-b last:border-0">
        <summary class="flex min-h-14 cursor-pointer list-none items-center gap-3 py-2 text-sm">
          <span class="source shrink-0 font-semibold">{source.label}</span>
          <span class="min-w-0 flex-1 truncate" class:problem={first.state === "attention"}>
            {first.title}{#if devices} · {first.detail}{/if}
          </span>
          <span class="font-mono text-xs text-muted-foreground">{rows.length}</span>
          <ChevronDown class="size-4 shrink-0 text-signal" aria-hidden="true" />
        </summary>
        <ul class="mb-2 grid gap-x-8 md:grid-cols-2">
          {#each rows as item (item.id)}
            {#snippet reading()}
              <span class="block min-w-0 flex-1">
                <span class="block font-medium" class:problem={item.state === "attention"}>{item.title}</span>
                <span class="block text-muted-foreground">
                  {item.detail}
                  {#if item.at && source.key !== "tasks"}
                    {@const at = Date.parse(item.at)}
                    · {clock.short(at)} {clock.time(at)}
                  {/if}
                </span>
              </span>
            {/snippet}
            <li class="border-t py-2 text-sm">
              {#if item.href.startsWith("https://")}
                <a class="flex min-h-11 items-center gap-2 rounded-lg hover:bg-tint" href={item.href} rel="noopener noreferrer" target="_blank">
                  {@render reading()}<ArrowUpRight class="size-4 shrink-0 text-signal" aria-hidden="true" />
                </a>
              {:else}
                {@render reading()}
              {/if}
            </li>
          {/each}
        </ul>
      </details>
    {/each}
  </section>
{/if}

<style>
  .source { width: 8.5rem; }
  .problem { color: var(--coral); }
  details[open] summary :global(svg) { transform: rotate(180deg); }
  summary::-webkit-details-marker { display: none; }
  @media (width < 30rem) {
    .source { width: 6rem; }
  }
</style>
