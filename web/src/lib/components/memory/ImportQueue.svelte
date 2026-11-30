<script lang="ts">
  import { untrack } from "svelte";
  import { SvelteSet } from "svelte/reactivity";
  import type { DisputedFact } from "$lib/api";
  import StatusGlyph from "$lib/components/kit/StatusGlyph.svelte";
  import type { Status } from "$lib/components/kit/status";
  import { Button } from "$lib/components/ui/button";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import { Label } from "$lib/components/ui/label";

  // Approved imported facts not yet in the notes, one row per reason they wait, so a decision never reads like
  // routine work: the owner's decision (Dom thinks a note already holds the fact and couldn't confirm it), stopped
  // retries (Try again), capacity (a full note: room brings them back by themselves) and routine background work
  // (Dom's next downtime, nothing to do). Decisions come first, routine last.
  let {
    organizing,
    full,
    stuck,
    disputed,
    busy,
    onretry,
    ondecide,
    onaddselected,
    onopen,
  }: {
    organizing: number;
    full: { file: string; count: number }[];
    stuck: number;
    disputed: DisputedFact[];
    busy: boolean;
    onretry: () => void;
    ondecide: (id: string, decision: "there" | "add") => void;
    /** Answers the server's message (what was queued, what still waits), or nothing when it was refused. */
    onaddselected: (ids: string[]) => Promise<string | undefined>;
    onopen: (file: string) => void;
  } = $props();

  const count = (n: number) => n.toLocaleString("en-US");
  const facts = (n: number) => `${count(n)} ${n === 1 ? "fact" : "facts"}`;
  const held = $derived(full.reduce((sum, note) => sum + note.count, 0));
  const routine = $derived(Math.max(0, organizing - held - stuck - disputed.length));

  const selected = new SvelteSet<string>();
  let answer = $state(""); // what Add selected did, beside it until the owner selects again
  $effect(() => {
    const still = new Set(disputed.map((fact) => fact.id)); // a fact decided elsewhere leaves the selection
    untrack(() => {
      for (const id of [...selected]) if (!still.has(id)) selected.delete(id);
    });
  });
  async function addSelected() {
    if (!selected.size) return;
    answer = (await onaddselected([...selected])) ?? answer;
  }
  function pick(id: string, checked: boolean) {
    if (checked) selected.add(id);
    else selected.delete(id);
    answer = "";
  }
  const link = "font-mono text-[0.8125rem] break-all underline decoration-border underline-offset-4 hover:decoration-current";
</script>

{#snippet head(status: Status, label: string, text: string, aside: string, id?: string)}
  <div class="flex min-w-0 flex-1 basis-64 items-start gap-2.5">
    <StatusGlyph {status} class="mt-0.5" />
    <p {id} class="min-w-0">
      <span class="font-medium">{label}</span> <span class="text-muted-foreground">·</span> {text}
      <span class="text-muted-foreground">{aside}</span>
    </p>
  </div>
{/snippet}

<div class="grid divide-y divide-line/70 rounded-xl border bg-surface text-sm" aria-label="Imported facts not yet in your notes" role="group">
  {#if disputed.length}
    <div id="memory-decisions" tabindex="-1" class="grid scroll-mt-4 gap-2.5 rounded-t-xl px-4 py-3 outline-none">
      {@render head(
        "waiting",
        "Needs your decision",
        `Dom thinks ${facts(disputed.length)} ${disputed.length === 1 ? "is" : "are"} already in your notes.`,
        `He couldn't confirm ${disputed.length === 1 ? "the match" : "the matches"}, so ${disputed.length === 1 ? "it waits" : "they wait"} for you.`,
        "disputed-title",
      )}
      <div class="grid gap-2 sm:pl-6.5">
        <div class="sticky top-0 z-10 flex flex-wrap items-center gap-2 rounded-lg border bg-surface p-2">
          <Button size="sm" disabled={busy || !selected.size} onclick={addSelected}>
            Add selected{selected.size ? ` (${count(selected.size)})` : ""}
          </Button>
          {#if selected.size}
            <Button size="sm" variant="ghost" disabled={busy} onclick={() => selected.clear()}>Clear selection</Button>
          {:else}
            <p role="status" class="min-w-0 flex-1 text-meta leading-5 text-muted-foreground">{answer || "Select the facts you want Dom to add."}</p>
          {/if}
        </div>
        <ul class="grid gap-2" aria-labelledby="disputed-title">
          {#each disputed as fact (fact.id)}
            <li class="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-lg border bg-canvas/40 px-3 py-2.5">
              <div class="grid min-w-0 flex-1 basis-56 gap-0.5">
                <div class="flex items-start gap-2.5">
                  <Checkbox
                    id={`disputed-${fact.id}`}
                    class="mt-0.5"
                    disabled={busy}
                    checked={selected.has(fact.id)}
                    onCheckedChange={(checked) => pick(fact.id, checked)}
                  />
                  <Label for={`disputed-${fact.id}`} class="min-w-0 break-words text-sm leading-5 font-normal">{fact.text}</Label>
                </div>
                <p class="ml-7 break-words text-xs text-muted-foreground">
                  {#if fact.line && fact.file}
                    Dom pointed at “{fact.line}” in
                    <button type="button" class="text-left font-mono break-all underline decoration-border underline-offset-4 hover:decoration-current" onclick={() => onopen(fact.file)}>{fact.file}</button>
                  {:else if fact.line}
                    Dom pointed at “{fact.line}”, which isn't in your notes.
                  {:else}
                    Dom didn't name the line.
                  {/if}
                </p>
              </div>
              <div class="ml-auto flex shrink-0 gap-2">
                <Button variant="outline" size="sm" disabled={busy} aria-label={`It's there: ${fact.text}`} title="It's in your notes: take it off the queue" onclick={() => ondecide(fact.id, "there")}>It's there</Button>
                <Button variant="secondary" size="sm" disabled={busy} aria-label={`Add it: ${fact.text}`} title="Dom writes it at his next downtime" onclick={() => ondecide(fact.id, "add")}>Add it</Button>
              </div>
            </li>
          {/each}
        </ul>
      </div>
    </div>
  {/if}
  {#if stuck}
    <div id="memory-stopped" tabindex="-1" class="flex scroll-mt-4 flex-wrap items-start gap-x-3 gap-y-2 px-4 py-3 outline-none">
      {@render head("failed", "Stopped after 3 tries", `${facts(stuck)} couldn't be placed.`, `${stuck === 1 ? "It stays" : "They stay"} queued until you try again.`)}
      <Button variant="outline" size="sm" class="ml-auto" disabled={busy} onclick={onretry}>Try again</Button>
    </div>
  {/if}
  {#if held}
    <div class="flex items-start gap-2.5 px-4 py-3">
      <StatusGlyph status="held" class="mt-0.5" />
      <p class="min-w-0">
        <span class="font-medium">Waiting for room</span> <span class="text-muted-foreground">·</span> {facts(held)}:
        {#each full as note, i (note.file)}<!--
          --><button type="button" class={link} onclick={() => onopen(note.file)}>{note.file}</button><!--
          -->{i < full.length - 2 ? ", " : i === full.length - 2 ? " and " : ""}<!--
        -->{/each}
        {full.length === 1 ? "is" : "are"} full.
        <span class="text-muted-foreground">Dom tries again by himself once you make room there.</span>
      </p>
    </div>
  {/if}
  {#if routine}
    <div class="flex items-start gap-2.5 px-4 py-3">
      {@render head(
        "queued",
        "Organizing",
        `${count(routine)} approved ${routine === 1 ? "fact waits" : "facts wait"} for Dom's next downtime.`,
        "Nothing to do: he files them while he's offline or asleep.",
      )}
    </div>
  {/if}
</div>
