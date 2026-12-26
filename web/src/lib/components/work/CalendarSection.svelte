<script lang="ts">
  import { onMount } from "svelte";
  import { getJSON, onWrite, type CalendarData, type HomeData, type Upcoming } from "$lib/api";
  import { dated } from "./agenda";

  import DayOverview from "$lib/components/home/DayOverview.svelte";

  let { local, now, overview }: {
    local?: Upcoming[]; now: number; overview?: Exclude<HomeData, { setup: true }> | null;
  } = $props();
  let retry = $state<() => void>(() => {});
  const today = $derived(local !== undefined);
  let calendar = $state<CalendarData | null>(null);
  let failed = $state(false);
  const preference = "dom.today.hide-calendar-setup";
  let dismissed = $state(false);
  const optional = $derived(calendar?.status === "disconnected" || calendar?.status === "off");
  function hideSetup(hide: boolean) {
    dismissed = hide;
    try {
      if (hide) localStorage.setItem(preference, "1");
      else localStorage.removeItem(preference);
    } catch { /* Session-only preference when storage is unavailable. */ }
  }
  const events = $derived((calendar?.events ?? []).filter(event =>
    Date.parse(event.end) > now && (!today || event.all_day || Date.parse(event.at) >= now)));
  const rows = $derived(today
    ? [...(local ?? []), ...events].sort((a, b) => Date.parse(a.at) - Date.parse(b.at)).slice(0, 3)
    : events);

  onMount(() => {
    try { dismissed = localStorage.getItem(preference) === "1"; } catch { /* Storage unavailable. */ }
    let request: AbortController | undefined;
    function refresh() {
      request?.abort();
      const current = request = new AbortController();
      getJSON<CalendarData>("/api/home/calendar?limit=20", AbortSignal.any([current.signal, AbortSignal.timeout(23_000)])).then(result => {
        if (current.signal.aborted) return;
        calendar = result.status === "ok" || result.status === "partial" ? result : { ...result, events: [] };
        if (dismissed && result.status === "ok") hideSetup(false);
        failed = false;
      }).catch(() => {
        if (current.signal.aborted) return;
        calendar = null;
        failed = true;
      });
    }
    retry = refresh;
    const visible = () => { if (document.visibilityState === "visible") refresh(); };
    // Avoid showing a previous title while permissions are being rechecked.
    const off = onWrite(() => { calendar = null; refresh(); });
    refresh();
    const timer = setInterval(visible, 60000);
    document.addEventListener("visibilitychange", visible);
    return () => {
      off();
      request?.abort();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  });
</script>

{#if overview?.day}
  <DayOverview day={overview.day} {now} {calendar} {failed} {retry} waiting={overview.waiting}
    overdue={overview.today.overdue} {dismissed} dismiss={() => hideSetup(true)} />
{:else}
<section class="rounded-2xl border bg-surface px-4 py-3" class:priority={today} aria-labelledby="schedule-title">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h2 id="schedule-title" class="text-title font-semibold">{today ? "Coming up" : "Calendar"}</h2>
    {#if today}<a class="inline-flex min-h-11 items-center font-medium text-signal-strong" href="/app/work/reminders">Agenda →</a>{/if}
  </div>
  {#if !today || !optional}<p class="text-sm text-muted-foreground">Shows your main calendar and Dom's calendars{today ? "." : " · Today and tomorrow, up to 20 events."}</p>{/if}
  {#if failed || (calendar?.reason && !(today && dismissed && optional))}
    <p role="status" class="mt-2 rounded-xl bg-tint px-3 py-2 text-sm">
      {failed ? "Couldn't read Google Calendar." : calendar?.reason}
      {#if optional}
        <span class="block text-muted-foreground">Connecting it is optional.</span>
        <a href="/app/system?section=services" class="inline-flex min-h-11 items-center font-medium underline">Settings → Services</a>
        {#if today}
          <button class="ml-3 min-h-11 font-medium" onclick={() => hideSetup(true)}>Dismiss</button>
        {:else if dismissed}
          <button class="ml-3 min-h-11 font-medium" onclick={() => hideSetup(false)}>Show setup on Today</button>
        {/if}
      {/if}
    </p>
  {:else if !calendar}
    <p role="status" class="py-2 text-sm">Checking calendar…</p>
  {:else if optional && dismissed && today}
    {#if !rows.length}<p class="py-2 text-sm text-muted-foreground">No upcoming reminders.</p>{/if}
  {:else if !events.length}
    <p class="py-2 text-sm">{today ? "No upcoming events." : "No events today or tomorrow."}</p>
  {/if}
  {#if rows.length}
    <ul class="mt-2 divide-y">
      {#each rows as row, index (index)}
        <li class="py-2">
          <p class="font-medium">{row.text}</p>
          <p class="text-sm text-muted-foreground">
            {#if row.kind !== "calendar"}{row.kind} · {/if}
            {#if "all_day" in row && row.all_day}
              {row.when}
            {:else}
              {#if Date.parse(row.at) < now}{row.kind === "calendar" ? "Now" : "Overdue"} · {/if}
              {calendar ? dated(row.at, now, calendar.timezone) : row.when}
            {/if}
          </p>
        </li>
      {/each}
    </ul>
  {/if}
</section>
{/if}

<style>
  /* On a single-column Today, follow the queue and active task. */
  @media (width < 64rem) {
    .priority { order: -1; }
  }
</style>
