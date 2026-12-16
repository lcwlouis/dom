<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { getJSON, type SearchData, type SearchHit } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import Panel from "$lib/components/kit/Panel.svelte";
  import { Input } from "$lib/components/ui/input";
  import { search, searchHref } from "$lib/nav";
  import SearchMode from "$lib/components/shell/SearchMode.svelte";
  import { navigate, route } from "$lib/router.svelte";
  import { searchMode } from "$lib/search-mode.svelte";
  import { cn } from "$lib/utils";

  const query = $derived((new URLSearchParams(route.search).get("q") ?? "").trim());
  // A query's address carries its mode; with no query yet, the mode the owner last picked.
  const meaning = $derived.by(() => {
    const params = new URLSearchParams(route.search);
    return params.has("q") ? params.get("mode") === "meaning" : searchMode.meaning;
  });
  let value = $state("");
  let data = $state<SearchData | null>(null);
  let failed = $state("");
  let loading = $state(false);
  let retry = $state(0);

  $effect(() => {
    value = query;
  });

  // Ranked hits first: each group by score, and the groups by their best hit. Hits without a score keep the server's
  // order after the scored ones (Array.prototype.sort is stable).
  const rank = (score: number | null | undefined) => (typeof score === "number" && Number.isFinite(score) ? score : -Infinity);
  const higher = (a: number, b: number) => (a === b ? 0 : a > b ? -1 : 1);
  const best = (hits: SearchHit[]) => Math.max(...hits.map((hit) => rank(hit.score)));
  const groups = $derived(
    (data?.groups ?? [])
      .map((group) => ({ ...group, hits: [...group.hits].sort((a, b) => higher(rank(a.score), rank(b.score))) }))
      .sort((a, b) => higher(best(a.hits), best(b.hits))),
  );
  const STRENGTHS = new Set(["strong", "good", "weak"]);
  const strength = (hit: SearchHit) => (hit.match && STRENGTHS.has(hit.match) ? hit.match : null);

  // The file link identifies a journal document, never an audience.
  function journal(hit: SearchHit) {
    const file = new URL(hit.href, location.origin).searchParams.get("file") ?? "";
    return /(?:^|\/)(?:JOURNAL\.md$|journal\/)/.test(file);
  }

  function submit(event: SubmitEvent) {
    event.preventDefault();
    const text = value.trim();
    navigate(searchHref(text, meaning));
  }

  async function load(text: string, byMeaning: boolean, signal: AbortSignal) {
    loading = true;
    data = null;
    failed = "";
    try {
      const response = await getJSON<SearchData>(`/api/search?q=${encodeURIComponent(text)}${byMeaning ? "&mode=meaning" : ""}`, signal);
      if (!signal.aborted) data = response;
    } catch (error) {
      if (signal.aborted) return;
      failed = error instanceof Error ? error.message : "Unknown error";
    } finally {
      if (!signal.aborted) loading = false;
    }
  }

  $effect(() => {
    void retry;
    const text = query;
    const byMeaning = meaning;
    if (!text) {
      data = null;
      failed = "";
      loading = false;
      return;
    }
    const controller = new AbortController();
    load(text, byMeaning, controller.signal);
    return () => controller.abort();
  });
</script>

<PageHeader kicker="Everything" title={search.label} subtitle={search.blurb} />

<form role="search" onsubmit={submit} class="mb-4 flex flex-wrap items-end gap-2 rounded-2xl border bg-surface p-3">
  <label for="search-page-query" class="sr-only">Search Dom</label>
  <div class="grid min-w-0 flex-1 gap-2 sm:grid-cols-[minmax(0,1fr)_auto]">
    <Input id="search-page-query" type="search" bind:value maxlength={200} placeholder="Search chats, memory, work…" class="min-h-11 text-base" />
    <SearchMode
      {meaning}
      onchange={(next) => (searchMode.set(next), navigate(searchHref(value, next)))}
      class="w-fit [&_button]:h-10"
    />
  </div>
  <Button type="submit">Search</Button>
</form>

<!-- The heading follows the mode the search really ran in: with no meaning index, a meaning search runs by words. -->
<p class="mb-5 [overflow-wrap:anywhere] text-sm text-muted-foreground" aria-live="polite">
  {#if !query}Type a few words above to look through Dom.{:else if loading}Searching for “{query}”…{:else if data}{data.mode === "meaning" ? "Closest in meaning to" : "Results for"} “{data.query}”.{#if data.meaning_off}<span class="mt-1 block">Search by meaning isn't set up, so these match your words.
      <a href="/app/system?section=models" class="text-signal-strong underline underline-offset-2">Set it up in Settings → Models</a>.</span>{/if}{/if}
</p>

{#if failed}
  <StatusNote tone="error" title="Couldn't search" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="outline" onclick={() => retry++}>Try again</Button>
  </StatusNote>
{:else if query && data && !loading && data.groups.length === 0}
  <StatusNote
    title="Nothing found"
    detail={data.mode === "meaning"
      ? "Nothing close in meaning. Try searching by words."
      : `Try fewer or different words${data.meaning_off ? "" : ", or search by meaning"}. Every word you type has to appear in the same item.`}
  />
{:else if data && query}
  <div class="grid gap-5">
    {#each groups as group (group.kind)}
      <Panel id={"search-" + group.kind} title={group.label} count={group.hits.length} what="matches">
        <ul class="divide-y [overflow-wrap:anywhere]">
          {#each group.hits as hit}
            {@const how = strength(hit)}
            <li>
              <a href={hit.href} class="block rounded-[0.6rem] px-2.5 py-2 transition-colors outline-none hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50">
                <span class="flex flex-wrap items-center gap-2">
                  <span class="min-w-0 break-words font-medium">{hit.title}</span>
                  {#if journal(hit)}<Badge variant="secondary">Journal · Fiction</Badge>{/if}
                  {#if !hit.full}<Badge variant="secondary">Preview</Badge>{/if}
                  {#if how}<span class={cn("ml-auto text-caption", how === "strong" ? "text-signal-strong" : "text-muted-foreground")}>{how} match</span>{/if}
                </span>
                <span class="mt-0.5 block text-sm break-words text-muted-foreground">{hit.text}</span>
              </a>
            </li>
          {/each}
        </ul>
      </Panel>
    {/each}
  </div>
{:else if loading}
  <Skeleton shape="rows" label="Searching…" />
{/if}
