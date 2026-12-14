<script lang="ts">
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Undo2 from "@lucide/svelte/icons/undo-2";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button, buttonVariants } from "$lib/components/ui/button";
  import { memory, possessive, when, type Change, type Unit } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";

  // Recent changes (spec §9.4): one row per change unit (a chat's pass, an import, the overnight tidy, your own edit),
  // each undoable as a whole. An overnight move can also be kept in mind one fact at a time (M3).
  let { units, onchanged, library = false }: { library?: boolean; units: Unit[]; onchanged: () => void } = $props();
  let busy = $state(false);
  // Preview the audience even when a correction is the only change.
  let confirming = $state<Unit | null>(null);
  let asking = $state(false);
  const pending = $derived(confirming?.changes.filter(change => change.reverts) ?? []);
  // An Inbox event can refer to a fact without changing it.
  const target = (change: Change) => change.op?.startsWith("inbox_") ? null : change.fact_id;
  const facts = $derived(new Set(pending.map(target).filter(id => id != null)).size);
  function undo(unit: Unit) {
    if (library || unit.events > 1 || unit.changes.some(c => c.undo_audience)) {
      confirming = unit;
      asking = true;
    } else void run(() => memory.undo(unit.id), "Undone.");
  }

  async function run(work: () => Promise<unknown>, done: string) {
    if (busy) return;
    busy = true;
    try {
      await work();
      toast.show("ok", done);
      if (library) await onchanged();
      else onchanged();
    } catch {
      if (library) await onchanged();
    } finally {
      busy = false;
    }
  }
</script>

{#if units.length === 0}
  <p class="px-3 text-sm text-muted-foreground">No changes yet.</p>
{:else}
  <ul class="grid grid-cols-[minmax(0,1fr)] gap-1">
    {#each units as unit (unit.id)}
      <li class="relative rounded-lg border bg-surface">
        <!-- Undo sits beside the summary, not in it: a button inside <summary> is a control inside a control. -->
        {#if unit.can_undo}
          <Button class="absolute top-2 right-3 z-10" size="sm" variant="outline" disabled={busy}
            aria-label={`Undo: ${unit.label}`} onclick={() => undo(unit)}>
            <Undo2 aria-hidden="true" />Undo
          </Button>
        {/if}
        <details class="group">
          <summary class={`flex cursor-pointer list-none items-center gap-3 px-3 py-2.5 [&::-webkit-details-marker]:hidden ${unit.can_undo ? "pr-24" : ""}`}>
            <ChevronRight class="size-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-90" aria-hidden="true" />
            <span class="min-w-0 flex-1">
              <span class="block truncate text-sm font-medium">{unit.label}</span>
              <span class="block text-meta text-muted-foreground">
                {unit.who} · {when(unit.at)} · {unit.events} change{unit.events === 1 ? "" : "s"}{unit.undone ? " · undone" : ""}
              </span>
            </span>
          </summary>
          <div class="border-t px-3 py-2">
            {#if unit.reason}<p class="mb-2 text-meta text-muted-foreground">{unit.reason}</p>{/if}
            <ul class="grid grid-cols-[minmax(0,1fr)] gap-1.5">
              {#each unit.changes as change (change.id)}
                <li class="flex items-start gap-2 text-sm">
                  <span class="min-w-0 flex-1 [overflow-wrap:anywhere]">
                    <span class={change.undone ? "line-through opacity-60" : ""}>{change.summary}</span>
                    {#if change.page || change.reason}
                      <span class="block text-meta text-muted-foreground">{[change.page && (change.page === "You" ? "Your page" : `${possessive(change.page)} page`), change.reason].filter(Boolean).join(" · ")}</span>
                    {/if}
                  </span>
                  {#if unit.actor === "auto_demote" && change.op === "demote" && !change.undone}
                    <Button size="sm" variant="ghost" disabled={busy} onclick={() => run(() => memory.keep(change.id), "Kept in mind. Dom will ask before moving it again.")}>
                      Keep in mind
                    </Button>
                  {/if}
                </li>
              {/each}
            </ul>
          </div>
        </details>
      </li>
    {/each}
  </ul>
{/if}

<AlertDialog.Root bind:open={asking}>
  <AlertDialog.Content class={library ? "max-h-[85dvh] overflow-y-auto [overflow-wrap:anywhere]" : ""}>
    {#if library && confirming}
      <AlertDialog.Header>
        <AlertDialog.Title>Undo {confirming.label}?</AlertDialog.Title>
        <AlertDialog.Description>
          {confirming.who} · {when(confirming.at)} · {pending.length} change{pending.length === 1 ? "" : "s"}
          affecting {facts} fact{facts === 1 ? "" : "s"}. All listed changes will revert together.
        </AlertDialog.Description>
      </AlertDialog.Header>
      <ul class="divide-y text-sm">
        {#each pending as change (change.id)}
          <li class="py-2">{change.page ?? change.op}{target(change) != null ? ` · Fact #${change.fact_id}` : ""} · {change.summary}
            {#if change.undo_audience}<strong class="block">After undo: {change.undo_audience}</strong>{/if}
          </li>
        {/each}
      </ul>
      {#if confirming.actor !== "owner" && pending.some(c => ["promote", "demote"].includes(c.op))}
        <p>Dom will ask before moving these facts again. Locked facts stay locked.</p>
      {/if}
      <AlertDialog.Footer>
        <AlertDialog.Cancel>Cancel</AlertDialog.Cancel>
        <AlertDialog.Action disabled={busy || !pending.length} onclick={() => {
          const id = confirming!.id;
          const expected = pending.map(change => change.id);
          asking = false;
          void run(() => memory.undo(id, false, expected), "Undone.");
        }}>Confirm undo</AlertDialog.Action>
      </AlertDialog.Footer>
    {:else}
    <AlertDialog.Header>
      <AlertDialog.Title>{confirming?.events === 1 ? "Undo this change?" : `Undo all ${confirming?.events} changes?`}</AlertDialog.Title>
      <AlertDialog.Description>
        {#if confirming?.events === 1}
          {confirming.changes[0]?.summary}
        {:else}
          “{confirming?.label}” is undone as a whole: every change in it goes back to how it was. Open it first to see
          them.
        {/if}
        {#each confirming?.changes ?? [] as change}
          {#if change.undo_audience}<strong class="block">After undo: {change.undo_audience}</strong>{/if}
        {/each}
      </AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel>{confirming?.events === 1 ? "Cancel" : "Keep them"}</AlertDialog.Cancel>
      <AlertDialog.Action class={buttonVariants({ variant: "default" })} disabled={busy}
        onclick={() => { const unit = confirming; asking = false; if (unit) void run(() => memory.undo(unit.id), "Undone."); }}>
        {confirming?.events === 1 ? "Confirm undo" : `Undo all ${confirming?.events}`}
      </AlertDialog.Action>
    </AlertDialog.Footer>
    {/if}
  </AlertDialog.Content>
</AlertDialog.Root>
