<script lang="ts">
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import CalendarSection from "./CalendarSection.svelte";
  import ReminderForm from "./ReminderForm.svelte";
  import { dated, ownerDate } from "./agenda";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { onMount } from "svelte";
  import type { RemindersData, Reminder } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import GoneNote from "$lib/components/kit/GoneNote.svelte";
  import { linkedId, reveal } from "$lib/deep-link";
  import { Button } from "$lib/components/ui/button";
  import * as Tabs from "$lib/components/ui/tabs";
  import ReminderBulkBar from "$lib/components/work/ReminderBulkBar.svelte";
  import ReminderDialogs from "$lib/components/work/ReminderDialogs.svelte";
  import ReminderList from "$lib/components/work/ReminderList.svelte";
  import { newest, plural, ReminderSelection } from "$lib/components/work/reminder-selection.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<RemindersData>("/api/work/reminders");
  // A link may name one reminder (?id=<id>, from a Telegram notice or a search hit): the page asks for it by name,
  // so an older one than the list holds still comes, then selects it in place.
  let linked = $state(linkedId("id")); // a link made before v0.9.2 names the row by its number: the answer says its public id
  let gone = $state(false);
  const reminders = new ReminderSelection(page);

  let creating = $state(false);
  // Classify reminders against the server clock from the same snapshot as their status and due time.
  const now = $derived(page.data ? Date.parse(page.data.now) : Date.now());
  const zone = $derived(page.data?.timezone ?? "UTC");
  const today = $derived(ownerDate(now, zone));

  onMount(() => {
    void initial();
    function refresh() {
      if (!document.hidden && !page.busy) void page.load(linked ? `?id=${linked}` : "");
    }
    const timer = setInterval(refresh, 15000);
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("focus", refresh);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
      window.removeEventListener("focus", refresh);
    };
  });

  async function initial() {
    await page.load(linked ? `?id=${linked}` : "");
    if (linked === null || page.data === null) return;
    if (page.data.linked) linked = page.data.linked;
    const row = page.data.reminders.find((row) => row.id === linked);
    if (row) {
      reminders.view = row.status === "active" ? "upcoming" : row.status === "done" ? "done" : "cancelled";
      reveal(`reminder-row-${linked}`);
    } else gone = true;
  }

  const rows = $derived(reminders.rows);
  const hidden = $derived(Math.max(0, (page.data?.total ?? rows.length) - rows.length));
  // What is coming, what comes round again, and what has ended: done (it was sent) and cancelled (it was not).
  const live = $derived(rows.filter(row => row.status === "active"));
  const schedule = $derived.by(() => {
    const buckets = ["Overdue", "Today", "Later", "Repeating"].map(name => ({ name, items: [] as Reminder[] }));
    for (const row of live) {
      const at = Date.parse(row.due_at ?? row.due);
      const index = at < now ? 0 : row.repeat ? 3 : Number.isFinite(at) && ownerDate(at, zone) === today ? 1 : 2;
      buckets[index].items.push(row);
    }
    return buckets;
  });
  const done = $derived(newest(rows.filter((row) => row.status === "done")));
  const cancelled = $derived(newest(rows.filter((row) => row.status === "cancelled")));
  const shown = $derived(reminders.view === "upcoming" ? live : reminders.view === "done" ? done : cancelled);
  const views = $derived([
    { value: "upcoming", label: "Upcoming", count: live.length },
    { value: "done", label: "Done", count: done.length },
    { value: "cancelled", label: "Cancelled", count: cancelled.length },
  ]);
  const dueLabel = (row: Reminder) => row.due_at ? dated(row.due_at, now, zone) : row.due;
</script>

<LookScope class="pb-[max(7rem,env(safe-area-inset-bottom))] [overflow-wrap:anywhere] [&_button]:min-h-11 [&_button]:min-w-11">
<PageHeader kicker={destination.label} title="Agenda" subtitle="Reminders and the next two calendar days." />
<PageTabs {destination} {tab} />

{#if page.data}
  <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
    <p class="text-sm text-muted-foreground">{zone}</p>
    {#if !creating}<Button disabled={page.busy || reminders.selecting} onclick={() => creating = true}>New reminder</Button>{/if}
  </div>
  {#if creating}
    <ReminderForm {zone} {today} reload={() => page.load()} cancel={() => creating = false}
      saved={(data) => { page.data = data; creating = false; reminders.show("upcoming"); }} />
  {/if}
{/if}
<CalendarSection {now} />
<h2 class="mt-5 mb-2 text-title font-semibold">Reminders</h2>
{#if gone}<GoneNote text="That reminder is gone. It may have been deleted." ondismiss={() => (gone = false)} />{/if}

{#if page.data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load reminders" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if page.data === null}
  <Skeleton shape="rows" />
{:else if rows.length === 0}
  <StatusNote title="No reminders yet" detail="Choose New reminder or ask Dom in your DM." />
{:else}
  <Tabs.Root bind:value={() => reminders.view, (value) => reminders.show(value)}>
    <div class="mb-3 flex flex-wrap items-center gap-2">
      <Tabs.List aria-label="Reminders" class="h-auto! min-w-0 flex-wrap">
        {#each views as item (item.value)}
          <Tabs.Trigger value={item.value} class="gap-1 px-1 sm:gap-1.5 sm:px-3">
            {item.label} <span class="font-mono text-xs text-muted-foreground">{item.count}</span>
          </Tabs.Trigger>
        {/each}
      </Tabs.List>
      <!-- A toggle: pressed while choosing; pressing it again ends selecting. -->
      <Button variant={reminders.selecting ? "secondary" : "outline"} size="sm" class="ml-auto shrink-0" disabled={creating} aria-pressed={reminders.selecting} onclick={() => (reminders.selecting ? reminders.stopSelecting() : (reminders.selecting = true))}>
        Select
      </Button>
    </div>
    <ReminderBulkBar {reminders} {shown} />
    {#each views as item (item.value)}
      <Tabs.Content value={item.value} class="text-base">
        {#if item.value === "upcoming"}
          {#each schedule as group (group.name)}
            {#if group.items.length}
              <h3 class="mt-4 mb-2 text-sm font-semibold">{group.name} · {group.items.length}</h3>
              <ReminderList name={group.name} items={group.items} {reminders} {linked} {dueLabel} disabled={page.busy || creating} />
            {/if}
          {/each}
          {#if !live.length}<p class="py-3 text-sm text-muted-foreground">No active reminders.</p>{/if}
        {:else}
          {@const list_ = item.value === "done" ? done : cancelled}
          {#if list_.length}
            <ReminderList name={item.label} items={list_} {reminders} {linked} {dueLabel} disabled={page.busy || creating} />
          {:else}
            <p class="rounded-xl border border-dashed px-4 py-3 text-sm text-muted-foreground">None {item.label.toLowerCase()}.</p>
          {/if}
          {#if hidden}
            <p class="mt-3 text-sm text-muted-foreground">{plural(hidden)} older {hidden === 1 ? "isn't" : "aren't"} listed: the newest done and cancelled ones show here.</p>
          {/if}
        {/if}
      </Tabs.Content>
    {/each}
  </Tabs.Root>
{/if}

<ReminderDialogs {reminders} contentClass="max-h-[calc(100dvh-1.5rem)] overflow-y-auto [&_button]:min-h-11" />
</LookScope>
