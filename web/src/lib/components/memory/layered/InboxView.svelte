<script lang="ts">
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import type { ReviewKind } from "$lib/components/waiting/review";
  import { memory, pageName, when, type Fact, type Inbox, type InboxItem } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils";

  // The Inbox (spec §9.5): everything Dom couldn't place on his own, one card each, answered in place. The old Review
  // queue (memory and soul edits, imports, imported reminders) shows below the cards (LayeredMemory.svelte); `queue` is
  // how many of each it holds, so one row of pills filters both (owner decision A).
  let {
    data,
    queue,
    queueKinds,
    filter = $bindable("all"),
    onopen,
    onchanged,
  }: {
    data: Inbox;
    queue: Record<ReviewKind, number>;
    queueKinds: { id: ReviewKind; label: string }[];
    filter?: string;
    onopen: (fact: Fact) => void;
    onchanged: () => void;
  } = $props();

  const CARDS: { id: InboxItem["kind"]; label: string }[] = [
    { id: "disputed", label: "Disputed" }, { id: "forget_ask", label: "Asked to forget" }, { id: "unfiled", label: "Not filed" }, { id: "demote_ask", label: "Move out of mind?" },
    { id: "journal_check", label: "From Dom's journal" },
  ];
  const count = (kind: string) => data.items.filter((item) => item.kind === kind).length;
  // Imports are one pill: the Inbox's imported facts and the queue's import batches.
  const pills = $derived([
    ...CARDS.map((kind) => ({ ...kind, count: count(kind.id) })),
    { id: "imports", label: "Imports", count: count("import_fact") + queue.imports },
    ...queueKinds.map((kind) => ({ ...kind, count: queue[kind.id] })),
  ].filter((pill) => pill.count > 0 || pill.id === filter));
  const total = $derived(data.items.length + Object.values(queue).reduce((sum, n) => sum + n, 0));
  const shown = $derived(
    filter === "all" ? data.items : data.items.filter((item) => (filter === "imports" ? item.kind === "import_fact" : item.kind === filter)),
  );
  let busy = $state(false);
  let chosen = $state<Record<number, number>>({});

  async function answer(id: number, action: string, done: string, page: number | null = null) {
    if (busy) return;
    busy = true;
    try {
      const { message, failed_files } = await memory.answer(id, action, page);
      const incomplete = failed_files === null || Boolean(failed_files?.length);
      toast.show(incomplete ? "error" : "ok", message ?? done);
      onchanged();
    } catch {
      // `send` said why
    } finally {
      busy = false;
    }
  }
</script>

{#snippet pill(id: string, label: string, n: number)}
  <button type="button" aria-pressed={filter === id} onclick={() => (filter = id)}
    class={cn(
      "inline-flex h-8 items-center gap-1.5 rounded-full border px-3 text-sm font-medium text-muted-foreground transition-colors hover:bg-raised hover:text-foreground",
      filter === id && "border-transparent bg-tint text-signal-strong hover:bg-tint hover:text-signal-strong",
    )}>{label}<span class="tabular-nums">{n}</span></button>
{/snippet}

{#if total > 0}
  <div role="group" aria-label="Show" class="mb-4 flex flex-wrap gap-2">
    {@render pill("all", "Everything", total)}
    {#each pills as item (item.id)}{@render pill(item.id, item.label, item.count)}{/each}
  </div>
{/if}
{#if data.items.length === 0 && total === 0}
  <StatusNote title="Nothing waiting" detail="Dom placed everything on his own, and no edit or import waits for your yes or no." />
{:else if shown.length}
  <ul class="grid gap-3">
    {#each shown as item (item.id)}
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
                <span class="block text-meta text-muted-foreground">Now on {pageName(item.fact.page_kind, item.fact.page_label)}{item.fact.confirmed ? ", confirmed by you" : ""}</span>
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
              {:else if item.kind === "forget_ask"}
                <Button size="sm" variant="destructive" disabled={busy} onclick={() => answer(item.id, "forget", "Forgotten.")}>Forget for good</Button>
                <Button size="sm" variant="outline" disabled={busy} onclick={() => answer(item.id, "dismiss", "Kept.")}>Keep it</Button>
              {:else if item.state !== "refused" && item.kind !== "journal_check"}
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
