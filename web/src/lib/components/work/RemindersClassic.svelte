<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Ban from "@lucide/svelte/icons/ban";
  import RotateCcw from "@lucide/svelte/icons/rotate-ccw";
  import Trash from "@lucide/svelte/icons/trash";
  import { onMount } from "svelte";
  import type { RemindersData, Reminder } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import GoneNote from "$lib/components/kit/GoneNote.svelte";
  import { LINKED, linkedId, reveal } from "$lib/deep-link";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import * as Card from "$lib/components/ui/card";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import * as Tabs from "$lib/components/ui/tabs";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import RowMenu from "$lib/components/kit/RowMenu.svelte";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<RemindersData>("/api/work/reminders");
  // A link may name one reminder (?id=<id>, from a Telegram notice or a search hit): the page asks for it by name,
  // so an older one than the list holds still comes, then selects it in place.
  let linked = $state(linkedId("id")); // a link made before v0.9.2 names the row by its number: the answer says its public id
  let gone = $state(false);
  let cancelling = $state<Reminder | null>(null);
  let deleting = $state<Reminder | null>(null);
  // Which list shows: what is still to come (one-offs, then repeating), or what ended as done or cancelled.
  let view = $state<"upcoming" | "done" | "cancelled">("upcoming");
  // Bulk: off until "Select", then the selected ids in this list, and which action waits on its one confirm.
  let selecting = $state(false);
  let selected = $state<string[]>([]);
  let bulk = $state<"cancel" | "reinstate" | "delete" | null>(null);
  // A done or cancelled one-off whose time has passed comes back only with a new time, asked for in its own dialog.
  let rescheduling = $state<Reminder | null>(null);
  let newTime = $state("");

  onMount(async () => {
    await page.load(linked ? `?id=${linked}` : "");
    if (linked === null || page.data === null) return;
    if (page.data.linked) linked = page.data.linked;
    const row = page.data.reminders.find((row) => row.id === linked);
    if (row) {
      view = row.status === "active" ? "upcoming" : row.status === "done" ? "done" : "cancelled";
      reveal(`reminder-row-${linked}`);
    } else gone = true;
  });

  const tone = (row: Reminder) => (row.status === "active" ? (row.undeliverable ? "destructive" : "secondary") : "outline");
  const label = (row: Reminder) => (row.status !== "active" ? row.status : row.undeliverable ? "undeliverable" : "active");
  const rows = $derived(page.data?.reminders ?? []);
  const hidden = $derived(Math.max(0, (page.data?.total ?? rows.length) - rows.length));
  // Ended ones newest first, by when they were due.
  const newest = (list: Reminder[]) => [...list].sort((a, b) => (b.due_at ?? b.due).localeCompare(a.due_at ?? a.due));
  // What is coming, what comes round again, and what has ended: done (it was sent) and cancelled (it was not).
  const upcoming = $derived(rows.filter((row) => row.status === "active" && !row.repeat));
  const repeating = $derived(rows.filter((row) => row.status === "active" && row.repeat));
  const done = $derived(newest(rows.filter((row) => row.status === "done")));
  const cancelled = $derived(newest(rows.filter((row) => row.status === "cancelled")));
  const shown = $derived(view === "upcoming" ? [...upcoming, ...repeating] : view === "done" ? done : cancelled);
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
  // A reminder that left the list (deleted elsewhere) drops out of the selection.
  const chosen = $derived(rows.filter((row) => selected.includes(row.id)));
  const active = $derived(chosen.filter((row) => row.status === "active"));
  const settled = $derived(chosen.filter((row) => row.status !== "active"));
  const revivable = $derived(settled.filter((row) => !row.needs_time)); // the bulk action leaves a one-off past its time to its own dialog
  const all = $derived(shown.length > 0 && shown.every((row) => selected.includes(row.id)));
  const plural = (count: number) => `${count} reminder${count === 1 ? "" : "s"}`;

  function toggle(id: string, on: boolean) {
    selected = on ? [...selected, id] : selected.filter((other) => other !== id);
  }

  // Selecting starts empty and ends with the list it was in.
  function stopSelecting() {
    selecting = false;
    selected = [];
  }
  function show(value: string) {
    view = value as typeof view;
    selected = [];
  }

  async function runBulk(action: "cancel" | "reinstate" | "delete") {
    const targets = action === "cancel" ? active : action === "reinstate" ? revivable : chosen;
    const items = targets.map((row) => ({ id: row.id, expected: row.created_at }));
    if (items.length && (await page.write("/api/work/reminders/bulk", { action, items }))) selected = [];
    else selected = selected.filter((id) => rows.some((row) => row.id === id)); // keep what is still there to retry
  }

  // One back to active: at once when it can keep its time (or a repeating one's next), asking for a new time when it cannot.
  function reinstate(row: Reminder) {
    if (row.needs_time) {
      newTime = "";
      rescheduling = row;
    } else page.write("/api/work/reminders/reinstate", { id: row.id, expected: row.created_at });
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
  <Tabs.Root bind:value={() => view, show}>
    <div class="mb-3 flex items-center gap-2">
      <Tabs.List aria-label="Reminders" class="h-9! min-w-0">
        {#each views as item (item.value)}
          <Tabs.Trigger value={item.value} class="gap-1 px-2 sm:gap-1.5 sm:px-3">
            {item.label} <span class="font-mono text-xs text-muted-foreground">{item.count}</span>
          </Tabs.Trigger>
        {/each}
      </Tabs.List>
      <!-- A toggle: pressed while choosing; pressing it again ends selecting. -->
      <Button variant={selecting ? "secondary" : "outline"} size="sm" class="ml-auto shrink-0" aria-pressed={selecting} onclick={() => (selecting ? stopSelecting() : (selecting = true))}>
        Select
      </Button>
    </div>
    {#if selecting}
      <!-- Sticky on a phone, so the bulk actions stay in reach while picking from a long list. -->
      <div
        role="toolbar"
        aria-label="Selected reminders"
        class="sticky top-0 z-10 mb-3 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border bg-surface/95 px-4 py-2.5 backdrop-blur"
      >
        <label class="flex items-center gap-2 text-sm font-medium">
          <Checkbox
            checked={all}
            indeterminate={chosen.length > 0 && !all}
            disabled={shown.length === 0}
            onCheckedChange={(on) => (selected = on ? shown.map((row) => row.id) : [])}
          />
          Select all
        </label>
        <span class="text-sm text-muted-foreground" role="status">{chosen.length ? `${chosen.length} selected` : "None selected"}</span>
        <div class="ml-auto flex flex-wrap gap-2">
          {#if view === "upcoming"}
            <Button variant="outline" size="sm" disabled={page.busy || active.length === 0} aria-label={`Cancel ${plural(active.length)} selected`} onclick={() => (bulk = "cancel")}>
              Cancel{active.length ? ` ${active.length}` : ""}
            </Button>
          {:else}
            <Button variant="outline" size="sm" disabled={page.busy || revivable.length === 0} aria-label={`Reinstate ${plural(revivable.length)} selected`} onclick={() => (bulk = "reinstate")}>
              Reinstate{revivable.length ? ` ${revivable.length}` : ""}
            </Button>
          {/if}
          <Button variant="destructive" size="sm" disabled={page.busy || chosen.length === 0} aria-label={`Delete ${plural(chosen.length)} selected`} onclick={() => (bulk = "delete")}>
            Delete{chosen.length ? ` ${chosen.length}` : ""}
          </Button>
        </div>
      </div>
    {/if}
    {#each views as item (item.value)}
      <Tabs.Content value={item.value} class="text-base">
        {#if item.value === "upcoming"}
          {#if upcoming.length}{@render list("Upcoming", upcoming)}{/if}
          {#if repeating.length}
            <h2 id="reminders-repeating" class="mt-5 mb-2 text-sm font-semibold text-muted-foreground">Repeating</h2>
            {@render list("Repeating", repeating)}
          {/if}
          {#if !upcoming.length && !repeating.length}
            <p class="rounded-xl border border-dashed px-4 py-3 text-sm text-muted-foreground">Nothing coming up. Ask Dom in your DM to remind you of something.</p>
          {/if}
        {:else}
          {@const list_ = item.value === "done" ? done : cancelled}
          {#if list_.length}
            {@render list(item.label, list_)}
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

{#snippet list(name: string, items: Reminder[])}
  <Card.Root class="py-0">
    <ul class="divide-y" aria-label={name}>
      {#each items as row (row.id)}
        <li id={`reminder-row-${row.id}`} tabindex="-1" class={row.id === linked ? LINKED : "outline-none"}>
          <div class={["flex items-center gap-3 px-4 py-3", selected.includes(row.id) && "bg-signal/8"]}>
            {#if selecting}
              <Checkbox
                id={`reminder-${row.id}`}
                aria-label={`Select reminder ${row.text}`}
                checked={selected.includes(row.id)}
                onCheckedChange={(on) => toggle(row.id, on === true)}
              />
            {/if}
            <div class="min-w-0 flex-1">
              <p class="font-medium break-words">{row.text}</p>
              <p class="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground">
                <time datetime={row.due_at ?? row.due}>{dueLabel(row)}</time>
                {#if row.importance !== "normal" || row.repeat}<span>{[row.importance !== "normal" ? row.importance : "", row.repeat].filter(Boolean).join(", ")}</span>{/if}
                {#if row.undeliverable}<Badge variant={tone(row)}>{label(row)}</Badge>{/if}
              </p>
            </div>
            <RowMenu label={`Actions for reminder ${row.text}`} disabled={page.busy}>
              {#if row.status === "active"}
                <DropdownMenu.Item onSelect={() => (cancelling = row)}><Ban aria-hidden="true" /> Cancel reminder</DropdownMenu.Item>
              {:else}
                <DropdownMenu.Item onSelect={() => reinstate(row)}><RotateCcw aria-hidden="true" /> Reinstate reminder</DropdownMenu.Item>
              {/if}
              <DropdownMenu.Item variant="destructive" onSelect={() => (deleting = row)}><Trash aria-hidden="true" /> Delete reminder</DropdownMenu.Item>
            </RowMenu>
          </div>
        </li>
      {/each}
    </ul>
  </Card.Root>
{/snippet}

<Confirm
  bind:open={() => cancelling !== null, (open) => !open && (cancelling = null)}
  title="Cancel this reminder?"
  description="Dom won't remind you of this. It stays in the list as cancelled."
  keep="Keep it"
  action="Cancel reminder"
  onconfirm={() => cancelling && page.write("/api/work/reminders/cancel", { id: cancelling.id, expected: cancelling.created_at })}
/>
<Confirm
  bind:open={() => deleting !== null, (open) => !open && (deleting = null)}
  title="Delete this reminder?"
  description="A copy is saved to the deletion archive."
  keep="Keep it"
  action="Delete reminder"
  onconfirm={() => deleting && page.write("/api/work/reminders/delete", { id: deleting.id, expected: deleting.created_at })}
/>
<Confirm
  bind:open={() => bulk !== null, (open) => !open && (bulk = null)}
  title={bulk === "cancel" ? `Cancel ${plural(active.length)}?` : bulk === "reinstate" ? `Reinstate ${plural(revivable.length)}?` : `Delete ${plural(chosen.length)}?`}
  description={bulk === "cancel"
    ? `Dom won't remind you of these. They stay in the list as cancelled.${active.length < chosen.length ? " Selected reminders that are already done or cancelled are left as they are." : ""}`
    : bulk === "reinstate"
      ? `Dom will remind you of these again, at the same time. A repeating one picks up at its next time.${settled.length > revivable.length ? " A one-off whose time has passed needs a new time, so reinstate it by itself." : ""}${active.length ? " Selected reminders that are already active are left as they are." : ""}`
      : "A copy of each is saved to the deletion archive."}
  keep="Keep them"
  action={bulk === "cancel" ? "Cancel reminders" : bulk === "reinstate" ? "Reinstate reminders" : "Delete reminders"}
  destructive={bulk !== "reinstate"}
  onconfirm={() => bulk && runBulk(bulk)}
/>
<AlertDialog.Root bind:open={() => rescheduling !== null, (open) => !open && (rescheduling = null)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Reinstate this reminder?</AlertDialog.Title>
      <AlertDialog.Description>Its time has passed. Pick a new time and Dom will remind you of it then.</AlertDialog.Description>
    </AlertDialog.Header>
    <div class="grid gap-2">
      <Label for="reminder-new-time">New time</Label>
      <Input id="reminder-new-time" type="datetime-local" bind:value={newTime} />
    </div>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep it as it is</AlertDialog.Cancel>
      <AlertDialog.Action
        disabled={!newTime}
        onclick={() => {
          const row = rescheduling;
          rescheduling = null;
          if (row) page.write("/api/work/reminders/reinstate", { id: row.id, expected: row.created_at, when: newTime });
        }}
      >
        Reinstate reminder
      </AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
