<script lang="ts">
  import Lock from "@lucide/svelte/icons/lock";
  import Trash from "@lucide/svelte/icons/trash-2";
  import X from "@lucide/svelte/icons/x";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button, buttonVariants } from "$lib/components/ui/button";
  import { Label } from "$lib/components/ui/label";
  import * as Sheet from "$lib/components/ui/sheet";
  import { LAYER_LABELS, memory, when, type FactDetail, type Layer } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";

  // A fact's drawer (spec §9.3): its words (an edit is yours, so it counts as confirmed), where it sits, who can see it,
  // how Dom may move it, what it rests on, its History, and Forget. Every change is its own unit in Recent changes.
  let { factId = $bindable(), onchanged }: { factId: number | null; onchanged: () => void } = $props();

  let detail = $state<FactDetail | null>(null);
  let draft = $state("");
  let busy = $state(false);
  let failed = $state("");
  let forgetting = $state(false);
  let excludeMessages = $state(false);
  let open = $state(false);

  $effect(() => {
    open = factId !== null;
    if (factId !== null) void load(factId);
  });
  $effect(() => {
    if (!open && factId !== null) factId = null;
  });

  async function load(id: number) {
    try {
      detail = await memory.fact(id);
      draft = detail.fact.text;
      failed = "";
    } catch (error) {
      detail = null;
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  async function act(action: string, value: string | number | null = null, done = "Saved.") {
    if (!detail || busy) return;
    busy = true;
    try {
      await memory.act(detail.fact.id, action, value);
      toast.show("ok", done);
      onchanged();
      await load(detail.fact.id);
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }

  async function forget() {
    if (!detail) return;
    busy = true;
    try {
      await memory.forget(detail.fact.id, excludeMessages);
      toast.show("ok", "Forgotten.");
      forgetting = false;
      factId = null;
      onchanged();
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }
</script>

<Sheet.Root bind:open>
  <Sheet.Content class="w-[min(30rem,100vw)] overflow-y-auto bg-overlay" onswipe={() => (open = false)}>
    <div class="sticky top-0 z-10 flex items-center gap-2 border-b bg-overlay px-4 py-3">
      <Sheet.Title class="min-w-0 flex-1 text-title font-semibold">Fact</Sheet.Title>
      <Sheet.Close>
        {#snippet child({ props })}<IconButton {...props} label="Close the fact" icon={X} />{/snippet}
      </Sheet.Close>
    </div>
    <Sheet.Description class="sr-only">What Dom knows, where it came from, and who can see it.</Sheet.Description>
    {#if failed}
      <p role="alert" class="m-4 rounded-lg border border-coral/45 bg-coral-tint px-3 py-2 text-sm text-coral">{failed}</p>
    {:else if detail}
      {@const fact = detail.fact}
      <div class="grid gap-5 px-4 py-4" aria-busy={busy}>
        <section class="grid gap-2">
          <Label for="fact-text">The fact, on {fact.page_kind === "owner" ? "your" : `${fact.page_label}'s`} page</Label>
          <textarea id="fact-text" bind:value={draft} rows="3" maxlength="1000"
            class="w-full rounded-lg border border-input bg-canvas/50 px-3 py-2 text-sm"></textarea>
          <div class="flex flex-wrap gap-2">
            <Button size="sm" disabled={busy || draft.trim() === fact.text || !draft.trim()} onclick={() => act("correct", draft.trim(), "Edited.")}>Save wording</Button>
            {#if !fact.confirmed}<Button size="sm" variant="outline" disabled={busy} onclick={() => act("confirm", null, "Confirmed.")}>It's right</Button>{/if}
            {#if fact.status === "current" || fact.status === "disputed"}
              <Button size="sm" variant="outline" disabled={busy} onclick={() => act("retire", null, "Marked no longer true.")}>No longer true</Button>
            {:else}
              <Button size="sm" variant="outline" disabled={busy} onclick={() => act("restore", null, "Brought back.")}>Bring it back</Button>
            {/if}
          </div>
        </section>

        <section class="grid gap-3 sm:grid-cols-2">
          <div class="grid gap-1.5">
            <Label for="fact-layer">Where it sits</Label>
            <NativeSelect id="fact-layer" value={fact.layer} disabled={busy} onchange={(e) => act("layer", (e.currentTarget as HTMLSelectElement).value as Layer, "Moved.")}>
              {#each Object.entries(LAYER_LABELS) as [value, label] (value)}<option {value}>{label}</option>{/each}
            </NativeSelect>
          </div>
          <div class="grid gap-1.5">
            <Label for="fact-audience">Who can see it</Label>
            <NativeSelect id="fact-audience" value={fact.audience} disabled={busy} onchange={(e) => act("visibility", (e.currentTarget as HTMLSelectElement).value, "Changed who can see it.")}>
              {#each detail.audiences as option (option.value)}
                <option value={option.value}>{option.label}{option.wider ? " (wider than where it was said)" : ""}</option>
              {/each}
            </NativeSelect>
          </div>
          <div class="grid gap-1.5">
            <Label for="fact-policy">Dom may move it</Label>
            <NativeSelect id="fact-policy" value={fact.policy} disabled={busy} onchange={(e) => act("policy", (e.currentTarget as HTMLSelectElement).value, "Saved.")}>
              <option value="auto">On his own</option>
              <option value="ask">Only after asking you</option>
              <option value="locked">Never</option>
            </NativeSelect>
          </div>
          <div class="grid gap-1.5">
            <Label for="fact-page">Page</Label>
            <NativeSelect id="fact-page" value={fact.page_id} disabled={busy} onchange={(e) => act("move", Number((e.currentTarget as HTMLSelectElement).value), "Moved to that page.")}>
              {#each detail.pages as option (option.id)}<option value={option.id}>{option.label}</option>{/each}
            </NativeSelect>
          </div>
        </section>
        {#if fact.audience === "owner_dm"}
          <p class="-mt-3 flex items-center gap-1.5 text-meta text-muted-foreground"><Lock class="size-3" aria-hidden="true" />Only your DM: Dom never brings this up anywhere else.</p>
        {/if}

        <section class="grid gap-2">
          <h3 class="text-sm font-semibold">Where it came from</h3>
          {#if detail.sources.length === 0}<p class="text-sm text-muted-foreground">No source recorded.</p>{/if}
          <ul class="grid gap-2">
            {#each detail.sources as source, i (i)}
              <li class="rounded-lg border bg-surface px-3 py-2 text-sm">
                {#if source.message}
                  <p class="text-meta text-muted-foreground">{source.message.from || "Someone"} in {source.message.chat} · {when(source.message.at)}</p>
                  <p class="mt-0.5">{source.message.text || "(message deleted)"}</p>
                {:else if source.import}
                  <p>Imported ({source.import.replace("import:", "")}) · {when(source.noted_at)}</p>
                {:else}
                  <p>{source.excerpt || "Noted"} · {when(source.noted_at)}</p>
                {/if}
              </li>
            {/each}
          </ul>
        </section>

        <section class="grid gap-2">
          <h3 class="text-sm font-semibold">History</h3>
          <ol class="grid gap-1.5">
            {#each detail.history as entry (entry.event)}
              <li class="text-sm">
                <span class={entry.undone ? "line-through opacity-60" : ""}>{entry.summary}</span>
                <span class="block text-meta text-muted-foreground">{entry.who} · {when(entry.at)}{#if entry.reason} · {entry.reason}{/if}</span>
              </li>
            {/each}
          </ol>
        </section>

        <section class="border-t pt-4">
          <AlertDialog.Root bind:open={forgetting}>
            <AlertDialog.Trigger class={buttonVariants({ variant: "outline", class: "text-coral" })}>
              <Trash aria-hidden="true" />Forget…
            </AlertDialog.Trigger>
            <AlertDialog.Content>
              <AlertDialog.Header>
                <AlertDialog.Title>Forget this fact?</AlertDialog.Title>
                <AlertDialog.Description>
                  “{fact.text}” is deleted from {detail.forget.pages.join(", ")}, with its {detail.forget.history} History
                  entr{detail.forget.history === 1 ? "y" : "ies"}. The log keeps only that a fact was forgotten. This can't be undone.
                </AlertDialog.Description>
              </AlertDialog.Header>
              {#if detail.forget.messages > 0}
                <label class="flex items-center gap-2 text-sm">
                  <input type="checkbox" bind:checked={excludeMessages} />
                  Also keep the {detail.forget.messages} message{detail.forget.messages === 1 ? "" : "s"} it came from out of Dom's search
                </label>
              {/if}
              <AlertDialog.Footer>
                <AlertDialog.Cancel>Keep it</AlertDialog.Cancel>
                <AlertDialog.Action class={buttonVariants({ variant: "destructive" })} onclick={forget}>Forget</AlertDialog.Action>
              </AlertDialog.Footer>
            </AlertDialog.Content>
          </AlertDialog.Root>
        </section>
      </div>
    {:else}
      <div class="m-4 h-40 animate-pulse rounded-xl border bg-surface" aria-hidden="true"></div>
    {/if}
  </Sheet.Content>
</Sheet.Root>
