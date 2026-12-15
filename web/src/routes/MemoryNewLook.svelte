<script lang="ts">
  import { guardDraft } from "$lib/components/memory/draft";
  import type { ComponentProps } from "svelte";
  import MemoryClassic from "./MemoryClassic.svelte";
  import Shelves from "$lib/components/memory/Shelves.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import LibraryTabs from "$lib/components/memory/LibraryTabs.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { getJSON, type MemoryIndex } from "$lib/api";
  import { memoryReviewCount } from "$lib/components/waiting/review";
  import { shell } from "$lib/shell.svelte";
  import { route } from "$lib/router.svelte";

  let props: ComponentProps<typeof MemoryClassic> = $props();
  // The file workspace guards its own file switches. Cover leaving it via the surrounding navigation too.
  let edited = $state(false);
  $effect(() => { void route.path; void route.search; edited = false; });
  $effect(() => {
    if (edited && !browse && !props.embedded && props.tab?.id === "notes") return guardDraft();
  });
  const params = $derived(new URLSearchParams(route.search));
  const browse = $derived(!props.embedded && props.tab?.id === "notes" && !shell.layered &&
    !["files", "file", "talk", "proposal"].some(key => params.has(key)));
  let index = $state<MemoryIndex | null>(null);
  let failed = $state(false);
  $effect(() => {
    if (!browse) return;
    const controller = new AbortController();
    index = null;
    failed = false;
    getJSON<MemoryIndex>("/api/memory", controller.signal).then(data => {
      if (controller.signal.aborted) return;
      index = data;
      shell.review = memoryReviewCount(data);
    }, () => { if (!controller.signal.aborted) failed = true; });
    return () => controller.abort();
  });
</script>

<svelte:window oninput={(event) => {
  if ((event.target as HTMLElement)?.id === "memory-text") edited = true;
}} />

{#if !props.embedded && props.tab?.id === "review"}
  <PageHeader kicker="Review" title={props.destination.label} />
  <LibraryTabs destination={props.destination} tab={props.tab} />
  <MemoryClassic {...props} embedded />
{:else if browse && !failed}
  <PageHeader kicker="Memory" title={props.destination.label} />
  <LibraryTabs destination={props.destination} tab={props.tab} />
  {#if index}<Shelves files={index.sections} />{:else}<Skeleton shape="panels" />{/if}
  <a class="my-3 inline-flex min-h-11 items-center underline" href="/app/memory?files=1">File editor, core memories and imports</a>
{:else}
  <!-- Keep the existing file workspace, review decisions and embedded Inbox queue together. -->
  {#if !props.embedded}
    <p class="mb-3 text-sm">Audience unavailable · <a class="underline" href={shell.layered ? "/app/memory/inbox" : "/app/memory/review"}>Review</a>
      · Journal files are fiction.</p>
  {/if}
  {#key params.get("file")}<MemoryClassic {...props} />{/key}
{/if}
