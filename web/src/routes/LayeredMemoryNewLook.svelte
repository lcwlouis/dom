<script lang="ts">
  import PageAction from "$lib/components/kit/PageAction.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import Map from "@lucide/svelte/icons/map";
  import { Button } from "$lib/components/ui/button";
  import { guardDraft } from "$lib/components/memory/draft";
  import FolderOpen from "@lucide/svelte/icons/folder-open";
  import Shelves from "$lib/components/memory/Shelves.svelte";
  import { tick, untrack } from "svelte";
  import DomLifeView from "$lib/components/memory/layered/DomLife.svelte";
  import FactDrawer from "$lib/components/memory/layered/FactDrawer.svelte";
  import InboxView from "$lib/components/memory/layered/InboxView.svelte";
  import RecentChanges from "$lib/components/memory/layered/RecentChanges.svelte";
  import OverviewView from "$lib/components/memory/layered/Overview.svelte";
  import PageViewView from "$lib/components/memory/layered/PageView.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import LibraryTabs from "$lib/components/memory/LibraryTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import type { ReviewKind } from "$lib/components/waiting/review";
  import { memory, type DomLife, type Fact, type Inbox, type LibraryView, type PageView } from "$lib/memory-api";
  import type { Destination, Tab } from "$lib/nav";
  import { navigate, route } from "$lib/router.svelte";
  import { shell } from "$lib/shell.svelte";
  import Memory from "./MemoryNewLook.svelte";
  import World from "./World.svelte";

  // Memory in layered mode (spec §9): the overview and each page on the Memory tab (?page=<id> opens one, &fact=<id>
  // one of its facts), the Inbox with the old Review queue folded in (owner decision A), and Dom's own life with his
  // World folded in (M5). The notes' files (his soul file, imports, the talk about SOUL.md or WORLD.md) stay on the
  // file view, ?files=1 (or ?file=<path>, a search hit or Media link to one file), and every link into it still works.
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const asked = $derived(new URLSearchParams(route.search));
  const files = $derived(tab.id === "notes" && (asked.has("files") || asked.has("file") || asked.has("talk")));
  const pageId = $derived(tab.id === "notes" && asked.get("page") ? Number(asked.get("page")) : null);
  const view = $derived(tab.id === "inbox" ? "inbox" : tab.id === "dom-life" ? "dom" : pageId ? "page" : "overview");

  // Never render remembered proposals or evidence before the new read.
  let overview = $state<LibraryView | null>(null);
  let page = $state<PageView | null>(null);
  let inbox = $state<Inbox | null>(null);
  let life = $state<DomLife | null>(null);
  // Keep both editors mounted when switching views. A single guard covers either draft.
  const showWorld = $derived(asked.get("view") === "world");
  let visitedWorld = $state(false);
  let journalDirty = $state(false);
  let worldDirty = $state(false);
  $effect(() => {
    if (view === "dom" && !files && (journalDirty || worldDirty)) return guardDraft();
  });
  $effect(() => {
    if (view === "dom" && showWorld) visitedWorld = true;
  });
  async function switchLifeView() {
    const query = new URLSearchParams(route.search);
    if (showWorld) query.delete("view");
    else query.set("view", "world");
    navigate(route.path + (query.size ? "?" + query : ""), { replace: true });
    await tick();
    document.getElementById(showWorld ? "dom-world" : "dom-journal")?.focus({ preventScroll: true });
  }
  let failed = $state("");
  let factId = $state<number | null>(null);

  let generation = 0;
  async function load() {
    const current = ++generation;
    try {
      if (view === "overview") {
        const result = await memory.library();
        if (current !== generation) return;
        overview = result;
        shell.inbox = overview.inbox;
      } else if (view === "page" && pageId) {
        const result = await memory.page(pageId);
        if (current !== generation) return;
        page = result;
      } else if (view === "inbox") {
        const result = await memory.inbox();
        if (current !== generation) return;
        inbox = result;
        shell.inbox = inbox.items.filter((item) => item.state !== "refused").length;
      } else if (view === "dom") {
        const result = await memory.dom();
        if (current !== generation) return;
        life = result;
      }
      failed = "";
    } catch (error) {
      if (current !== generation) return;
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }
  $effect(() => {
    generation++;
    overview = page = inbox = life = null;
    failed = "";
    factId = null;
    visitedWorld = journalDirty = worldDirty = false;
    if (files) return;
    void view;
    void pageId;
    untrack(load);
    return () => { generation++; };
  });

  // ?fact=<id> (a search hit) opens that fact's drawer over its page, once per link.
  const askedFact = $derived(view === "page" && asked.get("fact") ? Number(asked.get("fact")) : null);
  let followed = "";
  $effect(() => {
    if (!askedFact || files) {
      followed = "";
      return;
    }
    if (page?.page.id !== pageId || followed === route.search) return;
    followed = route.search;
    untrack(() => (factId = askedFact));
  });

  const open = (fact: Fact) => (factId = fact.id);

  // The Inbox's filter pills: its own cards by kind, and the review queue's edits and imports (counted by Memory.svelte,
  // which shows them below the cards).
  let filter = $state<string>("all");
  let queue = $state<Record<ReviewKind, number>>({ memory_edit: 0, soul_edit: 0, imports: 0, reminder: 0 });
  const QUEUE: { id: ReviewKind; label: string }[] = [
    { id: "memory_edit", label: "Memory edits" }, { id: "soul_edit", label: "Soul edits" },
    { id: "reminder", label: "Imported reminders" },
  ];
  const queueFilter = $derived<ReviewKind | null>(
    filter === "imports" ? "imports" : QUEUE.some((item) => item.id === filter) ? (filter as ReviewKind) : null,
  );
  const showQueue = $derived(filter === "all" || queueFilter !== null);
  const loaded = $derived(
    view === "overview" ? overview : view === "page" ? (page?.page.id === pageId ? page : null) : view === "inbox" ? inbox : life,
  );
</script>

{#if files}
  <Memory {destination} {tab} />
{:else}
  <PageHeader kicker={tab.label} title={destination.label}>
    {#snippet aside()}
      {#if view === "overview"}
        <PageAction href="/app/memory?files=1" variant="secondary" icon={FolderOpen} label="Soul file and imports" />
      {:else if view === "dom" && life}
        <Button variant="secondary" class="max-sm:h-11 max-sm:px-2.5" onclick={switchLifeView}>
          {#if showWorld}<ArrowLeft aria-hidden="true" />Back to journal
          {:else}<Map aria-hidden="true" />Life sheet and places{/if}
        </Button>
      {/if}
    {/snippet}
  </PageHeader>
  <LibraryTabs {destination} {tab} />

  {#if loaded && failed}
    <StatusNote tone="error" class="mb-4" title="Couldn't refresh Dom's memory" detail={`Dom's dashboard answered: ${failed}.`}>
      <Button variant="outline" size="sm" onclick={load}>Try again</Button>
    </StatusNote>
  {/if}
  {#if loaded === null && failed}
    <StatusNote tone="error" title="Couldn't load Dom's memory" detail={`Dom's dashboard answered: ${failed}.`}>
      <Button variant="outline" onclick={load}>Try again</Button>
    </StatusNote>
  {:else if loaded === null}
    <Skeleton shape="panels" count={3} />
  {:else if view === "overview" && overview}
    <div class="mb-5"><Shelves facts={overview.shelf} onopen={open} /></div>
    <section aria-labelledby="changes" class="mb-5">
      <h2 id="changes" tabindex="-1" class="mb-3 scroll-mt-20 text-lg font-semibold">Recent changes</h2>
      <RecentChanges units={overview.recent} onchanged={load} library />
    </section>
    <details>
      <summary class="mb-4 cursor-pointer py-3 text-lg font-semibold">Pages and memory budget</summary>
      <OverviewView data={overview} onopen={open} onchanged={load} library />
    </details>
  {:else if view === "page" && page}
    <PageViewView library data={page} onopen={open} onchanged={load} />
  {:else if view === "inbox" && inbox}
    <InboxView data={inbox} {queue} queueKinds={QUEUE} bind:filter onopen={open} onchanged={load} />
    {#if showQueue}
      <div class="mt-3"><Memory {destination} {tab} embedded only={queueFilter} onqueue={(counts) => (queue = counts)} /></div>
    {/if}
  {:else if view === "dom" && life}
    <div class="@container/life [overflow-wrap:anywhere]">
      <div hidden={showWorld}>
        <DomLifeView data={life} onchanged={load} library bind:dirty={journalDirty} />
      </div>
      {#if showWorld || visitedWorld}
        <section hidden={!showWorld} id="dom-world" tabindex="-1" class="outline-none" aria-label="His world">
          <World {destination} {tab} embedded library bind:dirty={worldDirty} />
        </section>
      {/if}
    </div>
  {/if}
  <FactDrawer bind:factId onchanged={load} library />
{/if}
