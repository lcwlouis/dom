<script lang="ts">
  import Brain from "@lucide/svelte/icons/brain";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import SectionHeading from "$lib/components/kit/SectionHeading.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import type { Fact, Overview } from "$lib/memory-api";
  import FactRow from "./FactRow.svelte";
  import RecentChanges from "./RecentChanges.svelte";

  // The Memory overview (spec §9.1): Always in mind against its budget, every page by kind, and Recent changes.
  let { data, onopen, onchanged }: { data: Overview; onopen: (fact: Fact) => void; onchanged: () => void } = $props();

  const GROUPS: [string, string[]][] = [
    ["You", ["owner"]], ["People", ["person"]], ["Groups", ["group"]], ["Places, projects and goals", ["place", "project", "goal"]],
    ["Topics", ["topic"]],
  ];
  const share = $derived(Math.min(100, Math.round((data.used / Math.max(1, data.budget)) * 100)));
  // Always in mind shows its first few until asked: all of it pushed Pages, the way to a person, off the first screen.
  const FIRST = 5;
  let everything = $state(false);
  const shown = $derived(everything ? data.always_in_mind : data.always_in_mind.slice(0, FIRST));
  const byLabel = (kinds: string[]) =>
    data.pages.filter((page) => kinds.includes(page.kind)).sort((a, b) => a.label.localeCompare(b.label));
</script>

<div class="grid gap-6">
  <Card.Root>
    <Card.Header>
      <Card.Title class="flex items-center gap-2 text-lg"><Brain class="size-5" aria-hidden="true" />Always in mind</Card.Title>
      <Card.Description>Read on every turn, in the chats each fact may be seen in. Past the budget, Dom moves the least-used facts to Recalled when needed overnight and tells you why.</Card.Description>
    </Card.Header>
    <Card.Content class="grid gap-3">
      <div>
        <div class="mb-1 flex justify-between text-meta text-muted-foreground">
          <span>About {data.used.toLocaleString()} of {data.budget.toLocaleString()} tokens</span>
          <span>{data.always_in_mind.length} fact{data.always_in_mind.length === 1 ? "" : "s"}</span>
        </div>
        <div class="h-2 overflow-hidden rounded-full bg-raised" role="meter" aria-label="Always in mind budget used" aria-valuemin={0} aria-valuemax={data.budget} aria-valuenow={data.used}>
          <div class={share >= 100 ? "h-full bg-coral" : "h-full bg-signal"} style={`width: ${share}%`}></div>
        </div>
      </div>
      {#if data.always_in_mind.length}
        <ul class="-mx-3 grid gap-0.5">
          {#each shown as fact (fact.id)}<FactRow {fact} showPage {onopen} />{/each}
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
    <SectionHeading id="memory-pages" title="Pages" summary="One page per person, group, place, project or goal, and one for you." kicker={`${data.pages.length} pages`} />
    <div class="grid gap-4 sm:grid-cols-2">
      {#each GROUPS as [title, kinds] (title)}
        {@const pages = byLabel(kinds)}
        {#if pages.length}
          <Card.Root>
            <Card.Header><Card.Title class="text-base">{title}</Card.Title></Card.Header>
            <Card.Content>
              <ul class="-mx-2 grid">
                {#each pages as page (page.id)}
                  <li>
                    <a href={`/app/memory?page=${page.id}`} class="flex items-center gap-2 rounded-lg px-2 py-2 hover:bg-raised">
                      <span class="min-w-0 flex-1 truncate">{page.label}</span>
                      <span class="text-meta text-muted-foreground">{page.facts} fact{page.facts === 1 ? "" : "s"}</span>
                      <ChevronRight class="size-4 text-muted-foreground" aria-hidden="true" />
                    </a>
                  </li>
                {/each}
              </ul>
            </Card.Content>
          </Card.Root>
        {/if}
      {/each}
    </div>
  </section>

  <section aria-labelledby="memory-recent">
    <SectionHeading id="memory-recent" title="Recent changes" summary="Every change Dom or you made, each one undoable." />
    <RecentChanges units={data.recent} {onchanged} />
  </section>
</div>
