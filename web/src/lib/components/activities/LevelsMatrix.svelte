<script lang="ts">
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Plus from "@lucide/svelte/icons/plus";
  import RotateCcw from "@lucide/svelte/icons/rotate-ccw";
  import type { ActivitiesData, PacCell, PacLevel } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import RowMenu from "$lib/components/kit/RowMenu.svelte";
  import { Button } from "$lib/components/ui/button";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { cn } from "$lib/utils";
  import type { ActivitiesPage } from "./page.svelte";
  import { familyName, ORIGIN } from "./pac";

  // What each chat hears (PAC §4.1, §12 item 5): families are rows, and Groups, Friends and each chat with its own rows
  // are columns. A family cell is General or Nothing; expanding a family shows its entries, each with a Specific box
  // per column. A chat column's empty cell follows its class. Every edit goes through the commit path: a loosening is
  // held behind its note like any revealing change, a tightening applies at once. Each write is compare-and-swap on
  // the cell's event id, so a cell that moved meanwhile is refused and the page reloads.
  let { page, data }: { page: ActivitiesPage; data: ActivitiesData } = $props();

  let open = $state<Record<string, boolean>>({});
  let added = $state<string[]>([]); // chat columns added here, shown until their first row is saved
  let adding = $state("");
  let resetting = $state<string | null>(null); // a column key, or "all"

  const titles = $derived(new Map(data.chats.map((chat) => [`chat:${chat.chat_id}`, chat])));
  const columns = $derived([
    ...data.levels.columns,
    ...added.filter((key) => !data.levels.columns.some((col) => col.key === key)).map((key) => ({ key, title: titles.get(key)?.title ?? key })),
  ]);
  const candidates = $derived(data.chats.filter((chat) => chat.on && !columns.some((col) => col.key === `chat:${chat.chat_id}`)));
  const classOf = (key: string): "groups" | "friends" | null =>
    key === "groups" || key === "friends" ? null : (titles.get(key)?.class ?? (key.startsWith("chat:-") ? "groups" : "friends"));
  const classTitle = (cls: "groups" | "friends") => (cls === "groups" ? "Groups" : "Friends");

  const blank: PacCell = { level: null, origin: null, event_id: null };
  type Row = ActivitiesData["levels"]["rows"][number];
  const cell = (cells: Record<string, PacCell>, key: string) => cells[key] ?? blank;
  /** A family's level in a column: its own row, else (for a chat) its class's, else General. */
  function familyLevel(row: Row, key: string): PacLevel {
    const own = cell(row.cells, key).level;
    if (own) return own;
    const cls = classOf(key);
    return (cls && cell(row.cells, cls).level) || "general";
  }
  function entryLevel(entry: Row["entries"][number], key: string): PacLevel {
    const own = cell(entry.cells, key).level;
    if (own) return own;
    const cls = classOf(key);
    return (cls && cell(entry.cells, cls).level) || "general";
  }

  function setFamily(row: Row, key: string, value: string) {
    const current = cell(row.cells, key);
    const cls = classOf(key);
    // A class cell at General is the default: no row. A chat's "Same as …" removes its row.
    const level = value === "" || (cls === null && value === "general") ? null : (value as PacLevel);
    if (level === current.level) return;
    void page.act("levels", { subject: `f:${row.family}`, audience: key, level, event_id: current.event_id });
  }

  function setEntry(entry: Row["entries"][number], key: string, specific: boolean) {
    const current = cell(entry.cells, key);
    const cls = classOf(key);
    const inherited = cls ? cell(entry.cells, cls).level ?? "general" : "general";
    const level: PacLevel | null = specific ? (inherited === "specific" ? null : "specific") : inherited === "general" ? null : "general";
    void page.act("levels", { subject: `e:${entry.id}`, audience: key, level, event_id: current.event_id });
  }

  /** Every row a column (or the whole table) holds, as the deletions that reset it. */
  function resets(keys: string[]): [string, object][] {
    const writes: [string, object][] = [];
    for (const row of data.levels.rows) {
      for (const key of keys) {
        const fam = cell(row.cells, key);
        if (fam.level) writes.push(["levels", { subject: `f:${row.family}`, audience: key, level: null, event_id: fam.event_id }]);
        for (const entry of row.entries) {
          const own = cell(entry.cells, key);
          if (own.level) writes.push(["levels", { subject: `e:${entry.id}`, audience: key, level: null, event_id: own.event_id }]);
        }
      }
    }
    return writes;
  }
  const resetCount = (keys: string[]) => resets(keys).length;

  async function reset(target: string) {
    const keys = target === "all" ? columns.map((col) => col.key) : [target];
    const done = await page.series(resets(keys), target === "all" ? "Every chat follows the defaults again." : "That chat follows its class again.");
    if (done) added = added.filter((key) => !keys.includes(key));
  }

  function addColumn() {
    if (!adding) return;
    added = [...added, adding];
    adding = "";
  }
</script>

{#snippet origin(value: PacCell, where: string)}
  {#if value.origin}
    <InfoGlyph label={`${where}: ${value.origin}`} icon={ORIGIN[value.origin]} class="size-5">{value.origin}</InfoGlyph>
  {:else}
    <span class="inline-block size-5 shrink-0" aria-hidden="true"></span>
  {/if}
{/snippet}

<div class="@container grid min-w-0 gap-3">
  <div class="flex flex-wrap items-end justify-between gap-3">
    <div class="flex flex-wrap items-end gap-2">
      {#if candidates.length}
        <div class="grid gap-1.5">
          <label for="levels-add" class="text-meta text-muted-foreground">Add chat override</label>
          <div class="flex gap-2">
            <NativeSelect id="levels-add" size="sm" bind:value={adding} class="w-44">
              <option value="">Choose a chat</option>
              {#each candidates as chat (chat.chat_id)}<option value={`chat:${chat.chat_id}`}>{chat.title}</option>{/each}
            </NativeSelect>
            <Button size="sm" variant="outline" disabled={!adding} onclick={addColumn}><Plus aria-hidden="true" /> Add</Button>
          </div>
        </div>
      {/if}
    </div>
    <Button size="sm" variant="outline" disabled={page.busy || resetCount(columns.map((col) => col.key)) === 0} onclick={() => (resetting = "all")}>
      <RotateCcw aria-hidden="true" /> Reset to defaults
    </Button>
  </div>

  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <div
    role="region"
    tabindex="0"
    aria-label="What each chat hears, by kind of activity"
    class="levels overflow-x-auto rounded-xl border bg-surface outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
    onfocusin={(event) => {
      const control = event.target;
      if (control instanceof HTMLElement && control.matches(":focus-visible")) {
        const cell = control.closest("td, th:not(:first-child)");
        // Keep the chat name alongside the menu. A long column can be wider than the available space.
        cell?.scrollIntoView({ block: "nearest", inline: "nearest" });
        if (cell) control.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
    }}
  >
    <table class="w-full min-w-max border-separate border-spacing-0 text-sm">
      <caption class="sr-only">Kinds of activity as rows; Groups, Friends and chats with their own levels as columns</caption>
      <thead>
        <tr>
          <th scope="col" class="sticky left-0 z-10 border-b bg-surface px-3 py-2.5 text-left text-meta font-medium text-muted-foreground">Kind</th>
          {#each columns as col (col.key)}
            {@const cls = classOf(col.key)}
            <th scope="col" class="border-b border-l px-3 py-2 text-left align-bottom">
              <div class="flex items-center justify-between gap-1">
                <div class="min-w-0">
                  <p class="max-w-36 truncate font-medium" title={col.title}>{col.title}</p>
                  <p class="text-caption font-normal text-muted-foreground">{cls ? `own levels, else ${classTitle(cls)}` : col.key === "groups" ? "every group" : "every friend's DM"}</p>
                </div>
                {#if cls}
                  <RowMenu label={`Actions for ${col.title}'s levels`} disabled={page.busy}>
                    <DropdownMenu.Item disabled={resetCount([col.key]) === 0} onSelect={() => (resetting = col.key)}>
                      <RotateCcw aria-hidden="true" /> Follow {classTitle(cls)} again
                    </DropdownMenu.Item>
                  </RowMenu>
                {/if}
              </div>
            </th>
          {/each}
        </tr>
      </thead>
      <tbody>
        {#each data.levels.rows as row (row.family)}
          {@const expanded = !!open[row.family]}
          <tr class="group/row">
            <th scope="row" class="sticky left-0 z-10 border-b bg-surface px-2 py-2 text-left font-normal">
              {#snippet name()}
                <span class="min-w-0">
                  <span class="block font-medium">{familyName(row.family)}</span>
                  <span class="block text-caption text-muted-foreground">“{row.general}”{row.entries.length ? ` · ${row.entries.length} more specific` : ""}</span>
                </span>
              {/snippet}
              {#if row.entries.length}
                <button
                  type="button"
                  class="flex w-full items-center gap-1.5 rounded-md px-1 py-1 text-left outline-none hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50"
                  aria-expanded={expanded}
                  onclick={() => (open = { ...open, [row.family]: !expanded })}
                >
                  <ChevronRight class={cn("size-4 shrink-0 text-muted-foreground transition-transform duration-(--motion-quick)", expanded && "rotate-90")} aria-hidden="true" />
                  {@render name()}
                </button>
              {:else}
                <div class="flex items-center gap-1.5 px-1 py-1"><span class="size-4 shrink-0" aria-hidden="true"></span>{@render name()}</div>
              {/if}
            </th>
            {#each columns as col (col.key)}
              {@const own = cell(row.cells, col.key)}
              {@const cls = classOf(col.key)}
              <td class="border-b border-l px-2 py-2">
                <div class="flex items-center gap-1">
                  <NativeSelect
                    size="sm"
                    class={cls ? "w-40" : "w-28"}
                    aria-label={`${familyName(row.family)} in ${col.title}`}
                    value={cls ? (own.level ?? "") : (own.level ?? "general")}
                    disabled={page.busy}
                    onchange={(event) => setFamily(row, col.key, (event.currentTarget as HTMLSelectElement).value)}
                  >
                    {#if cls}<option value="">As {classTitle(cls)}: {familyLevel(row, cls) === "nothing" ? "Nothing" : "General"}</option>{/if}
                    <option value="general">General</option>
                    <option value="nothing">Nothing</option>
                  </NativeSelect>
                  {@render origin(own, `${familyName(row.family)} in ${col.title}`)}
                </div>
              </td>
            {/each}
          </tr>
          {#if expanded}
            {#each row.entries as entry (entry.id)}
              <tr class="bg-raised/30">
                <th scope="row" class="sticky left-0 z-10 border-b bg-[color-mix(in_oklab,var(--surface),var(--raised)_30%)] py-2 pr-3 pl-9 text-left font-normal">
                  <span class="text-meta">{entry.predicate}</span>
                </th>
                {#each columns as col (col.key)}
                  {@const own = cell(entry.cells, col.key)}
                  {@const quiet = familyLevel(row, col.key) === "nothing"}
                  {@const boxId = `level-${entry.id}-${col.key.replace(":", "")}`}
                  <td class="border-b border-l px-3 py-2">
                    <div class="flex items-center gap-2">
                      <Checkbox
                        id={boxId}
                        checked={entryLevel(entry, col.key) === "specific"}
                        disabled={page.busy || quiet}
                        aria-label={`${col.title} may hear "${entry.predicate}"`}
                        onCheckedChange={(value) => setEntry(entry, col.key, value === true)}
                      />
                      <label for={boxId} class={cn("text-meta", quiet ? "text-muted-foreground" : "")} aria-hidden="true">{quiet ? "Nothing" : "Specific"}</label>
                      {@render origin(own, `"${entry.predicate}" in ${col.title}`)}
                    </div>
                  </td>
                {/each}
              </tr>
            {/each}
          {/if}
        {/each}
      </tbody>
    </table>
  </div>
</div>

<Confirm
  bind:open={() => resetting !== null, (value) => !value && (resetting = null)}
  title={resetting === "all" ? "Reset every level to the defaults?" : `Let ${columns.find((col) => col.key === resetting)?.title} follow its class again?`}
  description={resetting === "all"
    ? "Every chat hears each kind of activity at its general sentence, and nothing more specific, until you change it again. Anything this reveals waits behind its note, so you can still Undo it."
    : "Its own levels are removed, so it hears what its class hears. Anything this reveals waits behind its note, so you can still Undo it."}
  keep="Keep them"
  action={resetting === "all" ? `Reset ${resetCount(columns.map((col) => col.key))} levels` : "Reset its levels"}
  onconfirm={() => resetting && reset(resetting)}
/>

<style>
  /* Reserve room for a focused select and its ring beside the pinned row label. */
  .levels {
    --kind-width: clamp(6.25rem, 100cqi - 13.75rem, 12rem);
    scroll-padding-inline: calc(var(--kind-width) + 4px) 4px;
  }

  .levels th:first-child {
    width: var(--kind-width);
    max-width: var(--kind-width);
    overflow-wrap: anywhere;
  }

  @container (width < 20rem) {
    .levels { scroll-padding-inline-start: 4px; }
    .levels th:first-child { position: static; }
  }
</style>
