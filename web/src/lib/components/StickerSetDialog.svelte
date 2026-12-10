<script lang="ts">
  import PenLine from "@lucide/svelte/icons/pen-line";
  import Sticker from "@lucide/svelte/icons/sticker";
  import Tag from "@lucide/svelte/icons/tag";
  import X from "@lucide/svelte/icons/x";
  import { tick } from "svelte";
  import { Dialog } from "bits-ui";
  import { getJSON, send } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";

  // One sticker set: its stickers with Dom's descriptions, and the owner's own names for the set and any sticker,
  // which win over a description wherever Dom reads one. A blank name clears it.
  type StickerCard = { emoji: string | null; description: string | null; name: string | null; thumbnail: string | null };
  type Details = { title: string | null; name: string | null; stickers: StickerCard[] | null; pending: boolean };
  const MAX_NAME = 80; // dom/stickers.py MAX_NAME_CHARS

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
  let editing = $state<"set" | number | null>(null); // the set, or a sticker by its place
  let draft = $state("");
  let saving = $state(false);
  let field = $state<HTMLInputElement | null>(null);
  let content = $state<HTMLElement | null>(null);
  let timer: ReturnType<typeof setTimeout> | undefined;
  let generation = 0;
  const id = $props.id();

  function poll(url: string, run: number) {
    clearTimeout(timer);
    timer = setTimeout(() => load(url, run), 1500);
  }

  async function load(url: string, run: number) {
    try {
      const result = await getJSON<Details>(url);
      if (run !== generation) return;
      details = result;
      if (result.pending) poll(url, run);
    } catch {
      if (run === generation) failed = true;
    }
  }

  $effect(() => {
    if (name === null) return;
    const run = ++generation;
    details = null;
    failed = false;
    broken = {};
    editing = null;
    load(`/api/stickers/sets/${encodeURIComponent(name)}`, run);
    return () => {
      generation++;
      clearTimeout(timer);
    };
  });

  async function edit(target: "set" | number, current: string | null) {
    draft = current ?? "";
    editing = target;
    await tick();
    field?.focus();
  }

  // A sticker's pencil is replaced by its form, so focus goes back to the pencil drawn after it closes.
  function stopEditing() {
    const target = editing;
    editing = null;
    tick().then(() => content?.querySelector<HTMLElement>(`[data-names="${target}"]`)?.focus());
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (saving || name === null || editing === null) return;
    const set = name;
    const run = generation;
    saving = true;
    try {
      const body = editing === "set" ? { set, name: draft } : { set, index: editing, name: draft };
      const result = await send<Details & { message: string }>("/api/stickers/name", body);
      if (run !== generation) return;
      details = result;
      if (result.pending) poll(`/api/stickers/sets/${encodeURIComponent(set)}`, run);
      stopEditing();
    } catch {
      // the toast says why; the field keeps the name to fix
    } finally {
      saving = false;
    }
  }
</script>

{#snippet nameForm(label: string, help: string, placeholder: string)}
  <form class="grid min-w-0 gap-1.5" onsubmit={save}>
    <Label for={`${id}-name`} class="text-xs">{label}</Label>
    <Input id={`${id}-name`} bind:ref={field} bind:value={draft} maxlength={MAX_NAME} {placeholder} autocomplete="off"
      aria-describedby={`${id}-help`} onkeydown={(event) => event.key === "Escape" && (event.stopPropagation(), stopEditing())} />
    <p id={`${id}-help`} class="text-xs text-muted-foreground">{help}</p>
    <div class="flex flex-wrap gap-2">
      <Button type="submit" size="sm" disabled={saving}>{saving ? "Saving…" : "Save"}</Button>
      <Button type="button" variant="outline" size="sm" disabled={saving} onclick={stopEditing}>Cancel</Button>
    </div>
  </form>
{/snippet}

<Dialog.Root open={name !== null} onOpenChange={(open) => !open && close()}>
  <Dialog.Portal>
    <Dialog.Overlay class="fixed inset-0 z-50 bg-canvas/75 supports-backdrop-filter:backdrop-blur-xs" />
    <Dialog.Content
      class="fixed inset-x-0 bottom-0 z-50 mx-auto flex max-h-[88dvh] min-h-0 w-full flex-col rounded-t-2xl border bg-overlay text-foreground shadow-xl outline-none sm:inset-x-4 sm:top-1/2 sm:bottom-auto sm:w-auto sm:max-w-3xl sm:-translate-y-1/2 sm:rounded-2xl"
      bind:ref={content}
      onOpenAutoFocus={(event) => { event.preventDefault(); title?.focus(); }}
      onCloseAutoFocus={(event) => { event.preventDefault(); restoreFocus(); }}
    >
      <header class="grid gap-3 border-b px-4 pt-4 pb-3 sm:px-6">
        <div class="flex items-start gap-2">
          <div class="min-w-0 flex-1">
            <Dialog.Title bind:ref={title} tabindex={-1} class="break-words text-lg font-semibold outline-none">
              {details?.name ?? details?.title ?? name}
            </Dialog.Title>
            {#if details?.name || details?.title}
              <p class="font-mono text-xs text-muted-foreground [overflow-wrap:anywhere]">{name}</p>
            {/if}
            <Dialog.Description class="mt-1 text-sm text-muted-foreground">
              Dom’s descriptions fill in over time. A name you give wins over them.
            </Dialog.Description>
          </div>
          {#if details?.stickers}
            <IconButton label={details.name ? "Rename this set" : "Name this set"} icon={PenLine} disabled={saving}
              aria-expanded={editing === "set"} data-names="set" onclick={() => edit("set", details?.name ?? null)} />
          {/if}
          <IconButton label="Close sticker set" icon={X} onclick={close} />
        </div>
        {#if editing === "set"}
          {@render nameForm("Your name for this set", "Who or what it shows. Dom describes its stickers again with it in mind. Empty clears it.", details?.title ?? "")}
        {/if}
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
                {#if editing === index}
                  <div class="p-2.5">
                    {@render nameForm("Your name for it", "Empty clears it.", item.description ?? "")}
                  </div>
                {:else}
                  <div class="flex items-start gap-2 p-2.5">
                    {#if item.emoji}<span class="shrink-0 leading-5">{item.emoji}</span>{/if}
                    <div class="min-w-0 flex-1 text-sm leading-5 [overflow-wrap:anywhere]">
                      {#if item.name}
                        <p class="flex items-start gap-1">
                          <Tag class="mt-1 size-3 shrink-0 text-signal-strong" aria-hidden="true" />
                          <span><span class="sr-only">Your name:</span> {item.name}</span>
                        </p>
                        {#if item.description}<p class="mt-0.5 text-xs text-muted-foreground">{item.description}</p>{/if}
                      {:else}
                        <p class:text-muted-foreground={!item.description}>{item.description ?? "Not described yet"}</p>
                      {/if}
                    </div>
                    <IconButton label={`${item.name ? "Rename" : "Name"} sticker ${index + 1}`} icon={PenLine} size="icon-xs"
                      class="-mt-0.5 -mr-1 shrink-0 text-muted-foreground" disabled={saving}
                      data-names={index} onclick={() => edit(index, item.name)} />
                  </div>
                {/if}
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
