<script lang="ts">
  import CircleAlert from "@lucide/svelte/icons/circle-alert";
  import Moon from "@lucide/svelte/icons/moon";
  import Plus from "@lucide/svelte/icons/plus";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import { untrack } from "svelte";
  import type { WaitingCard } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import { cn } from "$lib/utils";

  type JobCard = Extract<WaitingCard, { type: "proposal" }>;
  type DraftFields = { title: string; instruction: string; queries: string[]; days: number; at: string };

  const DAYS = [
    [0, "Mon"],
    [1, "Tue"],
    [2, "Wed"],
    [3, "Thu"],
    [4, "Fri"],
    [5, "Sat"],
    [6, "Sun"],
  ] as const;

  let {
    card,
    editing = false,
    busy = false,
    sleepHours,
    onsave,
    oncancel,
  }: {
    card: JobCard;
    editing?: boolean;
    busy?: boolean;
    sleepHours?: { start: string; end: string };
    onsave: (fields: DraftFields) => Promise<void> | void;
    oncancel: () => void;
  } = $props();

  const uid = $props.id();
  let draftTitle = $state("");
  let draftInstruction = $state("");
  let draftQueries = $state<string[]>([]);
  let draftDays = $state(0);
  let draftAt = $state("09:00");

  $effect(() => {
    if (!editing) return;
    untrack(() => {
      draftTitle = card.title;
      draftInstruction = card.instruction ?? "";
      draftQueries = [...(card.queries ?? [])];
      draftDays = card.days ?? 0;
      draftAt = card.at ?? "09:00";
    });
  });

  function isInSleepHours(clock: string, sleep?: { start: string; end: string }): boolean {
    if (!sleep || !/^\d{2}:\d{2}$/.test(clock)) return false;
    if (sleep.start < sleep.end) return clock >= sleep.start && clock < sleep.end;
    return clock >= sleep.start || clock < sleep.end;
  }

  function formatCost(cost: number | null | undefined): string {
    if (cost == null) return "Cost unknown yet";
    return `≈ $${cost > 0 && cost < 0.01 ? cost.toFixed(3) : cost.toFixed(2)} a run`;
  }

  function toggleDay(bit: number) {
    draftDays ^= 1 << bit;
  }

  function submit(event: SubmitEvent) {
    event.preventDefault();
    onsave({
      title: draftTitle.trim(),
      instruction: draftInstruction.trim(),
      queries: draftQueries.map((q) => q.trim()).filter(Boolean),
      days: draftDays,
      at: draftAt,
    });
  }
</script>

{#if editing}
  <form class="grid gap-3" onsubmit={submit}>
    <div class="grid gap-1.5">
      <Label for={`${uid}-title`}>Title</Label>
      <Input id={`${uid}-title`} maxlength={60} required bind:value={draftTitle} />
    </div>

    <div class="grid gap-1.5">
      <span class="text-sm font-medium">Days</span>
      <div class="flex flex-wrap gap-1" role="group" aria-label="Schedule days">
        {#each DAYS as [bit, label] (bit)}
          {@const active = (draftDays & (1 << bit)) !== 0}
          <button
            type="button"
            aria-pressed={active}
            class={cn(
              "rounded-md border px-2.5 py-1 text-sm transition-colors",
              active ? "border-primary bg-primary text-primary-foreground" : "bg-raised text-muted-foreground hover:border-signal/60",
            )}
            onclick={() => toggleDay(bit)}
          >
            {label}
          </button>
        {/each}
      </div>
    </div>

    <div class="grid gap-1.5">
      <Label for={`${uid}-at`}>Time</Label>
      <div class="flex items-center gap-2">
        <Input id={`${uid}-at`} type="time" class="h-9 w-32" required bind:value={draftAt} />
        {#if isInSleepHours(draftAt, sleepHours)}
          <InfoGlyph icon={Moon} label="Runs during Dom's sleep hours">
            This time falls inside Dom's sleep hours ({sleepHours?.start}–{sleepHours?.end}). He waits until he wakes (within 3 hours).
          </InfoGlyph>
        {/if}
      </div>
    </div>

    <div class="grid gap-1.5">
      <Label for={`${uid}-instruction`}>Instruction</Label>
      <textarea
        id={`${uid}-instruction`}
        rows={3}
        maxlength={1000}
        required
        bind:value={draftInstruction}
        class="w-full rounded-lg border bg-raised px-3 py-2 text-sm leading-relaxed focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
      ></textarea>
    </div>

    <div class="grid gap-2">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span class="text-sm font-medium">Search queries</span>
        {#if draftQueries.length < 2}
          <Button type="button" variant="outline" size="sm" onclick={() => (draftQueries = [...draftQueries, ""])}>
            <Plus class="size-3.5" aria-hidden="true" /> Add search query
          </Button>
        {/if}
      </div>
      {#if draftQueries.length === 0}
        <p class="text-sm text-muted-foreground">No web search. Add up to 2 queries (use &#123;today&#125; for today's date).</p>
      {:else}
        {#each draftQueries as _, index (index)}
          <div class="flex items-center gap-2">
            <Input
              maxlength={120}
              placeholder={"e.g. top tech news {today}"}
              aria-label={`Search query ${index + 1}`}
              bind:value={draftQueries[index]}
            />
            <IconButton
              label={`Remove search query ${index + 1}`}
              icon={Trash2}
              onclick={() => (draftQueries = draftQueries.filter((_, i) => i !== index))}
            />
          </div>
        {/each}
      {/if}
    </div>

    <div class="flex flex-wrap gap-2 pt-1">
      <Button type="submit" disabled={busy}>Save changes</Button>
      <Button type="button" variant="outline" disabled={busy} onclick={oncancel}>Cancel</Button>
    </div>
  </form>
{:else}
  <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
    <span class="font-medium">{card.schedule ?? "Pick days"}</span>
    {#if card.in_sleep_hours}
      <InfoGlyph icon={Moon} label="Runs during Dom's sleep hours">
        This time falls inside Dom's sleep hours ({sleepHours?.start ?? "23:59"}–{sleepHours?.end ?? "07:30"}). He waits until he wakes (within 3 hours).
      </InfoGlyph>
    {/if}
    <span class="text-muted-foreground">{formatCost(card.estimated_cost)}</span>
  </div>

  {#if card.instruction}
    <p class="whitespace-pre-line break-words">{card.instruction}</p>
  {/if}

  {#if card.queries?.length}
    <p class="flex flex-wrap items-center gap-1.5 text-sm text-muted-foreground">
      <span>Searches:</span>
      {#each card.queries as query, idx (idx)}
        <code class="rounded bg-raised px-1.5 py-0.5 font-mono text-xs text-foreground break-all">{query}</code>
      {/each}
    </p>
  {:else}
    <p class="text-sm text-muted-foreground">No web search</p>
  {/if}

  {#if !card.can_approve && card.unavailable}
    <p class="flex items-start gap-2 rounded-lg border border-status-waiting/45 bg-raised px-3 py-2 text-sm">
      <CircleAlert class="mt-0.5 size-4 shrink-0 text-status-waiting" aria-hidden="true" />
      <span class="whitespace-pre-line break-words">{card.unavailable}</span>
    </p>
  {/if}

  {#if card.preview}
    <div class="grid gap-1.5 rounded-lg border bg-raised/60 p-3">
      <div class="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span class="font-medium text-foreground">Preview (not sent)</span>
        <Badge variant={card.preview.state === "preview" || card.preview.state === "nothing" ? "secondary" : "outline"}>{card.preview.state}</Badge>
        {#if card.preview.cost > 0}
          <span>${card.preview.cost < 0.01 ? card.preview.cost.toFixed(3) : card.preview.cost.toFixed(2)}</span>
        {/if}
      </div>
      {#if card.preview.text}
        <p class="whitespace-pre-line break-words text-sm">{card.preview.text}</p>
      {:else}
        <p class="text-sm text-muted-foreground first-letter:uppercase">{card.preview.detail || "No message (no_response)."}</p>
      {/if}
    </div>
  {/if}
{/if}
