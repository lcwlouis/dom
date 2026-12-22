<script lang="ts">
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import FileCode from "@lucide/svelte/icons/file-code";
  import FileText from "@lucide/svelte/icons/file-text";
  import Search from "@lucide/svelte/icons/search";
  import { getJSON } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { Button } from "$lib/components/ui/button";
  import { byline, href, index, kind, type Metadata } from "$lib/components/artifacts/artifacts";
  import Reader from "$lib/components/artifacts/Reader.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { backConfirmed, navigate, route } from "$lib/router.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();
  const query = $derived(new URLSearchParams(route.search));
  const id = $derived(query.get("id"));
  const version = $derived(query.has("version") ? Number(query.get("version")) : null);
  let items = $state<Metadata[] | null>(null);
  let failed = $state(false);
  let retry = $state(0);
  let filter = $state("");
  function openFromList(event: MouseEvent, item: Metadata) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    navigate(href(item), { state: { fromArtifactList: true } });
  }

  function closeReader() {
    if (history.state?.fromArtifactList === true) backConfirmed();
    else navigate(index, { replace: true });
  }
  const visible = $derived(items?.filter(item =>
    [item.title, kind(item), item.kind].join(" ").toLowerCase().includes(filter.trim().toLowerCase())
  ));

  $effect(() => {
    void retry;
    items = null;
    failed = false;
    if (id !== null) return;
    const controller = new AbortController();
    let request = 0;
    const load = async () => {
      if (document.hidden) return;
      const run = ++request;
      try {
        const result = await getJSON<{ items: Metadata[] }>("/api/artifacts/list", controller.signal);
        if (controller.signal.aborted || run !== request) return;
        items = result.items;
        failed = false;
      } catch {
        if (controller.signal.aborted || run !== request) return;
        items = null;
        failed = true;
      }
    };
    void load();
    document.addEventListener("visibilitychange", load);
    return () => {
      controller.abort();
      document.removeEventListener("visibilitychange", load);
    };
  });
</script>

<LookScope>
  <PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
  <PageTabs {destination} {tab} />
  {#if id !== null}
    {#key route.search}
      <Reader {id} {version} prominent={query.get("download") === "1"}
        onversion={card => navigate(href(card), { replace: true, state: { fromArtifactList: history.state?.fromArtifactList } })}
        onclose={closeReader} />
    {/key}
  {:else if failed}
    <StatusNote tone="error" title="Couldn’t load artifacts">
      <Button onclick={() => retry++}>Try again</Button>
    </StatusNote>
  {:else if !items}
    <Skeleton shape="rows" label="Loading artifacts…" />
  {:else if !items.length}
    <StatusNote title="No artifacts yet" detail="Ask Dom in your private chat to draft a document or write some code.">
      <Button href="/app" variant="secondary">Open chat</Button>
    </StatusNote>
  {:else}
    <section aria-label="Private artifacts" class="overflow-hidden rounded-2xl border bg-surface">
      <div class="flex items-center gap-3 border-b p-3">
        <label class="flex min-w-0 flex-1 items-center gap-2 rounded-xl bg-raised px-3 focus-within:ring-2 focus-within:ring-ring">
          <Search class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <input type="search" aria-label="Find artifacts" placeholder="Find by title or language" bind:value={filter}
            class="h-10 min-w-0 flex-1 text-body outline-none" />
        </label>
        <span class="pr-1 text-meta text-muted-foreground tabular-nums" role="status">{visible?.length} of {items.length}</span>
      </div>
      <ul class="divide-y">
        {#each visible ?? [] as item (item.id)}
          {@const Icon = item.kind === "code" ? FileCode : FileText}
          <li>
            <a href={href(item)} onclick={event => openFromList(event, item)}
              class="flex items-center gap-3 px-4 py-3 hover:bg-raised focus-visible:outline-offset-[-3px]">
              <span class="grid size-10 shrink-0 place-items-center rounded-xl bg-tint text-signal-strong"><Icon class="size-5" aria-hidden="true" /></span>
              <span class="grid min-w-0 flex-1 gap-0.5">
                <strong class="truncate text-body font-semibold">{item.title}</strong>
                <span class="text-caption text-muted-foreground [overflow-wrap:anywhere]">{kind(item)} · {item.thread_id === null ? "Your DM" : "Side thread"} · {byline(item)}</span>
              </span>
              <span class="rounded-md border bg-raised px-2 py-1 font-mono text-caption">v{item.version}</span>
              <ChevronRight class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
            </a>
          </li>
        {:else}
          <li class="p-6 text-center text-meta text-muted-foreground">No matching artifacts</li>
        {/each}
      </ul>
    </section>
  {/if}
</LookScope>
