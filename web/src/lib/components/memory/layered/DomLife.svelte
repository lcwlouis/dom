<script lang="ts">
  import Copy from "@lucide/svelte/icons/copy";
  import Heart from "@lucide/svelte/icons/heart";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import Trash from "@lucide/svelte/icons/trash-2";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { memory, type DomLife } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";

  // Dom's own life (spec §9.6, M4, M5): how he feels about people (here only, never on their pages), his interests
  // (Remove only, #211), and his recent journal, whose lines you may copy to your own page. His world sits below.
  let { data, onchanged }: { data: DomLife; onchanged: () => void } = $props();
  let busy = $state(false);

  async function act(action: string, body: { id?: number; text?: string }, done: string) {
    if (busy) return;
    busy = true;
    try {
      await memory.domAction(action, body);
      toast.show("ok", done);
      onchanged();
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }
  const lines = (entry: string) => entry.split("\n").map((line) => line.trim()).filter((line) => line && !line.startsWith("#"));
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
            <ul class="grid gap-1 border-l-2 pl-3">
              {#each lines(entry) as line, j (j)}
                <li class="flex items-start gap-2 text-sm">
                  <span class="min-w-0 flex-1">{line.replace(/^-\s*/, "")}</span>
                  <Button size="xs" variant="ghost" disabled={busy} aria-label={`Copy to my page: ${line.replace(/^-\s*/, "")}`}
                    onclick={() => act("copy", { text: line.replace(/^-\s*/, "") }, "Copied to your page.")}>
                    <Copy aria-hidden="true" />Copy to my page
                  </Button>
                </li>
              {/each}
            </ul>
          {/each}
        </div>
      {:else}
        <p class="text-sm text-muted-foreground">No entries yet.</p>
      {/if}
    </Card.Content>
  </Card.Root>
</div>
