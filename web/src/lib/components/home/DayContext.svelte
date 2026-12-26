<script lang="ts">
  import ArrowUpRight from "@lucide/svelte/icons/arrow-up-right";
  import { icons } from "./source-icons";
  import CircleAlert from "@lucide/svelte/icons/circle-alert";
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
  <section class="context grid gap-x-6 px-4 sm:px-6 md:grid-cols-2" aria-label="More from your connections">
    {#each groups as source (source.key)}
      {@const rows = context[source.key] ?? []}
      {@const first = rows.find(row => row.state === "attention") ?? rows[0]}
      {@const devices = source.key === "home_assistant" || source.key === "proxmox"}
      {@const Icon = icons[source.key]}
      <details class="min-w-0 border-t">
        <summary class="flex min-h-14 cursor-pointer list-none items-center gap-3 py-3 text-sm">
          <Icon class="size-4 shrink-0 text-signal" aria-hidden="true" />
          <span class="min-w-0 flex-1">
            <span class="flex items-center gap-2 font-semibold">
              {source.label}
              {#if rows.length > 1}<span class="font-mono text-xs font-normal text-muted-foreground">{rows.length}</span>{/if}
            </span>
            <span class="flex items-center gap-1 text-muted-foreground" class:problem={first.state === "attention"}>
              {#if first.state === "attention"}<CircleAlert class="size-3.5 shrink-0" aria-hidden="true" /><span class="sr-only">Needs attention</span>{/if}
              <span class="truncate">{first.title}{#if devices} · {first.detail}{/if}</span>
            </span>
          </span>
          <ChevronDown class="size-4 shrink-0 text-signal" aria-hidden="true" />
        </summary>
        <ul class="mb-2">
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
  .problem { color: var(--coral); }
  details[open] summary :global(svg) { transform: rotate(180deg); }
  summary::-webkit-details-marker { display: none; }
  details:only-child { grid-column: 1 / -1; }
</style>
