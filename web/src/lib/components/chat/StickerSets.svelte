<script lang="ts">
  import Sticker from "@lucide/svelte/icons/sticker";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import { getJSON } from "$lib/api";
  import StickerSetDialog from "$lib/components/StickerSetDialog.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";

  // The sticker sets Dom picks stickers from, with a preview of each, until Settings → Personality holds them (Stage 1,
  // S6). `change` adds or removes one and answers whether it changed; `write` is All chats' one-at-a-time write.
  let {
    stickers,
    busy,
    change,
    write,
  }: {
    stickers: string[];
    busy: boolean;
    change: (action: "add" | "remove", name: string) => Promise<boolean>;
    write: (path: string, body: object) => Promise<boolean>;
  } = $props();

  let removing = $state<string | null>(null);
  let browsing = $state<string | null>(null);
  let opener: HTMLElement | null = null;
  let input = $state<HTMLInputElement | null>(null);
  let sticker = $state("");
  let previews = $state<Record<string, string>>({});

  $effect(() => {
    if (!stickers.length) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    async function loadPreviews() {
      try {
        const result = await getJSON<{ previews: Record<string, string>; pending: boolean }>("/api/stickers/previews");
        if (disposed) return;
        previews = result.previews;
        if (result.pending) timer = setTimeout(loadPreviews, 1500);
      } catch {
        // A missing preview leaves a placeholder on the tile.
      }
    }

    loadPreviews();
    return () => {
      disposed = true;
      clearTimeout(timer);
    };
  });

  async function add() {
    const name = sticker.trim();
    if (name && (await change("add", name))) sticker = "";
  }

  async function remove() {
    const name = removing;
    removing = null;
    if (name && (await change("remove", name))) {
      delete previews[name];
      if (browsing === name) browsing = null;
    }
  }
</script>

<Card.Root role="region" aria-labelledby="stickers-title">
  <Card.Header>
    <Card.Title id="stickers-title" class="flex items-center gap-1.5 text-lg">
      Sticker sets <InfoGlyph label="About sticker sets">The sets Dom picks stickers from.</InfoGlyph>
    </Card.Title>
  </Card.Header>
  <Card.Content class="grid gap-4">
    {#if stickers.length}
      <ul class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {#each stickers as name (name)}
          <li class="relative min-w-0 rounded-xl border bg-raised p-2.5">
            <button
              type="button"
              class="block w-full cursor-pointer rounded-lg text-left outline-none hover:underline focus-visible:ring-3 focus-visible:ring-ring/50"
              aria-label={`Browse ${name}`}
              aria-haspopup="dialog"
              onclick={(event) => {
                opener = event.currentTarget;
                browsing = name;
              }}
            >
              <span class="grid h-24 place-items-center rounded-lg border border-border/60 bg-background/60 px-2 py-1.5">
                {#if previews[name]}
                  <img src={previews[name]} alt={`Preview of ${name}`} class="h-20 max-w-full object-contain" onerror={() => delete previews[name]} />
                {:else}
                  <span class="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
                    <Sticker class="size-4" aria-hidden="true" /> No preview yet
                  </span>
                {/if}
              </span>
              <span class="mt-1.5 flex min-h-9 items-center pl-1 pr-10 font-mono text-sm text-signal-strong [overflow-wrap:anywhere]">{name}</span>
            </button>
            <IconButton label={`Remove ${name}`} icon={Trash2} size="icon" class="absolute right-2.5 bottom-2.5 text-muted-foreground hover:text-coral" disabled={busy} onclick={() => (removing = name)} />
          </li>
        {/each}
      </ul>
    {:else}
      <p class="text-sm text-muted-foreground">No sticker sets yet. Add one by its name or share link.</p>
    {/if}
    <form class="grid grid-cols-[minmax(0,1fr)_auto] items-end gap-3" onsubmit={(event) => (event.preventDefault(), add())}>
      <div class="grid gap-1.5">
        <Label for="sticker-name">Set name or link</Label>
        <Input id="sticker-name" bind:ref={input} bind:value={sticker} maxlength={200} />
      </div>
      <Button type="submit" variant="secondary" disabled={busy || !sticker.trim()}>Add</Button>
    </form>
    {#if stickers.length}
      <div>
        <Button variant="outline" size="sm" disabled={busy} onclick={() => write("/api/stickers/refresh", {})}>Refresh descriptions</Button>
      </div>
    {/if}
  </Card.Content>
</Card.Root>

<StickerSetDialog name={browsing} {busy} close={() => (browsing = null)} restoreFocus={() => (opener?.isConnected ? opener : input)?.focus()} remove={(name) => (removing = name)} />

<AlertDialog.Root open={removing !== null} onOpenChange={(open) => !open && (removing = null)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title class="[overflow-wrap:anywhere]">Remove {removing}?</AlertDialog.Title>
      <AlertDialog.Description>Dom stops using stickers from this set.</AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep it</AlertDialog.Cancel>
      <AlertDialog.Action variant="destructive-solid" onclick={remove}>Remove set</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
