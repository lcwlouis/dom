<script lang="ts">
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

  onMount(async () => {
    await page.load(linked ? `?id=${linked}` : "");
    if (linked === null || page.data === null) return;
    if (page.data.linked) linked = page.data.linked;
    const row = page.data.reminders.find((row) => row.id === linked);
    if (row) {
      reminders.view = row.status === "active" ? "upcoming" : row.status === "done" ? "done" : "cancelled";
      reveal(`reminder-row-${linked}`);
    } else gone = true;
  });

  const rows = $derived(reminders.rows);
  const hidden = $derived(Math.max(0, (page.data?.total ?? rows.length) - rows.length));
  // What is coming, what comes round again, and what has ended: done (it was sent) and cancelled (it was not).
  const upcoming = $derived(rows.filter((row) => row.status === "active" && !row.repeat));
  const repeating = $derived(rows.filter((row) => row.status === "active" && row.repeat));
  const done = $derived(newest(rows.filter((row) => row.status === "done")));
  const cancelled = $derived(newest(rows.filter((row) => row.status === "cancelled")));
  const shown = $derived(reminders.view === "upcoming" ? [...upcoming, ...repeating] : reminders.view === "done" ? done : cancelled);
  const views = $derived([
    { value: "upcoming", label: "Upcoming", count: upcoming.length + repeating.length },
    { value: "done", label: "Done", count: done.length },
    { value: "cancelled", label: "Cancelled", count: cancelled.length },
  ]);
  // "Sat 5 Dec, 20:00", one shape for every row: the year only when the day is half a year or more away, where the
  // month alone could mean two dates (G-3). A server without `due_at` sends its own words.
  const parts = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
  const HALF_YEAR = 182 * 86_400_000;
  function dueLabel(row: Reminder): string {
    if (!row.due_at) return row.due;
    const at = new Date(row.due_at);
    const part = Object.fromEntries(parts.formatToParts(at).map((item) => [item.type, item.value]));
    const year = Math.abs(at.getTime() - Date.now()) >= HALF_YEAR ? ` ${part.year}` : "";
    return `${part.weekday} ${part.day} ${part.month}${year}, ${part.hour}:${part.minute}`;
  }
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if gone}<GoneNote text="That reminder is gone. It may have been deleted." ondismiss={() => (gone = false)} />{/if}

{#if page.data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load reminders" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if page.data === null}
  <Skeleton shape="rows" />
{:else if rows.length === 0}
  <StatusNote title="No reminders yet" detail="Ask Dom to remind you of something and it shows up here." />
{:else}
  <Tabs.Root bind:value={() => reminders.view, (value) => reminders.show(value)}>
    <div class="mb-3 flex items-center gap-2">
      <Tabs.List aria-label="Reminders" class="h-9! min-w-0">
        {#each views as item (item.value)}
          <Tabs.Trigger value={item.value} class="gap-1 px-2 sm:gap-1.5 sm:px-3">
            {item.label} <span class="font-mono text-xs text-muted-foreground">{item.count}</span>
          </Tabs.Trigger>
        {/each}
      </Tabs.List>
      <!-- A toggle: pressed while choosing; pressing it again ends selecting. -->
      <Button variant={reminders.selecting ? "secondary" : "outline"} size="sm" class="ml-auto shrink-0" aria-pressed={reminders.selecting} onclick={() => (reminders.selecting ? reminders.stopSelecting() : (reminders.selecting = true))}>
        Select
      </Button>
    </div>
    <ReminderBulkBar {reminders} {shown} />
    {#each views as item (item.value)}
      <Tabs.Content value={item.value} class="text-base">
        {#if item.value === "upcoming"}
          {#if upcoming.length}<ReminderList name="Upcoming" items={upcoming} {reminders} {linked} {dueLabel} disabled={page.busy} />{/if}
          {#if repeating.length}
            <h2 id="reminders-repeating" class="mt-5 mb-2 text-sm font-semibold text-muted-foreground">Repeating</h2>
            <ReminderList name="Repeating" items={repeating} {reminders} {linked} {dueLabel} disabled={page.busy} />
          {/if}
          {#if !upcoming.length && !repeating.length}
            <p class="rounded-xl border border-dashed px-4 py-3 text-sm text-muted-foreground">Nothing coming up. Ask Dom in your DM to remind you of something.</p>
          {/if}
        {:else}
          {@const list_ = item.value === "done" ? done : cancelled}
          {#if list_.length}
            <ReminderList name={item.label} items={list_} {reminders} {linked} {dueLabel} disabled={page.busy} />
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

<ReminderDialogs {reminders} />
