<script lang="ts">
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Copy from "@lucide/svelte/icons/copy";
  import Heart from "@lucide/svelte/icons/heart";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import Trash from "@lucide/svelte/icons/trash-2";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import { memory, type DomLife } from "$lib/memory-api";
  import { toast } from "$lib/toast.svelte";

  // In the Library the owner writes a separate fact. Classic still preselects a line to reword.
  let { data, onchanged, library = false, dirty = $bindable(false) }: {
    data: DomLife; onchanged: () => void; library?: boolean; dirty?: boolean;
  } = $props();
  let busy = $state(false);
  let copying = $state<number | "new" | null>(null);
  let draft = $state("");
  $effect(() => {
    dirty = copying !== null && !!draft.trim();
  });

  function focusNow(box: HTMLTextAreaElement) {
    box.focus();
    box.select();
  }

  // Older entries kept the mood in the first line of the body.
  function journalText(item: DomLife["journal"][number]) {
    const lines = item.entry.split("\n");
    if (!item.mood && lines.length > 1 && lines[0].startsWith("Mood: ")) {
      return { date: item.date, mood: lines[0].slice(6), entry: lines.slice(1).join("\n") };
    }
    return item;
  }

  const journal = $derived(data.journal.map(journalText));
  const initialCount = 3;
  let limit = $state(initialCount);
  let filter = $state("");
  const filtered = $derived.by(() => {
    const query = filter.trim().toLocaleLowerCase();
    if (!library || !query) return data.reflections;
    return data.reflections.filter(item =>
      [item.page_label, item.text].some(value => value?.toLocaleLowerCase().includes(query)));
  });
  const visible = $derived(library ? filtered.slice(0, limit) : filtered);
  const normalize = (text: string) => text.toLocaleLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
  const duplicate = $derived(library && data.journal.some((item, i) =>
    [item.entry, journal[i].entry].some(text => normalize(text) === normalize(draft))));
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

{#snippet factForm()}
  <form class="grid gap-2 rounded-xl border bg-surface p-3" onsubmit={(event) => { event.preventDefault(); void saveCopy(); }}>
    <Label for="copy-text">{library ? "Write a fact about yourself in your own words." : "As a fact on your page (reword it so it is about you)"}</Label>
    <textarea disabled={busy} id="copy-text" bind:value={draft} rows="2" maxlength="1000" use:focusNow
      class="w-full rounded-lg border border-input bg-canvas/50 px-3 py-2 sm:text-sm"></textarea>
    {#if duplicate}<p role="status">Use your own words.</p>{/if}
    <div class="flex flex-wrap gap-2 max-sm:[&>button]:min-h-11">
      <Button size="sm" type="submit" disabled={busy || !draft.trim() || duplicate}>Save to my page</Button>
      <Button size="sm" variant="outline" type="button" disabled={busy} onclick={() => (copying = null)}>Cancel</Button>
    </div>
  </form>
{/snippet}

{#snippet dateAndMood(item: DomLife["journal"][number], latest: boolean)}
  <span class="flex flex-wrap items-center gap-x-2 gap-y-1 text-meta">
    {#if item.date}
      <time class="font-medium text-signal-strong" datetime={item.date}>{longDay(item.date)}</time>
    {:else}
      <span class="font-medium">{latest ? "Latest entry" : "Journal entry"}</span>
    {/if}
    {#if item.mood}<span class="rounded-md bg-tint px-2 py-0.5 text-signal-strong"><span class="sr-only">Mood </span>{item.mood}</span>{/if}
  </span>
{/snippet}

{#snippet personal()}
  <Card.Root>
    <Card.Header>
      <div class="flex items-center gap-1.5">
        <Card.Title role={library ? "heading" : undefined} aria-level={library ? 2 : undefined} class="flex items-center gap-2 text-lg"><Heart class="size-5" aria-hidden="true" />{library ? "Feelings about people" : "How Dom feels about people"}</Card.Title>
        <InfoGlyph label="About his feelings">His own feelings, from his journal. They stay here: never on anyone's page, never told as facts.</InfoGlyph>
      </div>
    </Card.Header>
    <Card.Content>
      {#if library && (data.reflections.length > initialCount || filter)}
        <Input type="search" aria-label="Search feelings" placeholder="Search by name or words"
          class="mb-2 max-sm:h-11" bind:value={filter} oninput={() => (limit = initialCount)} />
      {/if}
      {#if visible.length}
        <ul class={library ? "grid divide-y" : "grid gap-1"}>
          {#each visible as item (item.id)}
            <li class={library ? "flex items-start gap-2 py-3 last:pb-0 first:pt-1" : "flex items-start gap-2 rounded-lg px-2 py-1.5 hover:bg-raised"}>
              {#if library}
                <div class="min-w-0 flex-1 text-sm">
                  <p class="mb-1 flex flex-wrap items-baseline justify-between gap-x-2">
                    {#if item.page_label}<strong class="font-medium text-signal-strong">{item.page_label}</strong>{/if}
                    {#if item.journal_date}<time class="text-meta text-muted-foreground" datetime={item.journal_date}>{longDay(item.journal_date)}</time>{/if}
                  </p>
                  <p class="leading-relaxed">{item.text}</p>
                </div>
              {:else}
                <span class="min-w-0 flex-1 text-sm">{item.text}{#if item.page_label}<span class="block text-meta text-muted-foreground">About {item.page_label}</span>{/if}</span>
              {/if}
              <IconButton label="Remove this feeling" icon={Trash} class={library ? "max-sm:size-11" : ""} disabled={busy} onclick={() => act("remove_reflection", { id: item.id }, "Removed.")} />
            </li>
          {/each}
        </ul>
        {#if library && filtered.length > initialCount}
          <div class="mt-3 flex flex-wrap items-center justify-between gap-1 text-meta text-muted-foreground">
            <span aria-live="polite">{visible.length} of {filtered.length}</span>
            {#if visible.length < filtered.length}
              <Button size="sm" variant="ghost" class="max-sm:h-11" onclick={() => (limit += 5)}>Show more</Button>
            {/if}
            {#if limit > initialCount}
              <Button size="sm" variant="link" class="max-sm:h-11" onclick={() => (limit = initialCount)}>Show less</Button>
            {/if}
          </div>
        {/if}
      {:else if library && filter.trim()}
        <p class="text-sm text-muted-foreground" role="status">No matching feelings.</p>
      {:else}
        <p class="text-sm text-muted-foreground">{library ? "No feelings recorded yet." : "Nothing yet."}</p>
      {/if}
    </Card.Content>
  </Card.Root>

  <Card.Root>
    <Card.Header>
      <div class="flex items-center gap-1.5">
        <Card.Title role={library ? "heading" : undefined} aria-level={library ? 2 : undefined} class="flex items-center gap-2 text-lg"><Sparkles class="size-5" aria-hidden="true" />{library ? "Interests" : "His interests"}</Card.Title>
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
                <IconButton label={`Remove ${line.replace(/^-\s*/, "")}`} icon={Trash} class={library ? "max-sm:size-11" : ""} disabled={busy} onclick={() => act("remove_interest", { text: line }, "Removed.")} />
              </li>
            {/if}
          {/each}
        </ul>
      {:else}
        <p class="text-sm text-muted-foreground">{library ? "Dom hasn’t added any interests yet." : "Nothing yet."}</p>
      {/if}
    </Card.Content>
  </Card.Root>
{/snippet}

{#if library}
  <div class="grid items-start gap-4 @min-[45rem]:grid-cols-[minmax(0,1.55fr)_minmax(19rem,1fr)]">
    <Card.Root class="min-w-0">
      <Card.Header>
        <div class="flex items-center justify-between gap-2">
          <h2 id="dom-journal" tabindex="-1" class="flex items-center gap-2 text-lg font-semibold outline-none">
            <NotebookPen class="size-5 text-signal-strong" aria-hidden="true" />His journal
          </h2>
          {#if data.journal.length && copying === null}
            <Button size="sm" variant="ghost" class="max-sm:h-11" disabled={busy}
              onclick={() => { copying = "new"; draft = ""; }}><Pencil aria-hidden="true" />Write a fact</Button>
          {/if}
        </div>
        <p class="text-meta text-muted-foreground">Dom’s journal is fiction. It isn’t evidence about anyone.</p>
        {#if copying !== null}{@render factForm()}{/if}
      </Card.Header>
      <Card.Content>
        {#each journal as item, i}
          {#if i === 0}
            <article class="grid gap-2 border-t py-4 last:pb-0">
              {@render dateAndMood(item, true)}
              <p class="font-serif text-[1.15rem] leading-relaxed whitespace-pre-line sm:text-xl">{item.entry}</p>
            </article>
          {:else}
            <details class="group border-t">
              <summary class="flex min-h-12 cursor-pointer list-none items-center justify-between gap-2 pt-3 pb-1 [&::-webkit-details-marker]:hidden">
                <span class="grid min-w-0 flex-1 gap-1">
                  {@render dateAndMood(item, false)}
                  <span class="truncate text-sm text-muted-foreground group-open:hidden">{item.entry}</span>
                </span>
                <ChevronDown class="size-4 shrink-0 text-muted-foreground group-open:rotate-180" aria-hidden="true" />
              </summary>
              <p class="py-2 font-serif text-lg leading-relaxed whitespace-pre-line">{item.entry}</p>
            </details>
          {/if}
        {:else}
          <p class="text-sm text-muted-foreground">No entries yet.</p>
        {/each}
      </Card.Content>
    </Card.Root>
    <div class="grid min-w-0 gap-4">{@render personal()}</div>
  </div>
{:else}
  <div class="grid gap-6">
    {@render personal()}
    <Card.Root>
      <Card.Header>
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
                  <div class="flex items-start gap-2">
                    <p class="min-w-0 flex-1">{item.entry}</p>
                    <Button size="xs" variant="ghost" disabled={busy} aria-label={`Copy to my page: ${item.entry}`}
                      aria-expanded={copying === i} onclick={() => { copying = i; draft = item.entry; }}>
                      <Copy aria-hidden="true" />Copy to my page
                    </Button>
                  </div>
                  {#if copying === i}
                    {@render factForm()}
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
{/if}
