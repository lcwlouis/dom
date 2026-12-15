<script lang="ts">
  import { guardDraft } from "../draft";
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import Combine from "@lucide/svelte/icons/combine";
  import Plus from "@lucide/svelte/icons/plus";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button, buttonVariants } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import { LAYER_LABELS, memory, type Fact, type Layer, type PageView } from "$lib/memory-api";
  import { navigate } from "$lib/router.svelte";
  import { toast } from "$lib/toast.svelte";
  import FactRow from "./FactRow.svelte";

  // One page (spec §9.2): its facts by layer, what's in the past and replaced wording, the facts linked from other pages,
  // and who can see its facts by default. Add a fact puts your own words on it; Merge with… folds a page about the same
  // thing into this one (owner decision B), and the page names a near-twin so the move's duplicates get found.
  let { data, onopen, onchanged, library = false }: { library?: boolean; data: PageView; onopen: (fact: Fact) => void; onchanged: () => void } = $props();
  const LAYERS: Layer[] = ["hot", "warm", "cold"];

  let busy = $state(false);
  let adding = $state(false);
  let draft = $state("");
  $effect(() => {
    if (library && adding && draft.trim()) return guardDraft();
  });
  let addLayer = $state<Layer>("warm");
  let merging = $state(false);
  let other = $state<number | null>(null);
  const merge = $derived(data.page.merge);
  const twin = $derived(merge.suggested[0] ?? null);
  const chosen = $derived(merge.pages.find((page) => page.id === other) ?? null);
  // A page tied to a Telegram account is the one that stays, whichever side you start from
  const keptLabel = $derived(chosen?.stays ? chosen.label : data.page.label);
  const goneLabel = $derived(chosen?.stays ? data.page.label : (chosen?.label ?? ""));

  const focusNow = (box: HTMLTextAreaElement) => box.focus(); // the Add a fact box opens ready to type

  function startMerge(id: number | null) {
    other = id ?? merge.suggested[0]?.id ?? null;
    merging = true;
  }

  async function addFact() {
    if (busy || !draft.trim()) return;
    busy = true;
    try {
      await memory.addFact(data.page.id, draft.trim(), addLayer);
      toast.show("ok", "Added.");
      draft = "";
      adding = false;
      onchanged();
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }

  async function mergeNow() {
    if (busy || other === null) return;
    busy = true;
    try {
      const answer = await memory.merge(data.page.id, other);
      toast.show("ok", "Merged. Undo it from Recent changes if it was wrong.");
      merging = false;
      if (answer.page !== data.page.id) navigate(`/app/memory?page=${answer.page}`);
      else onchanged();
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }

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
      <div class="mt-3 flex flex-wrap gap-2">
        <Button size="sm" variant="outline" aria-expanded={adding} aria-controls="add-fact" onclick={() => (adding = !adding)}><Plus aria-hidden="true" />Add a fact</Button>
        {#if merge.pages.length}
          <Button size="sm" variant="outline" onclick={() => startMerge(null)}><Combine aria-hidden="true" />Merge with…</Button>
        {/if}
      </div>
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
  {#if twin}
    <div role="note" class="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-xl border border-dashed bg-surface px-4 py-3 text-sm">
      <Combine class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
      <p class="min-w-0 flex-1 basis-56">Looks like the same {data.page.kind === "person" ? "person" : "thing"} as <strong class="font-medium">{twin.label}</strong>. Merging keeps every fact and its history, and you can undo it.</p>
      <Button size="sm" variant="secondary" onclick={() => startMerge(twin.id)}>Merge with {twin.label}…</Button>
    </div>
  {/if}
  {#if adding}
    <form id="add-fact" class="grid gap-3 rounded-xl border bg-surface p-4" onsubmit={(event) => { event.preventDefault(); void addFact(); }}>
      <div class="grid gap-1.5">
        <Label for="add-fact-text">A fact about {data.page.kind === "owner" ? "you" : data.page.label}</Label>
        <textarea id="add-fact-text" bind:value={draft} rows="2" maxlength="1000" use:focusNow
          class="w-full rounded-lg border border-input bg-canvas/50 px-3 py-2 text-sm"></textarea>
        <p class="text-meta text-muted-foreground">In your own words. It counts as confirmed, and only your DM sees it until you say otherwise.</p>
      </div>
      <div class="flex flex-wrap items-end gap-2">
        <div class="grid gap-1">
          <Label for="add-fact-layer" class="text-meta">Where it sits</Label>
          <NativeSelect id="add-fact-layer" size="sm" bind:value={addLayer}>
            <option value="warm">{LAYER_LABELS.warm}</option>
            <option value="hot">{LAYER_LABELS.hot}</option>
          </NativeSelect>
        </div>
        <Button size="sm" type="submit" disabled={busy || !draft.trim()}>Add it</Button>
        <Button size="sm" variant="outline" type="button" onclick={() => ((adding = false), (draft = ""))}>Cancel</Button>
      </div>
    </form>
  {/if}
  {#each LAYERS as layer (layer)}
    {#if data.layers[layer].length || layer !== "cold"}
      <Card.Root>
        <Card.Header><Card.Title class="text-base">{LAYER_LABELS[layer]}</Card.Title></Card.Header>
        <Card.Content>
          {#if data.layers[layer].length}
            <ul class="-mx-3 grid gap-0.5">{#each data.layers[layer] as fact (fact.id)}<FactRow {fact} pageDefault={data.page.default_visibility} {onopen} />{/each}</ul>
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
      <Card.Header><Card.Title class="text-base">In the past</Card.Title></Card.Header>
      <Card.Content><ul class="-mx-3 grid gap-0.5">{#each data.past as fact (fact.id)}<FactRow {fact} pageDefault={data.page.default_visibility} {onopen} />{/each}</ul></Card.Content>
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
      <ul class="-mx-3 mt-2 grid gap-0.5">{#each data.replaced as fact (fact.id)}<FactRow {fact} pageDefault={data.page.default_visibility} {onopen} />{/each}</ul>
    </details>
  {/if}
</div>

<AlertDialog.Root bind:open={merging}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Merge into {keptLabel}?</AlertDialog.Title>
      <AlertDialog.Description>
        Every fact on {goneLabel || "the other page"} moves to {keptLabel} with its history, and no fact reaches more
        chats than before. Links to it and anything Dom learns about it later land on {keptLabel} too. You can undo it
        from Recent changes.
      </AlertDialog.Description>
    </AlertDialog.Header>
    <div class="grid gap-1.5">
      <Label for="merge-other">Page to merge in</Label>
      <NativeSelect id="merge-other" value={other ?? ""} onchange={(e) => (other = Number((e.currentTarget as HTMLSelectElement).value) || null)}>
        {#if other === null}<option value="" disabled>Choose a page…</option>{/if}
        {#each merge.suggested as page (page.id)}<option value={page.id}>{page.label} (looks the same)</option>{/each}
        {#each merge.pages.filter((page) => !merge.suggested.some((s) => s.id === page.id)) as page (page.id)}<option value={page.id}>{page.label}</option>{/each}
      </NativeSelect>
    </div>
    <AlertDialog.Footer>
      <AlertDialog.Cancel>Cancel</AlertDialog.Cancel>
      <AlertDialog.Action class={buttonVariants()} disabled={busy || other === null} onclick={mergeNow}>Merge{goneLabel ? ` ${goneLabel}` : ""}</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
