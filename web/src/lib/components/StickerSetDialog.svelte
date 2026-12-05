<script lang="ts">
  import Sticker from "@lucide/svelte/icons/sticker";
  import X from "@lucide/svelte/icons/x";
  import { Dialog } from "bits-ui";
  import { getJSON } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { Button } from "$lib/components/ui/button";

  type StickerCard = { emoji: string | null; description: string | null; thumbnail: string | null };
  type Details = { stickers: StickerCard[] | null; pending: boolean };

  let { name, busy, close, restoreFocus, remove }: {
    name: string | null;
    busy: boolean;
    close: () => void;
    restoreFocus: () => void;
    remove: (name: string) => void;
  } = $props();

  let details = $state<Details | null>(null);
  let failed = $state(false);
  let broken = $state<Record<string, boolean>>({});
  let title = $state<HTMLElement | null>(null);

  $effect(() => {
    if (name === null) return;
    const url = `/api/stickers/sets/${encodeURIComponent(name)}`;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    details = null;
    failed = false;
    broken = {};

    async function load() {
      try {
        const result = await getJSON<Details>(url);
        if (disposed) return;
        details = result;
        if (result.pending) timer = setTimeout(load, 1500);
      } catch {
        if (!disposed) failed = true;
      }
    }

    load();
    return () => {
      disposed = true;
      clearTimeout(timer);
    };
  });
</script>

<Dialog.Root open={name !== null} onOpenChange={(open) => !open && close()}>
  <Dialog.Portal>
    <Dialog.Overlay class="fixed inset-0 z-50 bg-canvas/75 supports-backdrop-filter:backdrop-blur-xs" />
    <Dialog.Content
      class="fixed inset-x-0 bottom-0 z-50 mx-auto flex max-h-[88dvh] min-h-0 w-full flex-col rounded-t-2xl border bg-overlay text-foreground shadow-xl outline-none sm:inset-x-4 sm:top-1/2 sm:bottom-auto sm:w-auto sm:max-w-3xl sm:-translate-y-1/2 sm:rounded-2xl"
      onOpenAutoFocus={(event) => { event.preventDefault(); title?.focus(); }}
      onCloseAutoFocus={(event) => { event.preventDefault(); restoreFocus(); }}
    >
      <header class="flex items-start gap-2 border-b px-4 pt-4 pb-3 sm:px-6">
        <div class="min-w-0 flex-1">
          <Dialog.Title bind:ref={title} tabindex={-1} class="break-words text-lg font-semibold outline-none">
            {name}
          </Dialog.Title>
          <Dialog.Description class="mt-1 text-sm text-muted-foreground">Dom’s descriptions fill in over time.</Dialog.Description>
        </div>
        <IconButton label="Close sticker set" icon={X} onclick={close} />
      </header>

      <div class="min-h-0 overflow-y-auto px-4 py-4 sm:px-6">
        {#if details?.stickers?.length}
          <ul aria-label="Stickers" class="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-4">
            {#each details.stickers as item, index (index)}
              <li class="min-w-0 overflow-hidden rounded-xl border bg-raised">
                <div class="grid h-24 place-items-center bg-background/60">
                  {#if item.thumbnail && !broken[item.thumbnail]}
                    {@const src = item.thumbnail}
                    <img {src} alt="" width="96" height="96" loading="lazy" decoding="async" class="size-24 object-contain"
                      onerror={() => (broken[src] = true)} />
                  {:else}
                    <Sticker class="size-6 text-muted-foreground" aria-hidden="true" />
                  {/if}
                </div>
                <div class="flex items-start gap-2 p-2.5">
                  {#if item.emoji}<span class="shrink-0 leading-5">{item.emoji}</span>{/if}
                  <p class="min-w-0 text-sm leading-5 [overflow-wrap:anywhere]" class:text-muted-foreground={!item.description}>
                    {item.description ?? "Not described yet"}
                  </p>
                </div>
              </li>
            {/each}
          </ul>
        {:else if !details || details.stickers === null}
          <p role="status" class="text-sm text-muted-foreground">
            {failed || details?.pending === false ? "Couldn’t load this sticker set." : "Loading stickers…"}
          </p>
        {:else}
          <p class="text-sm text-muted-foreground">This set has no stickers.</p>
        {/if}
      </div>

      {#if name}
        {@const set = name}
        <footer class="flex flex-wrap justify-between gap-2 border-t px-4 pt-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] sm:px-6">
          <Button href={`https://t.me/addstickers/${set}`} target="_blank" rel="noopener noreferrer" variant="outline" size="sm">
            Open in Telegram<span class="sr-only"> (opens in a new tab)</span>
          </Button>
          <Button variant="ghost" size="sm" class="text-coral" disabled={busy} onclick={() => remove(set)}>Remove set</Button>
        </footer>
      {/if}
    </Dialog.Content>
  </Dialog.Portal>
</Dialog.Root>
