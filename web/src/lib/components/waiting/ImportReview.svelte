<script lang="ts">
  import Upload from "@lucide/svelte/icons/upload";
  import ScrollRegion from "$lib/components/kit/ScrollRegion.svelte";
  import { Button } from "$lib/components/ui/button";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import { Label } from "$lib/components/ui/label";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import ReviewItem from "./ReviewItem.svelte";

  // One import's facts, ticked to keep. Keeping files the ticked ones for Dom's downtime organizer; Reject all
  // asks first. The page's Approve all never covers an import: its facts are decided here, as one batch, so this
  // card says "Keep", never "Approve all", and the two can't be mistaken for each other.
  type ImportCard = { id: number; service: string; facts: { id: number; text: string }[] };
  let {
    card,
    busy,
    ondecide,
  }: {
    card: ImportCard;
    busy: boolean;
    ondecide: (decision: "all" | "selected" | "reject", selected: number[]) => void;
  } = $props();

  let dropped = $state<Record<number, boolean>>({}); // fact id -> unticked; every fact starts ticked
  let rejecting = $state(false);
  const kept = $derived(card.facts.filter((fact) => !dropped[fact.id]).map((fact) => fact.id));
  const every = $derived(kept.length === card.facts.length);
  const noun = (n: number) => (n === 1 ? "memory" : "memories");
</script>

<ReviewItem kind="Memory import" title={`${card.facts.length} ${noun(card.facts.length)} imported from ${card.service}`} icon={Upload}>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <p class="text-muted-foreground">Tick the ones to keep. Dom organizes them into your notes while he's offline or asleep.</p>
    <Button variant="ghost" size="xs" disabled={busy} onclick={() => (dropped = every ? Object.fromEntries(card.facts.map((fact) => [fact.id, true])) : {})}>
      {every ? "Untick all" : "Tick all"}
    </Button>
  </div>
  <ScrollRegion label={`Memories imported from ${card.service}`} class="max-h-72 rounded-xl border bg-raised/40 p-3">
    <ul class="grid gap-2">
      {#each card.facts as fact (fact.id)}
        <li class="flex min-w-0 items-start gap-2.5">
          <Checkbox id={`fact-${fact.id}`} class="mt-0.5" checked={!dropped[fact.id]} onCheckedChange={(value) => (dropped[fact.id] = !value)} />
          <Label for={`fact-${fact.id}`} class="min-w-0 items-start text-sm leading-snug font-normal [overflow-wrap:anywhere]">{fact.text}</Label>
        </li>
      {/each}
    </ul>
  </ScrollRegion>
  {#snippet actions()}
    <Button disabled={busy || kept.length === 0} onclick={() => ondecide(every ? "all" : "selected", kept)}>
      {every ? `Keep all ${kept.length}` : `Keep ${kept.length} selected`}
    </Button>
    <Button variant="destructive" disabled={busy} onclick={() => (rejecting = true)}>Reject all</Button>
  {/snippet}
</ReviewItem>

<Confirm
  bind:open={rejecting}
  title="Reject every imported memory?"
  description="Dom drops every fact still waiting in this import. You can import the file again later."
  keep="Keep them"
  action="Reject all"
  onconfirm={() => ondecide("reject", [])}
/>
