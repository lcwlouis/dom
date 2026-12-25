<script lang="ts">
  import { ApiError } from "$lib/api";
  import { guardDraft } from "../draft";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Lock from "@lucide/svelte/icons/lock";
  import Trash from "@lucide/svelte/icons/trash-2";
  import X from "@lucide/svelte/icons/x";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button, buttonVariants } from "$lib/components/ui/button";
  import { Label } from "$lib/components/ui/label";
  import * as Sheet from "$lib/components/ui/sheet";
  import { attribution, LAYER_LABELS, memory, when, type FactDetail } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";
  import { HISTORY_MARK_LABELS, historyMarks, reviewCorrection } from "./correction";

  // A fact's drawer (spec §9.3): its words (an edit is yours, so it counts as confirmed), where it sits, who can see it,
  // how Dom may move it, what it rests on, its History, and Forget. Every change is its own unit in Recent changes.
  let { factId = $bindable(), onchanged, library = false }: { library?: boolean; factId: number | null; onchanged: () => void } = $props();

  let editing = $state(false);
  let detail = $state<FactDetail | null>(null);
  let draft = $state("");
  $effect(() => {
    if (library && open && detail && draft !== detail.fact.text) return guardDraft();
  });
  let busy = $state(false);
  let failed = $state("");
  let forgetting = $state(false);
  let excludeMessages = $state(false);
  let open = $state(false);
  // What the correction would change, and what saving keeps (correction.ts).
  const review = $derived(detail ? reviewCorrection(detail.fact, draft) : null);
  const marks = $derived(detail ? historyMarks(detail.history) : new Map());

  function resetDetail() {
    detail = null;
    draft = "";
    editing = false;
    failed = "";
  }

  $effect(() => {
    if (library && factId !== null) resetDetail();
    open = factId !== null;
    forgetting = false;
    excludeMessages = false; // a choice made for one fact never carries over to the next
    if (factId !== null) void load(factId);
  });
  $effect(() => {
    if (!open && factId !== null) {
      if (library && detail && draft !== detail.fact.text && !window.confirm("Discard unsaved wording?")) open = true;
      else factId = null;
    }
  });

  async function load(id: number) {
    try {
      const fresh = await memory.fact(id);
      if (library && (factId !== id || fresh.fact.id !== id)) return;
      detail = fresh;
      draft = detail.fact.text;
      failed = "";
    } catch (error) {
      if (library && factId !== id) return;
      detail = null;
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  async function act(action: string, value: string | number | null = null, done = "Saved."): Promise<boolean> {
    if (!detail || busy) return false;
    busy = true;
    try {
      const id = detail.fact.id;
      if (library && action !== "correct" && draft !== detail.fact.text && !window.confirm("Discard unsaved wording?")) return false;
      await memory.act(id, detail.version, action, value);
      toast.show("ok", done);
      onchanged();
      if (!library || factId === id) await load(id);
      if (library && factId === id) editing = false;
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409 && factId === detail?.fact.id) {
        editing = false;
        await load(factId);
        onchanged();
      }
      return false; // `send` said why
    } finally {
      busy = false;
    }
  }

  // A select's change: if Dom refuses it, the select goes back to what is really saved.
  function choose(event: Event, action: string, saved: string | number, done: string, numeric = false) {
    const select = event.currentTarget as HTMLSelectElement;
    const seen = detail;
    void act(action, numeric ? Number(select.value) : select.value, done).then((ok) => {
      if (!ok && detail === seen) select.value = String(saved);
    });
  }

  // A fact moved from Dom's old notes names its file ("memory/people/4002.md › Alex"): say "Your old notes" instead.
  const noteSource = (excerpt: string) => (/^memory\/|^private\//.test(excerpt) ? "From your old notes" : excerpt || "Noted");
  const noteReason = (reason: string) => (/^From (memory|private)\//.test(reason) ? "From your old notes" : reason);

  async function forget() {
    if (!detail || busy) return;
    busy = true;
    try {
      const id = detail.fact.id;
      const { message, failed_files } = await memory.forget(id, excludeMessages);
      toast.show(failed_files?.length === 0 ? "ok" : "error", message);
      forgetting = false;
      if (!library || factId === id) {
        if (library) resetDetail();
        factId = null;
      }
      onchanged();
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }
</script>

<!-- Keep the current view intact during a normal slide-out. A new selection
     clears it immediately, even if the previous animation was interrupted. -->
<Sheet.Root bind:open onOpenChangeComplete={(shown) => {
  if (library && !shown && factId === null) resetDetail();
}}>
  <!-- Focus lands on the title, not the close button: there its tooltip opened on every drawer and ate the first Escape. -->
  <Sheet.Content class={library ? "w-[min(660px,100vw)] overflow-y-auto bg-overlay pb-[calc(1rem+env(safe-area-inset-bottom))] [overflow-wrap:anywhere]" : "w-[min(30rem,100vw)] overflow-y-auto bg-overlay"} onswipe={() => (open = false)}
    onOpenAutoFocus={(event) => { event.preventDefault(); document.getElementById("fact-title")?.focus(); }}>
    <div class="sticky top-0 z-10 flex items-center gap-2 border-b bg-overlay px-4 py-3">
      <Sheet.Title id="fact-title" tabindex={-1} class="min-w-0 flex-1 text-title font-semibold outline-none">Fact</Sheet.Title>
      <Sheet.Close>
        {#snippet child({ props })}<IconButton {...props} label="Close the fact" icon={X} />{/snippet}
      </Sheet.Close>
    </div>
    <Sheet.Description class="sr-only">What Dom knows, where it came from, and who can see it.</Sheet.Description>
    {#if failed}
      <p role="alert" class="m-4 rounded-lg border border-coral/45 bg-coral-tint px-3 py-2 text-sm text-coral">{failed}</p>
    {:else if detail}
      {@const fact = detail.fact}
      <div class="grid min-w-0 grid-cols-1 gap-5 px-4 py-4" aria-busy={busy}>
        {#if library}
          <article class="grid min-w-0 gap-3 [overflow-wrap:anywhere]">
            <h2 class="font-serif text-2xl">{fact.page_label}</h2>
            {#if attribution(fact)}<p>{attribution(fact)}</p>
            {:else}<a href="/app/memory/inbox" class="underline">Audience unavailable · Review</a>{/if}
            <p class="text-sm text-muted-foreground">{fact.status} · {LAYER_LABELS[fact.layer]} · {fact.confirmed ? "Confirmed" : "Unconfirmed"} · Movement: {fact.policy}</p>
            <p class="font-serif text-xl">{fact.text}</p>
            {#if !editing && attribution(fact)}<Button onclick={() => (editing = true)}>Edit fact</Button>{/if}
          </article>
        {/if}
        {#if !library || editing}
        <section class="grid gap-2">
          <Label for="fact-text">The fact, on {fact.page_kind === "owner" ? "your" : `${fact.page_label}'s`} page</Label>
          <textarea disabled={library && busy} id="fact-text" bind:value={draft} rows="3" maxlength="1000"
            aria-describedby={review?.pending ? "fact-review" : undefined}
            class="w-full rounded-lg border border-input bg-canvas/50 px-3 py-2 text-sm"></textarea>
          {#if review?.pending}
            <!-- The correction before it is saved: the words now and after, side by side when there is room, and what
                 saving keeps, so who can see it is never a guess. -->
            <div id="fact-review" role="group" aria-label="Unsaved correction" class="grid min-w-0 gap-2 rounded-lg border border-dashed bg-surface px-3 py-2 text-sm">
              <dl class="grid min-w-0 gap-2 sm:grid-cols-2">
                <div class="min-w-0">
                  <dt class="text-meta text-muted-foreground">Now</dt>
                  <dd class="[overflow-wrap:anywhere]">{review.before}</dd>
                </div>
                <div class="min-w-0">
                  <dt class="text-meta text-muted-foreground">After saving</dt>
                  <dd class="font-medium [overflow-wrap:anywhere]">{review.after || "—"}</dd>
                </div>
              </dl>
              <ul class="flex flex-wrap gap-x-3 gap-y-1 text-meta text-muted-foreground">
                {#each review.notes as note, index (note)}<li class="inline-flex items-center gap-1">{#if index === 0 && fact.audience === "owner_dm"}<Lock class="size-3" aria-hidden="true" />{/if}{note}</li>{/each}
              </ul>
            </div>
          {/if}
          <div class="flex flex-wrap items-center gap-2">
            {#if library}
              <Button size="sm" variant="outline" disabled={busy} onclick={() => {
                if (draft === fact.text || window.confirm("Discard unsaved wording?")) {
                  draft = fact.text;
                  editing = false;
                }
              }}>Cancel</Button>
            {/if}
            <Button size="sm" disabled={busy || !review?.savable} onclick={() => act("correct", draft.trim(), "Edited.")}>Save wording</Button>
            {#if !fact.confirmed}<Button size="sm" variant="outline" disabled={busy} onclick={() => act("confirm", null, "Confirmed.")}>It's right</Button>{/if}
            {#if fact.status === "current" || fact.status === "disputed"}
              <Button size="sm" variant="outline" disabled={busy} onclick={() => act("retire", null, "Marked no longer true.")}>No longer true</Button>
            {:else}
              <Button size="sm" variant="outline" disabled={busy} onclick={() => act("restore", null, "Brought back.")}>Bring it back</Button>
            {/if}
            <span role="status" class="text-meta text-muted-foreground">{review?.pending ? "Unsaved wording" : ""}</span>
          </div>
        </section>

        <section class="grid gap-3 sm:grid-cols-2">
          <div class="grid gap-1.5">
            <Label for="fact-layer">Where it sits</Label>
            <NativeSelect id="fact-layer" value={fact.layer} disabled={busy} onchange={(e) => choose(e, "layer", fact.layer, "Moved.")}>
              {#each Object.entries(LAYER_LABELS) as [value, label] (value)}<option {value}>{label}</option>{/each}
            </NativeSelect>
          </div>
          <div class="grid gap-1.5">
            <Label for="fact-audience">Who can see it</Label>
            <NativeSelect id="fact-audience" value={fact.audience} disabled={busy} onchange={(e) => choose(e, "visibility", fact.audience, "Changed who can see it.")}>
              {#each detail.audiences as option (option.value)}
                <option value={option.value}>{option.label}{option.wider ? " (wider)" : ""}</option>
              {/each}
            </NativeSelect>
            {#if fact.audience === "owner_dm"}
              <p class="flex items-center gap-1.5 text-meta text-muted-foreground"><Lock class="size-3" aria-hidden="true" />Dom never brings this up anywhere else.</p>
            {:else if detail.audiences.some((option) => option.wider && option.value === fact.audience)}
              <p class="text-meta text-muted-foreground">Wider than where it was said.</p>
            {/if}
          </div>
          <div class="grid gap-1.5">
            <Label for="fact-policy">Dom may move it</Label>
            <NativeSelect id="fact-policy" value={fact.policy} disabled={busy} onchange={(e) => choose(e, "policy", fact.policy, "Saved.")}>
              <option value="auto">On his own</option>
              <option value="ask">Only after asking you</option>
              <option value="locked">Never</option>
            </NativeSelect>
          </div>
          <div class="grid gap-1.5">
            <Label for="fact-page">Page</Label>
            <NativeSelect id="fact-page" value={fact.page_id} disabled={busy} onchange={(e) => choose(e, "move", fact.page_id, "Moved to that page.", true)}>
              {#each detail.pages as option (option.id)}<option value={option.id}>{option.label}</option>{/each}
            </NativeSelect>
          </div>
        </section>

        {/if}
        <section class="grid gap-2">
          <h3 class="text-sm font-semibold">Where it came from</h3>
          {#if detail.sources.length === 0}<p class="text-sm text-muted-foreground">{fact.source_kind === "owner" ? "You added it here." : "No source recorded."}</p>{/if}
          <ul class="grid gap-2">
            {#each detail.sources as source, i (i)}
              <li class="rounded-lg border bg-surface px-3 py-2 text-sm">
                {#if source.message}
                  <p class="text-meta text-muted-foreground">{source.message.from || "Someone"} in {source.message.chat} · {when(source.message.at)}</p>
                  <p class="mt-0.5">{source.message.text || "(message deleted)"}</p>
                {:else if source.import}
                  <p>Imported ({source.import.replace("import:", "")}) · {when(source.noted_at)}</p>
                {:else}
                  <p>{noteSource(source.excerpt)} · {when(source.noted_at)}</p>
                {/if}
              </li>
            {/each}
          </ul>
        </section>

        <section class="grid gap-2">
          <h3 class="text-sm font-semibold">History</h3>
          <ol class="grid gap-1.5">
            {#each detail.history as entry (entry.event)}
              {@const mark = marks.get(entry.event)}
              <li class="text-sm">
                {#if mark}<span class={mark === "current" ? "mr-1.5 rounded bg-tint px-1.5 text-meta text-signal-strong" : "mr-1.5 text-meta text-muted-foreground"}>{HISTORY_MARK_LABELS[mark as keyof typeof HISTORY_MARK_LABELS]}<span class="sr-only">:</span></span>{/if}
                <span class={entry.undone ? "line-through opacity-60" : ""}>{entry.summary}</span>
                <span class="block text-meta text-muted-foreground">{entry.who} · {when(entry.at)}{entry.reason ? ` · ${noteReason(entry.reason)}` : ""}</span>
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
                  “{fact.text}” will be deleted from {detail.forget.pages.join(", ")}, with its {detail.forget.history} History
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
                <AlertDialog.Action class={buttonVariants({ variant: "destructive" })} disabled={busy} onclick={forget}>Forget</AlertDialog.Action>
              </AlertDialog.Footer>
            </AlertDialog.Content>
          </AlertDialog.Root>
        </section>
      </div>
    {:else if open}
      <Skeleton shape="lines" count={5} class="m-4" />
    {/if}
  </Sheet.Content>
</Sheet.Root>
