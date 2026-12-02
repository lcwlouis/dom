<script lang="ts">
  import type { PresenceEvent, PresenceItem, Upcoming } from "$lib/api";
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import { mediaLabels, money, rowIcons, spendPercent, upcomingLabels } from "./presence";

  let { item }: { item: PresenceItem } = $props();
  let broken = $state<Record<string, boolean>>({});
  const ticks = [0, 6, 12, 18, 24];
  const pct = (minute: number) => `${minute / 14.4}%`;
</script>

{#snippet rows(events: (PresenceEvent | Upcoming)[], upcoming = false)}
  <ul class="grid gap-1">
    {#each events as event}
      {@const Icon = rowIcons[event.kind]}
      <li class="grid min-h-[22px] grid-cols-[4.75rem_1rem_minmax(0,1fr)] items-center gap-2 text-sm">
        <time class="font-mono text-xs leading-tight text-muted-foreground" datetime={event.at}>{event.when}</time>
        <Icon class="size-3.5 text-signal" aria-hidden="true" />
        <span class="truncate" title={event.text}>
          {event.text}
          {#if upcoming}<span class="text-muted-foreground"> · {upcomingLabels[event.kind as Upcoming["kind"]]}</span>{/if}
        </span>
      </li>
    {/each}
  </ul>
{/snippet}

{#if item.id === "now"}
  <p class="headline truncate" title={item.head}>{item.head}</p>
  {#if item.detail}
    <p class="mt-1 truncate text-sm text-muted-foreground" title={item.detail}>{item.detail}</p>
  {/if}
  {#if item.chips.length}
    <div class="mt-2 flex min-w-0 items-center gap-1.5">
      {#if item.head !== "On his mind"}<span class="shrink-0 text-xs text-muted-foreground">On his mind</span>{/if}
      {#each item.chips as chip (chip)}
        <span class="min-w-0 truncate rounded-md border bg-raised px-1.5 py-0.5 text-xs" title={chip}>{chip}</span>
      {/each}
    </div>
  {/if}
{:else if item.id === "coming"}
  {@render rows(item.rows, true)}
{:else if item.id === "today"}
  <div class="day-track" role="img" aria-label={`Today from midnight. ${item.sleep_label}. ${item.count} events, now ${item.clock}.`}>
    <span class="track-base"></span>
    {#each item.sleep as [start, end]}
      <span class="sleep" style:left={pct(start)} style:width={pct(end - start)}></span>
    {/each}
    <span class="done" style:width={pct(item.now)}></span>
    {#each item.events as event}
      <span class="event-dot" class:media={event.kind in mediaLabels} style:left={pct(event.minute)} title={`${event.when} · ${event.text}`}></span>
    {/each}
    <span class="hand" style:left={pct(item.now)}></span>
    {#each ticks as hour}
      <span class="tick" class:last={hour === 24} class:first={hour === 0} style:left={pct(hour * 60)}>{String(hour).padStart(2, "0")}</span>
    {/each}
  </div>
  {@render rows(item.events.slice(0, 2))}
{:else if item.id === "memory"}
  <p class="headline truncate" title={item.head}>{item.head}</p>
  {#if item.meter}
    <div class="mt-2 flex items-center gap-2 text-xs">
      <span class="max-w-2/5 truncate font-mono text-muted-foreground" title={item.meter.file}>{item.meter.file}</span>
      {@render meter(item.meter.percent, `${item.meter.file} is ${item.meter.percent}% full`)}
      <span class="shrink-0 font-mono text-muted-foreground">{item.meter.percent}% full</span>
    </div>
  {/if}
  {#if item.when}<p class="mt-1 text-sm text-muted-foreground">Last check · {item.when}</p>{/if}
{:else if item.id === "media"}
  <div class="flex min-w-0 items-center gap-2">
    {#each item.tiles as tile}
      {@const Icon = rowIcons[tile.kind]}
      <div class="media-tile" class:thumbnail={tile.src && !broken[tile.src]} title={tile.label}>
        {#if tile.src && !broken[tile.src]}
          {@const src = tile.src}
          <img {src} alt={tile.label} loading="lazy" onerror={() => (broken[src] = true)} />
        {:else}
          <Icon class="size-4 shrink-0 text-signal" aria-hidden="true" />
          <span class="sr-only">{tile.label} at </span>
        {/if}
        <span class="media-time">{tile.when}</span>
      </div>
    {/each}
  </div>
  <p class="mt-1.5 truncate text-sm text-muted-foreground">
    {item.count} {item.count === 1 ? "media note" : "media notes"} today · {item.tiles.map((tile) => mediaLabels[tile.kind]).join(" · ")}
  </p>
{:else if item.id === "spend"}
  <p class="flex items-baseline gap-2">
    <span class="text-xl font-semibold tracking-tight tabular-nums">{#if item.estimated}<EstimateMark />{/if}{money(item.amount)}</span>
    <span class="text-sm text-muted-foreground">of {money(item.cap)} cap · {spendPercent(item)}%</span>
  </p>
  <div class="mt-2 flex">{@render meter(spendPercent(item), `${spendPercent(item)}% of today's spend cap`)}</div>
  {#if item.top}<p class="mt-1.5 truncate text-sm text-muted-foreground">Most spend · {item.top}</p>{/if}
{/if}

{#snippet meter(percent: number, label: string)}
  <div class="meter" role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.min(percent, 100)}>
    <span style:width={`${Math.min(percent, 100)}%`}></span>
  </div>
{/snippet}

<style>
  .headline { font-size: 1.05rem; line-height: 1.35; font-weight: 550; }
  .meter { height: 6px; flex: 1; border-radius: 999px; background: var(--raised); box-shadow: inset 0 0 0 1px var(--border); }
  .meter > span { display: block; height: 100%; border-radius: inherit; background: var(--amber); }
  .day-track { position: relative; margin: 0 2px 2px; height: 30px; }
  .track-base, .done { position: absolute; top: 8px; left: 0; height: 2px; border-radius: 2px; }
  .track-base { right: 0; background: var(--border); }
  .done { background: color-mix(in srgb, var(--signal) 65%, transparent); }
  .sleep { position: absolute; top: 6px; height: 6px; border-radius: 3px; background: color-mix(in srgb, var(--muted-foreground) 35%, transparent); }
  .event-dot { position: absolute; top: 5px; width: 8px; height: 8px; transform: translateX(-50%); border: 1.5px solid var(--signal); border-radius: 50%; background: var(--surface); }
  .event-dot.media { border-color: var(--amber); }
  .hand { position: absolute; top: 0; width: 2px; height: 18px; border-radius: 2px; background: var(--signal-strong); }
  .tick { position: absolute; top: 16px; transform: translateX(-50%); font: 10px var(--font-mono); color: var(--muted-foreground); }
  .tick.first { transform: none; }
  .tick.last { transform: translateX(-100%); }
  .media-tile {
    display: flex; align-items: center; justify-content: center; gap: 6px; height: 48px; min-width: 64px;
    padding: 0 9px; position: relative; overflow: hidden; border-radius: 8px; background: var(--raised);
    box-shadow: inset 0 0 0 1px var(--border); color: var(--muted-foreground);
  }
  .media-time { font: 11px var(--font-mono); }
  .thumbnail { width: 64px; }
  .thumbnail img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .thumbnail .media-time { position: absolute; bottom: 3px; left: 4px; padding: 2px 3px; border-radius: 4px; color: white; background: #000a; font-size: 9px; }
</style>
