<script lang="ts">
  import Archive from "@lucide/svelte/icons/archive";
  import Book from "@lucide/svelte/icons/book-open";
  import File from "@lucide/svelte/icons/file-text";
  import Lock from "@lucide/svelte/icons/lock";
  import Users from "@lucide/svelte/icons/users";
  import Shelf from "$lib/components/kit/Shelf.svelte";
  import Panel from "$lib/components/kit/Panel.svelte";
  import Row from "$lib/components/kit/Row.svelte";
  import type { Fact, LibraryView } from "$lib/memory-api";
  import { attribution } from "$lib/memory-api";
  import type { MemoryIndex } from "$lib/api";

  let { facts, files, onopen }: {
    facts?: LibraryView["shelf"];
    files?: MemoryIndex["sections"];
    onopen?: (fact: Fact) => void;
  } = $props();

  let shelf = $state(0);
  let query = $state("");
  const needle = $derived(query.trim().toLocaleLowerCase());
  const collections = $derived(files
    ? [{ title: "All files", icon: Book }, { title: "Active", icon: File }, { title: "Archive", icon: Archive }]
    : [{ title: "All facts", icon: Book }, { title: "Your DM", icon: Lock }, { title: "Groups", icon: Users }]);
  const rows = $derived(files
    ? files.flatMap(section => section.files.map(file => ({
        ref: file.path, title: file.label, context: /(?:^|\/)(?:JOURNAL\.md$|journal\/)/.test(file.path) ? "Journal · Fiction" : section.heading, icon: File, bucket: section.archive ? 2 : 1,
        href: `/app/memory?file=${encodeURIComponent(file.path)}`, fact: null,
      })))
    : (facts ?? []).map(fact => {
        const context = attribution(fact);
        return { ref: String(fact.id), title: fact.text, icon: Book, fact,
          context: `${fact.page_label} · ${context ?? "Audience unavailable"}`,
          bucket: !context ? 0 : fact.audience === "owner_dm" ? 1 : fact.group ? 2 : 0 };
      }));
  const matches = $derived(rows.filter(row => [row.title, row.context].some(value => value.toLocaleLowerCase().includes(needle))));
  const visible = $derived(matches.filter(row => !shelf || row.bucket === shelf));
</script>

<div class="mb-4 grid grid-cols-3 gap-2 sm:gap-3.5">
  {#each collections as collection, i}
    {@const count = matches.filter(row => !i || row.bucket === i).length}
    <Shelf {...collection} tone={i === 0 ? "green" : i === 1 ? "attention" : "access"}
      pressed={shelf === i} detail={`${count} saved`} onclick={() => (shelf = i)} />
  {/each}
</div>
<Panel id="saved-memory" title={files ? "Memory files" : "Saved facts"} count={visible.length} what="shown"
  action={files ? undefined : { label: "Recent changes", href: "#changes" }}>
  <input type="search" aria-label={files ? "Filter files" : "Filter facts"} class="my-3 min-h-11 w-full rounded-xl border px-3"
    placeholder={files ? "Find a file…" : "Find a fact or person…"} bind:value={query} />
  {#if files || visible.some(row => row.fact && !attribution(row.fact))}
    <p class="py-2 text-sm">Audience unavailable · <a class="underline" href={files ? "/app/memory/review" : "/app/memory/inbox"}>Review</a></p>
  {/if}
  <ul class="divide-y">
    {#each visible as row (row.ref)}
      <li><Row item={row} onopen={() => row.fact && onopen?.(row.fact)} /></li>
    {:else}
      <li class="py-4">Nothing here. <button class="underline" onclick={() => { shelf = 0; query = ""; }}>Reset filters</button></li>
    {/each}
  </ul>
</Panel>
