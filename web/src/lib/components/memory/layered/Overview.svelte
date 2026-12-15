<script lang="ts">
  import Brain from "@lucide/svelte/icons/brain";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Search from "@lucide/svelte/icons/search";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import type { Fact, Overview } from "$lib/memory-api";
  import FactRow from "./FactRow.svelte";
  import RecentChanges from "./RecentChanges.svelte";

  // The Memory overview (spec §9.1): Always in mind against its budget, every page by kind, and Recent changes.
  let { data, onopen, onchanged, library = false }: { library?: boolean; data: Overview; onopen: (fact: Fact) => void; onchanged: () => void } = $props();

  const GROUPS: [string, string[]][] = [
    ["You", ["owner"]], ["People", ["person"]], ["Groups", ["group"]], ["Places, projects and goals", ["place", "project", "goal"]],
    ["Topics", ["topic"]],
  ];
  // How much Dom keeps in mind, as one line; the tokens on tap, how upkeep works behind (i) (less always-on text).
  const count = $derived(data.always_in_mind.length);
  const over = $derived(data.used > data.budget);
  // Always in mind shows its first few until asked: all of it pushed Pages, the way to a person, off the first screen.
  const FIRST = 5;
  let everything = $state(false);
  const shown = $derived(everything ? data.always_in_mind : data.always_in_mind.slice(0, FIRST));
  // Pages: a filter by name, with pages that have nothing on them or no name yet ("Unnamed person 12", from
  // dashboard.page_label) folded away until asked for (or a filter finds one). Each kind shows its first few.
  let filter = $state("");
  let showFolded = $state(false);
  const needle = $derived(filter.trim().toLocaleLowerCase());
  const UNNAMED = /^Unnamed (person|group)( \d+)?$/;
  const folded = (page: Overview["pages"][number]) => page.kind !== "owner" && (page.facts === 0 || UNNAMED.test(page.label));
  const hiddenCount = $derived(data.pages.filter(folded).length);
  const listed = $derived(
    data.pages.filter((page) => (needle ? page.label.toLocaleLowerCase().includes(needle) : showFolded || !folded(page))),
  );
  const byLabel = (kinds: string[]) =>
    listed.filter((page) => kinds.includes(page.kind)).sort((a, b) => a.label.localeCompare(b.label));
  const PER_KIND = 5;
  let openKinds = $state<string[]>([]);
  // Who can see a fact on Always in mind goes unsaid when it is its page's default.
  const defaults = $derived(new Map(data.pages.map((page) => [page.id, page.default_visibility])));
</script>

<div class="grid grid-cols-[minmax(0,1fr)] gap-6">
  <Card.Root>
    <Card.Header>
      <div class="flex items-center gap-1.5">
        <Card.Title class="flex items-center gap-2 text-lg"><Brain class="size-5" aria-hidden="true" />Always in mind</Card.Title>
        <InfoGlyph label="About Always in mind">Read on every turn, in the chats each fact may be seen in. Overnight Dom moves down what nobody mentioned for three weeks and moves up what he keeps recalling, and says why in Recent changes.</InfoGlyph>
      </div>
    </Card.Header>
    <Card.Content class="grid gap-3">
      <details class="group -mx-1">
        <summary class="flex w-fit cursor-pointer list-none items-center gap-1.5 rounded-md px-1 text-sm text-muted-foreground hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none [&::-webkit-details-marker]:hidden">
          <span>Dom keeps {count} thing{count === 1 ? "" : "s"} in mind{#if over}<span class="text-coral"> · over its budget</span>{/if}</span>
          <ChevronRight class="size-3.5 transition-transform group-open:rotate-90" aria-hidden="true" />
        </summary>
        <p class="mt-2 px-1 text-meta text-muted-foreground">
          About {data.used.toLocaleString()} of {data.budget.toLocaleString()} tokens; he keeps it near {data.target.toLocaleString()} so
          there's room for new things.
        </p>
      </details>
      {#if data.always_in_mind.length}
        <ul class="-mx-3 grid gap-0.5">
          {#each shown as fact (fact.id)}<FactRow {fact} showPage pageDefault={defaults.get(fact.page_id)} {onopen} />{/each}
        </ul>
        {#if data.always_in_mind.length > FIRST}
          <Button variant="ghost" size="sm" class="justify-self-start" aria-expanded={everything} onclick={() => (everything = !everything)}>
            {everything ? "Show fewer" : `Show all ${data.always_in_mind.length}`}
          </Button>
        {/if}
      {:else}
        <p class="text-sm text-muted-foreground">Nothing yet.</p>
      {/if}
    </Card.Content>
  </Card.Root>

  <section aria-labelledby="memory-pages">
    <div class="mb-3 flex items-center gap-1.5">
      <h2 id="memory-pages" class="text-lg font-semibold">Pages</h2>
      <InfoGlyph label="About Pages">One page per person, group, place, project or goal, and one for you.</InfoGlyph>
    </div>
    <div class="mb-4 flex flex-wrap items-center gap-x-4 gap-y-2">
      <label for="memory-page-filter" class="sr-only">Filter pages by name</label>
      <div class="relative w-full sm:max-w-xs">
        <Search class="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
        <input
          id="memory-page-filter"
          type="search"
          bind:value={filter}
          onkeydown={(event) => event.key === "Escape" && filter && (event.preventDefault(), (filter = ""))}
          placeholder="Filter pages"
          autocomplete="off"
          class="h-9 w-full rounded-lg border border-input bg-canvas/50 pr-2.5 pl-8 text-sm outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
        />
      </div>
      {#if hiddenCount && !needle}
        <Button variant="ghost" size="sm" aria-expanded={showFolded} onclick={() => (showFolded = !showFolded)}>
          {showFolded ? "Hide empty and unnamed pages" : `Show ${hiddenCount} empty or unnamed page${hiddenCount === 1 ? "" : "s"}`}
        </Button>
      {/if}
      <p class="sr-only" role="status">{needle ? `${listed.length} ${listed.length === 1 ? "page matches" : "pages match"}` : ""}</p>
    </div>
    {#if needle && !listed.length}
      <p class="text-sm text-muted-foreground">No page is called that.</p>
    {/if}
    <div class="grid gap-4 sm:grid-cols-2">
      {#each GROUPS as [title, kinds] (title)}
        {@const pages = byLabel(kinds)}
        {#if pages.length}
          <Card.Root class="min-w-0">
            <Card.Header><Card.Title class="text-base">{title}</Card.Title></Card.Header>
            <Card.Content>
              {@const all = needle !== "" || openKinds.includes(title)}
              <ul class="-mx-2 grid" id={`memory-pages-${kinds[0]}`}>
                {#each all ? pages : pages.slice(0, PER_KIND) as page (page.id)}
                  <li>
                    <a href={`/app/memory?page=${page.id}`} class="flex items-center gap-2 rounded-lg px-2 py-2 hover:bg-raised">
                      <span class="min-w-0 flex-1 truncate">{page.label}</span>
                      <span class="text-meta text-muted-foreground">{page.facts} fact{page.facts === 1 ? "" : "s"}</span>
                      <ChevronRight class="size-4 text-muted-foreground" aria-hidden="true" />
                    </a>
                  </li>
                {/each}
              </ul>
              {#if pages.length > PER_KIND && !needle}
                <button
                  type="button"
                  class="-mx-2 mt-1 flex min-h-9 w-[calc(100%+1rem)] items-center justify-between rounded-lg px-2 text-sm text-muted-foreground outline-none hover:bg-raised hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
                  aria-expanded={all}
                  aria-controls={`memory-pages-${kinds[0]}`}
                  onclick={() => (openKinds = all ? openKinds.filter((other) => other !== title) : [...openKinds, title])}
                >
                  {all ? "Show fewer" : `${pages.length - PER_KIND} more`}
                  <ChevronDown class={["size-4 transition-transform duration-(--motion-quick)", all && "rotate-180"]} aria-hidden="true" />
                </button>
              {/if}
            </Card.Content>
          </Card.Root>
        {/if}
      {/each}
    </div>
  </section>

  {#if !library}
  <section aria-labelledby="memory-recent">
    <div class="mb-3 flex items-center gap-1.5">
      <h2 id="memory-recent" class="text-lg font-semibold">Recent changes</h2>
      <InfoGlyph label="About Recent changes">Every change Dom or you made, each one undoable.</InfoGlyph>
    </div>
    <RecentChanges units={data.recent} {onchanged} />
  </section>
  {/if}
</div>
