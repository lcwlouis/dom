<script lang="ts">
  import { guardDraft } from "../draft";
  import Copy from "@lucide/svelte/icons/copy";
  import Heart from "@lucide/svelte/icons/heart";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import Trash from "@lucide/svelte/icons/trash-2";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import { memory, type DomLife } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";

  // Dom's own life (spec §9.6, M4, M5): how he feels about people (here only, never on their pages), his interests
  // (Remove only, #211), and his recent journal, whose lines you may copy to your own page. His world sits below.
  // Copy opens the line in an edit box first: it is Dom's diary, in his voice, so you reword it to be about you before
  // it is saved (owner decision C).
  let { data, onchanged, library = false }: { library?: boolean; data: DomLife; onchanged: () => void } = $props();
  let busy = $state(false);
  let copying = $state<number | null>(null); // which journal entry has its edit box open
  let draft = $state("");
  $effect(() => {
    if (library && copying !== null && draft.trim()) return guardDraft();
  });

  // The edit box opens with the line in it, focused and selected, ready to reword.
  function focusNow(box: HTMLTextAreaElement) {
    box.focus();
    box.select();
  }

  function startCopy(index: number, text: string) {
    if (library && copying !== null && draft.trim() && !window.confirm("Discard this draft?")) return;
    copying = index;
    draft = library ? "" : text;
  }

  const normalize = (text: string) => text.toLocaleLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
  const duplicate = $derived(library && data.journal.some(item => normalize(item.entry) === normalize(draft)));
  async function saveCopy() {
    if (!draft.trim() || duplicate) return;
    if (await act("copy", { text: draft.trim() }, "Saved to your page.")) copying = null;
  }

  async function act(action: string, body: { id?: number; text?: string }, done: string): Promise<boolean> {
    if (busy) return false;
    busy = true;
    try {
      await memory.domAction(action, body);
      toast.show("ok", done);
      onchanged();
      return true;
    } catch {
      return false; // `send` said why
    } finally {
      busy = false;
    }
  }
  const longDay = (iso: string) =>
    new Date(`${iso}T12:00:00Z`).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
</script>

<div class={library ? "mx-auto grid max-w-[660px] gap-4 [overflow-wrap:anywhere]" : "grid gap-6"}>
  <Card.Root>
    <Card.Header>
      <div class="flex items-center gap-1.5">
        <Card.Title class="flex items-center gap-2 text-lg"><Heart class="size-5" aria-hidden="true" />How Dom feels about people</Card.Title>
        <InfoGlyph label="About his feelings">His own feelings, from his journal. They stay here: never on anyone's page, never told as facts.</InfoGlyph>
      </div>
    </Card.Header>
    <Card.Content>
      {#if data.reflections.length}
        <ul class="grid gap-1">
          {#each data.reflections as item (item.id)}
            <li class="flex items-start gap-2 rounded-lg px-2 py-1.5 hover:bg-raised">
              <span class="min-w-0 flex-1 text-sm">{item.text}{#if item.page_label}<span class="block text-meta text-muted-foreground">About {item.page_label}</span>{/if}</span>
              <IconButton label="Remove this feeling" icon={Trash} disabled={busy} onclick={() => act("remove_reflection", { id: item.id }, "Removed.")} />
            </li>
          {/each}
        </ul>
      {:else}
        <p class="text-sm text-muted-foreground">Nothing yet.</p>
      {/if}
    </Card.Content>
  </Card.Root>

  <Card.Root>
    <Card.Header>
      <div class="flex items-center gap-1.5">
        <Card.Title class="flex items-center gap-2 text-lg"><Sparkles class="size-5" aria-hidden="true" />His interests</Card.Title>
        <InfoGlyph label="About his interests">What Dom is into, from his own reading, chats and journal. He keeps this list himself; you can only remove a line, and it won't come back.</InfoGlyph>
      </div>
    </Card.Header>
    <Card.Content>
      {#if data.interests.length}
        <ul class="grid gap-1">
          {#each data.interests as line, i (i)}
            {#if line.startsWith("## ")}
              <li class="px-2 pt-2 text-meta font-medium text-muted-foreground">{line.slice(3)}</li>
            {:else}
              <li class="flex items-center gap-2 rounded-lg px-2 py-1 hover:bg-raised">
                <span class="min-w-0 flex-1 text-sm">{line.replace(/^-\s*/, "")}</span>
                <IconButton label={`Remove ${line.replace(/^-\s*/, "")}`} icon={Trash} disabled={busy} onclick={() => act("remove_interest", { text: line }, "Removed.")} />
              </li>
            {/if}
          {/each}
        </ul>
      {:else}
        <p class="text-sm text-muted-foreground">Nothing yet.</p>
      {/if}
    </Card.Content>
  </Card.Root>

  <Card.Root class={library ? "order-first" : ""}>
    <Card.Header>
      {#if library}<p class="text-sm text-signal-strong">Fiction · These entries tell Dom’s story. They are never evidence about people.</p>{/if}
      <div class="flex items-center gap-1.5">
        <Card.Title class="flex items-center gap-2 text-lg"><NotebookPen class="size-5" aria-hidden="true" />His journal</Card.Title>
        <InfoGlyph label="About his journal">Dom’s diary is fiction. To save a fact about yourself, write it in your own words.</InfoGlyph>
      </div>
    </Card.Header>
    <Card.Content>
      {#if data.journal.length}
        <div class="grid gap-4">
          {#each data.journal as item, i (i)}
            <section class="grid gap-1" aria-label={item.date ? `Journal, ${longDay(item.date)}` : "Journal entry"}>
              {#if item.date}<h3 class="text-meta font-medium text-muted-foreground"><time datetime={item.date}>{longDay(item.date)}</time>{#if item.mood} · {item.mood}{/if}</h3>{/if}
              <div class="grid gap-2 border-l-2 pl-3 text-sm">
                <div class={library ? "grid gap-2" : "flex items-start gap-2"}>
                  <p class={library ? "font-serif text-xl leading-relaxed" : "min-w-0 flex-1"}>{item.entry}</p>
                  <Button size="xs" variant="ghost" class={library ? "justify-self-start" : ""} disabled={busy} aria-label={`Copy to my page: ${item.entry}`}
                    aria-expanded={copying === i} onclick={() => startCopy(i, item.entry)}>
                    <Copy aria-hidden="true" />Copy to my page
                  </Button>
                </div>
                {#if copying === i}
                  <form class="grid gap-2 rounded-xl border bg-surface p-3" onsubmit={(event) => { event.preventDefault(); void saveCopy(); }}>
                    <Label for="copy-text">As a fact on your page (reword it so it is about you)</Label>
                    <textarea id="copy-text" bind:value={draft} rows="2" maxlength="1000" use:focusNow
                      class="w-full rounded-lg border border-input bg-canvas/50 px-3 py-2 text-sm"></textarea>
                    {#if duplicate}<p role="status">Use your own words.</p>{/if}
                    <div class="flex flex-wrap gap-2">
                      <Button size="sm" type="submit" disabled={busy || !draft.trim() || duplicate}>Save to my page</Button>
                      <Button size="sm" variant="outline" type="button" onclick={() => (copying = null)}>Cancel</Button>
                    </div>
                  </form>
                {/if}
              </div>
            </section>
          {/each}
        </div>
      {:else}
        <p class="text-sm text-muted-foreground">No entries yet.</p>
      {/if}
    </Card.Content>
  </Card.Root>
</div>
