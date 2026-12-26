<script lang="ts">
  import { onMount } from "svelte";
  import ArrowUpRight from "@lucide/svelte/icons/arrow-up-right";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import CloudSun from "@lucide/svelte/icons/cloud-sun";
  import Inbox from "@lucide/svelte/icons/inbox";
  import RefreshCw from "@lucide/svelte/icons/refresh-cw";
  import SlidersHorizontal from "@lucide/svelte/icons/sliders-horizontal";
  import type { CalendarData, HomeData, PersonalDay } from "$lib/api";
  import { lifecycleLabel } from "$lib/components/work/build-inspector";
  import { rowsForDay, type DayRow } from "./day";
  import { Connections } from "./connections.svelte";
  import DaySources from "./DaySources.svelte";
  import DayContext from "./DayContext.svelte";

  let { day, now, calendar, failed, retry, waiting, overdue, dismissed, dismiss }: {
    day: PersonalDay; now: number; calendar: CalendarData | null; failed: boolean; retry: () => void;
    waiting: Exclude<HomeData, { setup: true }>["waiting"]; overdue: number;
    dismissed: boolean; dismiss: () => void;
  } = $props();

  const connections = new Connections();
  onMount(connections.start);
  let showSettings = $state(false);
  let tomorrow = $state(false);
  let expanded = $state(false);
  let allDecisions = $state(false);
  // A paused task can add a row and one import can group several decisions. Count decisions as the sidebar does.
  const needsInput = $derived(waiting.decisions > 0 || day.handoffs.length > 0);
  const schedule = $derived(rowsForDay(day, calendar, connections.feeds, now, tomorrow));
  const items = $derived(schedule.rows);
  const enabled = $derived(connections.sources?.filter(s => s.enabled && s.configured) ?? []);
  const pending = $derived(enabled.filter(s => !connections.feeds[s.key]));
  const issues = $derived(enabled.filter(s => connections.feeds[s.key] && connections.feeds[s.key]?.status !== "ok"));
  const optional = $derived(calendar?.status === "off" || calendar?.status === "disconnected");
  const attention = $derived(day.attention.filter(a => a.href !== "/app/memory"));
  const location = $derived(day.zone.split("/").at(-1)?.replaceAll("_", " "));
  const date = $derived(new Intl.DateTimeFormat("en-GB", { timeZone: day.zone, weekday: "short", day: "numeric", month: "short" }).format(now));
  const remaining = $derived(items.slice(4).filter(item => item.overdue).length);

  function select(next: boolean) {
    tomorrow = next;
    expanded = false;
  }
</script>

<section class="day mb-4 overflow-hidden rounded-2xl border bg-surface" aria-label="Your day">
  <header class="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 border-b px-4 py-2 sm:gap-x-4 sm:px-6">
    <div class="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2 text-sm">
      <span class="font-mono font-medium tabular-nums text-signal-strong">{schedule.clock.time(now)}</span>
      <span class="wrap-anywhere text-muted-foreground" title={day.zone}>{location}</span>
      <span class="basis-full text-muted-foreground sm:hidden">{date}</span>
    </div>
    <div class="flex items-center gap-1">
      <button class="action gap-2 px-2 text-sm" aria-expanded={showSettings}
        onclick={() => showSettings = !showSettings}>
        <SlidersHorizontal class="size-4 min-[371px]:max-sm:hidden" aria-hidden="true" /><span class="max-[370px]:sr-only">Connections</span>
        {#if enabled.length}<span class="count">{enabled.length}<span class="sr-only"> enabled</span></span>{/if}
      </button>
      <button class="action" aria-label="Refresh calendar and connections" disabled={!!connections.saving}
        onclick={() => { retry(); void connections.load(true); }}>
        <RefreshCw class="size-4" aria-hidden="true" />
      </button>
    </div>
  </header>
  {#if showSettings}<DaySources {connections} />{/if}
  {#if connections.error}
    <p role="status" class="notice">{connections.error} <button onclick={() => connections.load()} class="action">Retry</button></p>
  {/if}
  {#each attention as problem (problem.label)}
    <a class="notice flex items-center justify-between gap-2" href={problem.href}>
      <span><strong>{problem.label}</strong> {problem.detail}</span><ChevronRight class="size-4 shrink-0" aria-hidden="true" />
    </a>
  {/each}

  <div class="sections">
    <section class="decisions px-4 py-3 sm:px-6" aria-labelledby="waiting-title">
      <div class="flex min-h-11 items-center justify-between gap-2">
        <h2 id="waiting-title" class="flex items-center gap-2 text-base font-semibold">
          <Inbox class="size-4 shrink-0 text-signal" aria-hidden="true" />{needsInput ? "Waiting for you" : "Nothing waiting"}
          {#if waiting.decisions}
            <span class="count">{waiting.decisions}</span>
            <span class="sr-only">{waiting.decisions === 1 ? "decision" : "decisions"}</span>
          {/if}
        </h2>
        {#if waiting.decisions || waiting.automatic_sends}
          <a class="action px-1 text-sm" href={waiting.href} aria-label="Open waiting items">Open<ChevronRight class="size-4" aria-hidden="true" /></a>
        {/if}
      </div>
      {#if day.handoffs.length}
        <ul class="divide-y">
          {#each day.handoffs.slice(0, allDecisions ? undefined : 2) as item (item.id)}
            {@const task = item.id.startsWith("task:")}
            {@const summary = waiting.items.find(row => row.target.type === "proposal" && item.id === "proposal:" + row.target.publicId)}
            <li>
              <a href={item.href} class="handoff flex items-center justify-between gap-2 py-2 text-sm font-medium"
                aria-label={task ? undefined : "Open: " + item.title}>
                <span class="min-w-0">
                  {#if task}
                    <span class="block text-meta text-muted-foreground">Active task · {lifecycleLabel("waiting_owner")}</span>
                  {/if}
                  <span class="block">{item.title}</span>
                  {#if summary?.detail && summary.detail !== item.title}
                    <span class="line-clamp-2 font-normal text-muted-foreground">{summary.detail}</span>
                  {/if}
                </span>
                <ChevronRight class="size-4 shrink-0 text-signal" aria-hidden="true" />
              </a>
            </li>
          {/each}
        </ul>
        {#if day.handoffs.length > 2}
          <button class="action text-sm" aria-expanded={allDecisions} onclick={() => allDecisions = !allDecisions}>
            {allDecisions ? "Show fewer" : "Show all"}
          </button>
        {/if}
      {:else if !needsInput}
        <p class="hidden text-sm text-muted-foreground md:block">You’re caught up on decisions.</p>
      {/if}
      {#if waiting.automatic_sends}
        <a class="flex items-center text-sm text-muted-foreground hover:underline" href={waiting.href}>
          {waiting.automatic_sends} automatic {waiting.automatic_sends === 1 ? "send" : "sends"} · No approval needed
        </a>
      {/if}
      {#if overdue}
        <a class="late flex items-center justify-between gap-2 text-sm font-medium" href="/app/work/reminders">
          {overdue} overdue {overdue === 1 ? "reminder" : "reminders"}<ChevronRight class="size-4" aria-hidden="true" />
        </a>
      {/if}
      {#if day.weather}
        <p class="weather flex items-start gap-2 border-t pt-3 text-sm text-muted-foreground">
          <CloudSun class="mt-0.5 size-4 shrink-0 text-signal" aria-hidden="true" />
          <span>{day.weather}</span>
        </p>
      {/if}
    </section>
    <section class="schedule min-w-0 px-4 py-3 sm:px-6" aria-labelledby="schedule-title">
      <div class="flex flex-wrap items-center justify-between gap-x-2">
        <h2 id="schedule-title" class="text-lg font-semibold tracking-tight">Coming up</h2>
        <div class="flex" role="group" aria-label="Schedule date">
          <button class="action choice" aria-pressed={!tomorrow} onclick={() => select(false)}>Today</button>
          <button class="action choice" aria-pressed={tomorrow} onclick={() => select(true)}>Tomorrow</button>
        </div>
      </div>
      {#snippet content(item: DayRow)}
        <span class="stamp" class:late={item.overdue}>{item.time}</span>
        <span class="min-w-0 flex-1">
          <span class="block font-medium leading-snug">{item.title}</span>
          <span class="block text-sm text-muted-foreground">
            {#if item.overdue}<strong class="late">Overdue · </strong>{/if}{item.detail}
          </span>
        </span>
        {#if item.href.startsWith("https://")}<ArrowUpRight class="size-4 shrink-0 text-signal" aria-hidden="true" />
        {:else if item.href}<ChevronRight class="size-4 shrink-0 text-signal" aria-hidden="true" />{/if}
      {/snippet}
      {#if items.length}
        <ol class="track mt-2">
          {#each items.slice(0, expanded ? undefined : 4) as item, index (item.id)}
            <li class:highlight={item.active || (index === 0 && !item.overdue)} class:overdue={item.overdue}>
              {#if item.href}
                {@const outside = item.href.startsWith("https://")}
                <a class="entry" href={item.href} target={outside ? "_blank" : undefined} rel="noopener noreferrer">
                  {@render content(item)}
                </a>
              {:else}
                <div class="entry">{@render content(item)}</div>
              {/if}
            </li>
          {/each}
        </ol>
      {:else}
        <p class="py-4 text-sm text-muted-foreground">
          {tomorrow ? "Nothing scheduled here for tomorrow." : "Nothing else scheduled here today."}
        </p>
      {/if}
      <div class="flex flex-wrap items-center justify-between gap-x-3 text-sm">
        {#if items.length > 4}
          <button class="action" aria-expanded={expanded} onclick={() => expanded = !expanded}>
            {expanded ? "Show fewer" : "Show " + (items.length - 4) + " more" + (remaining ? " · " + remaining + " overdue" : "")}
          </button>
        {:else if !calendar && !failed}<span role="status" class="text-muted-foreground">Checking calendar…</span>
        {:else if calendar?.status === "ok" && !calendar.events.length}
          <span class="text-muted-foreground">No upcoming events.</span>
        {/if}
        <a href="/app/work/reminders" class="action ml-auto">Open agenda <ChevronRight class="size-4" aria-hidden="true" /></a>
      </div>
      {#if failed || (calendar?.reason && !(optional && dismissed))}
        <div class="flex flex-wrap items-center gap-x-3 text-sm text-muted-foreground" role="status">
          <span>{failed ? "Couldn't read Google Calendar." : calendar?.reason}</span>
          {#if optional}
            <a class="action" href="/app/system?section=services">Settings → Services</a>
            <button class="action" onclick={dismiss}>Dismiss</button>
          {:else}<button class="action" onclick={retry}>Retry calendar</button>{/if}
        </div>
      {:else if calendar?.more}
        <p class="text-sm text-muted-foreground">Showing the first 20 calendar events.</p>
      {/if}
    </section>
  </div>
  <DayContext {connections} context={schedule.context} clock={schedule.clock} />
  {#if pending.length || issues.length}
    <div class="flex flex-wrap items-center gap-x-3 border-t px-4 py-2 text-sm text-muted-foreground sm:px-6" role="status">
      {#if pending.length}<span>Checking {pending.map(s => s.label).join(", ")}…</span>{/if}
      {#each issues as source (source.key)}
        <span>{source.label} · {connections.feeds[source.key]?.detail || "Unavailable"}</span>
      {/each}
      {#if issues.length}<button class="action" onclick={() => connections.load(true)}>Retry connections</button>{/if}
    </div>
  {/if}
</section>

<style>
  .day { overflow-wrap: anywhere; }
  .action, .handoff { min-height: 2.75rem; min-width: 2.75rem; }
  .action { display: inline-flex; align-items: center; justify-content: center; border-radius: .8rem; font-weight: 550; color: var(--signal-strong); }
  .action:hover, .handoff:hover, .track a:hover, .action[aria-expanded=true] { background: var(--tint); }
  .decisions { display: flex; flex-direction: column; background: color-mix(in srgb, var(--tint) 34%, var(--surface)); border-bottom: 1px solid var(--line); }
  .weather { margin-block: .25rem; text-wrap: pretty; }
  .count { border-radius: 2rem; padding: .08rem .48rem; font: 500 .8rem var(--font-mono); background: var(--tint); color: var(--signal-strong); }
  .notice { font-size: .875rem; background: var(--coral-tint); color: var(--coral); padding: .6rem 1rem; }
  .late { color: var(--coral); }
  .choice { font-size: .875rem; padding: 0 .6rem; color: var(--text-muted); }
  .choice[aria-pressed=true] { color: var(--signal-strong); background: var(--tint); }
  .entry { display: flex; align-items: center; gap: .5rem; border-radius: .7rem; padding: .7rem .3rem; }
  .stamp {
    position: relative; width: 5.1rem; flex: none; font-family: var(--font-mono);
    font-size: .79rem; font-variant-numeric: tabular-nums; color: var(--text-muted);
  }
  .track li { position: relative; }
  .track li:not(:last-child)::before {
    content: ""; position: absolute; top: 50%; height: 100%; left: 4.55rem;
    border-left: 1px solid var(--line); pointer-events: none;
  }
  .stamp::after {
    content: ""; position: absolute; left: 4rem; top: calc(50% - .25rem); width: .55rem; height: .55rem;
    border-radius: 50%; background: var(--surface); border: 1.5px solid var(--signal);
  }
  .highlight .stamp { color: var(--signal-strong); font-weight: 650; }
  .highlight .stamp::after { background: var(--signal); box-shadow: 0 0 0 4px var(--tint); }
  .overdue .stamp, .stamp.late { color: var(--coral); }
  .overdue .stamp::after { border-color: var(--coral); }
  @media (width >= 48rem) {
    .sections { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(0, 1fr); }
    .decisions { grid-column: 2; grid-row: 1; border: none; border-left: 1px solid var(--line); }
    .schedule { grid-column: 1; grid-row: 1; }
    .weather { margin-top: auto; padding-bottom: .7rem; }
  }
</style>
