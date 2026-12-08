<script lang="ts">
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import { LAYER_LABELS, memory, type Fact, type Layer, type PageView } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";
  import FactRow from "./FactRow.svelte";

  // One page (spec §9.2): its facts by layer, what's no longer true and replaced wording, the facts linked from other pages,
  // and who can see its facts by default.
  let { data, onopen, onchanged }: { data: PageView; onopen: (fact: Fact) => void; onchanged: () => void } = $props();
  const LAYERS: Layer[] = ["hot", "warm", "cold"];

  async function setDefault(select: HTMLSelectElement) {
    try {
      await memory.pageDefault(data.page.id, select.value);
      toast.show("ok", "Saved.");
      onchanged();
    } catch {
      select.value = data.page.default_visibility; // refused (`send` said why): show what is really saved
    }
  }
</script>

<div class="grid gap-5">
  <div class="flex flex-wrap items-end justify-between gap-3">
    <div>
      <a href="/app/memory" class="mb-1 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"><ArrowLeft class="size-4" aria-hidden="true" />All pages</a>
      <h2 class="text-xl font-semibold">{data.page.label}</h2>
    </div>
    {#if data.page.defaults.length > 1}
      <div class="grid gap-1">
        <Label for="page-default">Who can see its facts</Label>
        <NativeSelect id="page-default" size="sm" value={data.page.default_visibility} onchange={(e) => setDefault(e.currentTarget as HTMLSelectElement)}>
          {#each data.page.defaults as option (option.value)}<option value={option.value}>{option.label}</option>{/each}
        </NativeSelect>
      </div>
    {/if}
  </div>
  {#each LAYERS as layer (layer)}
    {#if data.layers[layer].length || layer !== "cold"}
      <Card.Root>
        <Card.Header><Card.Title class="text-base">{LAYER_LABELS[layer]}</Card.Title></Card.Header>
        <Card.Content>
          {#if data.layers[layer].length}
            <ul class="-mx-3 grid gap-0.5">{#each data.layers[layer] as fact (fact.id)}<FactRow {fact} {onopen} />{/each}</ul>
          {:else}
            <p class="text-sm text-muted-foreground">Nothing here.</p>
          {/if}
        </Card.Content>
      </Card.Root>
    {/if}
  {/each}
  {#if data.past.length}
    <Card.Root>
      <!-- Past holds facts you marked no longer true as well as plans whose date went by, so not "Past plans". -->
      <Card.Header><Card.Title class="text-base">No longer true</Card.Title></Card.Header>
      <Card.Content><ul class="-mx-3 grid gap-0.5">{#each data.past as fact (fact.id)}<FactRow {fact} {onopen} />{/each}</ul></Card.Content>
    </Card.Root>
  {/if}
  {#if data.linked.length}
    <Card.Root>
      <Card.Header><Card.Title class="text-base">Linked from other pages</Card.Title></Card.Header>
      <Card.Content><ul class="-mx-3 grid gap-0.5">{#each data.linked as fact (fact.id)}<FactRow {fact} showPage {onopen} />{/each}</ul></Card.Content>
    </Card.Root>
  {/if}
  {#if data.replaced.length}
    <details class="rounded-xl border bg-surface px-4 py-3">
      <summary class="cursor-pointer text-sm font-medium">Older wording ({data.replaced.length})</summary>
      <ul class="-mx-3 mt-2 grid gap-0.5">{#each data.replaced as fact (fact.id)}<FactRow {fact} {onopen} />{/each}</ul>
    </details>
  {/if}
</div>
