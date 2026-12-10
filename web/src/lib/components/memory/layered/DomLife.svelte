<script lang="ts">
  import Copy from "@lucide/svelte/icons/copy";
  import Heart from "@lucide/svelte/icons/heart";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import Trash from "@lucide/svelte/icons/trash-2";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import { memory, type DomLife } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";

  // Dom's own life (spec §9.6, M4, M5): how he feels about people (here only, never on their pages), his interests
  // (Remove only, #211), and his recent journal, whose lines you may copy to your own page. His world sits below.
  // Copy opens the line in an edit box first: it is Dom's diary, in his voice, so you reword it to be about you before
  // it is saved (owner decision C).
  let { data, onchanged }: { data: DomLife; onchanged: () => void } = $props();
  let busy = $state(false);
  let copying = $state<string | null>(null); // which journal line ("entry:line") has its edit box open
  let draft = $state("");

  // The edit box opens with the line in it, focused and selected, ready to reword.
  function focusNow(box: HTMLTextAreaElement) {
    box.focus();
    box.select();
  }

  function startCopy(key: string, line: string) {
    copying = key;
    draft = line;
  }

  async function saveCopy() {
    if (!draft.trim()) return;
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
  const lines = (entry: string) => entry.split("\n").map((line) => line.trim()).filter((line) => line && !line.startsWith("#"));
  // An entry starts with its day (`## 2026-12-08`, JOURNAL.md's heading): shown as a date over the entry.
  const entryDay = (entry: string) => /^##\s*(\d{4}-\d{2}-\d{2})/.exec(entry.trim())?.[1] ?? null;
  const longDay = (iso: string) =>
    new Date(`${iso}T12:00:00Z`).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
</script>

<div class="grid gap-6">
  <Card.Root>
    <Card.Header>
      <Card.Title class="flex items-center gap-2 text-lg"><Heart class="size-5" aria-hidden="true" />How Dom feels about people</Card.Title>
      <Card.Description>His own feelings, from his journal. They stay here: never on anyone's page, never told as facts.</Card.Description>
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
      <Card.Title class="flex items-center gap-2 text-lg"><Sparkles class="size-5" aria-hidden="true" />His interests</Card.Title>
      <Card.Description>What Dom is into, from his own reading, chats and journal. He keeps this list himself; you can only remove a line, and it won't come back.</Card.Description>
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

  <Card.Root>
    <Card.Header>
      <Card.Title class="flex items-center gap-2 text-lg"><NotebookPen class="size-5" aria-hidden="true" />His journal</Card.Title>
      <Card.Description>Dom's own diary. Nothing in it becomes a fact about you unless you copy it to your page.</Card.Description>
    </Card.Header>
    <Card.Content>
      {#if data.journal.length}
        <div class="grid gap-4">
          {#each data.journal as entry, i (i)}
            {@const day = entryDay(entry)}
            <section class="grid gap-1" aria-label={day ? `Journal, ${longDay(day)}` : "Journal entry"}>
              {#if day}<h3 class="text-meta font-medium text-muted-foreground"><time datetime={day}>{longDay(day)}</time></h3>{/if}
              <ul class="grid gap-1 border-l-2 pl-3">
                {#each lines(entry) as line, j (j)}
                  {@const text = line.replace(/^-\s*/, "")}
                  <li class="grid gap-2 text-sm">
                    <div class="flex items-start gap-2">
                      <span class="min-w-0 flex-1">{text}</span>
                      <Button size="xs" variant="ghost" disabled={busy} aria-label={`Copy to my page: ${text}`}
                        aria-expanded={copying === `${i}:${j}`} onclick={() => startCopy(`${i}:${j}`, text)}>
                        <Copy aria-hidden="true" />Copy to my page
                      </Button>
                    </div>
                    {#if copying === `${i}:${j}`}
                      <form class="grid gap-2 rounded-xl border bg-surface p-3" onsubmit={(event) => { event.preventDefault(); void saveCopy(); }}>
                        <Label for="copy-text">As a fact on your page (reword it so it is about you)</Label>
                        <textarea id="copy-text" bind:value={draft} rows="2" maxlength="1000" use:focusNow
                          class="w-full rounded-lg border border-input bg-canvas/50 px-3 py-2 text-sm"></textarea>
                        <div class="flex flex-wrap gap-2">
                          <Button size="sm" type="submit" disabled={busy || !draft.trim()}>Save to my page</Button>
                          <Button size="sm" variant="outline" type="button" onclick={() => (copying = null)}>Cancel</Button>
                        </div>
                      </form>
                    {/if}
                  </li>
                {/each}
              </ul>
            </section>
          {/each}
        </div>
      {:else}
        <p class="text-sm text-muted-foreground">No entries yet.</p>
      {/if}
    </Card.Content>
  </Card.Root>
</div>
