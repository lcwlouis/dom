<script lang="ts">
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import { memory, when, type Fact, type Inbox } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";

  // The Inbox (spec §9.5): everything Dom couldn't place on his own, one card each, answered in place.
  let { data, onopen, onchanged }: { data: Inbox; onopen: (fact: Fact) => void; onchanged: () => void } = $props();
  let busy = $state(false);
  let chosen = $state<Record<number, number>>({});

  async function answer(id: number, action: string, done: string, page: number | null = null) {
    if (busy) return;
    busy = true;
    try {
      await memory.answer(id, action, page);
      toast.show("ok", done);
      onchanged();
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }
</script>

{#if data.items.length === 0}
  <StatusNote title="Nothing waiting" detail="Dom placed everything on his own." />
{:else}
  <ul class="grid gap-3">
    {#each data.items as item (item.id)}
      <li>
        <Card.Root role="group" aria-label={`${item.kind_label}: ${item.text}`}>
          <Card.Header>
            <p class="kicker">{item.kind_label}{item.state === "refused" ? " · held back" : ""} · {when(item.created_at)}</p>
            <Card.Title class="text-base font-medium">{item.text}</Card.Title>
            <Card.Description>{item.reason}{item.page_label && item.state === "refused" ? ` · ${item.page_label}` : ""}</Card.Description>
          </Card.Header>
          <Card.Content class="grid gap-3">
            {#if item.fact}
              <button type="button" class="rounded-lg border bg-surface px-3 py-2 text-left text-sm hover:bg-raised" onclick={() => onopen(item.fact!)}>
                <span class="block text-meta text-muted-foreground">Now on {item.fact.page_kind === "owner" ? "your" : `${item.fact.page_label}'s`} page{item.fact.confirmed ? ", confirmed by you" : ""}</span>
                {item.fact.text}
              </button>
            {/if}
            <div class="flex flex-wrap items-end gap-2">
              {#if item.kind === "demote_ask"}
                <Button size="sm" disabled={busy} onclick={() => answer(item.id, "move", "Moved to Recalled when needed.")}>Move it</Button>
                <Button size="sm" variant="outline" disabled={busy} onclick={() => answer(item.id, "keep", "Kept in mind.")}>Keep in mind</Button>
              {:else if item.kind === "disputed"}
                <Button size="sm" disabled={busy} onclick={() => answer(item.id, "accept", "Changed.")}>Use the new one</Button>
                <Button size="sm" variant="outline" disabled={busy} onclick={() => answer(item.id, "dismiss", "Kept as it was.")}>Keep what's there</Button>
              {:else if item.state !== "refused"}
                <div class="grid gap-1">
                  <Label for={`inbox-page-${item.id}`} class="text-meta">File on</Label>
                  <!-- No page is picked for you: Dom couldn't tell whose it is, so a guess (it used to be You) files it wrong in one click. -->
                  <NativeSelect id={`inbox-page-${item.id}`} size="sm" value={chosen[item.id] ?? item.page_id ?? ""}
                    onchange={(e) => (chosen[item.id] = Number((e.currentTarget as HTMLSelectElement).value))}>
                    {#if !item.page_id}<option value="" disabled>Choose a page…</option>{/if}
                    {#each data.pages as page (page.id)}<option value={page.id}>{page.label}</option>{/each}
                  </NativeSelect>
                </div>
                <Button size="sm" disabled={busy || !(chosen[item.id] ?? item.page_id)} onclick={() => answer(item.id, "file", "Filed.", chosen[item.id] ?? item.page_id ?? null)}>File it</Button>
                <Button size="sm" variant="outline" disabled={busy} onclick={() => answer(item.id, "dismiss", "Dismissed.")}>Dismiss</Button>
              {:else}
                <Button size="sm" variant="outline" disabled={busy} onclick={() => answer(item.id, "dismiss", "Dismissed.")}>Dismiss</Button>
              {/if}
            </div>
          </Card.Content>
        </Card.Root>
      </li>
    {/each}
  </ul>
{/if}
